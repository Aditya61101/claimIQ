import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import portalocker
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import START
from langgraph.types import Command, Interrupt
from langsmith import tracing_context

from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.filesystem import (
    check_directory,
    check_private_file,
    check_sqlite_paths,
)
from claimiq.evaluation.workflow import DemoWorkflow, GraphContext, RecoveryIssue
from claimiq.services.common import DomainError

ROUTES = {
    "validate": "limit",
    "limit": "prepare",
    "prepare": "sharing",
    "sharing": "finalize",
    "finalize": None,
}
STEPS = {"limit": 1, "sharing": 2}
OUTPUTS = {
    "limit": {"consumed", "limit"},
    "sharing": {"consumed", "sharing"},
    "finalize": {"result"},
}


@contextmanager
def execution_lock(settings: Settings, evaluation_id: UUID) -> Iterator[None]:
    if not isinstance(evaluation_id, UUID):
        raise DomainError(ErrorCode.DOMAIN_INVALID)
    directory = settings.database_dir / "evaluation-locks"
    try:
        check_directory(directory)
        directory.mkdir(exist_ok=True)
        path = directory / f"{evaluation_id}.lock"
        check_private_file(path)
        lock = portalocker.Lock(path, mode="a+b", timeout=0)
        handle = lock.acquire()
        try:
            current = check_private_file(path)
            if current is None:
                raise OSError("The evaluation lock path disappeared.")
            if not os.path.samestat(current, os.fstat(handle.fileno())):
                raise OSError("The evaluation lock path changed.")
        except BaseException:
            lock.release()
            raise
    except portalocker.exceptions.AlreadyLocked as exc:
        raise DomainError(ErrorCode.DATABASE_BUSY) from exc
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise DomainError(ErrorCode.EVALUATION_EXECUTION_ERROR) from exc
    try:
        yield
    finally:
        lock.release()


@dataclass(frozen=True)
class Observation:
    values: dict
    node: str | None
    interrupt: Interrupt | None
    writes: dict


class Execution:
    def __init__(
        self, saver: SqliteSaver, spec: DemoWorkflow, evaluation_id: UUID
    ) -> None:
        self.saver = saver
        self.spec = spec
        self.graph = spec.factory(saver)
        self.config = {"configurable": {"thread_id": str(evaluation_id)}}

    def bootstrap(self, context: GraphContext) -> None:
        self.graph.update_state(
            self.config,
            {"identity": context.identity.model_dump(mode="json")},
            as_node=START,
        )

    def invoke(self, context: GraphContext, command: Command | None = None) -> None:
        self.graph.invoke(command, self.config, context=context, durability="sync")

    def observe(self) -> Observation | None:
        stored = self.saver.get_tuple(self.config)
        if stored is None:
            return None
        channels = stored.checkpoint["channel_values"]
        saved = getattr(
            self.spec,
            "saved_channels",
            {"identity", "consumed", "limit", "sharing", "result"},
        )
        routes_by_node = getattr(
            self.spec,
            "routes",
            {key: (route,) if route else () for key, route in ROUTES.items()},
        )
        outputs = getattr(self.spec, "outputs", OUTPUTS)
        interrupting = getattr(self.spec, "interrupting", STEPS)
        values = {key: item for key, item in channels.items() if key in saved}
        routes = [
            key.removeprefix("branch:to:")
            for key in channels
            if key.startswith("branch:to:")
        ]
        if len(routes) > 1 or (routes and routes[0] not in routes_by_node):
            raise RecoveryIssue("The checkpoint has an unsupported execution route.")
        node = routes[0] if routes else None
        writes = stored.pending_writes or []
        if not writes:
            return Observation(values, node, None, {})
        if node is None:
            raise RecoveryIssue("A completed checkpoint has unexpected pending writes.")
        tasks = self.graph.get_state(stored.config).tasks
        if len(tasks) != 1 or tasks[0].name != node:
            raise RecoveryIssue(
                "Pending writes cannot be assigned to a single execution node."
            )
        pending = {}
        allowed = set(outputs.get(node, ()))
        allowed.update(f"branch:to:{target}" for target in routes_by_node[node])
        if node in interrupting:
            allowed.update({"__interrupt__", "__resume__"})
        for task_id, channel, value in writes:
            if task_id != tasks[0].id or channel not in allowed or channel in pending:
                raise RecoveryIssue("The checkpoint has an unsupported pending write.")
            if channel.startswith("branch:to:") and value is not None:
                raise RecoveryIssue(
                    "A continuation route contains an unexpected value."
                )
            pending[channel] = value
        interruptions = pending.get("__interrupt__", [])
        if not isinstance(interruptions, list) or len(interruptions) > 1:
            raise RecoveryIssue("Expected at most one interrupt.")
        interruption = interruptions[0] if interruptions else None
        check_interrupt = getattr(self.spec, "check_interrupt", None)
        if interruption is not None and (
            not isinstance(interruption, Interrupt)
            or not interruption.id
            or (
                not check_interrupt(node, values, interruption.value)
                if check_interrupt
                else interruption.value != {"step": STEPS.get(node)}
            )
        ):
            raise RecoveryIssue(
                "An interrupt does not match its registered occurrence."
            )
        return Observation(values, node, interruption, pending)


@contextmanager
def checkpoint_execution(
    path: Path,
    spec: DemoWorkflow,
    evaluation_id: UUID,
    *,
    may_create: bool,
) -> Iterator[Execution]:
    try:
        check_sqlite_paths(path)
    except OSError as exc:
        raise RecoveryIssue("The checkpoint database path is unsafe.") from exc
    if not may_create and not path.is_file():
        raise RecoveryIssue("The checkpoint database is missing.")
    target = str(path) if may_create else f"{path.as_uri()}?mode=rw"
    connection = sqlite3.connect(
        target, uri=not may_create, timeout=5, check_same_thread=False
    )
    with closing(connection), tracing_context(enabled=False):
        if not may_create:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {"checkpoints", "writes"} <= tables:
                raise RecoveryIssue("The checkpoint schema is missing.")
        serializer = JsonPlusSerializer(
            pickle_fallback=False,
            allowed_msgpack_modules=[("langgraph.types", "Interrupt")],
        )
        yield Execution(SqliteSaver(connection, serde=serializer), spec, evaluation_id)

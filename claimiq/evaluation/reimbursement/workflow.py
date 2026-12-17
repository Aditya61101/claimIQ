"""Phase 3 workflow handler for versioned hospitalization reimbursement."""

from dataclasses import dataclass, replace
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from pydantic import TypeAdapter

from claimiq.core.exceptions import ErrorCode
from claimiq.evaluation.contracts import digest
from claimiq.evaluation.types import TaskStatus
from claimiq.evaluation.workflow import RecoveryIssue
from claimiq.services.common import DomainError, ServiceContext

from .artifacts import journal_identity
from .durable_contracts import Audit, Consumption, Identity, RequestEnvelope, Snapshot
from .progression import (
    AuditEncoding,
    final_audit,
    make_request,
    next_step,
    receipt_key,
    replay,
)
from .receipts import Receipt, admit, admit_raw, load_receipts


class State(TypedDict, total=False):
    identity: dict
    consumed: list[dict]
    pending: dict | None
    result: dict | None


@dataclass
class TerminalAudit:
    identity: tuple | None = None
    audit: Audit | None = None
    marker: dict | None = None
    payload: dict | None = None


@dataclass
class ReplayProjection:
    # Single-entry, operation-local projection of a freshly verified journal.
    key: tuple | None = None
    state: object = None
    planned: object = None
    prepared: tuple | None = None


@dataclass(frozen=True)
class Context:
    identity: Identity
    snapshot: Snapshot
    services: ServiceContext
    tasks: tuple
    receipts: tuple[Receipt, ...]
    accepted: tuple | None = None
    terminal: TerminalAudit | None = None
    replay_projection: ReplayProjection | None = None


@dataclass(frozen=True)
class Progress:
    markers: tuple[Consumption, ...]
    result: Audit | None = None
    pending_resume: bool = False
    request: RequestEnvelope | None = None
    error_code: ErrorCode | None = None
    stored_result: dict | None = None

    @property
    def failed(self) -> bool:
        return self.error_code is not None


def _plan(context, count, receipts):
    # All Context instances used by the drive originate from _load, or
    # from freshly admitted and reloaded receipts. Hash the actual request
    # payloads, accepted response identities, snapshot and receipt digests.
    # Only the consumed prefix is an input to this projection. The remaining
    # task/response and its checkpoint are checked independently in verify.
    # Accepting the next response does not mutate that already checked prefix.
    slot = context.replay_projection
    journal = replace(context, tasks=context.tasks[:count], receipts=receipts)
    key = (count, journal_identity(journal))
    if slot is not None and slot.key == key:
        return slot.state, slot.planned
    state = replay(context.identity, context.snapshot, context.tasks[:count], receipts)
    planned = next_step(context.snapshot, state, context.tasks[:count])
    if slot is not None:
        slot.key, slot.state, slot.planned, slot.prepared = key, state, planned, None
    return state, planned


def _receipts(context):
    with context.services.operation(include_fts=False) as session:
        return load_receipts(
            session, context.identity.evaluation_id, context.snapshot.inputs
        )


def _prepared(context: Context, count: int, receipts):
    state, planned = _plan(context, count, receipts)
    if planned is None:
        return None, state, receipts
    needed = {receipt_key(count + 1, action) for action in planned.actions}
    have = {item.key for item in receipts}
    if needed - have and "retrieval-budget" not in have:
        raise RecoveryIssue("An interrupt lacks its committed retrieval receipts.")
    slot = context.replay_projection
    if slot is not None and slot.prepared is not None:
        return slot.prepared, state, receipts
    request = make_request(context.identity, state, count + 1, planned, receipts)
    prepared = (request, planned.kind)
    if slot is not None:
        slot.prepared = prepared
    return prepared, state, receipts


def _audit(context, count, receipts, state):
    identity = (count, journal_identity(context))
    slot = context.terminal
    if slot is not None and slot.identity == identity:
        return slot.audit, slot.marker
    encoding = AuditEncoding()
    try:
        audit = final_audit(
            context.identity,
            context.snapshot,
            context.tasks[:count],
            receipts,
            state,
            encoding=encoding,
        )
    except DomainError as exc:
        if exc.code not in {
            ErrorCode.EVALUATION_EXECUTION_ERROR,
            ErrorCode.EVALUATION_AUDIT_BUDGET,
        }:
            raise
        return None, {"error": exc.code.value}
    if encoding.payload is None or encoding.checksum is None:
        raise RecoveryIssue("Final audit encoding was not produced.")
    payload = encoding.payload
    marker = {"digest": encoding.checksum}
    if slot is not None:
        slot.identity, slot.audit, slot.marker, slot.payload = (
            identity,
            audit,
            marker,
            payload,
        )
    return audit, marker


def _terminal_matches(recorded, expected):
    return recorded == expected or (
        expected == {"error": ErrorCode.EVALUATION_AUDIT_BUDGET.value}
        and recorded == {"error": ErrorCode.EVALUATION_EXECUTION_ERROR.value}
    )


def _descriptor(request, kind, count):
    return {
        "step": count + 1,
        "request_sha256": digest(request.model_dump(mode="json")),
        "kind": kind.value,
    }


def before_prepare(context: Context, count: int):
    """Keep live reads and receipt transactions outside checkpoint execution."""
    changed = False
    if count == 0:
        raw = tuple(
            item for item in context.snapshot.inputs.evidence if item.kind == "RAW"
        )
        for offset in range(0, len(raw), 64):
            changed = True
            admit_raw(
                context.services,
                context.identity.evaluation_id,
                context.snapshot.inputs,
                f"claim-raw:{offset // 64}",
                raw[offset : offset + 64],
            )
    state, planned = _plan(context, count, context.receipts)
    if planned:
        for action in planned.actions:
            changed = True
            admit(
                context.services,
                context.identity.evaluation_id,
                state.inputs,
                receipt_key(count + 1, action),
                action,
                state.selections,
            )
    return replace(context, receipts=_receipts(context)) if changed else context


def prepare(state: State, runtime: Runtime[Context]):
    context = runtime.context
    if Identity.model_validate(state["identity"]) != context.identity:
        raise RecoveryIssue("A checkpoint belongs to a different evaluation.")
    count = len(state.get("consumed", []))
    prepared, computed, receipts = _prepared(context, count, context.receipts)
    if prepared is not None:
        request, kind = prepared
        return Command(
            update={"pending": _descriptor(request, kind, count)}, goto="respond"
        )
    _, result = _audit(context, count, receipts, computed)
    return Command(update={"pending": None, "result": result}, goto=END)


def respond(state: State, runtime: Runtime[Context]):
    marker = Consumption.model_validate(interrupt(state["pending"]))
    context = runtime.context
    ordinal = len(state.get("consumed", []))
    if (
        ordinal >= len(context.tasks)
        or marker != context.tasks[ordinal].marker()
        or marker.step != ordinal + 1
    ):
        raise RecoveryIssue("The resumed response does not match its accepted task.")
    return {"consumed": [*state.get("consumed", []), marker.model_dump(mode="json")]}


def graph(saver):
    builder = StateGraph(State, context_schema=Context)
    builder.add_node("prepare", prepare, ends=("respond", END))
    builder.add_node("respond", respond)
    builder.add_edge(START, "prepare")
    builder.add_edge("respond", "prepare")
    return builder.compile(checkpointer=saver, interrupt_after=["respond"])


class Workflow:
    snapshot_contract = TypeAdapter(Snapshot)
    identity_contract = Identity
    factory = staticmethod(graph)
    start_node = "prepare"
    saved_channels = {"identity", "consumed", "pending", "result"}
    routes = {"prepare": ("respond",), "respond": ("prepare",)}
    outputs = {"prepare": {"pending", "result"}, "respond": {"consumed"}}
    interrupting = {"respond"}
    before_prepare = staticmethod(before_prepare)

    @staticmethod
    def check_interrupt(node, values, value):
        return node == "respond" and value == values.get("pending")

    @staticmethod
    def verify(observation, context):
        values, node, writes = observation.values, observation.node, observation.writes
        if Identity.model_validate(values.get("identity")) != context.identity:
            raise RecoveryIssue("Checkpoint identity differs from the frozen run.")
        markers = tuple(
            Consumption.model_validate(item) for item in values.get("consumed", ())
        )
        count = len(markers)
        if count > len(context.tasks) or len(context.tasks) > count + 1:
            raise RecoveryIssue(
                "Checkpoint consumption is inconsistent with the task journal."
            )
        for index, marker in enumerate(markers):
            task = context.tasks[index]
            if (
                task.row.status
                not in {TaskStatus.APPLIED, TaskStatus.RESPONSE_ACCEPTED}
                or marker != task.marker()
            ):
                raise RecoveryIssue(
                    "A checkpoint consumption marker has no accepted response."
                )
        remaining = context.tasks[count] if count < len(context.tasks) else None
        paused = observation.interrupt
        if remaining and (
            not paused
            or remaining.envelope.interrupt_id != paused.id
            or remaining.row.status
            not in {TaskStatus.PENDING, TaskStatus.RESPONSE_ACCEPTED}
        ):
            raise RecoveryIssue(
                "The unresolved task does not match the checkpoint interrupt."
            )
        if node == "respond":
            prepared, _, _ = _prepared(context, count, context.receipts)
            if prepared is None:
                raise RecoveryIssue(
                    "Checkpoint requests a task after workflow completion."
                )
            req, kind = prepared
            if (
                values.get("pending") != _descriptor(req, kind, count)
                or values.get("result") is not None
            ):
                raise RecoveryIssue("Checkpoint does not bind the reproducible task.")
            waiting = "__resume__" in writes
            envelope = (
                RequestEnvelope(
                    request=req,
                    kind=kind,
                    step=count + 1,
                    interrupt_id=paused.id,
                )
                if paused
                else None
            )
            if remaining is not None and remaining.envelope != envelope:
                raise RecoveryIssue(
                    "Persisted task differs from its checkpoint request."
                )
            if writes and not paused:
                raise RecoveryIssue(
                    "The response node has writes without an interrupt."
                )
            continuation = {"consumed", "branch:to:prepare"}
            active = continuation & writes.keys()
            if (active and (active != continuation or not waiting)) or (
                waiting
                and (
                    remaining is None
                    or remaining.row.status != TaskStatus.RESPONSE_ACCEPTED
                )
            ):
                raise RecoveryIssue(
                    "A pending continuation lacks a committed response."
                )
            if waiting:
                expected = remaining.marker().model_dump(mode="json")
                if writes["__resume__"] != [expected] or (
                    active
                    and writes["consumed"] != [*values.get("consumed", []), expected]
                ):
                    raise RecoveryIssue(
                        "Pending writes conflict with accepted consumption."
                    )
            return Progress(markers, request=envelope, pending_resume=waiting)
        if node == "prepare" and not writes:
            if values.get("result") is not None:
                raise RecoveryIssue("A nonterminal checkpoint contains final output.")
            return Progress(markers)
        prepared, state, receipts = _prepared(context, count, context.receipts)
        if prepared is not None:
            req, kind = prepared
            if node != "prepare" or writes != {
                "pending": _descriptor(req, kind, count),
                "branch:to:respond": None,
            }:
                raise RecoveryIssue("Pending task preparation cannot be verified.")
            return Progress(markers)
        audit, terminal = _audit(context, count, receipts, state)
        if node == "prepare":
            if (
                set(writes) != {"pending", "result"}
                or writes["pending"] is not None
                or not _terminal_matches(writes["result"], terminal)
            ):
                raise RecoveryIssue("Pending final output differs from durable inputs.")
            return Progress(markers)
        if (
            node is not None
            or values.get("pending") is not None
            or not _terminal_matches(values.get("result"), terminal)
        ):
            raise RecoveryIssue(
                "Final graph marker does not match the calculated audit."
            )
        # Reuse the exact serialized value whose digest was just checked
        # against the terminal checkpoint. It is private to this drive
        # and was bounded and verified during final_audit.
        slot = context.terminal
        stored_result = (
            {"audit": slot.payload, "sha256": terminal["digest"]}
            if audit is not None and slot is not None and slot.audit is audit
            else None
        )
        return Progress(
            markers,
            result=audit,
            error_code=ErrorCode(terminal["error"]) if audit is None else None,
            stored_result=stored_result,
        )

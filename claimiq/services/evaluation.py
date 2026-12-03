import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from langgraph.types import Command
from pydantic import ValidationError
from sqlalchemy.orm import Session

from claimiq import __version__
from claimiq.core.exceptions import ClaimIQError, ErrorCode
from claimiq.evaluation.checkpoints import (
    STEPS,
    Observation,
    checkpoint_execution,
    execution_lock,
)
from claimiq.evaluation.contracts import (
    WORKFLOW_TYPE,
    WORKFLOW_VERSION,
    DemoResult,
    EvaluationRecord,
    PendingTask,
    StartManaged,
    StartQuick,
    digest,
)
from claimiq.evaluation.reconciliation import (
    Progress,
    TaskEvidence,
    expected_result,
    load_task,
    verify_observation,
)
from claimiq.evaluation.snapshots import build_snapshot
from claimiq.evaluation.types import EvaluationStatus, TaskKind, TaskStatus
from claimiq.evaluation.workflow import (
    TASKS,
    WORKFLOWS,
    DemoWorkflow,
    GraphContext,
    RecoveryIssue,
    task_request,
    validate_response,
)
from claimiq.models import EvaluationRun, EvaluationSnapshot, ReasoningTask
from claimiq.repositories.evaluation import EvaluationRepository
from claimiq.services.common import (
    DomainError,
    ServiceContext,
    conflict,
    insert,
    invalid,
    now,
    require,
)
from claimiq.services.contracts import DEFAULT_PAGE, Page

_TERMINAL = {
    EvaluationStatus.COMPLETED,
    EvaluationStatus.CANCELLED,
    EvaluationStatus.FAILED,
}
_AWAITING = {EvaluationStatus.AWAITING_REASONING, EvaluationStatus.AWAITING_USER_INPUT}


@dataclass(frozen=True)
class RunEvidence:
    run: EvaluationRun
    workflow: DemoWorkflow
    context: GraphContext
    tasks: list[TaskEvidence]

    @property
    def can_bootstrap(self) -> bool:
        return (
            self.run.started_at is None
            and not self.tasks
            and self.run.status
            in {
                EvaluationStatus.CREATED,
                EvaluationStatus.RECOVERY_REQUIRED,
            }
        )


def _spec(run: EvaluationRun) -> DemoWorkflow:
    spec = WORKFLOWS.get((run.workflow_type, run.workflow_version))
    if spec is None:
        raise RecoveryIssue("Workflow version is unavailable.")
    return spec


def _load(session: Session, evaluation_id: UUID) -> RunEvidence:
    run = require(session, EvaluationRun, evaluation_id)
    spec = _spec(run)
    stored = session.get(EvaluationSnapshot, evaluation_id)
    if (
        stored is None
        or stored.schema_version != 1
        or digest(stored.payload) != stored.payload_sha256
    ):
        raise RecoveryIssue("Snapshot is missing or its digest does not match.")
    snapshot = spec.snapshot_contract.validate_python(stored.payload)
    if digest(snapshot.model_dump(mode="json")) != stored.payload_sha256:
        raise RecoveryIssue("The snapshot payload is not in its persisted format.")
    if snapshot.mode != run.mode or getattr(snapshot, "claim_id", None) != run.claim_id:
        raise RecoveryIssue("Snapshot does not belong to the evaluation.")
    if snapshot.mode == "MANAGED" and snapshot.claim.claim_id != run.claim_id:
        raise RecoveryIssue("The nested claim does not match the evaluation.")
    identity = spec.identity_contract(
        evaluation_id=run.id,
        snapshot_sha256=stored.payload_sha256,
        workflow_type=run.workflow_type,
        workflow_version=run.workflow_version,
    )
    rows = EvaluationRepository(session).tasks(run.id)
    if len(rows) > 2:
        raise RecoveryIssue("Unexpected number of reasoning occurrences.")
    if any(row.sequence_number != index for index, row in enumerate(rows, 1)):
        raise RecoveryIssue("Reasoning occurrences are out of sequence.")
    tasks = [
        load_task(row, task_request(snapshot, run.id, row.id, row.sequence_number))
        for row in rows
    ]
    return RunEvidence(run, spec, GraphContext(identity, snapshot), tasks)


class EvaluationService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context
        self._settings = context.database.settings

    def _load(self, evaluation_id: UUID) -> RunEvidence:
        with self._context.operation() as session:
            return _load(session, evaluation_id)

    @contextmanager
    def _execution(self, evaluation_id: UUID):
        self.get_status(evaluation_id)
        with execution_lock(self._settings, evaluation_id):
            try:
                yield
            except (RecoveryIssue, ValueError, KeyError, TypeError) as exc:
                self._mark_recovery(evaluation_id)
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
            except sqlite3.Error as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                    self._mark_recovery(evaluation_id)
                    raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
                if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise DomainError(ErrorCode.DATABASE_BUSY) from exc
                raise DomainError(ErrorCode.EVALUATION_EXECUTION_ERROR) from exc
            except ClaimIQError:
                raise
            except Exception as exc:
                raise DomainError(ErrorCode.EVALUATION_EXECUTION_ERROR) from exc

    def _mark_recovery(self, evaluation_id: UUID) -> None:
        with self._context.operation(write=True) as session:
            run = require(session, EvaluationRun, evaluation_id)
            if run.status not in _TERMINAL:
                run.status = EvaluationStatus.RECOVERY_REQUIRED
                run.error_code = ErrorCode.EVALUATION_RECOVERY_REQUIRED

    def _mark_running(self, evaluation_id: UUID) -> None:
        with self._context.operation(write=True) as session:
            run = require(session, EvaluationRun, evaluation_id)
            run.started_at = run.started_at or now()
            run.status = EvaluationStatus.RUNNING
            run.error_code = None

    def start(self, request: StartQuick | StartManaged | dict) -> EvaluationRecord:
        try:
            workflow = WORKFLOWS[WORKFLOW_TYPE, WORKFLOW_VERSION]
            data = workflow.request_contract.validate_python(
                request.model_dump(mode="json")
                if isinstance(request, (StartQuick, StartManaged))
                else request
            )
            with self._context.operation(write=True) as session:
                snapshot = build_snapshot(session, data)
                payload = snapshot.model_dump(mode="json")
                timestamp = now()
                run = insert(
                    session,
                    EvaluationRun(
                        claim_id=getattr(data, "claim_id", None),
                        mode=data.mode,
                        status=EvaluationStatus.CREATED,
                        workflow_type=WORKFLOW_TYPE,
                        workflow_version=WORKFLOW_VERSION,
                        engine_version=__version__,
                        created_at=timestamp,
                        updated_at=timestamp,
                    ),
                )
                session.add(
                    EvaluationSnapshot(
                        evaluation_id=run.id,
                        schema_version=snapshot.schema_version,
                        payload=payload,
                        payload_sha256=digest(payload),
                    )
                )
                evaluation_id = run.id
        except (ValidationError, ValueError) as exc:
            raise invalid(
                "Invalid evaluation input or unsupported snapshot size."
            ) from exc
        try:
            return self.resume(evaluation_id)
        except DomainError as exc:
            exc.evaluation_id = evaluation_id
            raise

    def get_status(self, evaluation_id: UUID) -> EvaluationRecord:
        if not isinstance(evaluation_id, UUID):
            raise invalid("The evaluation identifier must be a UUID.")
        with self._context.operation() as session:
            return EvaluationRecord.model_validate(
                require(session, EvaluationRun, evaluation_id)
            )

    def list(
        self,
        *,
        claim_id: UUID | None = None,
        status: EvaluationStatus | None = None,
        page: Page = DEFAULT_PAGE,
    ) -> list[EvaluationRecord]:
        with self._context.operation() as session:
            rows = EvaluationRepository(session).list(
                claim_id, status, page.limit, page.offset
            )
            return [EvaluationRecord.model_validate(row) for row in rows]

    def get_pending_task(self, evaluation_id: UUID) -> PendingTask | None:
        with self._context.operation() as session:
            run = require(session, EvaluationRun, evaluation_id)
            if run.status not in _AWAITING:
                return None
            try:
                evidence = _load(session, evaluation_id)
            except (RecoveryIssue, ValueError) as exc:
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
            if (
                not evidence.tasks
                or evidence.tasks[-1].row.status != TaskStatus.PENDING
            ):
                return None
            request = evidence.tasks[-1].request
            return PendingTask(
                **request.model_dump(),
                response_schema=TASKS[
                    request.task_type, request.task_version
                ].response.model_json_schema(),
            )

    def get_result(self, evaluation_id: UUID) -> DemoResult | None:
        with self._context.operation() as session:
            run = require(session, EvaluationRun, evaluation_id)
            if run.status != EvaluationStatus.COMPLETED:
                return None
            try:
                if run.result_schema_version != 1:
                    raise RecoveryIssue("The result version is unsupported.")
                evidence = _load(session, evaluation_id)
                result = evidence.workflow.result_contract.model_validate(
                    run.result_payload
                )
                if any(
                    task.row.status != TaskStatus.APPLIED for task in evidence.tasks
                ) or (result != expected_result(evidence.tasks)):
                    raise RecoveryIssue("Result does not match the applied responses.")
                return result
            except (RecoveryIssue, ValueError) as exc:
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc

    def cancel(self, evaluation_id: UUID) -> EvaluationRecord:
        self.get_status(evaluation_id)
        with (
            execution_lock(self._settings, evaluation_id),
            self._context.operation(write=True) as session,
        ):
            run = require(session, EvaluationRun, evaluation_id)
            if run.status == EvaluationStatus.CANCELLED:
                return EvaluationRecord.model_validate(run)
            if run.status in _TERMINAL:
                raise conflict("This evaluation cannot be cancelled.")
            for row in EvaluationRepository(session).tasks(run.id):
                if row.status in {TaskStatus.PENDING, TaskStatus.RESPONSE_ACCEPTED}:
                    row.status = TaskStatus.CANCELLED
            run.status = EvaluationStatus.CANCELLED
            run.error_code = None
            run.finished_at = now()
            session.flush()
            return EvaluationRecord.model_validate(run)

    def resume(self, evaluation_id: UUID) -> EvaluationRecord:
        with self._execution(evaluation_id):
            if self.get_status(evaluation_id).status in _TERMINAL:
                raise conflict("Terminal evaluations cannot resume.")
            return self._drive(evaluation_id)

    def _synchronize(
        self,
        evaluation_id: UUID,
        evidence: RunEvidence,
        observation: Observation,
        progress: Progress,
    ) -> EvaluationRecord:
        with self._context.operation(write=True) as session:
            run = require(session, EvaluationRun, evaluation_id)
            for marker in progress.markers:
                task = require(session, ReasoningTask, marker.task_id)
                if task.status == TaskStatus.RESPONSE_ACCEPTED:
                    task.status = TaskStatus.APPLIED
                    task.applied_at = now()
            # Flush resolved tasks before inserting the next unresolved task.
            session.flush()
            run.error_code = None
            if progress.result is not None:
                run.result_payload = progress.result.model_dump(mode="json")
                run.result_schema_version = progress.result.schema_version
                run.finished_at = now()
                run.status = EvaluationStatus.COMPLETED
            else:
                step = STEPS[observation.node]
                request = task_request(
                    evidence.context.snapshot, evaluation_id, uuid4(), step
                )
                if len(evidence.tasks) < step:
                    session.add(
                        ReasoningTask(
                            id=request.task_id,
                            evaluation_id=evaluation_id,
                            sequence_number=step,
                            task_type=request.task_type,
                            task_version=request.task_version,
                            task_kind=request.kind,
                            status=TaskStatus.PENDING,
                            interrupt_id=observation.interrupt.id,
                            request_payload=request.model_dump(mode="json"),
                        )
                    )
                run.status = (
                    EvaluationStatus.AWAITING_REASONING
                    if request.kind == TaskKind.REASONING
                    else EvaluationStatus.AWAITING_USER_INPUT
                )
            session.flush()
            return EvaluationRecord.model_validate(run)

    @staticmethod
    def _resume_context(
        evidence: RunEvidence, observation: Observation
    ) -> GraphContext:
        if observation.node not in STEPS or not evidence.tasks:
            return evidence.context
        task = evidence.tasks[-1]
        if task.request.sequence_number != STEPS[observation.node] or (
            task.row.status != TaskStatus.RESPONSE_ACCEPTED
        ):
            return evidence.context
        return replace(
            evidence.context,
            accepted=(
                task.resume_marker(),
                task.request,
                task.response.model_dump(mode="json"),
            ),
        )

    def _drive(self, evaluation_id: UUID) -> EvaluationRecord:
        evidence = self._load(evaluation_id)
        with checkpoint_execution(
            self._settings.checkpoint_path,
            evidence.workflow,
            evaluation_id,
            may_create=evidence.can_bootstrap,
        ) as execution:
            if execution.observe() is None:
                if not evidence.can_bootstrap:
                    raise RecoveryIssue(
                        "A previously started evaluation has no checkpoint."
                    )
                execution.bootstrap(evidence.context)
            for _ in range(8):
                evidence = self._load(evaluation_id)
                observation = execution.observe()
                if observation is None:
                    raise RecoveryIssue("The checkpoint disappeared.")
                progress = verify_observation(
                    observation, evidence.context, evidence.tasks
                )
                if evidence.run.started_at is None:
                    if observation.node != "validate" or observation.writes:
                        raise RecoveryIssue(
                            "An unstarted evaluation has an advanced checkpoint."
                        )
                    self._mark_running(evaluation_id)
                if progress.result is not None:
                    return self._synchronize(
                        evaluation_id, evidence, observation, progress
                    )

                context = self._resume_context(evidence, observation)
                if observation.interrupt is not None and not progress.pending_resume:
                    status = self._synchronize(
                        evaluation_id, evidence, observation, progress
                    )
                    if context.accepted is None:
                        return status
                    marker = context.accepted[0]
                    execution.invoke(
                        context,
                        Command(
                            resume={
                                observation.interrupt.id: marker.model_dump(
                                    mode="json"
                                ),
                            }
                        ),
                    )
                else:
                    execution.invoke(context)
            raise RecoveryIssue(
                "The workflow did not reach a supported stable boundary."
            )

    def _pending_observation(self, evidence: RunEvidence) -> None:
        with checkpoint_execution(
            self._settings.checkpoint_path,
            evidence.workflow,
            evidence.run.id,
            may_create=False,
        ) as execution:
            observation = execution.observe()
            if observation is None:
                raise RecoveryIssue("Pending task has no checkpoint.")
            progress = verify_observation(observation, evidence.context, evidence.tasks)
            if observation.interrupt is None or progress.pending_resume:
                raise RecoveryIssue("Pending task is not at a fresh interrupt.")

    def submit_response(
        self,
        evaluation_id: UUID,
        task_id: UUID,
        response: object,
    ) -> EvaluationRecord:
        with self._execution(evaluation_id):
            evidence = self._load(evaluation_id)
            task = next(
                (item for item in evidence.tasks if item.row.id == task_id), None
            )
            if task is None:
                raise DomainError(ErrorCode.NOT_FOUND)
            if evidence.run.status in {
                EvaluationStatus.CANCELLED,
                EvaluationStatus.FAILED,
            }:
                raise conflict("Terminal evaluations cannot accept responses.")
            if evidence.run.status == EvaluationStatus.RECOVERY_REQUIRED:
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED)
            try:
                validated = validate_response(task.request, response)
            except (TypeError, ValueError) as exc:
                raise invalid(
                    "Invalid response for the registered reasoning task."
                ) from exc
            payload = validated.model_dump(mode="json")
            checksum = digest(payload)
            if task.row.status in {TaskStatus.APPLIED, TaskStatus.RESPONSE_ACCEPTED}:
                if checksum != task.row.response_sha256:
                    raise conflict("An accepted response cannot be replaced.")
                if task.row.status == TaskStatus.APPLIED:
                    return EvaluationRecord.model_validate(evidence.run)
                return self._drive(evaluation_id)
            if (
                evidence.run.status not in _AWAITING
                or task.row.status != TaskStatus.PENDING
            ):
                raise conflict("The task is not awaiting a response.")

            self._pending_observation(evidence)
            with self._context.operation(write=True) as session:
                row = require(session, ReasoningTask, task_id)
                row.response_payload = payload
                row.response_sha256 = checksum
                row.accepted_at = now()
                row.status = TaskStatus.RESPONSE_ACCEPTED
            return self._drive(evaluation_id)

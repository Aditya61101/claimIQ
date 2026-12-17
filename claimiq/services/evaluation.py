import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

from langgraph.types import Command
from pydantic import ValidationError
from sqlalchemy import Text, cast, func, select
from sqlalchemy.orm import Session, defer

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
    artifact_bytes,
    digest,
)
from claimiq.evaluation.reconciliation import (
    Progress,
    expected_result,
    load_task,
    verify_observation,
)
from claimiq.evaluation.reimbursement.artifacts import ResultProofs, journal_identity
from claimiq.evaluation.snapshots import build_snapshot
from claimiq.evaluation.types import EvaluationStatus, TaskKind, TaskStatus
from claimiq.evaluation.workflow import (
    TASKS,
    WORKFLOWS,
    GraphContext,
    RecoveryIssue,
    task_request,
    validate_response,
)
from claimiq.models import EvaluationRun, EvaluationSnapshot, ReasoningTask
from claimiq.repositories.evaluation import EvaluationRepository
from claimiq.services.common import (
    DomainError,
    ReimbursementValidationError,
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


def _serialize_snapshot(snapshot):
    from claimiq.evaluation.reimbursement.budgets import snapshot_limit
    from claimiq.evaluation.reimbursement.durable_contracts import SNAPSHOT_LIMIT

    payload = snapshot.model_dump(mode="json")
    encoded = artifact_bytes(payload)
    if len(encoded) > SNAPSHOT_LIMIT:
        raise snapshot_limit()
    return payload, sha256(encoded).hexdigest()


@dataclass(frozen=True)
class RunEvidence:
    run: EvaluationRun
    workflow: object
    context: object
    tasks: tuple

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


def _spec(run: EvaluationRun):
    if (run.workflow_type, run.workflow_version) == (
        "hospitalization_reimbursement",
        1,
    ):
        from claimiq.evaluation.reimbursement.workflow import Workflow

        return Workflow()
    spec = WORKFLOWS.get((run.workflow_type, run.workflow_version))
    if spec is None:
        raise RecoveryIssue("Workflow version is unavailable.")
    return spec


@dataclass
class _SnapshotProof:
    # Scoped to one drive, never carried across tools or workspaces.
    key: tuple | None = None
    value: object = None
    raw_payload: str | None = None
    receipt_proof: object = None


def _validated_snapshot(stored, contract, proof=None):
    if (
        stored is None
        or stored.schema_version != 1
        or digest(stored.payload) != stored.payload_sha256
    ):
        raise RecoveryIssue("Snapshot is missing or its digest does not match.")
    key = (stored.evaluation_id, contract, stored.schema_version, stored.payload_sha256)
    # The stored payload is freshly hashed above on *every* read. The
    # versioned snapshot contract and canonical round trip need only be
    # evaluated once per exact artifact within this drive.
    if proof is not None and proof.key == key:
        return proof.value
    snapshot = contract.validate_python(stored.payload)
    if digest(snapshot.model_dump(mode="json")) != stored.payload_sha256:
        raise RecoveryIssue("The snapshot payload is not in its persisted format.")
    if proof is not None:
        proof.key, proof.value = key, snapshot
        proof.raw_payload = None
    return snapshot


def _read_snapshot(session, evaluation_id, contract, proof):
    if proof is None:
        row = session.get(EvaluationSnapshot, evaluation_id)
        return _validated_snapshot(row, contract), row.payload_sha256
    # Re-read the complete actual stored text every time. Identical bytes
    # plus identical metadata are the proof of the same verified artifact;
    # a different byte, checksum or contract requires full revalidation.
    row = session.execute(
        select(
            EvaluationSnapshot.evaluation_id,
            EvaluationSnapshot.schema_version,
            EvaluationSnapshot.payload_sha256,
            cast(EvaluationSnapshot.payload, Text).label("raw_payload"),
        ).where(EvaluationSnapshot.evaluation_id == evaluation_id)
    ).one_or_none()
    if row is None or row.schema_version != 1:
        raise RecoveryIssue("Snapshot is missing or its version is unsupported.")
    key = (row.evaluation_id, contract, row.schema_version, row.payload_sha256)
    if proof.key == key and proof.raw_payload == row.raw_payload:
        return proof.value, row.payload_sha256
    stored = SimpleNamespace(
        evaluation_id=row.evaluation_id,
        schema_version=row.schema_version,
        payload_sha256=row.payload_sha256,
        payload=json.loads(row.raw_payload),
    )
    snapshot = _validated_snapshot(stored, contract, proof)
    proof.raw_payload = row.raw_payload
    return snapshot, row.payload_sha256


def _load(
    session: Session, evaluation_id: UUID, services: ServiceContext, snapshot_proof=None
) -> RunEvidence:
    run = require(session, EvaluationRun, evaluation_id)
    spec = _spec(run)
    snapshot, snapshot_sha256 = _read_snapshot(
        session, evaluation_id, spec.snapshot_contract, snapshot_proof
    )
    if run.workflow_type == "hospitalization_reimbursement":
        from claimiq.evaluation.reimbursement.progression import (
            load_task as load_reimbursement_task,
        )
        from claimiq.evaluation.reimbursement.receipts import ReadProof, load_receipts
        from claimiq.evaluation.reimbursement.workflow import Context

        if snapshot.inputs.mode != run.mode or snapshot.inputs.claim_id != run.claim_id:
            raise RecoveryIssue(
                "Reimbursement snapshot does not belong to the evaluation."
            )
        rows = EvaluationRepository(session).tasks(run.id, limit=6)
        if len(rows) > snapshot.budgets.reasoning + snapshot.budgets.user_input or any(
            row.sequence_number != index for index, row in enumerate(rows, 1)
        ):
            raise RecoveryIssue("Reimbursement task journal exceeds its frozen budget.")
        tasks = tuple(load_reimbursement_task(row, run.id) for row in rows)
        identity = spec.identity_contract(
            evaluation_id=run.id, snapshot_sha256=snapshot_sha256
        )
        receipt_proof = None
        if snapshot_proof is not None:
            if snapshot_proof.receipt_proof is None:
                snapshot_proof.receipt_proof = ReadProof()
            receipt_proof = snapshot_proof.receipt_proof
        receipts = load_receipts(session, run.id, snapshot.inputs, proof=receipt_proof)
        return RunEvidence(
            run, spec, Context(identity, snapshot, services, tasks, receipts), tasks
        )
    if snapshot.mode != run.mode or getattr(snapshot, "claim_id", None) != run.claim_id:
        raise RecoveryIssue("Snapshot does not belong to the evaluation.")
    if snapshot.mode == "MANAGED" and snapshot.claim.claim_id != run.claim_id:
        raise RecoveryIssue("The nested claim does not match the evaluation.")
    identity = spec.identity_contract(
        evaluation_id=run.id,
        snapshot_sha256=snapshot_sha256,
        workflow_type=run.workflow_type,
        workflow_version=run.workflow_version,
    )
    rows = EvaluationRepository(session).tasks(run.id)
    if len(rows) > 2:
        raise RecoveryIssue("Unexpected number of reasoning occurrences.")
    if any(row.sequence_number != index for index, row in enumerate(rows, 1)):
        raise RecoveryIssue("Reasoning occurrences are out of sequence.")
    tasks = tuple(
        load_task(row, task_request(snapshot, run.id, row.id, row.sequence_number))
        for row in rows
    )
    return RunEvidence(run, spec, GraphContext(identity, snapshot), tasks)


class EvaluationService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context
        self._settings = context.database.settings
        self._result_proofs = ResultProofs()

    def _load(self, evaluation_id: UUID, snapshot_proof=None) -> RunEvidence:
        with self._context.operation(include_fts=False) as session:
            return _load(session, evaluation_id, self._context, snapshot_proof)

    @contextmanager
    def _execution(self, evaluation_id: UUID, *, mark_recovery: bool = True):
        self.get_status(evaluation_id)
        with execution_lock(self._settings, evaluation_id):
            try:
                yield
            except (RecoveryIssue, ValueError, KeyError, TypeError) as exc:
                if mark_recovery:
                    self._mark_recovery(evaluation_id)
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
            except sqlite3.Error as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                    if mark_recovery:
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
        with self._context.operation(write=True, include_fts=False) as session:
            run = require(session, EvaluationRun, evaluation_id)
            if run.status not in _TERMINAL:
                run.status = EvaluationStatus.RECOVERY_REQUIRED
                run.error_code = ErrorCode.EVALUATION_RECOVERY_REQUIRED

    def _mark_running(self, evaluation_id: UUID) -> None:
        with self._context.operation(write=True, include_fts=False) as session:
            run = require(session, EvaluationRun, evaluation_id)
            run.started_at = run.started_at or now()
            run.status = EvaluationStatus.RUNNING
            run.error_code = None

    def start(self, request: StartQuick | StartManaged | dict) -> EvaluationRecord:
        if isinstance(request, dict) and "workflow" in request:
            return self._start_reimbursement(request)
        try:
            workflow = WORKFLOWS[WORKFLOW_TYPE, WORKFLOW_VERSION]
            data = workflow.request_contract.validate_python(
                request.model_dump(mode="json")
                if isinstance(request, (StartQuick, StartManaged))
                else request
            )
            with self._context.operation(write=True, include_fts=False) as session:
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

    def _start_reimbursement(self, payload: dict) -> EvaluationRecord:
        from claimiq.evaluation.reimbursement.assembly import (
            freeze_managed,
            freeze_quick,
        )
        from claimiq.evaluation.reimbursement.budgets import snapshot_limit
        from claimiq.evaluation.reimbursement.durable_contracts import (
            CURRENT_CALCULATOR_VERSION,
            WORKFLOW,
            ReimbursementStart,
            Snapshot,
        )
        from claimiq.evaluation.reimbursement.evidence import validate_frozen_evidence

        try:
            request = ReimbursementStart.model_validate(payload)
            semantic = request.model_dump(mode="json", exclude={"operation_key"})
            for field, value in semantic["request"].items():
                if isinstance(value, list):
                    semantic["request"][field] = sorted(
                        value, key=lambda item: digest({"item": item})
                    )
            request_digest = digest(semantic)
            with self._context.operation(write=True, include_fts=False) as session:
                if request.operation_key:
                    matches = session.execute(
                        select(EvaluationRun, EvaluationSnapshot)
                        .join(EvaluationSnapshot)
                        .where(
                            EvaluationRun.workflow_type == WORKFLOW,
                            EvaluationRun.workflow_version == 1,
                            func.json_extract(
                                EvaluationSnapshot.payload, "$.operation_key"
                            )
                            == request.operation_key,
                        )
                        .limit(2)
                    ).all()
                    if matches:
                        if len(matches) != 1:
                            raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED)
                        run, stored = matches[0]
                        try:
                            snapshot = _validated_snapshot(
                                stored, _spec(run).snapshot_contract
                            )
                        except (RecoveryIssue, ValueError, KeyError, TypeError) as exc:
                            raise DomainError(
                                ErrorCode.EVALUATION_RECOVERY_REQUIRED
                            ) from exc
                        if (
                            snapshot.inputs.claim_id != run.claim_id
                            or snapshot.inputs.mode != run.mode
                        ):
                            raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED)
                        if snapshot.start_sha256 != request_digest:
                            raise conflict(
                                "The operation key belongs to different inputs."
                            )
                        return EvaluationRecord.model_validate(run)
                assembly = (
                    freeze_quick if request.request.mode == "QUICK" else freeze_managed
                )
                inputs = assembly(session, request.request)
                validate_frozen_evidence(inputs)
                snapshot = Snapshot(
                    calculator_version=CURRENT_CALCULATOR_VERSION,
                    inputs=inputs,
                    operation_key=request.operation_key,
                    start_sha256=request_digest,
                    budgets=request.budgets,
                )
                stored, snapshot_digest = _serialize_snapshot(snapshot)
                timestamp = now()
                run = insert(
                    session,
                    EvaluationRun(
                        claim_id=inputs.claim_id,
                        mode=inputs.mode,
                        status=EvaluationStatus.CREATED,
                        workflow_type=WORKFLOW,
                        workflow_version=1,
                        engine_version=__version__,
                        created_at=timestamp,
                        updated_at=timestamp,
                    ),
                )
                session.add(
                    EvaluationSnapshot(
                        evaluation_id=run.id,
                        schema_version=1,
                        payload=stored,
                        payload_sha256=snapshot_digest,
                    )
                )
                evaluation_id = run.id
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError) and any(
                item["type"] == ErrorCode.EVALUATION_SNAPSHOT_BUDGET
                for item in exc.errors(include_input=False, include_context=False)
            ):
                raise snapshot_limit() from exc
            raise invalid("Invalid reimbursement inputs.") from exc
        try:
            return self.resume(evaluation_id)
        except DomainError as exc:
            exc.evaluation_id = evaluation_id
            raise

    def get_status(self, evaluation_id: UUID) -> EvaluationRecord:
        if not isinstance(evaluation_id, UUID):
            raise invalid("The evaluation identifier must be a UUID.")
        with self._context.operation(include_fts=False) as session:
            run = session.get(
                EvaluationRun,
                evaluation_id,
                options=(defer(EvaluationRun.result_payload),),
            )
            if run is None:
                raise DomainError(ErrorCode.NOT_FOUND)
            return EvaluationRecord.model_validate(run)

    def list(
        self,
        *,
        claim_id: UUID | None = None,
        status: EvaluationStatus | None = None,
        page: Page = DEFAULT_PAGE,
    ) -> list[EvaluationRecord]:
        with self._context.operation(include_fts=False) as session:
            rows = EvaluationRepository(session).list(
                claim_id, status, page.limit, page.offset
            )
            return [EvaluationRecord.model_validate(row) for row in rows]

    def get_pending_task(self, evaluation_id: UUID) -> PendingTask | None:
        return self.read_pending(evaluation_id)[1]

    def read_pending(self, evaluation_id: UUID, *, projection=None, task_id=None):
        """Return status and pending task from one read transaction and replay."""
        with self._context.operation(include_fts=False) as session:
            run = session.get(
                EvaluationRun,
                evaluation_id,
                options=(defer(EvaluationRun.result_payload),),
            )
            if run is None:
                raise DomainError(ErrorCode.NOT_FOUND)
            record = EvaluationRecord.model_validate(run)
            if run.status not in _AWAITING:
                if task_id is not None:
                    raise conflict("The addressed task is no longer pending.")
                return record, None
            try:
                evidence = _load(session, evaluation_id, self._context)
            except (RecoveryIssue, ValueError) as exc:
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
            if (
                not evidence.tasks
                or evidence.tasks[-1].row.status != TaskStatus.PENDING
            ):
                if task_id is not None:
                    raise conflict("The addressed task is no longer pending.")
                return record, None
            active = evidence.tasks[-1]
            if task_id is not None and task_id != active.row.id:
                raise conflict("The addressed task is no longer pending.")
            if run.workflow_type == "hospitalization_reimbursement":
                from claimiq.evaluation.reimbursement.progression import replay
                from claimiq.evaluation.reimbursement.projections import project_pending

                try:
                    state = replay(
                        evidence.context.identity,
                        evidence.context.snapshot,
                        evidence.tasks,
                        evidence.context.receipts,
                    )
                except (RecoveryIssue, ValueError) as exc:
                    raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc
                if projection is not None:
                    return record, project_pending(
                        evidence, state, active.envelope, *projection
                    )
                return record, active.envelope
            request = active.request
            return record, PendingTask(
                **request.model_dump(),
                response_schema=TASKS[
                    request.task_type, request.task_version
                ].response.model_json_schema(),
            )

    def get_result(self, evaluation_id: UUID) -> DemoResult | None:
        return self._read_result(evaluation_id)

    def get_reimbursement_projection(self, evaluation_id: UUID, section, cursor, limit):
        return self._read_result(evaluation_id, (section, cursor, limit))

    def _read_result(self, evaluation_id, projection=None):
        with self._context.operation(include_fts=False) as session:
            run = require(session, EvaluationRun, evaluation_id)
            if run.status != EvaluationStatus.COMPLETED:
                self._result_proofs.discard(evaluation_id)
                return None
            try:
                if run.result_schema_version != 1:
                    raise RecoveryIssue("The result version is unsupported.")
                evidence = _load(session, evaluation_id, self._context)
                if run.workflow_type == "hospitalization_reimbursement":
                    audit, checksum = self._reimbursement_result(evidence)
                    if projection is None:
                        return audit
                    from claimiq.evaluation.reimbursement.projections import (
                        project_result,
                    )

                    return project_result(
                        evidence.context, session, audit, checksum, *projection
                    )
                if projection is not None:
                    raise invalid(
                        "This projection requires a completed reimbursement result."
                    )
                result = evidence.workflow.result_contract.model_validate(
                    run.result_payload
                )
                if any(
                    task.row.status != TaskStatus.APPLIED for task in evidence.tasks
                ) or (result != expected_result(evidence.tasks)):
                    raise RecoveryIssue("Result does not match the applied responses.")
                return result
            except (RecoveryIssue, ValueError, KeyError, TypeError) as exc:
                self._result_proofs.discard(evaluation_id)
                raise DomainError(ErrorCode.EVALUATION_RECOVERY_REQUIRED) from exc

    @staticmethod
    def _verified_fingerprint(evidence):
        run = evidence.run
        payload = run.result_payload
        if not isinstance(payload, dict) or set(payload) != {"audit", "sha256"}:
            raise RecoveryIssue("Stored assessment has an invalid envelope.")
        actual = digest(payload["audit"])
        if actual != payload["sha256"]:
            raise RecoveryIssue("Stored assessment digest differs.")
        if any(task.row.status != TaskStatus.APPLIED for task in evidence.tasks):
            raise RecoveryIssue("A completed assessment has unapplied tasks.")
        fingerprint = digest(
            {
                "journal": journal_identity(evidence.context),
                "result_version": run.result_schema_version,
                "audit": actual,
            }
        )
        return actual, bytes.fromhex(fingerprint)

    def _reimbursement_result(self, evidence):
        from claimiq.evaluation.reimbursement.durable_contracts import Audit
        from claimiq.evaluation.reimbursement.progression import (
            AuditEncoding,
            final_audit,
            next_step,
            replay,
        )

        run, context = evidence.run, evidence.context
        actual, fingerprint = self._verified_fingerprint(evidence)
        if self._result_proofs.matches(run.id, fingerprint):
            return Audit.model_validate(run.result_payload["audit"]), actual
        state = replay(
            context.identity, context.snapshot, context.tasks, context.receipts
        )
        if next_step(context.snapshot, state, context.tasks) is not None:
            raise RecoveryIssue("The completed assessment would still require work.")
        encoding = AuditEncoding()
        try:
            computed = final_audit(
                context.identity,
                context.snapshot,
                context.tasks,
                context.receipts,
                state,
                encoding=encoding,
            )
        except DomainError as exc:
            raise RecoveryIssue(
                "A completed assessment failed financial replay."
            ) from exc
        # The independently replayed, typed audit must match the exact
        # canonical stored artifact, rather than just Python value equality
        # (which can equate true/1 and 1/1.0). Only then remember a proof.
        if encoding.checksum != actual:
            raise RecoveryIssue("Stored assessment differs from deterministic replay.")
        self._result_proofs.remember(run.id, fingerprint)
        return computed, actual

    def cancel(self, evaluation_id: UUID) -> EvaluationRecord:
        self.get_status(evaluation_id)
        with (
            execution_lock(self._settings, evaluation_id),
            self._context.operation(write=True, include_fts=False) as session,
        ):
            run = require(session, EvaluationRun, evaluation_id)
            if run.status == EvaluationStatus.CANCELLED:
                return EvaluationRecord.model_validate(run)
            if run.status in _TERMINAL:
                raise conflict("This evaluation cannot be cancelled.")
            for row in EvaluationRepository(session).tasks(run.id, limit=6):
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
        with self._context.operation(write=True, include_fts=False) as session:
            run = require(session, EvaluationRun, evaluation_id)
            for marker in progress.markers:
                task = require(session, ReasoningTask, marker.task_id)
                if task.status == TaskStatus.RESPONSE_ACCEPTED:
                    task.status = TaskStatus.APPLIED
                    task.applied_at = now()
            # Flush resolved tasks before inserting the next unresolved task.
            session.flush()
            run.error_code = None
            durable = run.workflow_type == "hospitalization_reimbursement"
            if durable and progress.failed:
                run.status = EvaluationStatus.FAILED
                run.error_code = progress.error_code
                run.finished_at = now()
            elif progress.result is not None:
                if durable and progress.stored_result is not None:
                    run.result_payload = progress.stored_result
                else:
                    payload = progress.result.model_dump(mode="json")
                    run.result_payload = (
                        {"audit": payload, "sha256": digest(payload)}
                        if durable
                        else payload
                    )
                run.result_schema_version = progress.result.schema_version
                run.finished_at = now()
                run.status = EvaluationStatus.COMPLETED
            elif durable:
                envelope = progress.request
                request = envelope.request
                if len(evidence.tasks) < envelope.step:
                    session.add(
                        ReasoningTask(
                            id=request.task_id,
                            evaluation_id=evaluation_id,
                            sequence_number=envelope.step,
                            task_type=request.task_type,
                            task_version=request.task_version,
                            task_kind=envelope.kind,
                            status=TaskStatus.PENDING,
                            interrupt_id=envelope.interrupt_id,
                            request_payload=envelope.model_dump(mode="json"),
                        )
                    )
                run.status = (
                    EvaluationStatus.AWAITING_USER_INPUT
                    if envelope.kind == TaskKind.USER_INPUT
                    else EvaluationStatus.AWAITING_REASONING
                )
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
        if evidence.run.workflow_type == "hospitalization_reimbursement":
            if observation.interrupt is not None and evidence.tasks:
                task = evidence.tasks[-1]
                if (
                    task.row.status == TaskStatus.RESPONSE_ACCEPTED
                    and task.row.interrupt_id == observation.interrupt.id
                ):
                    return replace(evidence.context, accepted=(task.marker(),))
            return evidence.context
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

    @staticmethod
    def _verify(evidence, observation):
        if evidence.run.workflow_type == "hospitalization_reimbursement":
            return evidence.workflow.verify(observation, evidence.context)
        return verify_observation(observation, evidence.context, evidence.tasks)

    def _drive(
        self, evaluation_id: UUID, snapshot_proof=None, replay_projection=None
    ) -> EvaluationRecord:
        snapshot_proof = snapshot_proof or _SnapshotProof()
        evidence = self._load(evaluation_id, snapshot_proof)
        terminal = None
        if evidence.run.workflow_type == "hospitalization_reimbursement":
            from claimiq.evaluation.reimbursement.workflow import (
                ReplayProjection,
                TerminalAudit,
            )

            terminal = TerminalAudit()
            replay_projection = replay_projection or ReplayProjection()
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
            for iteration in range(8):
                # The initial read already validated the journal immediately
                # before opening the checkpoint. Bootstrap writes only the
                # checkpoint. Re-read after every invocation/SQL transition.
                if iteration:
                    evidence = self._load(evaluation_id, snapshot_proof)
                if terminal is not None:
                    evidence = replace(
                        evidence,
                        context=replace(
                            evidence.context,
                            terminal=terminal,
                            replay_projection=replay_projection,
                        ),
                    )
                observation = execution.observe()
                if observation is None:
                    raise RecoveryIssue("The checkpoint disappeared.")
                progress = self._verify(evidence, observation)
                if evidence.run.started_at is None:
                    if (
                        observation.node
                        != getattr(evidence.workflow, "start_node", "validate")
                        or observation.writes
                    ):
                        raise RecoveryIssue(
                            "An unstarted evaluation has an advanced checkpoint."
                        )
                    self._mark_running(evaluation_id)
                if progress.result is not None or getattr(progress, "failed", False):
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
                    before_prepare = getattr(evidence.workflow, "before_prepare", None)
                    if (
                        before_prepare
                        and observation.node == evidence.workflow.start_node
                        and not observation.writes
                    ):
                        context = before_prepare(context, len(progress.markers))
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
            progress = self._verify(evidence, observation)
            if observation.interrupt is None or progress.pending_resume:
                raise RecoveryIssue("Pending task is not at a fresh interrupt.")

    def submit_response(
        self,
        evaluation_id: UUID,
        task_id: UUID,
        response: object,
        *,
        validate_only: bool = False,
    ) -> EvaluationRecord:
        from claimiq.evaluation.reimbursement.host import (
            CompactResponse,
            bind_response,
            compact_problem,
        )

        compact = isinstance(response, CompactResponse)
        with self._execution(evaluation_id, mark_recovery=not validate_only):
            snapshot_proof = _SnapshotProof()
            replay_projection = None
            evidence = self._load(evaluation_id, snapshot_proof)
            if (compact or validate_only) and (
                evidence.run.workflow_type != "hospitalization_reimbursement"
            ):
                raise invalid("Compact responses and preflight require reimbursement.")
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
                if evidence.run.workflow_type == "hospitalization_reimbursement":
                    from claimiq.evaluation.reimbursement.durable_contracts import (
                        Submission,
                    )
                    from claimiq.evaluation.reimbursement.progression import (
                        validate_submission,
                    )
                    from claimiq.evaluation.reimbursement.workflow import (
                        ReplayProjection,
                        _plan,
                    )

                    replay_projection = ReplayProjection()
                    context = replace(
                        evidence.context, replay_projection=replay_projection
                    )
                    evidence = replace(evidence, context=context)
                    state, _ = _plan(context, task.envelope.step - 1, context.receipts)
                    validated = validate_submission(
                        state,
                        task.envelope,
                        bind_response(task.envelope, response)
                        if compact
                        else Submission.model_validate(response),
                        context.receipts,
                        require_accounting_cutoff=task.row.status == TaskStatus.PENDING,
                        validate_new_financial_findings=(
                            task.row.status == TaskStatus.PENDING
                        ),
                    )
                else:
                    validated = validate_response(task.request, response)
            except (TypeError, ValueError) as exc:
                if evidence.run.workflow_type == "hospitalization_reimbursement":
                    raise ReimbursementValidationError(
                        compact_problem(exc) if compact else exc,
                        prefix="compact_response"
                        if compact
                        else "reimbursement_response",
                    ) from exc
                raise invalid(
                    "Invalid response for the registered reasoning task."
                ) from exc
            payload = validated.model_dump(mode="json")
            checksum = digest(payload)
            if task.row.status in {TaskStatus.APPLIED, TaskStatus.RESPONSE_ACCEPTED}:
                if checksum != task.row.response_sha256:
                    raise conflict("An accepted response cannot be replaced.")
                if task.row.status == TaskStatus.APPLIED or validate_only:
                    return EvaluationRecord.model_validate(evidence.run)
                return self._drive(evaluation_id, snapshot_proof, replay_projection)
            if (
                evidence.run.status not in _AWAITING
                or task.row.status != TaskStatus.PENDING
            ):
                raise conflict("The task is not awaiting a response.")

            if evidence.run.workflow_type == "hospitalization_reimbursement":
                from claimiq.evaluation.reimbursement.progression import (
                    accepted_follow_up,
                )
                from claimiq.evaluation.reimbursement.receipts import (
                    verify_requested_locators,
                )

                verify_requested_locators(
                    self._context,
                    state,
                    accepted_follow_up(validated),
                )
            self._pending_observation(evidence)
            if validate_only:
                return EvaluationRecord.model_validate(evidence.run)
            with self._context.operation(write=True, include_fts=False) as session:
                row = require(session, ReasoningTask, task_id)
                row.response_payload = payload
                row.response_sha256 = checksum
                row.accepted_at = now()
                row.status = TaskStatus.RESPONSE_ACCEPTED
            return self._drive(evaluation_id, snapshot_proof, replay_projection)

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.database import Base, Database
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import (
    CoverageTransactionType,
    DocumentType,
    PolicyVersionType,
    SourceType,
)
from claimiq.domain.money import Money
from claimiq.evaluation.checkpoints import (
    Execution,
    checkpoint_execution,
    execution_lock,
)
from claimiq.evaluation.contracts import (
    SNAPSHOT,
    Evidence,
    StartManaged,
    StartQuick,
    digest,
)
from claimiq.evaluation.types import EvaluationMode, EvaluationStatus, TaskStatus
from claimiq.evaluation.workflow import WORKFLOWS
from claimiq.models import (
    Claim,
    CoverageTransaction,
    Currency,
    EvaluationRun,
    EvaluationSnapshot,
    Person,
    ReasoningTask,
)
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    ClaimFacts,
    ClaimInput,
    DocumentInput,
    HistoryAttestationInput,
    MemberInput,
    MovementInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from claimiq.services.evaluation import EvaluationService
from langgraph.checkpoint.sqlite import SqliteSaver
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError

LIMIT = "coverage_limit"
SHARING = "cost_sharing"


@pytest.fixture
def settings(tmp_path):
    settings = Settings(data_dir=tmp_path / "evaluation workspace")
    MigrationManager(settings).upgrade_to_head()
    return settings


@pytest.fixture
def app(settings):
    with create_application(settings) as app:
        yield app


def quick():
    return StartQuick(
        currency_code="INR",
        evidence=(
            Evidence(id="limit", text="The sample limit is INR 100.00."),
            Evidence(id="share", text="The sample cost share is 12.5%."),
        ),
    )


def unknown(task_type):
    return {"task_type": task_type, "task_version": 1, "outcome": "UNKNOWN"}


def established_limit():
    return {
        "task_type": LIMIT,
        "task_version": 1,
        "outcome": "ESTABLISHED",
        "limit": {"amount_minor": 10_000, "currency_code": "INR"},
        "citations": [{"evidence_id": "limit", "quote": "INR 100.00."}],
    }


def rows(app, run_id):
    with app.database.session() as session:
        return list(
            session.scalars(
                select(ReasoningTask)
                .where(ReasoningTask.evaluation_id == run_id)
                .order_by(ReasoningTask.sequence_number)
            )
        )


def snapshot(app, run_id):
    with app.database.session() as session:
        return session.get(EvaluationSnapshot, run_id).payload


def test_exact_quote_cannot_truncate_numeric_token(app):
    service = app.services.evaluations
    run = service.start(quick())
    limit = service.get_pending_task(run.id)
    partial = established_limit()
    partial["limit"]["amount_minor"] = 100
    partial["citations"][0]["quote"] = "INR 1"
    with pytest.raises(DomainError) as error:
        service.submit_response(run.id, limit.task_id, partial)
    assert error.value.code == ErrorCode.DOMAIN_INVALID
    assert service.get_pending_task(run.id) == limit
    service.submit_response(run.id, limit.task_id, established_limit())
    share = service.get_pending_task(run.id)
    with pytest.raises(DomainError) as error:
        service.submit_response(
            run.id,
            share.task_id,
            {
                **unknown(SHARING),
                "outcome": "ESTABLISHED",
                "basis_points": 500,
                "citations": [{"evidence_id": "share", "quote": "5%"}],
            },
        )
    assert error.value.code == ErrorCode.DOMAIN_INVALID
    assert service.get_pending_task(run.id) == share


@pytest.mark.parametrize(
    "damage", ["workflow", "task", "snapshot", "response", "result"]
)
def test_incompatible_persisted_evaluation_fails_closed(app, damage):
    service = app.services.evaluations
    run = service.start(quick())
    task = service.get_pending_task(run.id)
    if damage in {"response", "result"}:
        service.submit_response(run.id, task.task_id, unknown(LIMIT))
    if damage == "result":
        share = service.get_pending_task(run.id)
        service.submit_response(run.id, share.task_id, unknown(SHARING))
    with app.database.transaction() as session:
        stored_run = session.get(EvaluationRun, run.id)
        if damage == "workflow":
            stored_run.workflow_version = 2
        elif damage == "task":
            session.get(ReasoningTask, task.task_id).task_version = 2
        elif damage == "snapshot":
            stored = session.get(EvaluationSnapshot, run.id)
            stored.payload = {
                key: value
                for key, value in stored.payload.items()
                if key != "schema_version"
            }
            stored.payload_sha256 = digest(stored.payload)
        elif damage == "response":
            accepted = session.get(ReasoningTask, task.task_id)
            accepted.response_payload = {
                key: value
                for key, value in accepted.response_payload.items()
                if key != "citations"
            }
        else:
            stored_run.result_payload = {
                **stored_run.result_payload,
                "cost_sharing": {"outcome": "ESTABLISHED", "basis_points": 1000},
            }
    with pytest.raises(DomainError) as error:
        if damage == "result":
            service.get_result(run.id)
        else:
            service.resume(run.id)
    assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
    status = (
        EvaluationStatus.COMPLETED
        if damage == "result"
        else EvaluationStatus.RECOVERY_REQUIRED
    )
    assert service.get_status(run.id).status == status


def test_quick_two_interrupts_validate_and_retain_responses(app):
    service = app.services.evaluations
    run = service.start(quick())
    other = service.start(quick())
    task = service.get_pending_task(run.id)
    assert run.status is EvaluationStatus.AWAITING_REASONING
    assert task.task_type == LIMIT and task.evaluation_id == run.id
    assert "limit" in task.response_schema["properties"]
    assert service.get_result(run.id) is None

    bad = established_limit()
    for response in (
        unknown(SHARING),
        {**bad, "unexpected": True},
        {**bad, "citations": [{"evidence_id": "fabricated", "quote": "INR 100.00."}]},
        {**bad, "citations": [{"evidence_id": "limit", "quote": "made up"}]},
        {**bad, "limit": {"amount_minor": 9000, "currency_code": "INR"}},
        {**bad, "limit": {"amount_minor": 10000, "currency_code": "JPY"}},
        {**bad, "limit": {"amount_minor": 10000.0, "currency_code": "INR"}},
    ):
        with pytest.raises(DomainError) as error:
            service.submit_response(run.id, task.task_id, response)
        assert error.value.code == ErrorCode.DOMAIN_INVALID
        assert rows(app, run.id)[0].response_payload is None
    with pytest.raises(DomainError) as wrong:
        service.submit_response(other.id, task.task_id, bad)
    assert wrong.value.code == ErrorCode.NOT_FOUND

    assert (
        service.submit_response(run.id, task.task_id, bad).status
        == EvaluationStatus.AWAITING_REASONING
    )
    next_task = service.get_pending_task(run.id)
    assert next_task.task_type == SHARING and next_task.task_id != task.task_id
    assert rows(app, run.id)[0].interrupt_id != rows(app, run.id)[1].interrupt_id
    assert service.submit_response(run.id, task.task_id, bad).status == run.status
    with pytest.raises(DomainError) as stale:
        service.submit_response(run.id, task.task_id, unknown(LIMIT))
    assert stale.value.code == ErrorCode.DOMAIN_CONFLICT
    assert service.get_pending_task(run.id).task_id == next_task.task_id

    second = {
        "task_type": SHARING,
        "task_version": 1,
        "outcome": "ESTABLISHED",
        "basis_points": 1250,
        "citations": [{"evidence_id": "share", "quote": "12.5%"}],
    }
    done = service.submit_response(run.id, next_task.task_id, second)
    assert done.status is EvaluationStatus.COMPLETED
    assert service.submit_response(run.id, next_task.task_id, second) == done
    result = service.get_result(run.id)
    assert result.purpose == "workflow_demonstration"
    assert result.coverage_limit.limit.money() == Money(10_000, "INR")
    assert result.cost_sharing.basis_points == 1250
    assert [row.status for row in rows(app, run.id)] == [
        TaskStatus.APPLIED,
        TaskStatus.APPLIED,
    ]
    assert service.get_pending_task(other.id).task_type == LIMIT
    with pytest.raises(DomainError):
        service.resume(run.id)
    with app.database.session() as session:
        assert session.scalar(select(func.count()).select_from(Claim)) == 0


def test_managed_snapshot_freezes_claim_policy_documents_and_ledger(app, tmp_path):
    svc = app.services
    begin, end = date(2026, 1, 1), date(2027, 1, 1)
    day = date(2026, 3, 1)
    person = svc.people.create(PersonInput(full_name="Synthetic member"))
    policy = svc.policies.register(
        PolicyInput(
            display_name="Synthetic policy",
            insurer_name="Synthetic insurer",
            period=PeriodInput(
                start_date=begin, end_date_exclusive=end, currency_code="INR"
            ),
        )
    )
    initial = policy.version.id
    pool = svc.coverage.create_pool(policy.period.id, "Shared")
    svc.policies.set_entitlement(initial, pool.id, Money(15000, "INR"))
    svc.policies.set_member(
        initial, MemberInput(person_id=person.id, coverage_pool_id=pool.id)
    )
    source = tmp_path / "synthetic.txt"
    source.write_text("Synthetic wording", encoding="utf-8")
    wording = svc.documents.import_policy(
        initial,
        source,
        DocumentInput(
            display_name="Wording",
            document_type=DocumentType.POLICY_WORDING,
        ),
    )
    svc.policies.publish(initial)
    claim = svc.claims.create(
        ClaimInput(
            person_id=person.id,
            claim_reference="SYNTHETIC",
            hospital_name="Synthetic Hospital",
            admission_date=day,
            discharge_date=day,
            claimed_amount_minor=10,
            claimed_currency_code="JPY",
        )
    )
    svc.claims.associate(claim.id, policy.period.id)
    bill = svc.documents.import_claim(
        claim.id,
        source,
        DocumentInput(
            display_name="Synthetic bill",
            document_type=DocumentType.HOSPITAL_BILL,
        ),
    )
    movement = MovementInput(
        transaction_type=CoverageTransactionType.UTILIZATION,
        amount_minor=-100,
        effective_date=begin,
        source_type=SourceType.USER_REPORTED,
    )
    svc.coverage.record(pool.id, movement)
    review = svc.coverage.review_history(pool.id, day)
    receipt = svc.coverage.attest_history(
        pool.id,
        HistoryAttestationInput(
            operation_id=uuid4(),
            currency_code=review.currency_code,
            cutoff=review.cutoff,
            review_digest=review.review_digest,
            basis="Synthetic history reviewed through admission.",
            confirmed=True,
        ),
    )
    service = svc.evaluations
    first = service.start(StartManaged(claim_id=claim.id))
    old = snapshot(app, first.id)
    assert old["claim"]["claimed_currency_precision"] == 0
    assert old["policy_documents"][0]["revision_id"] == str(wording.revision.id)
    assert old["claim_documents"][0]["sha256"] == bill.revision.sha256
    assert old["applicability"][0]["coverage"]["movements_minor"] == -100
    provenance = old["applicability"][0]["coverage"]["history_provenance"]
    assert provenance["kind"] == "USER_ATTESTED"
    assert provenance["receipt"] == receipt.model_dump(mode="json")
    historical = SNAPSHOT.validate_python(old).model_dump(mode="json")
    for item in historical["applicability"]:
        if item["coverage"] is not None:
            item["coverage"].pop("history_provenance")
    restored = SNAPSHOT.validate_python(historical)
    assert restored.model_dump(mode="json") == historical
    assert digest(restored.model_dump(mode="json")) == digest(historical)
    assert "claim_and_policy_currency_mismatch" in old["unresolved"]

    svc.claims.update(claim.id, ClaimFacts(hospital_name="Changed synthetic hospital"))
    source.write_text("Changed synthetic file", encoding="utf-8")
    new_bill = svc.documents.replace(bill.document.id, source)
    correction = svc.policies.create_version(
        policy.period.id,
        initial,
        PolicyVersionType.CORRECTION,
        begin,
    )
    new_wording = svc.documents.replace(
        wording.document.id, source, policy_version_id=correction.id
    )
    svc.policies.set_entitlement(correction.id, pool.id, Money(17000, "INR"))
    svc.policies.publish(correction.id)
    svc.coverage.record(pool.id, movement)
    second = service.start(StartManaged(claim_id=claim.id))
    current = snapshot(app, second.id)
    assert current["claim"]["hospital_name"] != old["claim"]["hospital_name"]
    assert current["claim_documents"][0]["revision_id"] == str(new_bill.id)
    assert current["policy_documents"][0]["revision_id"] == str(new_wording.id)
    assert current["applicability"][0]["policy_version_id"] == str(correction.id)
    assert current["applicability"][0]["coverage"]["movements_minor"] == -200
    current_coverage = current["applicability"][0]["coverage"]
    assert current_coverage["history_status"] == "UNKNOWN"
    assert current_coverage["history_provenance"]["kind"] == "UNATTESTED"

    for task_type in (LIMIT, SHARING):
        task = service.get_pending_task(first.id)
        assert not task.evidence
        service.submit_response(first.id, task.task_id, unknown(task_type))
    assert service.get_result(first.id).coverage_limit.outcome == "UNKNOWN"
    assert service.get_result(first.id).cost_sharing.outcome == "UNKNOWN"
    assert snapshot(app, first.id) == old
    with app.database.session() as session:
        assert (
            session.scalar(select(func.count()).select_from(CoverageTransaction)) == 2
        )


def test_upgrade_original_phase_two_head_preserves_person_and_currency(tmp_path):
    settings = Settings(data_dir=tmp_path / "old")
    database = Database(settings)
    try:
        database.initialize()
        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            config = MigrationManager._config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0002_currency_reference")
        with database.transaction() as session:
            person = Person(full_name="Synthetic before migration")
            session.add(person)
        manager = MigrationManager(settings)
        assert manager.inspect().status is SchemaStatus.OUTDATED
        assert len(inspect(database.engine).get_table_names()) == 16
        assert manager.upgrade_to_head().current_revision == "0010_coverage_history"
        assert set(manager.inspect().domain_tables) == set(Base.metadata.tables)
        assert manager.upgrade_to_head() == manager.inspect()
        with database.session() as session:
            assert (
                session.get(Person, person.id).full_name == "Synthetic before migration"
            )
            assert session.get(Currency, "KWD").minor_unit == 3
    finally:
        database.close()


def test_upgrade_phase_eight_preserves_pending_and_completed_demo(settings, app):
    service = app.services.evaluations
    pending = service.start(quick())
    completed = service.start(quick())
    for task_type in (LIMIT, SHARING):
        next_task = service.get_pending_task(completed.id)
        service.submit_response(completed.id, next_task.task_id, unknown(task_type))
    saved_result = service.get_result(completed.id)
    saved_task = service.get_pending_task(pending.id)
    saved_snapshot = snapshot(app, pending.id)
    with app.database.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE coverage_history_revisions")
        connection.exec_driver_sql("DROP TABLE coverage_history_attestations")
        connection.exec_driver_sql("DROP TABLE evaluation_evidence_batches")
        connection.exec_driver_sql(
            "UPDATE alembic_version SET version_num = '0008_clause_anchors'"
        )
    manager = MigrationManager(settings)
    assert manager.inspect().status is SchemaStatus.OUTDATED
    assert manager.upgrade_to_head().current_revision == "0010_coverage_history"
    assert service.get_result(completed.id) == saved_result
    assert snapshot(app, pending.id) == saved_snapshot
    assert service.resume(pending.id).status is EvaluationStatus.AWAITING_REASONING
    assert service.get_pending_task(pending.id) == saved_task
    assert (
        service.submit_response(
            pending.id,
            saved_task.task_id,
            unknown(LIMIT),
        ).status
        is EvaluationStatus.AWAITING_REASONING
    )


def test_database_rejects_invalid_evaluation_and_task_state(app):
    service = app.services.evaluations
    run = service.start(quick())
    task = rows(app, run.id)[0]
    for mutate, constraint in (
        (lambda row: setattr(row, "mode", EvaluationMode.MANAGED), "mode_claim"),
        (lambda row: setattr(row, "status", EvaluationStatus.COMPLETED), "result_pair"),
        (lambda row: setattr(row, "finished_at", row.created_at), "lifecycle_times"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            with app.database.transaction() as session:
                mutate(session.get(EvaluationRun, run.id))
    with pytest.raises(IntegrityError, match="UNIQUE"):
        with app.database.transaction() as session:
            old = session.get(EvaluationSnapshot, run.id)
            session.add(
                EvaluationSnapshot(
                    evaluation_id=run.id,
                    schema_version=1,
                    payload=old.payload,
                    payload_sha256=old.payload_sha256,
                )
            )
            session.expunge(old)
    with pytest.raises(IntegrityError, match="response_lifecycle"):
        with app.database.transaction() as session:
            session.get(ReasoningTask, task.id).status = TaskStatus.APPLIED
    with pytest.raises(IntegrityError, match="UNIQUE"):
        with app.database.transaction() as session:
            session.add(
                ReasoningTask(
                    evaluation_id=run.id,
                    sequence_number=2,
                    task_type=task.task_type,
                    task_version=1,
                    task_kind=task.task_kind,
                    status=TaskStatus.PENDING,
                    interrupt_id="another_interrupt",
                    request_payload={},
                )
            )
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        with app.database.transaction() as session:
            session.delete(session.get(EvaluationRun, run.id))


@pytest.mark.parametrize("bootstrapped", [False, True])
def test_interrupted_initial_bootstrap_and_read_only_status(
    app, monkeypatch, bootstrapped
):
    service = app.services.evaluations
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise RuntimeError("injected during initial execution")

        if bootstrapped:
            patch.setattr(service, "_mark_running", fail)
        else:
            patch.setattr(Execution, "bootstrap", fail)
        with pytest.raises(DomainError) as failed:
            service.start(quick())
    run_id = failed.value.evaluation_id
    assert service.get_status(run_id).status is EvaluationStatus.CREATED
    assert service.get_pending_task(run_id) is None
    if not bootstrapped:
        assert rows(app, run_id) == []
    assert service.resume(run_id).status is EvaluationStatus.AWAITING_REASONING
    assert service.get_pending_task(run_id).task_type == LIMIT


def test_interrupt_before_domain_task_creation_is_reconciled(app, monkeypatch):
    service = app.services.evaluations
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise RuntimeError("injected before creating the domain task")

        patch.setattr(service, "_synchronize", fail)
        with pytest.raises(DomainError) as failed:
            service.start(quick())
    run_id = failed.value.evaluation_id
    assert service.get_status(run_id).status is EvaluationStatus.RUNNING
    assert rows(app, run_id) == []
    assert service.get_pending_task(run_id) is None
    assert service.resume(run_id).status is EvaluationStatus.AWAITING_REASONING
    assert len(rows(app, run_id)) == 1


@pytest.mark.parametrize(
    "boundary", ["accepted", "resume_write", "pending_writes", "advanced", "completed"]
)
def test_interrupted_response_recovery(app, monkeypatch, boundary):
    service = app.services.evaluations
    run = service.start(quick())
    if boundary == "completed":
        first = service.get_pending_task(run.id)
        service.submit_response(run.id, first.task_id, unknown(LIMIT))
    task = service.get_pending_task(run.id)

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected interruption")

    with monkeypatch.context() as patch:
        if boundary == "accepted":
            patch.setattr(Execution, "invoke", fail)
        elif boundary == "resume_write":

            def write_resume_only(execution, context, command):
                checkpoint = execution.saver.get_tuple(execution.config)
                stored_task = execution.graph.get_state(checkpoint.config).tasks[0]
                marker = context.accepted[0].model_dump(mode="json")
                execution.saver.put_writes(
                    checkpoint.config, [("__resume__", [marker])], stored_task.id
                )
                fail()

            patch.setattr(Execution, "invoke", write_resume_only)
        elif boundary == "pending_writes":
            original = SqliteSaver.put

            def before_checkpoint(saver, config, checkpoint, metadata, versions):
                if checkpoint["channel_values"].get("consumed"):
                    raise RuntimeError("injected before checkpoint commit")
                return original(saver, config, checkpoint, metadata, versions)

            patch.setattr(SqliteSaver, "put", before_checkpoint)
        else:
            original_sync = EvaluationService._synchronize

            def before_sync(self, evaluation_id, evidence, observation, progress):
                if (boundary == "advanced" and observation.node == "sharing") or (
                    boundary == "completed" and progress.result is not None
                ):
                    raise RuntimeError("injected after checkpoint commit")
                return original_sync(
                    self, evaluation_id, evidence, observation, progress
                )

            patch.setattr(EvaluationService, "_synchronize", before_sync)
        with pytest.raises(DomainError) as error:
            service.submit_response(run.id, task.task_id, unknown(task.task_type))
        assert error.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR

    assert rows(app, run.id)[-1].status is TaskStatus.RESPONSE_ACCEPTED
    assert service.get_pending_task(run.id) is None
    with create_application(app.settings) as reopened:
        result = reopened.services.evaluations.resume(run.id)
        if boundary == "completed":
            assert result.status is EvaluationStatus.COMPLETED
        else:
            assert result.status is EvaluationStatus.AWAITING_REASONING
            next_task = reopened.services.evaluations.get_pending_task(run.id)
            assert next_task.task_type == SHARING
    assert rows(app, run.id)[0].status is TaskStatus.APPLIED
    assert len(rows(app, run.id)) == 2


def test_cancellation_retains_an_accepted_response(app, monkeypatch):
    service = app.services.evaluations
    run = service.start(quick())
    task = service.get_pending_task(run.id)
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise RuntimeError("injected after accepting the response")

        patch.setattr(Execution, "invoke", fail)
        with pytest.raises(DomainError):
            service.submit_response(run.id, task.task_id, unknown(LIMIT))
    accepted = rows(app, run.id)[0]
    assert accepted.status is TaskStatus.RESPONSE_ACCEPTED
    assert service.cancel(run.id).status is EvaluationStatus.CANCELLED
    stored = rows(app, run.id)[0]
    assert stored.status is TaskStatus.CANCELLED
    assert stored.response_payload == accepted.response_payload
    assert stored.response_sha256 == accepted.response_sha256
    assert app.settings.checkpoint_path.is_file()
    with pytest.raises(DomainError):
        service.resume(run.id)


@pytest.mark.parametrize(
    "damage",
    ["missing", "snapshot", "identity", "pending", "route_without_resume", "no_writes"],
)
def test_bad_checkpoint_or_snapshot_fails_closed(app, damage):
    service = app.services.evaluations
    run = service.start(quick())
    if damage == "missing":
        app.settings.checkpoint_path.unlink()
    elif damage == "snapshot":
        with app.database.transaction() as session:
            stored = session.get(EvaluationSnapshot, run.id)
            stored.payload = {**stored.payload, "currency_code": "JPY"}
    else:
        spec = WORKFLOWS[run.workflow_type, run.workflow_version]
        with checkpoint_execution(
            app.settings.checkpoint_path, spec, run.id, may_create=False
        ) as execution:
            checkpoint = execution.saver.get_tuple(execution.config)
            if damage == "identity":
                identity = checkpoint.checkpoint["channel_values"]["identity"]
                execution.graph.update_state(
                    execution.config,
                    {
                        "identity": {**identity, "snapshot_sha256": "0" * 64},
                    },
                    as_node="validate",
                )
            else:
                task = execution.graph.get_state(checkpoint.config).tasks[0]
                write = {
                    "route_without_resume": ("branch:to:prepare", None),
                    "no_writes": ("__no_writes__", None),
                    "pending": ("unknown_write", 1),
                }[damage]
                execution.saver.put_writes(checkpoint.config, [write], task.id)
    with pytest.raises(DomainError) as error:
        service.resume(run.id)
    assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
    assert service.get_status(run.id).status is EvaluationStatus.RECOVERY_REQUIRED
    assert rows(app, run.id)[0].status is TaskStatus.PENDING
    assert service.get_result(run.id) is None
    if damage == "missing":
        assert not app.settings.checkpoint_path.exists()


def test_pending_resume_cannot_advance_without_consumption(app, monkeypatch):
    service = app.services.evaluations
    run = service.start(quick())
    task = service.get_pending_task(run.id)

    def write_incomplete_step(execution, context, command):
        checkpoint = execution.saver.get_tuple(execution.config)
        stored_task = execution.graph.get_state(checkpoint.config).tasks[0]
        marker = context.accepted[0].model_dump(mode="json")
        execution.saver.put_writes(
            checkpoint.config,
            [("__resume__", [marker]), ("branch:to:prepare", None)],
            stored_task.id,
        )
        raise RuntimeError("injected incomplete pending writes")

    with monkeypatch.context() as patch:
        patch.setattr(Execution, "invoke", write_incomplete_step)
        with pytest.raises(DomainError) as error:
            service.submit_response(run.id, task.task_id, unknown(LIMIT))
        assert error.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR

    def unexpected_invoke(*_args, **_kwargs):
        pytest.fail("An inconsistent pending step must never be invoked")

    monkeypatch.setattr(Execution, "invoke", unexpected_invoke)
    with pytest.raises(DomainError) as error:
        service.resume(run.id)
    assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
    assert service.get_status(run.id).status == EvaluationStatus.RECOVERY_REQUIRED
    assert [row.status for row in rows(app, run.id)] == [TaskStatus.RESPONSE_ACCEPTED]


def test_locked_submission_cancellation_and_independent_evaluations(app, monkeypatch):
    service = app.services.evaluations
    run = service.start(quick())
    other = service.start(quick())
    task = service.get_pending_task(run.id)
    entered, proceed = Event(), Event()
    original = Execution.invoke

    def pause(execution, context, command=None):
        if context.identity.evaluation_id == run.id:
            entered.set()
            assert proceed.wait(timeout=15)
        return original(execution, context, command)

    monkeypatch.setattr(Execution, "invoke", pause)
    with ThreadPoolExecutor(1) as worker:
        pending = worker.submit(
            service.submit_response, run.id, task.task_id, unknown(LIMIT)
        )
        try:
            assert entered.wait(timeout=15)
            for competing in (
                lambda: service.cancel(run.id),
                lambda: service.resume(run.id),
                lambda: service.submit_response(run.id, task.task_id, unknown(LIMIT)),
            ):
                with pytest.raises(DomainError) as error:
                    competing()
                assert error.value.code == ErrorCode.DATABASE_BUSY
            other_task = service.get_pending_task(other.id)
            independent = service.submit_response(
                other.id, other_task.task_id, unknown(LIMIT)
            )
            assert independent.status is EvaluationStatus.AWAITING_REASONING
            assert service.get_pending_task(other.id).task_type == SHARING
        finally:
            proceed.set()
        assert pending.result(timeout=15).status is EvaluationStatus.AWAITING_REASONING
    assert service.get_pending_task(run.id).task_type == SHARING


def test_process_termination_releases_lock_and_recovers_accepted_response(settings):
    code = """
import sys
from claimiq.application import create_application
from claimiq.evaluation.checkpoints import Execution
from claimiq.evaluation.contracts import StartQuick
with create_application() as app:
    service = app.services.evaluations
    run = service.start(StartQuick(currency_code='INR', evidence=()))
    task = service.get_pending_task(run.id)

    def pause_before_resume(execution, context, command):
        print(run.id, task.task_id, flush=True)
        sys.stdin.read()

    Execution.invoke = pause_before_resume
    service.submit_response(run.id, task.task_id, {
        'task_type': task.task_type, 'task_version': 1, 'outcome': 'UNKNOWN',
    })
"""
    env = {**os.environ, "CLAIMIQ_DATA_DIR": str(settings.data_dir)}
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [sys.executable, "-c", code],
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        ) as child,
    ):
        try:
            line = reader.submit(child.stdout.readline).result(timeout=30)
            run_id, task_id = (UUID(value) for value in line.split())
            with create_application(settings) as app:
                service = app.services.evaluations
                [accepted] = rows(app, run_id)
                assert accepted.id == task_id
                assert accepted.status is TaskStatus.RESPONSE_ACCEPTED
                assert service.get_pending_task(run_id) is None
                for competing in (
                    lambda: service.resume(run_id),
                    lambda: service.cancel(run_id),
                    lambda: service.submit_response(run_id, task_id, unknown(LIMIT)),
                ):
                    with pytest.raises(DomainError) as error:
                        competing()
                    assert error.value.code == ErrorCode.DATABASE_BUSY
        finally:
            child.kill()
            exit_code = child.wait(timeout=15)
    assert exit_code != 0

    restart_code = """
import sys
from uuid import UUID
from claimiq.application import create_application
from claimiq.evaluation.types import EvaluationStatus

run_id, task_id = map(UUID, sys.argv[1:])
with create_application() as app:
    service = app.services.evaluations
    assert service.get_pending_task(run_id) is None
    service.submit_response(run_id, task_id, {
        'task_type': 'coverage_limit', 'task_version': 1, 'outcome': 'UNKNOWN',
    })
    second = service.get_pending_task(run_id)
    assert second.task_type == 'cost_sharing'
    completed = service.submit_response(run_id, second.task_id, {
        'task_type': second.task_type, 'task_version': 1, 'outcome': 'UNKNOWN',
    })
    assert completed.status is EvaluationStatus.COMPLETED
"""
    restarted = subprocess.run(
        [sys.executable, "-c", restart_code, str(run_id), str(task_id)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert restarted.returncode == 0, restarted.stderr
    with create_application(settings) as app:
        assert [row.status for row in rows(app, run_id)] == [
            TaskStatus.APPLIED,
            TaskStatus.APPLIED,
        ]
        assert app.services.evaluations.get_result(run_id).cost_sharing.outcome == (
            "UNKNOWN"
        )


def test_evaluation_executes_without_socket_or_tracing(app, monkeypatch):
    import socket

    from langsmith import get_tracing_context

    def no_network(*_args, **_kwargs):
        raise AssertionError("network access attempted")

    original = Execution.invoke

    def verify(execution, context, command=None):
        assert get_tracing_context()["enabled"] is False
        original(execution, context, command)

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(Execution, "invoke", verify)
    service = app.services.evaluations
    run = service.start(quick())
    for kind in (LIMIT, SHARING):
        task = service.get_pending_task(run.id)
        service.submit_response(run.id, task.task_id, unknown(kind))
    assert service.get_status(run.id).status is EvaluationStatus.COMPLETED


def test_evaluation_lock_rejects_hardlinked_leaf(settings, tmp_path):
    directory = settings.database_dir / "evaluation-locks"
    directory.mkdir(parents=True, exist_ok=True)
    evaluation_id = uuid4()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"private")
    try:
        os.link(outside, directory / f"{evaluation_id}.lock")
    except OSError as exc:
        pytest.skip(f"Hard links unavailable: {exc}")
    with pytest.raises(DomainError) as error:
        with execution_lock(settings, evaluation_id):
            pytest.fail("Unsafe lock acquired.")
    assert error.value.code is ErrorCode.EVALUATION_EXECUTION_ERROR
    assert outside.read_bytes() == b"private"

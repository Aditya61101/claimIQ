"""Phase 6E refinement boundaries against the actual evaluation services."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager
from claimiq.evaluation.contracts import digest
from claimiq.evaluation.reimbursement import durable_contracts, progression, workflow
from claimiq.evaluation.reimbursement.artifacts import PROOF_LIMIT, ResultProofs
from claimiq.evaluation.reimbursement.durable_contracts import (
    AUDIT_LIMIT,
    WORKFLOW_NAME,
    AccountingPreview,
)
from claimiq.evaluation.reimbursement.projections import pending_read
from claimiq.evaluation.types import EvaluationStatus
from claimiq.mcp.errors import tool_error
from claimiq.models import EvaluationRun, EvaluationSnapshot
from claimiq.models.evaluation import EvaluationEvidenceBatch, ReasoningTask
from claimiq.services.common import DomainError
from sqlalchemy import select

from test_reimbursement import _attest_history, _bill, _policy_entities
from test_reimbursement_workflow import (
    assessment,
    money,
    pending,
    quick,
    response,
    submit,
)


@pytest.fixture
def app(tmp_path):
    settings = Settings(data_dir=tmp_path / "refinement")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as running:
        yield running


def managed(app, tmp_path, complete=True, *, wording_text=None):
    _, claim, _, pool, _, _, _ = _policy_entities(
        app, tmp_path, complete=True, wording_text=wording_text
    )
    _, _, raw = _bill(app, tmp_path, claim, complete=True)
    if complete:
        _attest_history(app.services, pool.id, date(2026, 12, 31))
    service = app.services.evaluations
    run = service.start(
        {
            "workflow": WORKFLOW_NAME,
            "request": {
                "mode": "MANAGED",
                "claim_id": str(claim.id),
                "raw_locations": [raw.model_dump(mode="json")],
            },
        }
    )
    task = pending(service, run)
    (scope,) = task["request"]["selected_scopes"]
    refs = {row["kind"]: row["id"] for row in task["evidence"]}
    return (
        service,
        run,
        task,
        refs,
        {
            "task_id": task["request"]["task_id"],
            "scope": scope,
            "selection": {
                "cutoff": "2026-07-01",
                "version_id": scope["policy_version_id"],
                "evidence": [refs["POLICY"]],
            },
        },
    )


def preview(service, run, request):
    return pending_read(
        service,
        run.id,
        service.get_pending_task(run.id),
        "accounting",
        0,
        20,
        AccountingPreview.model_validate(request),
    )


@pytest.mark.parametrize("complete", [True, False])
def test_accounting_preview_and_actual_submission(app, tmp_path, complete):
    service, run, task, refs, query = managed(app, tmp_path, complete)
    checked = preview(service, run, query)
    observation = checked["observation"]
    if complete:
        assert observation["available"]["amount_minor"] == 100_000
    else:
        assert observation["available"] is None
        assert "COVERAGE_HISTORY_INCOMPLETE" in {
            row["code"] for row in observation["issues"]
        }
    with pytest.raises(DomainError):
        preview(service, run, {**query, "task_id": str(uuid4())})
    with pytest.raises(DomainError):
        preview(
            service,
            run,
            {**query, "scope": {**query["scope"], "manifest_id": str(uuid4())}},
        )
    for changes in ({"cutoff": "2027-01-01"}, {"evidence": [refs["STRUCTURED"]]}):
        with pytest.raises(DomainError):
            preview(service, run, {**query, "selection": query["selection"] | changes})

    def answer(selection):
        return assessment(
            task,
            observation["id"],
            claim_ref=refs["STRUCTURED"],
            policy_ref=refs["POLICY"],
            scope=query["scope"],
            accounting=selection,
        )

    with pytest.raises(DomainError):
        submit(
            service, run, task, answer(checked["selection"] | {"cutoff": "2026-07-02"})
        )
    with pytest.raises(DomainError):
        submit(
            service, run, task, answer(checked["selection"] | {"cutoff": "2027-07-01"})
        )
    assert (
        submit(service, run, task, answer(checked["selection"])).status
        == EvaluationStatus.COMPLETED
    )
    assert service.get_result(run.id).policy.accounting.id == observation["id"]
    with pytest.raises(DomainError):
        preview(service, run, query)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_claim_wide_support_uses_frozen_calculator_version(
    app, tmp_path, monkeypatch, version
):
    monkeypatch.setattr(durable_contracts, "CURRENT_CALCULATOR_VERSION", version)
    service, run, task, refs, query = managed(app, tmp_path)
    checked = preview(service, run, query)
    payload = assessment(
        task,
        checked["observation"]["id"],
        claim_ref=refs["STRUCTURED"],
        policy_ref=refs["POLICY"],
        scope=query["scope"],
        accounting=checked["selection"],
    )
    data = payload["response"]["data"]
    data["applicability"][0]["targets"] = ["claim"]
    data["material"][0]["targets"] = ["episode"]

    with app.database.session() as session:
        stored = session.get(EvaluationSnapshot, run.id)
        assert stored.payload["calculator_version"] == version

    assert submit(service, run, task, payload).status == EvaluationStatus.COMPLETED
    audit = service.get_result(run.id)
    issues = {item.code for item in audit.policy.issues}
    mismatches = {"RULE_APPLICABILITY_UNRESOLVED", "RULE_MATERIAL_UNRESOLVED"}
    if version == 1:
        assert mismatches <= issues
        assert audit.assessment.outcome == "UNDETERMINED"
        assert not audit.calculations[0].trace.steps
    else:
        assert not mismatches & issues
        assert audit.assessment.outcome == "DETERMINATE"
        amount = audit.assessment.established_amount
        assert amount.model_dump(mode="json") == money(10_000)

    # Reopen with the current default and an empty result proof cache.
    monkeypatch.setattr(durable_contracts, "CURRENT_CALCULATOR_VERSION", 3)
    with create_application(Settings(data_dir=tmp_path / "refinement")) as reopened:
        assert reopened.services.evaluations.get_result(run.id) == audit


@pytest.mark.parametrize(
    "missing_support",
    [None, "eligibility", "financial_completeness", "material"],
)
def test_supported_prefix_with_unknown_coverage(app, tmp_path, missing_support):
    service, run, task, refs, query = managed(
        app,
        tmp_path,
        complete=False,
        wording_text=(
            "Hospitalization and room rent are covered. Apply an INR 80.00 "
            "limit per stay before applying the available coverage recorded "
            "at July 1, 2026."
        ),
    )
    checked = preview(service, run, query)
    assert checked["observation"]["available"] is None
    payload = assessment(
        task,
        checked["observation"]["id"],
        claim_ref=refs["STRUCTURED"],
        policy_ref=refs["POLICY"],
        scope=query["scope"],
        accounting=checked["selection"],
    )
    data = payload["response"]["data"]
    cap = data["proposals"][0]
    data["proposals"].insert(
        0,
        {
            "id": "benefit-limit",
            "kind": "MONEY_LIMIT",
            "obligation": "per-stay-limit",
            "event": "stay",
            "targets": cap["targets"],
            "basis": "CURRENT_ELIGIBLE",
            "claim_evidence": [refs["STRUCTURED"]],
            "policy_evidence": [refs["POLICY"]],
            "amount": money(8000),
        },
    )
    data["precedence"] = [
        {
            "before": "benefit-limit",
            "after": "cap",
            "evidence": [refs["POLICY"]],
        }
    ]
    if missing_support == "eligibility":
        assert data["findings"][0]["subject"] == "HOSPITALIZATION"
        data["findings"].pop(0)
    elif missing_support == "financial_completeness":
        assert data["findings"][1]["subject"] == "FINANCIAL_COMPLETENESS"
        data["findings"].pop(1)
    elif missing_support == "material":
        data["material"] = []
    assert submit(service, run, task, payload).status == EvaluationStatus.COMPLETED
    audit = service.get_result(run.id)
    result = audit.assessment
    assert "established_amount" not in result.model_dump()
    assert audit.calculations[0].trace.mathematical_total is None
    assert any(
        item.issue.code == "COVERAGE_HISTORY_INCOMPLETE" for item in result.blockers
    )
    if missing_support is None:
        assert result.outcome == "PARTIAL"
        assert [step.operation_id for step in result.steps] == ["benefit-limit"]
        assert result.checkpoints[0].basis.model_dump(mode="json") == money(8000)
    else:
        assert result.outcome == "UNDETERMINED"
        assert not audit.calculations[0].trace.steps

    with create_application(Settings(data_dir=tmp_path / "refinement")) as reopened:
        assert reopened.services.evaluations.get_result(run.id) == audit


def test_cache_is_bounded_and_evicts_least_recently_used():
    entries = ResultProofs()
    keys = [uuid4() for _ in range(PROOF_LIMIT + 1)]
    expected = bytes(32)
    for key in keys[:-1]:
        entries.remember(key, expected)
    assert entries.matches(keys[0], expected)
    entries.remember(keys[-1], expected)
    assert not entries.matches(keys[1], expected)
    assert entries.matches(keys[0], expected)
    assert not entries.matches(keys[0], b"x" * 32)
    assert not entries.matches(keys[0], expected)


@pytest.mark.parametrize("artifact", ["result", "snapshot", "receipt", "response"])
@pytest.mark.parametrize("rehash", [False, True])
def test_cache_authenticates_actual_persisted_artifacts(
    app, tmp_path, artifact, rehash
):
    service, run, task, _, _ = managed(app, tmp_path)
    submit(service, run, task, response(task))
    assert service.get_result(run.id)
    assert service.get_result(run.id)
    with app.database.transaction() as session:
        if artifact == "result":
            row = session.get(EvaluationRun, run.id)
            payload = row.result_payload["audit"] | {"snapshot_sha256": "a" * 64}
            checksum = digest(payload) if rehash else row.result_payload["sha256"]
            row.result_payload = {"audit": payload, "sha256": checksum}
        elif artifact == "snapshot":
            row = session.get(EvaluationSnapshot, run.id)
            row.payload = row.payload | {"operation_key": "tampered"}
            if rehash:
                row.payload_sha256 = digest(row.payload)
        elif artifact == "receipt":
            row = session.scalar(
                select(EvaluationEvidenceBatch).where(
                    EvaluationEvidenceBatch.evaluation_id == run.id
                )
            )
            row.payload = row.payload | {"issue": "FORGED_RECEIPT_NOTE"}
            if rehash:
                row.payload_sha256 = digest(row.payload)
        else:
            row = session.scalar(
                select(ReasoningTask).where(ReasoningTask.evaluation_id == run.id)
            )
            original = row.response_payload
            response_data = original["response"]["data"] | {
                "findings": [
                    {
                        "id": "fabricated",
                        "subject": "HOSPITALIZATION",
                        "status": "UNKNOWN",
                        "targets": ["coverage"],
                    }
                ]
            }
            row.response_payload = original | {
                "response": original["response"] | {"data": response_data}
            }
            if rehash:
                row.response_sha256 = digest(row.response_payload)
    with pytest.raises(DomainError) as exc:
        service.get_result(run.id)
    assert exc.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED


def test_cache_rejects_missing_accepted_response(app, tmp_path):
    service, run, task, _, _ = managed(app, tmp_path)
    submit(service, run, task, response(task))
    assert service.get_result(run.id)
    with app.database.transaction() as session:
        row = session.scalar(
            select(ReasoningTask).where(ReasoningTask.evaluation_id == run.id)
        )
        connection = session.connection()
        connection.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
        try:
            row.response_payload = None
            session.flush()
        finally:
            connection.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
    with pytest.raises(DomainError) as exc:
        service.get_result(run.id)
    assert exc.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED


def test_verified_reads_are_concurrent_and_isolated(app, tmp_path, monkeypatch):
    service = app.services.evaluations
    first, second = [
        service.start(quick(budgets={"reasoning": 0, "user_input": 0}))
        for _ in range(2)
    ]
    original = progression.final_audit
    calls = []

    def counted(*args, **kwargs):
        calls.append(args[0].evaluation_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(progression, "final_audit", counted)
    expected = service.get_result(first.id).assessment
    with ThreadPoolExecutor(4) as pool:
        assert all(
            answer.assessment == expected
            for answer in pool.map(service.get_result, [first.id] * 8)
        )
    assert service.get_result(second.id)
    assert calls == [first.id, second.id]
    other_settings = Settings(data_dir=tmp_path / "unrelated")
    MigrationManager(other_settings).upgrade_to_head()
    with create_application(other_settings) as other:
        with pytest.raises(DomainError) as exc:
            other.services.evaluations.get_result(first.id)
        assert exc.value.code == ErrorCode.NOT_FOUND
    # A new process has an empty proof cache and verifies the immutable result anew.
    script = """
import sys
from pathlib import Path
from uuid import UUID
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.evaluation.reimbursement import progression
original = progression.final_audit
calls = []
def counted(*args, **kwargs):
    calls.append(True)
    return original(*args, **kwargs)
progression.final_audit = counted
with create_application(Settings(data_dir=Path(sys.argv[1]))) as app:
    evaluation = UUID(sys.argv[2])
    assert app.services.evaluations.get_result(evaluation)
    assert app.services.evaluations.get_result(evaluation)
    assert calls == [True]
"""
    subprocess.run(
        [sys.executable, "-c", script, str(app.settings.data_dir), str(first.id)],
        check=True,
        timeout=65,
    )


def test_terminal_audit_is_reused_only_within_the_drive(app, monkeypatch):
    original = workflow.final_audit
    calls = []

    def counted(*args, **kwargs):
        calls.append(args[0].evaluation_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(workflow, "final_audit", counted)
    service = app.services.evaluations
    run = service.start(quick(budgets={"reasoning": 0, "user_input": 0}))
    assert run.status == EvaluationStatus.COMPLETED
    assert calls == [run.id]


def test_budget_errors_are_bounded_and_distinct(app, monkeypatch):
    from claimiq.evaluation.reimbursement import contracts

    service = app.services.evaluations
    with monkeypatch.context() as limited:
        limited.setattr(contracts, "SNAPSHOT_BYTES", 1)
        with pytest.raises(DomainError) as exc:
            service.start(quick())
        public = tool_error(exc.value).structured_content["error"]
        assert public["code"] == "evaluation_snapshot_budget"
        assert public["budget_diagnostic"] == {
            "artifact": "initial_snapshot",
            "limit_bytes": 2097152,
        }
    monkeypatch.setattr(progression, "AUDIT_LIMIT", 1)
    run = service.start(quick(budgets={"reasoning": 0, "user_input": 0}))
    assert run.status == EvaluationStatus.FAILED
    assert run.error_code == "evaluation_audit_budget"
    from claimiq.mcp.tools import _view

    assert _view(run).budget_diagnostic == {
        "artifact": "final_audit",
        "limit_bytes": AUDIT_LIMIT,
    }


@pytest.mark.parametrize("field", ["ADMISSION", "DISCHARGE"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_date_conflict_keeps_the_expense_subtotal(app, field, version, monkeypatch):
    monkeypatch.setattr(durable_contracts, "CURRENT_CALCULATOR_VERSION", version)
    service = app.services.evaluations
    request = quick(budgets={"reasoning": 0, "user_input": 0})
    request["request"]["facts"] = [
        {
            "id": "reported",
            "field": field,
            "authority": "USER",
            "value": "2026-07-01",
            "evidence": ["invoice"],
        },
        {
            "id": "alternate",
            "field": field,
            "authority": "USER",
            "value": "2026-07-02",
            "evidence": ["invoice"],
        },
    ]
    run = service.start(request)
    result = service.get_reimbursement_projection(run.id, "summary", None, 20)
    assert result["reconciled"] == (money(10000) if version == 3 else None)
    assert result["reconciled_expense_subtotal"] == money(10000)
    assert result["outcome"] == "UNDETERMINED"
    assert "established_amount" not in result


@pytest.mark.parametrize("field", ["ADMISSION", "DISCHARGE"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_conflicting_episode_date_preserves_only_economic_total(
    app, tmp_path, monkeypatch, field, version
):
    monkeypatch.setattr(durable_contracts, "CURRENT_CALCULATOR_VERSION", version)
    service = app.services.evaluations
    request = quick(budgets={"reasoning": 0, "user_input": 0})
    request["request"]["facts"] = [
        {
            "id": f"date-{index}",
            "field": field,
            "value": value,
            "authority": "USER",
            "evidence": ["invoice"],
        }
        for index, value in enumerate(("2026-06-29", "2026-06-30"))
    ]
    run = service.start(request)
    assert run.status == EvaluationStatus.COMPLETED
    audit = service.get_result(run.id)
    assert getattr(audit.claim.episode, field.lower()) is None
    assert audit.claim.reconciled_subtotal.model_dump(mode="json") == money(10_000)
    assert any(issue.code == "FACT_CONFLICT" for issue in audit.claim.issues)
    if version == 3:
        assert audit.claim.reconciled_total.model_dump(mode="json") == money(10_000)
        assert audit.assessment.reconciled.model_dump(mode="json") == money(10_000)
    else:
        assert audit.claim.reconciled_total is audit.assessment.reconciled is None
    assert audit.assessment.outcome == "UNDETERMINED"
    assert audit.calculations[0].trace.mathematical_total is None
    assert any(
        blocker.issue.code == "FACT_CONFLICT"
        for blocker in audit.calculations[0].plan.blockers
    )
    # A new process/service has no proof cache and must replay the old
    # snapshot under its original calculator version.
    monkeypatch.setattr(durable_contracts, "CURRENT_CALCULATOR_VERSION", 3)
    with create_application(Settings(data_dir=tmp_path / "refinement")) as reopened:
        assert reopened.services.evaluations.get_result(run.id) == audit


def test_snapshot_proof_checks_fresh_payload_even_on_repeated_load(app):
    from claimiq.evaluation.workflow import RecoveryIssue
    from claimiq.services.evaluation import _SnapshotProof, _validated_snapshot

    run = app.services.evaluations.start(
        quick(budgets={"reasoning": 0, "user_input": 0})
    )
    proof = _SnapshotProof()
    with app.database.session() as session:
        row = session.get(EvaluationSnapshot, run.id)
        contract = workflow.Workflow.snapshot_contract
        prior = _validated_snapshot(row, contract, proof)
        assert _validated_snapshot(row, contract, proof) is prior
        row.payload = row.payload | {"operation_key": "changed"}
        with pytest.raises(RecoveryIssue, match="digest"):
            _validated_snapshot(row, contract, proof)
        row.payload_sha256 = digest(row.payload)
        new = _validated_snapshot(row, contract, proof)
        assert new is not prior and new.operation_key == "changed"


def test_projection_cache_is_invalidated_by_frozen_semantics_and_inputs(app):
    from claimiq.evaluation.reimbursement.facts import reconcile_claim

    run = app.services.evaluations.start(
        quick(budgets={"reasoning": 0, "user_input": 0})
    )
    frozen = app.services.evaluations.get_result(run.id).effective_inputs
    state = progression.Projection(frozen)
    original = state.claim()
    assert state.claim() is original
    state.calculator_version = 3
    current = state.claim()
    assert current is not original
    assert current == reconcile_claim(frozen, calculator_version=3)
    state.inputs = frozen.model_copy(update={"declared": current.reconciled_total})
    # Change the actual frozen input even if the resulting totals are equal.
    assert state.claim() is not current


def test_durable_audit_projection_matches_independent_builder(app):
    from claimiq.evaluation.reimbursement.result import verify_result

    from test_reimbursement_workflow import accounting_id, scenario_answer

    service = app.services.evaluations
    run = service.start(quick(lines=20))
    task = pending(service, run)
    run = submit(service, run, task, scenario_answer(task))
    task = pending(service, run)
    run = submit(
        service,
        run,
        task,
        assessment(
            task,
            accounting_id(service, run),
            claim_ref="invoice",
            policy_ref="terms",
            many=True,
        ),
    )
    audit = service.get_result(run.id)
    assert audit.assessment.outcome == "CONDITIONAL"
    scenarios = tuple(row.selection for row in audit.assessment.scenarios)
    assert (
        verify_result(
            audit.effective_inputs,
            audit.claim,
            audit.policy,
            audit.assessment,
            scenarios=scenarios,
        )
        == audit.assessment
    )
    for result, artifact in zip(
        audit.assessment.scenarios, audit.calculations[1:], strict=True
    ):
        assert result.plan_digest == artifact.plan.digest
        assert result.trace_digest == artifact.trace.digest
        assert result.steps == artifact.trace.steps


def test_rehashed_audit_numeric_type_change_is_not_a_proof_hit(app):
    service = app.services.evaluations
    run = service.start(quick(budgets={"reasoning": 0, "user_input": 0}))
    assert service.get_result(run.id)
    with app.database.transaction() as session:
        row = session.get(EvaluationRun, run.id)
        audit = row.result_payload["audit"] | {"schema_version": True}
        row.result_payload = {"audit": audit, "sha256": digest(audit)}
    with pytest.raises(DomainError) as error:
        service.get_result(run.id)
    assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED


def test_replay_projection_is_invalidated_by_actual_receipt_change(app, tmp_path):
    from dataclasses import replace

    service, run, _, _, _ = managed(app, tmp_path)
    slot = workflow.ReplayProjection()
    first = replace(service._load(run.id).context, replay_projection=slot)
    original, _ = workflow._plan(first, 0, first.receipts)
    assert workflow._plan(first, 0, first.receipts)[0] is original
    with app.database.transaction() as session:
        row = session.scalar(
            select(EvaluationEvidenceBatch).where(
                EvaluationEvidenceBatch.evaluation_id == run.id
            )
        )
        row.payload = row.payload | {"issue": "FORGED_RECEIPT_NOTE"}
        row.payload_sha256 = digest(row.payload)
    revised = replace(service._load(run.id).context, replay_projection=slot)
    assert workflow._plan(revised, 0, revised.receipts)[0] is not original


def test_source_row_retention_is_bounded(monkeypatch):
    from claimiq.evaluation.reimbursement import assembly

    loads = []
    rows = {}

    def load(session, model, key):
        loads.append(key)
        return key

    monkeypatch.setattr(assembly, "require", load)
    for key in range(129):
        assert assembly._source_row(None, object, key, rows) == key
    assert len(rows) == 128
    assert assembly._source_row(None, object, 128, rows) == 128
    assert len(loads) == 129
    assert assembly._source_row(None, object, 0, rows) == 0
    assert len(rows) == 128 and len(loads) == 130


def test_exact_read_proof_reloads_changed_receipt_bytes(app, tmp_path):
    from claimiq.evaluation.workflow import RecoveryIssue
    from claimiq.services.evaluation import _SnapshotProof

    service, run, _, _, _ = managed(app, tmp_path)
    proof = _SnapshotProof()
    first = service._load(run.id, proof).context
    same = service._load(run.id, proof).context
    assert same.snapshot is first.snapshot
    assert all(
        actual is prior
        for actual, prior in zip(same.receipts, first.receipts, strict=True)
    )
    with app.database.transaction() as session:
        row = session.scalar(
            select(EvaluationEvidenceBatch).where(
                EvaluationEvidenceBatch.evaluation_id == run.id
            )
        )
        ident = row.id
        row.payload = row.payload | {"issue": "FORGED_RECEIPT_NOTE"}
    with pytest.raises(RecoveryIssue, match="receipt"):
        service._load(run.id, proof)
    with app.database.transaction() as session:
        row = session.get(EvaluationEvidenceBatch, ident)
        row.payload_sha256 = digest(row.payload)
    changed = service._load(run.id, proof).context
    revised = next(row for row in changed.receipts if row.id == ident)
    assert revised.payload.issue == "FORGED_RECEIPT_NOTE"
    assert revised is not next(row for row in same.receipts if row.id == ident)
    with app.database.transaction() as session:
        row = session.get(EvaluationSnapshot, run.id)
        row.payload = row.payload | {"operation_key": "corrupt"}
    with pytest.raises(RecoveryIssue, match="Snapshot"):
        service._load(run.id, proof)


def test_pending_acceptance_reuses_only_the_unconsumed_prefix(app, monkeypatch):
    from dataclasses import replace

    from claimiq.evaluation.reimbursement.host import CompactResponse

    from test_reimbursement_workflow import scenario_answer

    service = app.services.evaluations
    run = service.start(quick())
    task = pending(service, run)
    slot = workflow.ReplayProjection()
    before = replace(service._load(run.id).context, replay_projection=slot)
    prior, planned = workflow._plan(before, 0, before.receipts)
    assert planned.task_type == "clarify_assessment"

    def interrupted(*_args):
        raise RuntimeError("Stopped after durable response acceptance.")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_drive", interrupted)
        with pytest.raises(DomainError) as error:
            service.submit_response(
                run.id,
                before.tasks[0].row.id,
                CompactResponse.model_validate(scenario_answer(task, compact=True)),
            )
        assert error.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR
    after = replace(service._load(run.id).context, replay_projection=slot)
    assert after.tasks[0].submission is not None
    assert workflow._plan(after, 0, after.receipts)[0] is prior
    applied, next_task = workflow._plan(after, 1, after.receipts)
    assert applied is not prior
    assert next_task.task_type == "assess_policy"
    assert applied.inputs.assumptions
    assert service.resume(run.id).status == EvaluationStatus.AWAITING_REASONING

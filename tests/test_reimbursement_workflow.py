"""Durable reimbursement and exact Phase 5/6 integration fixtures."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from uuid import UUID, uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import PolicyVersionType
from claimiq.evaluation.checkpoints import Execution
from claimiq.evaluation.contracts import digest
from claimiq.evaluation.reimbursement import receipts
from claimiq.evaluation.reimbursement.assessment import expense_group
from claimiq.evaluation.reimbursement.durable_contracts import WORKFLOW_NAME, size
from claimiq.evaluation.reimbursement.projections import pending_read
from claimiq.evaluation.reimbursement.values import checksum
from claimiq.evaluation.types import EvaluationStatus, TaskStatus
from claimiq.models import CoverageTransaction, EvaluationRun, ExtractedSegment
from claimiq.models.evaluation import (
    EvaluationEvidenceBatch,
    EvaluationSnapshot,
    ReasoningTask,
)
from claimiq.policy_intelligence.contracts import StartGeneration
from claimiq.policy_intelligence.retrieval_contracts import (
    GapReason,
    ManifestSelection,
    SealManifest,
)
from claimiq.services.common import DomainError
from claimiq.services.contracts import ClaimFacts, MovementInput
from claimiq.services.evaluation import EvaluationService
from langgraph.checkpoint.sqlite import SqliteSaver
from sqlalchemy import func, select

from test_reimbursement import _bill, _policy_entities


def money(amount):
    return {"amount_minor": amount, "currency_code": "INR"}


def quick(lines=0, **options):
    expense = {
        "id": "bill",
        "source_id": "bill",
        "currency_code": "INR",
        "evidence": ["invoice"],
    }
    if lines:
        expense.update(
            totals={"gross": lines * 101},
            line_basis="GROSS",
            line_coverage="COMPLETE",
        )
    else:
        expense.update(totals={"net": 10000}, aggregate_basis="NET")
    return {
        "workflow": WORKFLOW_NAME,
        "request": {
            "mode": "QUICK",
            "currency_code": "INR",
            "invoices": [expense],
            "charges": [
                {
                    "id": f"line-{i}",
                    "invoice_id": "bill",
                    "line_id": str(i),
                    "description": "Synthetic service",
                    "amount": money(101),
                    "evidence": ["invoice"],
                    "category": "PROCEDURE",
                }
                for i in range(lines)
            ],
            "evidence": [
                {
                    "id": "invoice",
                    "source_id": "bill",
                    "role": "EXPENSE",
                    "text": "Synthetic invoice.",
                },
                {
                    "id": "terms",
                    "source_id": "policy",
                    "role": "POLICY",
                    "text": (
                        "Hospitalization covered after an INR 10.01 deductible "
                        "and 10% co-payment, subject to available coverage."
                    ),
                },
                {
                    "id": "balance",
                    "source_id": "client",
                    "role": "COVERAGE",
                    "text": "Supplied available amount at cutoff.",
                },
            ],
            "coverage": {
                "asserted_available": money(3500),
                "cutoff": "2026-07-01",
                "evidence": ["balance"],
            },
        },
        **options,
    }


def response(task, *, follow_up=(), compact=False, **data):
    if compact:
        return {
            "user_confirmed": task["kind"] == "USER_INPUT",
            "data": data,
            "follow_up": list(follow_up),
        }
    request = task["request"]
    return {
        "workflow": task["workflow"],
        "sequence": task["step"],
        "interrupt_id": task["interrupt_id"],
        "kind": task["kind"],
        "user_confirmed": task["kind"] == "USER_INPUT",
        "response": {
            "data": {
                **{
                    key: request[key]
                    for key in (
                        "task_id",
                        "assessment_id",
                        "task_type",
                        "task_version",
                        "inputs_digest",
                    )
                },
                "request_digest": task["request_digest"],
                **data,
            },
            "follow_up": list(follow_up),
        },
    }


def scenario_answer(task, *, compact=False):
    return response(
        task,
        compact=compact,
        answers=[
            {
                "kind": "SCENARIO",
                "question_id": question["id"],
                "condition": "Use the supplied synthetic figures in this scenario.",
            }
            for question in task["request"]["questions"]
        ],
    )


def assessment(
    task,
    accounting_id,
    *,
    claim_ref,
    policy_ref,
    accounting=None,
    scope=None,
    many=False,
    duplicate=False,
    targets=None,
    compact=False,
):
    group = [task["request"]["expense_group"]] if targets is None else targets
    common = {
        "targets": group,
        "event": "stay",
        "basis": "CURRENT_ELIGIBLE",
        "claim_evidence": [claim_ref],
        "policy_evidence": [policy_ref],
    }
    cap = {
        **common,
        "kind": "AVAILABLE_COVERAGE_CAP",
        "id": "cap",
        "obligation": "pool",
        "accounting_id": accounting_id,
    }
    operations, precedence = [cap], []
    if many:
        operations += [
            {
                **common,
                "kind": "DEDUCTIBLE",
                "id": "deductible",
                "obligation": "deduct",
                "occurrence": "CLAIM",
                "amount": money(1001),
            },
            {
                **common,
                "kind": "COPAY",
                "id": "copay",
                "obligation": "share",
                "patient_share": {"numerator": 1, "denominator": 10},
            },
        ]
        precedence = [
            {"before": "deductible", "after": "copay", "evidence": [policy_ref]},
            {"before": "copay", "after": "cap", "evidence": [policy_ref]},
        ]
    if duplicate:
        operations.append({**operations[1], "id": "duplicate-deductible"})
    applicability = (
        []
        if scope is None
        else [
            {
                "id": "admission",
                "status": "ESTABLISHED",
                "trigger": "ADMISSION",
                "day": "2026-06-30",
                "scope": scope,
                "targets": group,
                "evidence": [policy_ref],
            }
        ]
    )
    return response(
        task,
        compact=compact,
        accounting=accounting,
        proposals=operations,
        precedence=precedence,
        applicability=applicability,
        findings=[
            {
                "id": key.lower(),
                "subject": key,
                "status": "ESTABLISHED",
                "targets": group,
                "evidence": [policy_ref],
                "applies": True,
                "conclusion": "The synthetic fixture states the reviewed terms apply.",
            }
            for key in ("HOSPITALIZATION", "FINANCIAL_COMPLETENESS")
        ],
        material=[
            {
                "id": "complete",
                "targets": group,
                "state": "SATISFIED",
                "required": ["GRANT"],
                "evidence": [policy_ref],
            },
        ],
    )


@pytest.fixture
def settings(tmp_path):
    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    return settings


def pending(service, run):
    envelope = service.get_pending_task(run.id)
    return pending_read(service, run.id, envelope, "task", 0, 20)


def submit(service, run, task, payload):
    return service.submit_response(run.id, UUID(task["request"]["task_id"]), payload)


def accounting_id(service, run):
    return pending_read(
        service,
        run.id,
        service.get_pending_task(run.id),
        "accounting",
        0,
        20,
    )["default_accounting_id"]


@pytest.mark.parametrize("lines", [0, 300])
def test_quick_user_authority_and_single_aggregate_obligations(settings, lines):
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick(lines, operation_key="reimbursement"))
        assert run.status == EvaluationStatus.AWAITING_USER_INPUT
        task = pending(service, run)
        answer = scenario_answer(task)
        with pytest.raises(DomainError) as error:
            submit(service, run, task, {**answer, "user_confirmed": False})
        assert error.value.code == ErrorCode.DOMAIN_INVALID
        run = submit(service, run, task, answer)
        assert run.status == EvaluationStatus.AWAITING_REASONING
        assert submit(service, run, task, answer).id == run.id
        task = pending(service, run)
        assert size(task) <= 32 * 1024
        balance = accounting_id(service, run)
        invalid = assessment(
            task,
            balance,
            claim_ref="invoice",
            policy_ref="terms",
            targets=["expense-group:foreign"],
        )
        with pytest.raises(DomainError):
            submit(service, run, task, invalid)
        result = assessment(
            task,
            balance,
            claim_ref="invoice",
            policy_ref="terms",
            many=bool(lines),
            duplicate=bool(lines),
        )
        terminal = submit(service, run, task, result)
        assert terminal.status == EvaluationStatus.COMPLETED
        audit = service.get_result(run.id)
        assert audit.assessment.outcome == "CONDITIONAL"
        assert audit.assessment.scenarios[0].amount.amount_minor == 3500
        assert all(ref.applied and ref.relied_upon for ref in audit.tasks)
        assert service.start(quick(lines, operation_key="reimbursement")).id == run.id
        if lines:
            assert expense_group(audit.claim) == task["request"]["expense_group"]
            scenario = audit.calculations[1]
            assert [op.rule.kind for op in scenario.plan.operations] == [
                "DEDUCTIBLE",
                "COPAY",
                "AVAILABLE_COVERAGE_CAP",
            ]
            assert [step.deduction.amount_minor for step in scenario.trace.steps] == [
                1001,
                2930,
                22869,
            ]
            assert all(len(op.rule.targets) == lines for op in scenario.plan.operations)
            assert all(len(step.allocations) == lines for step in scenario.trace.steps)
            cursor, count = None, 0
            while True:
                page = service.get_reimbursement_projection(
                    run.id, "allocations", cursor, 100
                )
                assert size(page) <= 32 * 1024
                count += len(page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
                with pytest.raises(DomainError):
                    service.get_reimbursement_projection(
                        run.id, "rounding", cursor, 100
                    )
            assert count == 900
        assert service.get_result(run.id) == audit
        with app.database.session() as session:
            assert (
                session.scalar(select(func.count()).select_from(CoverageTransaction))
                == 0
            )


def test_atomic_start_retries_and_lost_reply(settings, monkeypatch):
    request = quick(operation_key="lost", budgets={"reasoning": 0, "user_input": 0})
    with create_application(settings) as app:
        service = app.services.evaluations
        with monkeypatch.context() as patch:
            patch.setattr(service, "resume", lambda *_: pytest.fail("Lost start reply"))
            with pytest.raises(pytest.fail.Exception, match="Lost start reply"):
                service.start(request)
        with ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(lambda _: service.start(request), range(8)))
        run = runs[0]
        assert {item.id for item in runs} == {run.id}
        assert run.status == EvaluationStatus.CREATED
        assert service.resume(run.id).status == EvaluationStatus.COMPLETED
        with pytest.raises(DomainError):
            service.start({**request, "budgets": {"reasoning": 1, "user_input": 0}})
        fresh = {**request, "operation_key": "concurrent-new"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            simultaneous = list(pool.map(lambda _: service.start(fresh), range(8)))
        assert len({item.id for item in simultaneous}) == 1
        assert (
            service.get_status(simultaneous[0].id).status == EvaluationStatus.COMPLETED
        )
        with app.database.session() as session:
            assert session.scalar(select(func.count()).select_from(EvaluationRun)) == 2


@pytest.mark.parametrize(
    "damage", ["digest", "version", "noncanonical", "invalid_payload"]
)
def test_start_retry_rejects_incompatible_persisted_snapshot(settings, damage):
    request = quick(operation_key="damaged", budgets={"reasoning": 0, "user_input": 0})
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(request)
        with app.database.transaction() as session:
            stored = session.get(EvaluationSnapshot, run.id)
            if damage == "version":
                stored.schema_version = 2
            else:
                payload = dict(stored.payload)
                if damage == "digest":
                    payload["start_sha256"] = "a" * 64
                elif damage == "noncanonical":
                    payload.pop("calculator_version")
                else:
                    payload["calculator_version"] = 99
                stored.payload = payload
                if damage != "digest":
                    stored.payload_sha256 = digest(payload)
        with pytest.raises(DomainError) as error:
            service.start(request)
        assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
        with app.database.session() as session:
            count = session.scalar(select(func.count()).select_from(EvaluationRun))
            assert count == 1


def test_cancellation_keeps_the_accepted_user_journal(settings, monkeypatch):
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        task = pending(service, run)
        interrupted = Event()
        release = Event()

        def held(*args, **kwargs):
            interrupted.set()
            assert release.wait(timeout=20)
            raise RuntimeError("injected after acceptance")

        with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
            patch.setattr(Execution, "invoke", held)
            attempt = pool.submit(submit, service, run, task, scenario_answer(task))
            assert interrupted.wait(timeout=20)
            try:
                with pytest.raises(DomainError) as error:
                    service.cancel(run.id)
                assert error.value.code == ErrorCode.DATABASE_BUSY
            finally:
                release.set()
            with pytest.raises(DomainError):
                attempt.result(timeout=20)
        assert service.cancel(run.id).status is EvaluationStatus.CANCELLED
        assert service.get_result(run.id) is None
        with pytest.raises(DomainError):
            service.resume(run.id)
        with app.database.session() as session:
            row = session.get(ReasoningTask, UUID(task["request"]["task_id"]))
            assert row.status is TaskStatus.CANCELLED and row.response_sha256


def test_started_reimbursement_with_missing_checkpoint_requires_recovery(settings):
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        settings.checkpoint_path.unlink()
        with pytest.raises(DomainError) as error:
            service.resume(run.id)
        assert error.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
        assert service.get_status(run.id).status is EvaluationStatus.RECOVERY_REQUIRED
        assert not settings.checkpoint_path.exists()


def test_reconciliation_then_user_fact_correction_reassesses_policy(settings):
    request = quick(2)
    data = request["request"]
    data["invoices"][0]["line_basis"] = "UNKNOWN"
    data["evidence"][0]["text"] = "Synthetic invoice. Both lines are gross charges."
    data["evidence"].append(
        {
            "id": "stated-date",
            "source_id": "client",
            "role": "FACT",
            "text": "2026-06-30",
        }
    )
    data["facts"] = [
        {
            "id": "admission-old",
            "field": "ADMISSION",
            "value": "2026-06-30",
            "authority": "USER",
            "evidence": ["stated-date"],
        }
    ]
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(request)
        task = pending(service, run)
        assert task["request"]["task_type"] == "reconcile_claim"
        submit(
            service,
            run,
            task,
            response(
                task,
                decisions=[
                    {
                        "kind": "INVOICE_BASIS",
                        "target": "bill",
                        "evidence": ["invoice"],
                        "line_basis": "GROSS",
                        "line_coverage": "COMPLETE",
                        "aggregate_basis": "GROSS",
                    }
                ],
            ),
        )
        task = pending(service, run)
        submit(service, run, task, scenario_answer(task))
        first_policy = pending(service, run)
        facts = pending_read(
            service, run.id, service.get_pending_task(run.id), "facts", 0, 20
        )
        admission = next(row for row in facts["items"] if row["field"] == "ADMISSION")
        submit(
            service,
            run,
            first_policy,
            response(
                first_policy,
                findings=[
                    {
                        "id": "check-day",
                        "subject": "HOSPITALIZATION",
                        "status": "UNKNOWN",
                        "targets": [admission["id"]],
                        "clarification": "Check the submitted admission date.",
                    }
                ],
            ),
        )
        task = pending(service, run)
        (question,) = task["request"]["questions"]
        submit(
            service,
            run,
            task,
            response(
                task,
                answers=[
                    {
                        "kind": "ASSERTION",
                        "question_id": question["id"],
                        "value": "2026-07-01",
                    }
                ],
            ),
        )
        revised = pending(service, run)
        assert revised["request"]["task_type"] == "assess_policy"
        assert (
            revised["request"]["expense_group"]
            != first_policy["request"]["expense_group"]
        )
        with pytest.raises(DomainError):
            submit(
                service,
                run,
                revised,
                assessment(
                    revised,
                    accounting_id(service, run),
                    claim_ref="invoice",
                    policy_ref="terms",
                    targets=[first_policy["request"]["expense_group"]],
                ),
            )
        submit(
            service,
            run,
            revised,
            assessment(
                revised,
                accounting_id(service, run),
                claim_ref="invoice",
                policy_ref="terms",
            ),
        )
        audit = service.get_result(run.id)
        assert audit.claim.episode.admission == date(2026, 7, 1)
        assert audit.assessment.scenarios[0].amount.amount_minor == 202
        assert [task.relied_upon for task in audit.tasks] == [
            True,
            True,
            False,
            True,
            True,
        ]


def test_overlapping_large_scope_keeps_occurrence_conflict(settings):
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick(120))
        task = pending(service, run)
        submit(service, run, task, scenario_answer(task))
        task = pending(service, run)
        answer = assessment(
            task,
            accounting_id(service, run),
            claim_ref="invoice",
            policy_ref="terms",
            many=True,
            duplicate=True,
        )
        expense_rows = pending_read(
            service,
            run.id,
            service.get_pending_task(run.id),
            "expenses",
            0,
            100,
        )["items"]
        answer["response"]["data"]["proposals"][-1]["targets"] = [
            row["id"] for row in expense_rows
        ]
        submit(service, run, task, answer)
        result = service.get_result(run.id).assessment
        assert result.outcome != "CONDITIONAL"
        assert any(
            row.issue.code == "CONFLICTING_CONSTRAINT_OCCURRENCE"
            for row in (
                *result.blockers,
                *(
                    row
                    for scenario in result.incomplete_scenarios
                    for row in scenario.blockers
                ),
            )
        )


def _continue_in_new_process(settings, run, expected):
    script = """
import sys
from pathlib import Path
from uuid import UUID
from claimiq.application import create_application
from claimiq.core.config import Settings
with create_application(Settings(data_dir=Path(sys.argv[1]))) as app:
    service = app.services.evaluations
    run = service.resume(UUID(sys.argv[2]))
    assert run.status == sys.argv[3], run.status
    if run.status == "COMPLETED":
        assert service.get_result(run.id).assessment.outcome == "CONDITIONAL"
"""
    subprocess.run(
        [sys.executable, "-c", script, str(settings.data_dir), str(run.id), expected],
        check=True,
        timeout=65,
    )


@pytest.mark.parametrize(
    "boundary",
    [
        "bootstrap",
        "pending",
        "accepted",
        "consumed",
        "applied",
        "final",
    ],
)
def test_reimbursement_fresh_process_recovery(settings, monkeypatch, boundary):
    def interrupted(*args, **kwargs):
        raise RuntimeError("injected durable interruption")

    original_sync = EvaluationService._synchronize
    with create_application(settings) as app:
        service = app.services.evaluations
        if boundary in {"bootstrap", "pending"}:
            with monkeypatch.context() as patch:
                if boundary == "bootstrap":
                    patch.setattr(Execution, "bootstrap", interrupted)
                else:
                    patch.setattr(EvaluationService, "_synchronize", interrupted)
                with pytest.raises(DomainError) as error:
                    service.start(quick(operation_key=boundary))
            run = service.get_status(error.value.evaluation_id)
            expected = "AWAITING_USER_INPUT"
        else:
            run = service.start(quick())
            task = pending(service, run)
            answer = scenario_answer(task)
            if boundary == "final":
                run = submit(service, run, task, answer)
                task = pending(service, run)
                answer = assessment(
                    task,
                    accounting_id(service, run),
                    claim_ref="invoice",
                    policy_ref="terms",
                )

            def sync(self, evaluation_id, evidence, observation, progress):
                if (boundary == "applied" and progress.markers) or (
                    boundary == "final" and progress.result is not None
                ):
                    interrupted()
                return original_sync(
                    self, evaluation_id, evidence, observation, progress
                )

            original_put = SqliteSaver.put

            def put(self, config, checkpoint, metadata, versions):
                if checkpoint["channel_values"].get("consumed"):
                    interrupted()
                return original_put(self, config, checkpoint, metadata, versions)

            with monkeypatch.context() as patch:
                if boundary == "accepted":
                    patch.setattr(Execution, "invoke", interrupted)
                elif boundary == "consumed":
                    patch.setattr(SqliteSaver, "put", put)
                else:
                    patch.setattr(EvaluationService, "_synchronize", sync)
                with pytest.raises(DomainError) as error:
                    submit(service, run, task, answer)
            expected = "COMPLETED" if boundary == "final" else "AWAITING_REASONING"
        assert error.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR
    _continue_in_new_process(settings, run, expected)
    with create_application(settings) as app, app.database.session() as session:
        rows = list(
            session.scalars(
                select(ReasoningTask)
                .where(ReasoningTask.evaluation_id == run.id)
                .order_by(ReasoningTask.sequence_number)
            )
        )
        assert len(rows) == (1 if expected == "AWAITING_USER_INPUT" else 2)
        assert (
            sum(row.status == TaskStatus.APPLIED for row in rows)
            == {
                "AWAITING_USER_INPUT": 0,
                "AWAITING_REASONING": 1,
                "COMPLETED": 2,
            }[expected]
        )


def test_managed_frozen_scope_admission_and_partial_after_live_edit(settings, tmp_path):
    with create_application(settings) as app:
        svc = app.services
        _, claim, policy, pool, _, _, manifest = _policy_entities(app, tmp_path)
        bill, extraction, raw = _bill(app, tmp_path, claim)
        start_request = {
            "workflow": WORKFLOW_NAME,
            "operation_key": "managed",
            "request": {
                "mode": "MANAGED",
                "claim_id": str(claim.id),
                "raw_locations": [raw.model_dump(mode="json")],
            },
        }
        run = svc.evaluations.start(start_request)
        service = svc.evaluations
        task = pending(service, run)
        assert task["request"]["task_type"] == "assess_policy"
        policy_ref = next(item for item in task["evidence"] if item["kind"] == "POLICY")
        assert policy_ref["record"]["scope"]["manifest_id"] == str(manifest.id)
        scope = task["request"]["selected_scopes"][0]
        with pytest.raises(DomainError):
            submit(
                service,
                run,
                task,
                response(
                    task,
                    follow_up=[
                        {
                            "action": "replay",
                            "request": {"scope": scope, "evidence_ref": "tampered"},
                        }
                    ],
                ),
            )
        with pytest.raises(DomainError):
            submit(
                service,
                run,
                task,
                response(
                    task,
                    follow_up=[
                        {
                            "action": "search",
                            "request": {
                                "scope": {**scope, "manifest_id": str(uuid4())},
                                "queries": [{"text": "room"}],
                            },
                        }
                    ],
                ),
            )
        follow_up = {
            "action": "replay",
            "request": {
                "scope": scope,
                "evidence_ref": policy_ref["record"]["evidence_ref"],
            },
        }
        chunk = policy_ref["record"]["chunk_id"]
        next_run = submit(
            service,
            run,
            task,
            response(
                task,
                follow_up=[
                    follow_up,
                    {
                        "action": "lookup_clause",
                        "request": {"scope": scope, "clause": "9.7"},
                    },
                    {
                        "action": "read_chunk",
                        "request": {"scope": scope, "chunk_id": chunk},
                    },
                    {
                        "action": "expand",
                        "request": {"scope": scope, "chunk_ids": [chunk]},
                    },
                ],
            ),
        )
        assert next_run.status == EvaluationStatus.AWAITING_REASONING
        svc.claims.update(claim.id, ClaimFacts(admission_date="2026-05-01"))
        svc.coverage.set_history(pool.id, "COMPLETE", as_of=date(2026, 12, 31))
        task2 = pending(service, run)
        claim_ref = next(
            item["id"] for item in task2["evidence"] if item["kind"] == "STRUCTURED"
        )
        payload = assessment(
            task2,
            accounting_id(service, run),
            claim_ref=claim_ref,
            policy_ref=policy_ref["id"],
            scope=scope,
        )
        submit(service, run, task2, payload)
        audit = service.get_result(run.id)
        assert audit.claim.episode.admission == date(2026, 6, 30)
        assert audit.assessment.outcome in {"PARTIAL", "UNDETERMINED"}
        assert audit.policy.accounting.available is None
        assert audit.policy.elected_scopes[0].policy_version_id == policy.version.id
        assert [ref.relied_upon for ref in audit.tasks] == [False, True]
        detail = service.get_reimbursement_projection(run.id, "audit", None, 100)
        assert detail["historical_source_replay"] == "VERIFIED"
        with app.database.session() as session:
            rows = tuple(session.scalars(select(EvaluationEvidenceBatch)))
            assert len(rows) == 6
            actions = {row.payload["request"]["action"]: row.payload for row in rows}
            assert actions["lookup_clause"]["output"]["status"] == "UNRESOLVED"
            assert actions["read_chunk"]["policy"] and actions["replay"]["policy"]
            assert "scope" in actions["expand"]["output"]
            assert max(size(row.payload) for row in rows) <= 128 * 1024
            assert (
                session.scalar(select(func.count()).select_from(CoverageTransaction))
                == 0
            )
        replacement = tmp_path / "replacement.txt"
        replacement.write_text("Synthetic replacement invoice.", encoding="utf8")
        svc.extractions.new_version(extraction, retain_raw=True)
        svc.documents.replace(bill.document.id, replacement)
        endorsement = svc.policies.create_version(
            policy.period.id,
            policy.version.id,
            PolicyVersionType.ENDORSEMENT,
            effective_from=date(2026, 7, 1),
        )
        svc.policies.publish(endorsement.id)
        svc.coverage.record(
            pool.id,
            MovementInput(
                transaction_type="UTILIZATION",
                amount_minor=-1,
                effective_date="2026-07-01",
                source_type="USER_REPORTED",
            ),
        )
        generation = svc.policy_intelligence.start(
            UUID(policy_ref["record"]["extraction_id"]),
            StartGeneration(operation_key="after-assessment", origin="LOCAL"),
        )
        ready = svc.policy_intelligence.run_local(generation.id)
        svc.policy_retrieval.build_index(ready.id)
        assert service.start(start_request).id == run.id
        with app.database.engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE policy_fts")
        assert service.get_result(run.id) == audit
        detail = service.get_reimbursement_projection(run.id, "audit", None, 100)
        assert detail["historical_source_replay"] == "VERIFIED"
        with app.database.transaction() as session:
            session.get(ExtractedSegment, raw.segment_id).text = "X" * raw.end
        detail = service.get_reimbursement_projection(run.id, "audit", None, 100)
        assert detail["historical_source_replay"] == "UNAVAILABLE_OR_CHANGED"
        assert (
            detail["financial_replay"]
            == detail["stored_result_integrity"]
            == "VERIFIED"
        )
        assert checksum(audit.assessment) == checksum(
            service.get_result(run.id).assessment
        )


def test_manifest_choice_and_receipt_commit_recovery(settings, tmp_path, monkeypatch):
    with create_application(settings) as app:
        svc = app.services
        _, claim, policy, _, pin, gap, manifest = _policy_entities(app, tmp_path)
        _bill(app, tmp_path, claim)
        alternative = svc.policy_retrieval.seal_manifest(
            SealManifest(
                policy_version_id=policy.version.id,
                selections=(
                    ManifestSelection(
                        revision_id=pin.revision_id, gap=GapReason.NO_READY_EXTRACTION
                    ),
                    gap,
                ),
            )
        )
        service = svc.evaluations
        run = service.start(
            {
                "workflow": WORKFLOW_NAME,
                "request": {
                    "mode": "MANAGED",
                    "claim_id": str(claim.id),
                },
            }
        )
        task = pending(service, run)
        assert task["kind"] == "USER_INPUT"
        (question,) = task["request"]["questions"]
        choices = {item["manifest_id"]: item for item in question["manifest_choices"]}
        assert set(choices) == {str(alternative.id), str(manifest.id)}
        answer = response(
            task,
            answers=[
                {
                    "kind": "MANIFEST",
                    "question_id": question["id"],
                    "selection": choices[str(manifest.id)],
                }
            ],
        )
        original_store = receipts._store

        def after_commit(context, evaluation_id, key, payload):
            original_store(context, evaluation_id, key, payload)
            if key.startswith("02:"):
                raise RuntimeError("injected after receipt commit")

        with monkeypatch.context() as patch:
            patch.setattr(receipts, "_store", after_commit)
            with pytest.raises(DomainError) as error:
                submit(service, run, task, answer)
        assert error.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR
        with app.database.session() as session:
            stored = session.scalar(
                select(EvaluationEvidenceBatch).where(
                    EvaluationEvidenceBatch.batch_key.like("02:%")
                )
            )
            assert stored is not None
            receipt_id = stored.id
            receipt_digest = stored.payload_sha256
    _continue_in_new_process(settings, run, "AWAITING_REASONING")
    with create_application(settings) as app:
        service = app.services.evaluations
        task = pending(service, run)
        assert task["request"]["selected_scopes"] == [choices[str(manifest.id)]]
        assert any(item["kind"] == "POLICY" for item in task["evidence"])
        with app.database.session() as session:
            (stored,) = session.scalars(
                select(EvaluationEvidenceBatch).where(
                    EvaluationEvidenceBatch.batch_key.like("02:%")
                )
            )
            assert stored.id == receipt_id and stored.payload_sha256 == receipt_digest

"""Compact task contracts must preserve authority, canonical retries and audit state."""

import asyncio
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager
from claimiq.evaluation.reimbursement.assessment import ResponseBinding
from claimiq.evaluation.reimbursement.durable_contracts import (
    RECEIPT_LIMIT,
    WORKFLOW_NAME,
    size,
)
from claimiq.evaluation.reimbursement.host import CompactResponse, bind_response
from claimiq.evaluation.reimbursement.projections import schema_page
from claimiq.evaluation.types import EvaluationStatus, TaskStatus
from claimiq.models.evaluation import EvaluationEvidenceBatch, ReasoningTask
from claimiq.services.common import DomainError
from jsonschema import Draft202012Validator
from sqlalchemy import func, select

from test_mcp import client, error, ok, start_quick
from test_reimbursement_workflow import assessment, pending, quick, scenario_answer


def compact(full):
    return {
        "user_confirmed": full["user_confirmed"],
        "data": {
            key: value
            for key, value in full["response"]["data"].items()
            if key not in ResponseBinding.model_fields
        },
        "follow_up": full["response"]["follow_up"],
    }


def combine(records):
    root = next(row["root"] for row in records if "root" in row)
    root["$defs"] = {
        row["definition"]: row["value"] for row in records if "definition" in row
    }
    Draft202012Validator.check_schema(root)
    return Draft202012Validator(root)


async def schema(conn, section, **guard):
    offset = 0
    records = []
    while offset is not None:
        value = await ok(
            conn, "get_pending_task", section=section, offset=offset, limit=100, **guard
        )
        page = value.get("task", value)
        records.extend(page["items"])
        offset = page["next_offset"]
    return combine(records)


@pytest.mark.parametrize(
    "task_type", ["clarify_assessment", "reconcile_claim", "assess_policy"]
)
def test_compact_schema_does_not_advertise_server_owned_fields(task_type):
    page = schema_page("decision_schema", 0, 100, task_type)
    first = page["items"][0]["root"]
    assert not set(first["properties"]) & ResponseBinding.model_fields.keys()
    assert first["additionalProperties"] is False
    # A consumer must not be able to mutate the cached schema source.
    first["properties"].clear()
    assert schema_page("decision_schema", 0, 100, task_type)["items"][0]["root"][
        "properties"
    ]


def test_compact_mcp_lifecycle_schema_and_legacy_retry(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            await ok(conn, "initialize_workspace")
            request = quick(2)
            request["request"]["invoices"][0]["line_basis"] = "UNKNOWN"
            request["request"]["evidence"][0]["text"] += (
                " Both lines are gross charges."
            )
            args = {
                "workflow": WORKFLOW_NAME,
                "reimbursement": request["request"],
                "operation_key": "compact-regression",
            }
            start_schema = await schema(conn, "reimbursement_start_schema")
            start_schema.validate(args)
            assert not start_schema.is_valid(
                {"workflow": WORKFLOW_NAME, "request": request["request"]}
            )
            run = await ok(conn, "start_evaluation", **args)
            eid = run["evaluation"]["id"]

            async def decision():
                return (
                    await ok(
                        conn,
                        "get_pending_task",
                        evaluation_id=eid,
                        section="decision_task",
                    )
                )["task"]

            async def legacy():
                return (await ok(conn, "get_pending_task", evaluation_id=eid))["task"]

            async def guarded(task, section="decision_schema"):
                return await schema(
                    conn, section, evaluation_id=eid, task_id=task["request"]["task_id"]
                )

            def submission(task, data, **kwargs):
                return {
                    "evaluation_id": eid,
                    "task_id": task["request"]["task_id"],
                    "compact_response": {"data": data, **kwargs},
                }

            task = await decision()
            assert task["request"]["task_type"] == "reconcile_claim"
            assert "interrupt_id" not in task and "request_digest" not in task
            assert not set(task["request"]) & {
                "assessment_id",
                "inputs_digest",
                "claim_digest",
            }
            data = {
                "decisions": [
                    {
                        "kind": "INVOICE_BASIS",
                        "target": "bill",
                        "evidence": ["invoice"],
                        "line_basis": "GROSS",
                        "line_coverage": "COMPLETE",
                        "aggregate_basis": "GROSS",
                    }
                ]
            }
            reconciliation = await guarded(task)
            reconciliation.validate(data)
            # Pydantic discriminants are actually required, even with model defaults.
            missing = deepcopy(data)
            del missing["decisions"][0]["kind"]
            assert not reconciliation.is_valid(missing)
            result = await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **submission(task, missing),
                validate_only=True,
            )
            assert result["details"][0]["path"].startswith("compact_response.data")
            assert await decision() == task
            receipt = await ok(
                conn,
                "submit_task_response",
                **submission(task, data),
                validate_only=True,
            )
            assert receipt["validation"] == "validated_no_changes"
            assert await decision() == task
            await ok(conn, "submit_task_response", **submission(task, data))
            await error(
                conn,
                "get_pending_task",
                "domain_conflict",
                evaluation_id=eid,
                task_id=task["request"]["task_id"],
                section="decision_schema",
                offset=1,
            )
            task = await decision()
            assert task["kind"] == "USER_INPUT"
            full = scenario_answer(await legacy())
            answer = compact(full)
            (await guarded(task)).validate(answer["data"])
            no_consent = {**answer, "user_confirmed": False}
            parameters = {"evaluation_id": eid, "task_id": task["request"]["task_id"]}
            result = await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **parameters,
                compact_response=no_consent,
            )
            assert result["details"][0]["path"] == "compact_response.user_confirmed"
            await error(
                conn,
                "get_pending_task",
                "domain_invalid",
                **parameters,
                section="follow_up_schema",
            )
            # Neither a forged binding nor an answer for another run gets accepted.
            forged = deepcopy(answer)
            forged["data"]["request_digest"] = "0" * 64
            result = await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **parameters,
                compact_response=forged,
            )
            assert result["details"][0]["category"] == "server_binding_field"
            await error(
                conn,
                "submit_task_response",
                "not_found",
                evaluation_id=eid,
                task_id=str(uuid4()),
                compact_response=answer,
            )
            assert await decision() == task
            await ok(
                conn, "submit_task_response", **parameters, compact_response=answer
            )
            # The full and compact paths normalize to the exact same accepted digest.
            await ok(
                conn, "submit_task_response", **parameters, reimbursement_response=full
            )
            conflict = deepcopy(answer)
            conflict["data"]["answers"][0]["condition"] = "A different scenario."
            await error(
                conn,
                "submit_task_response",
                "domain_conflict",
                **parameters,
                compact_response=conflict,
                validate_only=True,
            )
            task = await decision()
            assert task["request"]["task_type"] == "assess_policy"
            account = await ok(
                conn, "get_pending_task", evaluation_id=eid, section="accounting"
            )
            assert (
                task["default_accounting_id"]
                == account["task"]["default_accounting_id"]
            )
            full = assessment(
                await legacy(),
                task["default_accounting_id"],
                claim_ref="invoice",
                policy_ref="terms",
            )
            answer = compact(full)
            policy_schema = await guarded(task)
            policy_schema.validate(answer["data"])
            (await guarded(task, "follow_up_schema")).validate([])
            parameters = {"evaluation_id": eid, "task_id": task["request"]["task_id"]}
            # Same semantic validation applies to compact submissions and preflight.
            wrong = deepcopy(answer)
            wrong["data"]["findings"][0]["evidence"] = ["invoice"]
            result = await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **parameters,
                compact_response=wrong,
                validate_only=True,
            )
            assert result["details"][0]["path"].startswith("compact_response.data")
            await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **parameters,
                compact_response={**answer, "user_confirmed": True},
            )
            assert await decision() == task
            # Explicit user approval cannot be synthesized by the compact binder.
            validated = await ok(
                conn,
                "submit_task_response",
                **parameters,
                compact_response=answer,
                validate_only=True,
            )
            assert validated["evaluation"]["status"] == "AWAITING_REASONING"
            completed = await ok(
                conn, "submit_task_response", **parameters, compact_response=answer
            )
            assert completed["evaluation"]["status"] == "COMPLETED"
            await ok(
                conn, "submit_task_response", **parameters, reimbursement_response=full
            )
            result = await ok(conn, "get_evaluation_result", evaluation_id=eid)
            assert result["result"]["outcome"] == "CONDITIONAL"
            await error(
                conn,
                "get_pending_task",
                "domain_conflict",
                **parameters,
                section="decision_schema",
            )
            demo = await start_quick(conn)
            legacy_task = (await ok(conn, "get_pending_task", evaluation_id=demo))[
                "task"
            ]
            await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                evaluation_id=demo,
                task_id=legacy_task["task_id"],
                compact_response={"data": {}},
            )

    asyncio.run(scenario())


def journal(app, eid):
    with app.database.session() as session:
        tasks = session.scalars(
            select(ReasoningTask)
            .where(ReasoningTask.evaluation_id == eid)
            .order_by(ReasoningTask.sequence_number)
        ).all()
        return (
            [
                (t.id, t.status, t.response_sha256, t.response_payload, t.accepted_at)
                for t in tasks
            ],
            session.scalar(
                select(func.count())
                .select_from(EvaluationEvidenceBatch)
                .where(EvaluationEvidenceBatch.evaluation_id == eid)
            ),
        )


def test_preflight_does_not_commit_or_recover_missing_checkpoint(tmp_path):
    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        task = pending(service, run)
        response = CompactResponse.model_validate(compact(scenario_answer(task)))
        tid = UUID(task["request"]["task_id"])
        before = journal(app, run.id)
        assert before[0][0][1] == TaskStatus.PENDING and before[0][0][2] is None
        assert service.submit_response(run.id, tid, response, validate_only=True) == run
        assert journal(app, run.id) == before
        # The advisory check reports recovery needed without changing run status.
        settings.checkpoint_path.unlink()
        with pytest.raises(DomainError) as exc:
            service.submit_response(run.id, tid, response, validate_only=True)
        assert exc.value.code == ErrorCode.EVALUATION_RECOVERY_REQUIRED
        assert service.get_status(run.id).status == EvaluationStatus.AWAITING_USER_INPUT
        assert journal(app, run.id) == before
        assert not settings.checkpoint_path.exists()


def test_compact_managed_follow_up_preflight_is_advisory(tmp_path):
    from test_reimbursement import _bill, _policy_entities

    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        _, claim, _, _, _, _, _ = _policy_entities(app, tmp_path)
        _bill(app, tmp_path, claim)
        service = app.services.evaluations
        run = service.start(
            {
                "workflow": WORKFLOW_NAME,
                "request": {"mode": "MANAGED", "claim_id": str(claim.id)},
            }
        )
        task = pending(service, run)
        tid = UUID(task["request"]["task_id"])
        policy = next(row for row in task["evidence"] if row["kind"] == "POLICY")
        scope = task["request"]["selected_scopes"][0]
        action = {
            "action": "replay",
            "request": {
                "scope": scope,
                "evidence_ref": policy["record"]["evidence_ref"],
            },
        }
        valid = CompactResponse(data={}, follow_up=(action,))
        before = journal(app, run.id)
        invalid = deepcopy(action)
        invalid["request"]["evidence_ref"] = "forged"
        with pytest.raises(DomainError):
            service.submit_response(
                run.id,
                tid,
                CompactResponse(data={}, follow_up=(invalid,)),
                validate_only=True,
            )
        invalid = deepcopy(action)
        invalid["request"]["scope"]["manifest_id"] = str(uuid4())
        with pytest.raises(DomainError):
            service.submit_response(
                run.id,
                tid,
                CompactResponse(data={}, follow_up=(invalid,)),
                validate_only=True,
            )
        assert journal(app, run.id) == before
        assert service.submit_response(run.id, tid, valid, validate_only=True) == run
        assert journal(app, run.id) == before
        result = service.submit_response(run.id, tid, valid)
        assert result.status == EvaluationStatus.AWAITING_REASONING
        after = journal(app, run.id)
        assert after[1] > before[1]
        assert after[0][0][1] == TaskStatus.APPLIED
        # A previous answer cannot be changed or applied again to the new task.
        assert service.submit_response(run.id, tid, valid, validate_only=True) == result
        assert journal(app, run.id) == after
        assert service.submit_response(run.id, tid, valid) == result
        assert journal(app, run.id) == after


def test_preflight_does_not_drive_already_accepted_response(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        task = pending(service, run)
        tid = UUID(task["request"]["task_id"])
        answer = CompactResponse.model_validate(compact(scenario_answer(task)))

        def interrupted(_evaluation_id, *_operation_proofs):
            raise RuntimeError("Synthetic interruption after acceptance.")

        with monkeypatch.context() as fault:
            fault.setattr(service, "_drive", interrupted)
            with pytest.raises(DomainError) as exc:
                service.submit_response(run.id, tid, answer)
            assert exc.value.code == ErrorCode.EVALUATION_EXECUTION_ERROR
            before = journal(app, run.id)
            assert before[0][0][1] == TaskStatus.RESPONSE_ACCEPTED
            # Preflight of the identical accepted answer must never try to drive it.
            service.submit_response(run.id, tid, answer, validate_only=True)
            assert journal(app, run.id) == before
        resumed = service.submit_response(run.id, tid, answer)
        assert resumed.status == EvaluationStatus.AWAITING_REASONING
        assert journal(app, run.id)[0][0][1] == TaskStatus.APPLIED


def test_compact_expansion_cannot_exceed_bound_response_budget(tmp_path):
    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        envelope = service.get_pending_task(run.id)
        tid = envelope.request.task_id
        answer = CompactResponse(
            data={"padding": "x" * (RECEIPT_LIMIT - 250)}, user_confirmed=True
        )
        args = {
            "evaluation_id": str(run.id),
            "task_id": str(tid),
            "compact_response": answer.model_dump(mode="json"),
        }
        # The MCP argument fits, but the server-expanded durable envelope does not.
        assert size(args) < RECEIPT_LIMIT
        before = journal(app, run.id)
        with pytest.raises(DomainError) as exc:
            bind_response(envelope, answer)
        assert exc.value.code == ErrorCode.EVALUATION_ARTIFACT_LIMIT
        with pytest.raises(DomainError) as exc:
            service.submit_response(run.id, tid, answer)
        assert exc.value.code == ErrorCode.EVALUATION_ARTIFACT_LIMIT
        assert journal(app, run.id) == before


def test_pending_projection_single_journal_replay(tmp_path, monkeypatch):
    from claimiq.evaluation.reimbursement import progression
    from claimiq.services import evaluation

    settings = Settings(data_dir=tmp_path / "synthetic")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        service = app.services.evaluations
        run = service.start(quick())
        calls = {"load": 0, "replay": 0}
        load, replay = evaluation._load, progression.replay

        def counted_load(*args, **kwargs):
            calls["load"] += 1
            return load(*args, **kwargs)

        def counted_replay(*args, **kwargs):
            calls["replay"] += 1
            return replay(*args, **kwargs)

        monkeypatch.setattr(evaluation, "_load", counted_load)
        monkeypatch.setattr(progression, "replay", counted_replay)
        status, task = service.read_pending(
            run.id, projection=("decision_task", 0, 20, None)
        )
        assert status == run and task["kind"] == "USER_INPUT"
        assert calls == {"load": 1, "replay": 1}

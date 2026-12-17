"""Run against an installed ClaimIQ package from outside its source checkout."""

import json
import os
import sqlite3
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import claimiq
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.evaluation.reimbursement.applicability import AccountingSelection
from claimiq.evaluation.reimbursement.durable_contracts import WORKFLOW_NAME, size
from claimiq.services.contracts import MovementInput


class Wire:
    def __init__(self, process, reader, measurements):
        self.process = process
        self.reader = reader
        self.measurements = measurements
        self.sequence = 0

    def send(self, data):
        self.process.stdin.write(json.dumps(data).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def rpc(self, method, params=None):
        self.sequence += 1
        self.send(
            {
                "jsonrpc": "2.0",
                "id": self.sequence,
                "method": method,
                "params": params or {},
            }
        )
        line = self.reader.submit(self.process.stdout.readline).result(timeout=90)
        if not line:
            raise AssertionError(self.process.stderr.read().decode("utf-8", "replace"))
        body = json.loads(line)
        assert (body["jsonrpc"], body["id"]) == ("2.0", self.sequence)
        assert "error" not in body, body.get("error")
        return body["result"], len(line.rstrip(b"\r\n"))

    def call(self, name, **arguments):
        started = perf_counter()
        result, byte_count = self.rpc(
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        assert not result.get("isError"), (name, result.get("structuredContent"))
        payload = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == payload
        self.measurements[name].append(
            (round((perf_counter() - started) * 1000, 2), size(payload), byte_count)
        )
        return payload


@contextmanager
def server(root, measurements):
    environment = {
        **os.environ,
        "CLAIMIQ_DATA_DIR": str(root),
        "CLAIMIQ_MCP_DEMO": "1",
    }
    root.mkdir(parents=True, exist_ok=True)
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [sys.executable, "-I", "-m", "claimiq.mcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        ) as process,
    ):
        try:
            wire = Wire(process, reader, measurements)
            result, _ = wire.rpc(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "installed-reimbursement", "version": "1"},
                },
            )
            assert result["serverInfo"]["name"] == "ClaimIQ"
            wire.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            yield wire
            process.stdin.close()
            assert process.wait(timeout=30) == 0
            assert process.stdout.read() == process.stderr.read() == b""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)


def submit(wire, evaluation, task, answer):
    return wire.call(
        "submit_task_response",
        evaluation_id=evaluation,
        task_id=task["request"]["task_id"],
        reimbursement_response=answer,
    )


def demo(wire):
    run = wire.call(
        "start_evaluation",
        request={
            "mode": "QUICK",
            "currency_code": "INR",
            "evidence": [{"id": "limit", "text": "Limit INR 100.00."}],
        },
    )
    assert run["evaluation"]["workflow_type"] == "clause_demo"
    evaluation = run["evaluation"]["id"]
    for _ in range(2):
        task = wire.call("get_pending_task", evaluation_id=evaluation)["task"]
        wire.call(
            "submit_task_response",
            evaluation_id=evaluation,
            task_id=task["task_id"],
            response={
                "task_type": task["task_type"],
                "task_version": 1,
                "outcome": "UNKNOWN",
            },
        )
    result = wire.call("get_evaluation_result", evaluation_id=evaluation)
    assert result["result"] and result["purpose"] == "workflow_demonstration"


def main():
    installed = Path(claimiq.__file__).resolve()
    source = Path(__file__).resolve().parents[1]
    assert installed.is_relative_to(Path(sys.prefix).resolve())
    assert not installed.is_relative_to(source)
    assert not Path.cwd().is_relative_to(source)
    sys.path.append(str(Path(__file__).resolve().parent))
    from test_reimbursement import _attest_history, _bill, _policy_entities
    from test_reimbursement_workflow import assessment, quick, scenario_answer

    measurements = defaultdict(list)
    with TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        settings = Settings(data_dir=scratch / "workspace")
        with server(settings.data_dir, measurements) as wire:
            catalogue, catalogue_wire_bytes = wire.rpc("tools/list")
            assert len(catalogue["tools"]) == 48
            assert size(catalogue) <= 134891
            assert wire.call("initialize_workspace")["current_revision"] == (
                "0010_coverage_history"
            )
            demo(wire)
            schema = wire.call("get_pending_task", section="start_schema", limit=1)
            assert schema["contract_version"] == 1 and schema["next_offset"] == 1
            request = quick(300)
            run = wire.call(
                "start_evaluation",
                workflow=WORKFLOW_NAME,
                reimbursement=request["request"],
                operation_key="quick-300",
            )
            quick_id = run["evaluation"]["id"]
            task = wire.call("get_pending_task", evaluation_id=quick_id)["task"]
            assert task["kind"] == "USER_INPUT"
            answer = scenario_answer(task)
            assert (
                submit(wire, quick_id, task, answer)["next_step"] == "get_pending_task"
            )
            assert submit(wire, quick_id, task, answer)["evaluation"]["id"] == quick_id
        with create_application(settings) as app:
            svc = app.services
            _, claim, policy, pool, _, _, _ = _policy_entities(
                app, scratch, complete=True
            )
            _, _, raw = _bill(app, scratch, claim, complete=True)
            svc.coverage.record(
                pool.id,
                MovementInput(
                    transaction_type="UTILIZATION",
                    amount_minor=-96_500,
                    effective_date="2026-06-30",
                    source_type="USER_REPORTED",
                ),
            )
            _attest_history(svc, pool.id, date(2026, 12, 31))
        with server(settings.data_dir, measurements) as wire:
            run = wire.call("resume_evaluation", evaluation_id=quick_id)
            assert run["evaluation"]["status"] == "AWAITING_REASONING"
            task = wire.call("get_pending_task", evaluation_id=quick_id)["task"]
            balance = wire.call(
                "get_pending_task", evaluation_id=quick_id, section="accounting"
            )["task"]["default_accounting_id"]
            result = assessment(
                task,
                balance,
                claim_ref="invoice",
                policy_ref="terms",
                many=True,
                duplicate=True,
            )
            assert (
                submit(wire, quick_id, task, result)["next_step"]
                == "get_evaluation_result"
            )
            summary = wire.call("get_evaluation_result", evaluation_id=quick_id)[
                "result"
            ]
            assert (
                summary["outcome"] == "CONDITIONAL" and summary["expense_count"] == 300
            )
            assert summary["scenario_amounts"][0]["amount"]["amount_minor"] == 3500
            cursor, count = None, 0
            while True:
                reply = wire.call(
                    "get_evaluation_result",
                    evaluation_id=quick_id,
                    section="allocations",
                    limit=100,
                    cursor=cursor,
                )
                assert size(reply) <= 32 * 1024
                page = reply["result"]
                count += len(page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            assert count == 900
            managed = wire.call(
                "start_evaluation",
                workflow=WORKFLOW_NAME,
                reimbursement={
                    "mode": "MANAGED",
                    "claim_id": str(claim.id),
                    "raw_locations": [raw.model_dump(mode="json")],
                },
            )["evaluation"]["id"]
            task = wire.call(
                "get_pending_task", evaluation_id=managed, section="decision_task"
            )["task"]
            assert not any(
                row["kind"] == "RAW" and row["text"] == "Synthetic member"
                for row in task["evidence"]
            )
            refs = {row["kind"]: row["id"] for row in task["evidence"]}
            selection = AccountingSelection(
                cutoff="2026-07-01",
                version_id=policy.version.id,
                evidence=(refs["POLICY"],),
            ).model_dump(mode="json")
            scope = task["request"]["selected_scopes"][0]
            preview = wire.call(
                "get_pending_task",
                evaluation_id=managed,
                task_id=task["request"]["task_id"],
                section="accounting",
                accounting_preview={
                    "task_id": task["request"]["task_id"],
                    "scope": scope,
                    "selection": selection,
                },
            )["task"]
            payload = assessment(
                task,
                preview["observation"]["id"],
                claim_ref=refs["STRUCTURED"],
                policy_ref=refs["POLICY"],
                accounting=preview["selection"],
                scope=scope,
                compact=True,
            )
            payload["data"]["findings"].append(
                {
                    "id": "room-type",
                    "subject": "CLASSIFICATION",
                    "status": "ESTABLISHED",
                    "targets": [task["request"]["expense_group"]],
                    "evidence": [refs["STRUCTURED"]],
                    "conclusion": "The extracted bill describes a room charge.",
                    "category": "ROOM_AND_BOARD",
                }
            )
            parameters = {
                "evaluation_id": managed,
                "task_id": task["request"]["task_id"],
                "compact_response": payload,
            }
            checked = wire.call(
                "submit_task_response", **parameters, validate_only=True
            )
            assert checked["validation"] == "validated_no_changes"
            assert checked["evaluation"]["status"] == "AWAITING_REASONING"
            wire.call("submit_task_response", **parameters)
            summary = wire.call("get_evaluation_result", evaluation_id=managed)[
                "result"
            ]
            assert summary["outcome"] == "DETERMINATE", summary
            assert summary["established_amount"]["amount_minor"] == 3500
            (expense,) = wire.call(
                "get_evaluation_result",
                evaluation_id=managed,
                section="expenses",
            )["result"]["items"]
            assert expense["category"] == "ROOM_AND_BOARD"
            details = wire.call(
                "get_evaluation_result", evaluation_id=managed, section="audit"
            )
            assert details["result"]["historical_source_replay"] == "VERIFIED"
        with closing(sqlite3.connect(settings.database_path)) as db:
            assert db.execute(
                "SELECT count(*) FROM coverage_transactions"
            ).fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM claim_settlements").fetchone() == (
                0,
            )
            receipt_sizes = [
                size(json.loads(payload))
                for (payload,) in db.execute(
                    "SELECT payload FROM evaluation_evidence_batches ORDER BY batch_key"
                )
            ]
            audit_sizes = {
                mode: size(json.loads(payload)["audit"])
                for mode, payload in db.execute(
                    "SELECT mode, result_payload FROM evaluation_runs "
                    "WHERE workflow_type = 'hospitalization_reimbursement'"
                )
            }
            snapshot_sizes = {
                mode: size(json.loads(payload))
                for mode, payload in db.execute(
                    "SELECT evaluation_runs.mode, evaluation_snapshots.payload "
                    "FROM evaluation_snapshots JOIN evaluation_runs "
                    "ON evaluation_runs.id = evaluation_snapshots.evaluation_id "
                    "WHERE evaluation_runs.workflow_type = ?",
                    ("hospitalization_reimbursement",),
                )
            }
    print(
        json.dumps(
            {
                "tools": len(catalogue["tools"]),
                "discovery_structured_bytes": size(catalogue),
                "discovery_wire_bytes": catalogue_wire_bytes,
                "receipt_bytes": receipt_sizes,
                "audit_bytes": audit_sizes,
                "snapshot_bytes": snapshot_sizes,
                "sqlite": sqlite3.sqlite_version,
                "round_trips": {
                    name: {
                        "count": len(rows),
                        "median_ms": median(row[0] for row in rows),
                        "max_ms": max(row[0] for row in rows),
                        "max_structured_bytes": max(row[1] for row in rows),
                        "max_wire_bytes": max(row[2] for row in rows),
                    }
                    for name, rows in measurements.items()
                },
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()

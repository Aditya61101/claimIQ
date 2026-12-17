"""Compare legacy and compact host traffic on the same synthetic QUICK workload."""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from installed_reimbursement_mcp_smoke import server  # noqa: E402
from test_reimbursement_workflow import assessment, quick, scenario_answer  # noqa: E402


def workload(root, *, compact, cold, lines):
    measurements = defaultdict(list)
    with server(root, measurements) as wire:
        wire.call("initialize_workspace")
        counts = defaultdict(int)
        total_ms = 0.0

        def call(name, **args):
            nonlocal total_ms
            payload = wire.call(name, **args)
            ms, structured, response = measurements[name][-1]
            request = len(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": wire.sequence,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    }
                ).encode("utf-8")
            )
            counts["calls"] += 1
            counts["request_bytes"] += request
            counts["structured_response_bytes"] += structured
            counts["response_wire_bytes"] += response
            total_ms += ms
            if name == "get_pending_task":
                counts["pending_reads"] += 1
                if args.get("section", "").endswith("_schema"):
                    counts["schema_reads"] += 1
                    counts["schema_wire_bytes"] += request + response
            return payload

        def pages(section, **args):
            offset = 0
            while offset is not None:
                reply = call(
                    "get_pending_task",
                    section=section,
                    offset=offset,
                    limit=100,
                    **args,
                )
                offset = reply.get("task", reply)["next_offset"]

        if cold:
            pages("reimbursement_start_schema" if compact else "start_schema")
        request = quick(lines)
        run = call(
            "start_evaluation",
            workflow=request["workflow"],
            reimbursement=request["request"],
            operation_key="traffic",
        )
        eid = run["evaluation"]["id"]

        def read():
            task = call(
                "get_pending_task",
                evaluation_id=eid,
                section="decision_task" if compact else "task",
            )["task"]
            if cold:
                guard = {"task_id": task["request"]["task_id"]} if compact else {}
                pages(
                    "decision_schema" if compact else "response_schema",
                    evaluation_id=eid,
                    **guard,
                )
            return task

        def submit(task, answer):
            field = "compact_response" if compact else "reimbursement_response"
            return call(
                "submit_task_response",
                evaluation_id=eid,
                task_id=task["request"]["task_id"],
                **{field: answer},
            )

        user = read()
        assert user["kind"] == "USER_INPUT"
        submit(user, scenario_answer(user, compact=compact))
        policy = read()
        if compact:
            balance = policy["default_accounting_id"]
        else:
            balance = call("get_pending_task", evaluation_id=eid, section="accounting")[
                "task"
            ]["default_accounting_id"]
        completed = submit(
            policy,
            assessment(
                policy,
                balance,
                claim_ref="invoice",
                policy_ref="terms",
                many=True,
                duplicate=True,
                compact=compact,
            ),
        )
        assert completed["evaluation"]["status"] == "COMPLETED"
        result = call("get_evaluation_result", evaluation_id=eid)["result"]
        assert result["outcome"] == "CONDITIONAL"
        assert result["expense_count"] == lines
        assert result["scenario_amounts"][0]["amount"]["amount_minor"] == 3500
        counts["wire_bytes"] = counts["request_bytes"] + counts["response_wire_bytes"]
        return dict(counts) | {"tool_ms": round(total_ms, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lines", type=int, default=300)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--legacy-only", action="store_true")
    args = parser.parse_args()
    results = {}
    with TemporaryDirectory() as scratch:
        for cold in (True, False):
            for compact in (False, True):
                if args.legacy_only and compact:
                    continue
                label = ("cold" if cold else "warm") + (
                    "_compact" if compact else "_legacy"
                )
                rows = [
                    workload(
                        Path(scratch) / f"{label}-{i}",
                        compact=compact,
                        cold=cold,
                        lines=args.lines,
                    )
                    for i in range(args.samples)
                ]
                results[label] = {
                    "median": {
                        key: median(row.get(key, 0) for row in rows) for key in rows[0]
                    },
                    "samples": rows,
                }
    print(json.dumps({"lines": args.lines, "results": results}, indent=2))


if __name__ == "__main__":
    main()

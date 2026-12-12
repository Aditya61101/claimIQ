"""Measure a two-scope installed stdio workload on a fresh synthetic database."""

import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import claimiq
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.evaluation.reimbursement.artifacts import PROOF_BYTES, PROOF_LIMIT
from claimiq.evaluation.reimbursement.contracts import ManagedInput
from claimiq.evaluation.reimbursement.durable_contracts import size
from claimiq.services.common import DomainError
from pydantic import ValidationError

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
from prepare import setup_managed  # noqa: E402
from reference.cases import bill, case  # noqa: E402
from verify import domain_state, journal, run_case  # noqa: E402

from installed_reimbursement_mcp_smoke import Wire  # noqa: E402


@contextmanager
def measure(root, log):
    measurements = defaultdict(list)
    environment = {**os.environ, "CLAIMIQ_DATA_DIR": str(root), "CLAIMIQ_MCP_DEMO": "1"}
    root.mkdir(parents=True, exist_ok=True)
    started = perf_counter()
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [sys.executable, "-I", str(HERE / "measure_server.py"), str(log)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        ) as process,
    ):
        try:
            wire = Wire(process, reader, measurements)
            wire.rpc(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "phase6e-controlled", "version": "1"},
                },
            )
            wire.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            yield wire, round((perf_counter() - started) * 1000, 2)
            process.stdin.close()
            assert process.wait(timeout=30) == 0
            assert process.stdout.read() == process.stderr.read() == b""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)


def workload(count, *, key):
    lines = [
        (f"R{i:04}", f"Ward service series {i % 11 + 1}", 36 + i % 17)
        for i in range(count)
    ]
    return case(
        key,
        "MANAGED",
        "installed capacity",
        [
            bill(f"ward-{n // 150 + 1}", *lines[n : n + 150])
            for n in range(0, count, 150)
        ],
        "Whole-stay hospitalization grant uses the policy on admission. Apply an "
        "inpatient "
        "INR 11250 aggregate sublimit, then INR 287 deductible, then 17% patient "
        "co-payment, "
        "then discharge-day available coverage.",
        transition="endorsement",
        balance=3800,
        operations=[
            ("stay-limit", "MONEY_LIMIT", "*", 11250),
            ("deductible", "DEDUCTIBLE", "*", 287),
            ("share", "COPAY", "*", 17),
        ],
        order=[("stay-limit", "deductible"), ("deductible", "share")],
    )


def stamp(wire, settings, spec, prepared, suffix, *, detail):
    before = {name: len(rows) for name, rows in wire.measurements.items()}
    first_seq = wire.sequence
    record = run_case(wire, spec, prepared, suffix=suffix, historical=False)
    core_calls = wire.sequence - first_seq
    assessment_ms = sum(
        row[0]
        for name, rows in wire.measurements.items()
        for row in rows[before.get(name, 0) :]
    )
    observation = journal(settings, record["id"])
    audit = observation["audit"]
    pages = []
    next_cursor = None
    if detail and audit:
        again = wire.call("get_evaluation_result", evaluation_id=record["id"])["result"]
        assert again == record["result"]
        for _ in range(2):
            reply = wire.call(
                "get_evaluation_result",
                evaluation_id=record["id"],
                section="allocations",
                cursor=next_cursor,
                limit=100,
            )["result"]
            pages.append(len(reply["items"]))
            next_cursor = reply["next_cursor"]
            if next_cursor is None:
                break
    profile = {}
    if audit:
        result = record["result"]
        assert result["outcome"] == "DETERMINATE", result
        assert result["established_amount"]["amount_minor"] == 380_000
        assert len(audit["claim"]["expenses"]) == sum(
            len(b["lines"]) for b in spec["bills"]
        )
        assert len(audit["calculations"][0]["trace"]["steps"]) == 4
        profile["audit_bytes"] = size(audit)
    profile.update(
        status=record["status"],
        budget_diagnostic=record["budget_diagnostic"],
        assessment_tool_ms=round(assessment_ms, 2),
        tool_round_trips_to_summary=core_calls,
        tools={
            name: rows[before.get(name, 0) :]
            for name, rows in wire.measurements.items()
        },
        tasks=record["tasks"],
        detail_page_items=pages,
        snapshot_bytes=observation["snapshot_bytes"],
        receipt_bytes=[size(row) for row in observation["receipts"]],
        first_sequence=first_seq,
        last_sequence=wire.sequence,
    )
    return profile


def summaries(observations):
    def stats(values):
        return {
            "samples": len(values),
            "median": round(median(values), 2),
            "p95": round(sorted(values)[math.ceil(len(values) * 0.95) - 1], 2),
            "max": round(max(values), 2),
        }

    categories = defaultdict(list)
    for run in observations:
        categories["assessment_tool_ms"].append(run["assessment_tool_ms"])
        names = []
        for tool_slice in run["server"]:
            section = tool_slice["section"]
            name = tool_slice["tool"]
            categories[name + (f".{section}" if section else "") + ".server_ms"].append(
                tool_slice["server_ms"]
            )
            for key, values in tool_slice["events"].items():
                if key not in {
                    "audit_candidate_bytes",
                    "proof_hit",
                    "proof_memory_bytes",
                }:
                    categories[f"{name}.{section or 'default'}.{key}.ms"].append(
                        sum(values)
                    )
            proof = tool_slice["events"].get("proof_hit")
            if proof is not None:
                categories["proof_memory_bytes"].extend(
                    tool_slice["events"]["proof_memory_bytes"]
                )
            names.append((name, section, proof))
        for tool, rows in run["tools"].items():
            sections = [
                (section, proof) for name, section, proof in names if name == tool
            ]
            assert len(sections) == len(rows)
            for row, (section, proof) in zip(rows, sections, strict=True):
                prefix = tool + (f".{section}" if section else "")
                if proof is not None:
                    cache = "hit" if proof == [1] else "miss"
                    categories[f"{prefix}.proof_{cache}.ms"].append(row[0])
                for name, value in zip(
                    ("ms", "structured_bytes", "wire_bytes"), row, strict=True
                ):
                    categories[f"{prefix}.{name}"].append(value)
    return {key: stats(values) for key, values in sorted(categories.items())}


def assign_profile(runs, log):
    rows = json.loads(log.read_text(encoding="utf-8"))
    i = 0
    for run in runs:
        count = run["last_sequence"] - run["first_sequence"]
        run["server"] = rows[i : i + count]
        assert len(run["server"]) == count
        i += count
    assert len(rows) == i


def snapshot_diagnostic(settings, prepared):
    """Inspect the local synthetic assembly failure behind a sanitized MCP error."""
    request = ManagedInput(claim_id=prepared.claim_id, manifests=prepared.scopes)
    with create_application(settings) as app:
        try:
            inputs = app.services.reimbursement.assemble_managed(request)
            return {"assembled_inputs_bytes": size(inputs.model_dump(mode="json"))}
        except (DomainError, ValidationError) as exc:
            cause = exc if isinstance(exc, ValidationError) else exc.__cause__
            if isinstance(cause, ValidationError):
                return {
                    "assembly_validation": cause.errors(
                        include_input=False,
                        include_context=False,
                        include_url=False,
                    )
                }
            return {"assembly_error": exc.code, "diagnostic": exc.args[0]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--warm", type=int, default=30)
    parser.add_argument("--cold", type=int, default=3)
    parser.add_argument(
        "--capacity", type=int, nargs="*", default=[450, 600, 800, 1000]
    )
    args = parser.parse_args()
    args.output = args.output.resolve()
    installed = Path(claimiq.__file__).resolve()
    assert not installed.is_relative_to(HERE.parents[2])
    with TemporaryDirectory(prefix="claimiq-6e-performance-") as temporary:
        root = Path(temporary)
        settings = Settings(data_dir=root / "workload")
        with measure(settings.data_dir, root / "initial.json") as (wire, _):
            wire.call("initialize_workspace")
        reference = workload(300, key="STDIO300")
        with create_application(settings) as app:
            prepared = (
                setup_managed(app, root / "inputs", reference, chunks=800)
                if args.cold or args.warm
                else None
            )
            capacity = []
            for n in args.capacity:
                spec = workload(n, key=f"CAPACITY{n}")
                capacity.append((n, spec, setup_managed(app, root / spec["key"], spec)))
        if prepared:
            assert prepared.documents <= 8 and len(prepared.scopes) == 2
            assert 1550 <= prepared.indexed_chunks <= 1650, prepared
            print(
                "Workload ready",
                prepared.documents,
                prepared.indexed_chunks,
                flush=True,
            )
        before = domain_state(settings)
        report = dict(
            runtime=sys.version.split()[0],
            sqlite=sqlite3.sqlite_version,
            indexed_chunks=prepared.indexed_chunks if prepared else None,
            documents=prepared.documents if prepared else None,
            scopes=len(prepared.scopes) if prepared else None,
            warm=[],
            cold=[],
            capacity=[],
            proof_limits={
                "max_entries": PROOF_LIMIT,
                "binary_payload_bytes": PROOF_LIMIT * PROOF_BYTES,
            },
        )
        for n in range(args.cold):
            log = root / f"cold-{n}.json"
            with measure(settings.data_dir, log) as (wire, launch_ms):
                run = stamp(
                    wire, settings, reference, prepared, f"-cold-{n}", detail=True
                )
                run["launch_ms"] = launch_ms
            assign_profile([run], log)
            report["cold"].append(run)
            print(f"Cold {n + 1}", run["status"], flush=True)
        log = root / "warm.json"
        with measure(settings.data_dir, log) as (wire, launch_ms):
            report["warm_process_launch_ms"] = launch_ms
            catalogue, frame_bytes = wire.rpc("tools/list")
            report["discovery"] = {
                "tools": len(catalogue["tools"]),
                "structured_bytes": size(catalogue),
                "wire_bytes": frame_bytes,
            }
            for n in range(args.warm):
                run = stamp(
                    wire, settings, reference, prepared, f"-warm-{n}", detail=True
                )
                report["warm"].append(run)
                print(f"Warm {n + 1}", run["status"], flush=True)
        assign_profile(report["warm"], log)
        for n, spec, fixture in capacity:
            log = root / f"capacity-{n}.json"
            try:
                with measure(settings.data_dir, log) as (wire, _):
                    run = stamp(
                        wire, settings, spec, fixture, "-capacity", detail=False
                    )
                assign_profile([run], log)
            except AssertionError as exc:
                run = {"fixture_or_execution_error": str(exc)}
                if (
                    exc.args
                    and isinstance(exc.args[0], tuple)
                    and exc.args[0][0] == "start_evaluation"
                ):
                    run.update(snapshot_diagnostic(settings, fixture))
            report["capacity"].append({"expenses": n, **run})
            print(
                f"Capacity {n}",
                run.get("status", run.get("fixture_or_execution_error")),
                flush=True,
            )
        report["domain_unchanged"] = before == domain_state(settings)
        report["summary"] = {
            key: summaries(report[key]) for key in ("cold", "warm") if report[key]
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

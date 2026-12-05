"""Run with a freshly installed wheel's Python from outside the source checkout."""

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

import claimiq

from mcp import Client, StdioServerParameters


def protocol_shutdown(executable: Path, workspace: str) -> None:
    """Check CLI stdout framing and exit after stdin closes."""
    env = {**os.environ, "CLAIMIQ_DATA_DIR": workspace, "CLAIMIQ_MCP_DEMO": "1"}
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [str(executable), "serve"],
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process,
    ):
        try:
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "installed-smoke", "version": "1"},
                },
            }
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            response = json.loads(
                reader.submit(process.stdout.readline).result(timeout=30)
            )
            assert response["id"] == 1 and response["jsonrpc"] == "2.0"
            assert response["result"]["serverInfo"]["name"] == "ClaimIQ"
            process.stdin.close()
            assert process.wait(timeout=30) == 0
            assert process.stdout.read() == process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)


async def main() -> None:
    installed = Path(claimiq.__file__).resolve()
    assert installed.is_relative_to(Path(sys.prefix).resolve())
    assert not installed.is_relative_to(Path(__file__).resolve().parents[1])
    assert files("claimiq.mcp").joinpath("contracts.py").is_file()
    assert (
        files("claimiq.migrations.versions")
        .joinpath("r0004_document_extractions.sql")
        .is_file()
    )
    assert files("claimiq.reference_data").joinpath("iso4217_2026_09_17.json").is_file()
    executable = Path(sys.executable).with_name(
        "claimiq.exe" if sys.platform == "win32" else "claimiq"
    )

    with TemporaryDirectory() as scratch:
        server = StdioServerParameters(
            command=str(executable),
            args=["serve"],
            env={"CLAIMIQ_DATA_DIR": scratch, "CLAIMIQ_MCP_DEMO": "1"},
        )
        async with Client(server, read_timeout_seconds=30) as client:
            catalogue = await client.list_tools()
            assert len(catalogue.tools) == 42

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.structured_content
                return result.structured_content

            status = await call("initialize_workspace")
            assert status["schema_status"] == "current"
            assert status["current_revision"] == "0004_document_extractions"
            assert (await call("get_currency", code="INR"))["minor_unit"] == 2
            staging = await call("prepare_document_inbox")
            inbox = Path(staging["inbox_path"])
            synthetic = "Synthetic Hospital\nInvoice SAMPLE-1: INR 500.00"
            payload = synthetic.encode()
            (inbox / "sample.txt").write_bytes(payload)
            managed = await call(
                "import_unassociated_document",
                category="claim",
                filename="sample.txt",
                sha256=sha256(payload).hexdigest(),
                document={
                    "display_name": "Synthetic bill",
                    "document_type": "HOSPITAL_BILL",
                },
            )
            (document,) = (await call("list_documents"))["items"]
            assert document["sha256"] == managed["sha256"]
            assert not document["associated"]
            opened = await call(
                "start_document_extraction", revision_id=document["revision_id"]
            )
            key = opened["extraction_id"]
            receipt = await call(
                "submit_extraction_raw",
                extraction_id=key,
                batch={
                    "units": [
                        {
                            "position": 1,
                            "key": "document",
                            "state": "EXTRACTED",
                            "segments": [{"text": synthetic}],
                        }
                    ]
                },
            )
            (unit,) = receipt["submitted"]
            assert "Invoice" not in repr(receipt)
            schema = await call("get_extraction_schema", document_type="HOSPITAL_BILL")
            assert set(schema["json_schema"]["required"]) >= {
                "document_type",
                "schema_version",
            }
            facts = await call(
                "submit_extraction_facts",
                extraction_id=key,
                facts={
                    "document_type": "HOSPITAL_BILL",
                    "schema_version": 1,
                    "patient_name": "Synthetic Patient",
                    "hospital_name": "Synthetic Hospital",
                    "currency_code": "INR",
                    "reported_billed_minor": 50_000,
                },
                evidence=[
                    {
                        "field_path": "/reported_billed_minor",
                        "quote": "INR 500.00",
                        "anchor": {
                            "unit_id": unit["unit_id"],
                            "segment_id": unit["segment_ids"][0],
                        },
                    }
                ],
            )
            assert facts["evidence_counts"]["MATCHED_HOST_CONTENT"] == 1
            closed = await call(
                "update_document_extraction", extraction_id=key, action="finalize"
            )
            assert closed["state"] == "FINALIZED" and closed["submitted_units"] == 1

            policy_bytes = b"Synthetic schedule SAMPLE-P1. Shared sum INR 200000.00."
            (inbox / "schedule.txt").write_bytes(policy_bytes)
            schedule = await call(
                "import_unassociated_document",
                filename="schedule.txt",
                sha256=sha256(policy_bytes).hexdigest(),
                category="policy",
                document={
                    "display_name": "Synthetic schedule",
                    "document_type": "POLICY_SCHEDULE",
                },
            )
            opened = await call(
                "start_document_extraction", revision_id=schedule["revision_id"]
            )
            policy_key = opened["extraction_id"]
            await call(
                "update_document_extraction", extraction_id=policy_key, action="local"
            )
            (unit,) = (
                await call("get_extraction_raw", extraction_id=policy_key, position=1)
            )["units"]
            assert unit["origin"] == "LOCAL"
            result = await call(
                "submit_extraction_facts",
                extraction_id=policy_key,
                facts={
                    "document_type": "POLICY_SCHEDULE",
                    "schema_version": 1,
                    "insurer_name": "Synthetic Insurer",
                    "policy_number": "SAMPLE-P1",
                    "policyholder_name": "Synthetic Holder",
                    "coverage_start_date": "2026-01-01",
                    "coverage_end_date_exclusive": "2027-01-01",
                    "currency_code": "INR",
                    "reported_sum_insured_minor": 20_000_000,
                },
                evidence=[
                    {
                        "field_path": "/reported_sum_insured_minor",
                        "quote": "INR 200000.00",
                        "anchor": {
                            "unit_id": unit["id"],
                            "segment_id": unit["segments"][0]["id"],
                        },
                    }
                ],
            )
            assert result["evidence_counts"]["MATCHED_LOCAL_TEXT"] == 1
            assert (
                await call(
                    "update_document_extraction",
                    extraction_id=policy_key,
                    action="finalize",
                )
            )["indexing_ready"]
            assert (await call("search_policies"))["items"] == []
            evaluation = (
                await call(
                    "start_evaluation",
                    request={
                        "mode": "QUICK",
                        "currency_code": "INR",
                        "evidence": [
                            {"id": "limit", "text": "The limit is INR 5000.00."},
                            {"id": "share", "text": "The copay is 10%."},
                        ],
                    },
                )
            )["evaluation"]
            for kind, interpretation in (
                (
                    "coverage_limit",
                    {
                        "limit": {"amount_minor": 500000, "currency_code": "INR"},
                        "citations": [{"evidence_id": "limit", "quote": "INR 5000.00"}],
                    },
                ),
                (
                    "cost_sharing",
                    {
                        "basis_points": 1000,
                        "citations": [{"evidence_id": "share", "quote": "10%"}],
                    },
                ),
            ):
                task = (await call("get_pending_task", evaluation_id=evaluation["id"]))[
                    "task"
                ]
                assert task["task_type"] == kind
                await call(
                    "submit_task_response",
                    evaluation_id=evaluation["id"],
                    task_id=task["task_id"],
                    response={
                        "task_type": kind,
                        "task_version": 1,
                        "outcome": "ESTABLISHED",
                        **interpretation,
                    },
                )
            finished = await call(
                "get_evaluation_result", evaluation_id=evaluation["id"]
            )
            assert finished["evaluation"]["status"] == "COMPLETED"
            assert (
                finished["result"]["coverage_limit"]["limit"]["amount_minor"] == 500000
            )
            assert finished["result"]["cost_sharing"]["basis_points"] == 1000
        await asyncio.to_thread(protocol_shutdown, executable, scratch)
        assert "application_stopped" in (Path(scratch) / "logs/claimiq.log").read_text()
    print(
        "Installed MCP extraction, QUICK demo, protocol stdout and shutdown "
        f"passed from {installed}"
    )


if __name__ == "__main__":
    asyncio.run(main())

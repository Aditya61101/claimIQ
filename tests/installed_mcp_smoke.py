"""Run with a freshly installed wheel's Python from outside the source checkout."""

import asyncio
import sys
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

import claimiq

from mcp import Client, StdioServerParameters


async def main() -> None:
    installed = Path(claimiq.__file__).resolve()
    assert installed.is_relative_to(Path(sys.prefix).resolve())
    assert not installed.is_relative_to(Path(__file__).resolve().parents[1])
    assert files("claimiq.mcp").joinpath("contracts.py").is_file()
    assert (
        files("claimiq.migrations.versions")
        .joinpath("r0003_evaluation_schema.sql")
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
            assert len(catalogue.tools) == 28

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.structured_content
                return result.structured_content

            status = await call("initialize_workspace")
            assert status["schema_status"] == "current"
            assert status["current_revision"] == "0003_evaluation_schema"
            assert (await call("get_currency", code="INR"))["minor_unit"] == 2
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
    print(f"Installed MCP entry point completed QUICK demonstration from {installed}")


if __name__ == "__main__":
    asyncio.run(main())

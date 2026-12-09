import asyncio
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import CoverageTransactionType, SourceType
from claimiq.evaluation.contracts import StartQuick
from claimiq.mcp.workspace import Workspace, designate_demo, isolated_workspace
from claimiq.services.contracts import MovementInput
from claimiq.storage.local import DocumentCategory, LocalStorage
from jsonschema import Draft202012Validator

from mcp import Client, StdioServerParameters


def client(root, *, demo=True, code=None, mode="auto"):
    return Client(
        StdioServerParameters(
            command=sys.executable,
            args=["-c", code] if code else ["-m", "claimiq.mcp.server"],
            env={"CLAIMIQ_DATA_DIR": str(root), "CLAIMIQ_MCP_DEMO": str(int(demo))},
        ),
        read_timeout_seconds=30,
        mode=mode,
    )


async def ok(connection, name, /, **arguments):
    result = await connection.call_tool(name, arguments)
    assert not result.is_error, result.structured_content
    assert json.loads(result.content[0].text) == result.structured_content
    return result.structured_content


async def error(connection, name, code, /, **arguments):
    result = await connection.call_tool(name, arguments)
    assert result.is_error
    assert json.loads(result.content[0].text) == result.structured_content
    data = result.structured_content["error"]
    assert data["code"] == code
    assert set(data) <= {
        "code",
        "message",
        "action",
        "evaluation_id",
        "details",
        "truncated",
    }
    return data


async def start_quick(connection, evidence=()):
    return (
        await ok(
            connection,
            "start_evaluation",
            request={
                "mode": "QUICK",
                "currency_code": "INR",
                "evidence": list(evidence),
            },
        )
    )["evaluation"]["id"]


async def task(connection, run):
    return (await ok(connection, "get_pending_task", evaluation_id=run))["task"]


def response(pending, **outcome):
    return {
        "evaluation_id": pending["evaluation_id"],
        "task_id": pending["task_id"],
        "response": {
            "task_type": pending["task_type"],
            "task_version": pending["task_version"],
            "outcome": "UNKNOWN",
            **outcome,
        },
    }


def test_mcp_discovery_schema_and_quick_demo(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            tools = {tool.name: tool for tool in (await conn.list_tools()).tools}
            assert set(tools) == set(
                """
                get_workspace_status initialize_workspace list_currencies get_currency
                search_people create_person search_policies get_policy
                get_policy_version
                register_policy create_coverage_pool create_policy_successor_draft
                configure_policy_draft
                publish_policy_version search_claims get_claim create_claim
                update_claim_facts associate_claim_period activate_claim import_document
                start_evaluation list_evaluations get_evaluation_status get_pending_task
                submit_task_response resume_evaluation get_evaluation_result
                cancel_evaluation
                prepare_document_inbox import_unassociated_document associate_document
                list_documents list_document_extractions get_document_extraction
                start_document_extraction update_document_extraction
                reprocess_document_extraction submit_extraction_raw get_extraction_raw
                get_extraction_schema submit_extraction_facts get_extraction_facts
                inspect_policy_retrieval prepare_policy_chunks manage_policy_index
                search_policy_evidence get_policy_evidence
            """.split()
            )
            for tool in tools.values():
                Draft202012Validator.check_schema(tool.input_schema)
                if tool.output_schema is None:
                    assert tool.name in {
                        "inspect_policy_retrieval",
                        "prepare_policy_chunks",
                        "manage_policy_index",
                        "search_policy_evidence",
                        "get_policy_evidence",
                    }
                    assert all(
                        branch["additionalProperties"] is False
                        for branch in tool.input_schema["oneOf"]
                    )
                else:
                    Draft202012Validator.check_schema(tool.output_schema)
                    assert tool.input_schema["additionalProperties"] is False
                assert tool.annotations.open_world_hint is False
            assert tools["get_pending_task"].annotations.read_only_hint
            assert not tools["start_evaluation"].annotations.idempotent_hint
            assert tools["submit_task_response"].annotations.idempotent_hint
            assert (await ok(conn, "get_workspace_status"))["schema_status"] == (
                "uninitialized"
            )
            await error(conn, "list_currencies", "incompatible_schema")
            initialized = await ok(conn, "initialize_workspace")
            assert initialized["schema_status"] == "current"
            assert await ok(conn, "initialize_workspace") == initialized
            currencies = await ok(conn, "list_currencies", page={"limit": 2})
            Draft202012Validator(tools["list_currencies"].output_schema).validate(
                currencies
            )
            assert len(currencies["items"]) == 2
            await error(conn, "list_currencies", "domain_invalid", page={"limit": 101})
            await error(conn, "get_workspace_status", "domain_invalid", extra="PRIVATE")

            run = await start_quick(
                conn,
                [
                    {"id": "limit", "text": "The example limit is INR 100.00."},
                    {"id": "share", "text": "The example copay is 12.5%."},
                ],
            )
            first = await task(conn, run)
            assert first["task_type"] == "coverage_limit"
            Draft202012Validator.check_schema(first["response_schema"])
            malformed = response(first, unsupported="not in schema")
            await error(conn, "submit_task_response", "domain_invalid", **malformed)
            body = response(
                first,
                outcome="ESTABLISHED",
                limit={
                    "amount_minor": 10000,
                    "currency_code": "INR",
                },
                citations=[{"evidence_id": "limit", "quote": "INR 100.00"}],
            )
            bad = {
                **body["response"],
                "citations": [
                    {
                        "evidence_id": "limit",
                        "quote": "fabricated",
                    }
                ],
            }
            await error(
                conn,
                "submit_task_response",
                "domain_invalid",
                **{
                    **body,
                    "response": bad,
                },
            )
            assert await task(conn, run) == first
            await ok(conn, "submit_task_response", **body)
            second = await task(conn, run)
            assert second["task_type"] == "cost_sharing"
            await ok(conn, "submit_task_response", **body)
            await error(
                conn, "submit_task_response", "domain_conflict", **response(first)
            )
            assert await task(conn, run) == second
            await ok(
                conn,
                "submit_task_response",
                **response(
                    second,
                    outcome="ESTABLISHED",
                    basis_points=1250,
                    citations=[{"evidence_id": "share", "quote": "12.5%"}],
                ),
            )
            result = await ok(conn, "get_evaluation_result", evaluation_id=run)
            assert result["result"]["coverage_limit"]["limit"]["amount_minor"] == 10000
            assert result["result"]["cost_sharing"]["basis_points"] == 1250
            assert result["purpose"] == "workflow_demonstration"

    asyncio.run(scenario())


def test_mcp_discovery_boundaries_and_sanitized_errors(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            tools = {tool.name: tool for tool in (await conn.list_tools()).tools}
            schema = tools["list_currencies"].input_schema
            limit = schema["$defs"]["Page"]["properties"]["limit"]
            assert (limit["minimum"], limit["maximum"], limit["default"]) == (
                1,
                100,
                50,
            )
            validator = Draft202012Validator(schema)
            await ok(conn, "initialize_workspace")
            assert len((await ok(conn, "list_currencies"))["items"]) == 50
            for value in (1, 100):
                validator.validate({"page": {"limit": value}})
                assert (
                    len(
                        (await ok(conn, "list_currencies", page={"limit": value}))[
                            "items"
                        ]
                    )
                    == value
                )
            assert not validator.is_valid({"page": {"limit": 200}})
            failure = await error(
                conn, "list_currencies", "domain_invalid", page={"limit": 200}
            )
            assert failure["details"] == [
                {
                    "path": "page.limit",
                    "category": "less_than_equal",
                    "expected": "Maximum: 100.",
                }
            ]
            valid = await ok(conn, "get_currency", code="INR")
            Draft202012Validator(tools["get_currency"].output_schema).validate(valid)
            assert valid["minor_unit"] == 2
            await error(conn, "get_currency", "not_found", code="ZZZ")

            private = "PRIVATE synthetic medical detail"
            tests = [
                ("list_evaluations", {"status": private}, "status", "enum"),
                ("get_claim", {}, "claim_id", "missing"),
                (
                    "create_claim",
                    {"claimed_amount_minor": -1},
                    "claimed_amount_minor",
                    "greater_than_equal",
                ),
                (
                    "create_claim",
                    {"claimed_amount_minor": private},
                    "claimed_amount_minor",
                    "int_type",
                ),
                (
                    "start_evaluation",
                    {
                        "request": {
                            "mode": "QUICK",
                            "currency_code": "INR",
                            "evidence": [{"id": "!", "text": private}],
                        }
                    },
                    "request.evidence[0].id",
                    "string_pattern_mismatch",
                ),
                (
                    "start_evaluation",
                    {"request": {"mode": private}},
                    "request",
                    "union_tag_invalid",
                ),
                (
                    "start_evaluation",
                    {"request": {"currency_code": "INR", "evidence": []}},
                    "request",
                    "union_tag_not_found",
                ),
                (
                    "list_currencies",
                    {"page": {private: private}},
                    "page",
                    "extra_forbidden",
                ),
            ]
            for tool, arguments, path, category in tests:
                assert not Draft202012Validator(tools[tool].input_schema).is_valid(
                    arguments
                )
                failure = await error(conn, tool, "domain_invalid", **arguments)
                assert any(
                    (item["path"], item["category"]) == (path, category)
                    for item in failure["details"]
                )
                assert private not in json.dumps(failure)

            oversized = {"mode": "QUICK", "currency_code": "INR", "evidence": [{}] * 12}
            failure = await error(
                conn, "start_evaluation", "domain_invalid", request=oversized
            )
            assert len(failure["details"]) == 6 and failure["truncated"]
            assert len(json.dumps(failure)) < 1500
            failure = await error(
                conn,
                "get_workspace_status",
                "domain_invalid",
                **{private * 500: private},
            )
            assert failure["details"][0]["path"] == "$"
            assert private not in json.dumps(failure)

            person = await ok(conn, "create_person", full_name="Synthetic person")
            invalid_date = await error(
                conn,
                "create_person",
                "domain_invalid",
                full_name="Synthetic person",
                date_of_birth="2020-01-01T00:00:00",
            )
            assert invalid_date["details"][0]["path"] == "date_of_birth"
            generated = await ok(conn, "create_claim", person_id=person["id"])
            assert generated["claim_reference"].startswith("CLM-")
            explicit = {"person_id": person["id"], "claim_reference": "USER-123"}
            assert (await ok(conn, "create_claim", **explicit))[
                "claim_reference"
            ] == "USER-123"
            await error(conn, "create_claim", "domain_conflict", **explicit)

    asyncio.run(scenario())


def test_mcp_workspace_gate_and_incompatible_schema(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "unmarked").touch()
    demo = tmp_path / "approved"

    async def scenario():
        async with client(existing) as conn:
            assert not (await ok(conn, "get_workspace_status"))["sharing_enabled"]
            await error(conn, "search_people", "configuration_error")
            await error(conn, "initialize_workspace", "configuration_error")
        assert set(existing.iterdir()) == {existing / "unmarked"}
        async with client(demo, mode="legacy") as conn:
            assert (await ok(conn, "get_workspace_status"))["sharing_enabled"]
        with closing(sqlite3.connect(demo / "database/claimiq.db")) as db, db:
            db.execute("CREATE TABLE unexpected (id INTEGER)")
        async with client(demo) as conn:
            assert (await ok(conn, "get_workspace_status"))[
                "schema_status"
            ] == "unversioned"
            await error(conn, "initialize_workspace", "incompatible_schema")
            await error(conn, "search_people", "incompatible_schema")
        async with client(demo, demo=False) as conn:
            assert not (await ok(conn, "get_workspace_status"))["sharing_enabled"]
        async with client(demo) as conn:
            assert (await ok(conn, "get_workspace_status"))["sharing_enabled"]
            (demo / ".claimiq-mcp-synthetic-v1").unlink()
            assert not (await ok(conn, "get_workspace_status"))["sharing_enabled"]
            await error(conn, "search_people", "configuration_error")

    asyncio.run(scenario())


@pytest.mark.parametrize("real_link", [False, True], ids=["metadata", "real-link"])
def test_mcp_workspace_rejects_database_hard_link(tmp_path, real_link):
    demo = tmp_path / "demo"
    other = tmp_path / "other"

    async def scenario():
        async with client(demo) as conn:
            await ok(conn, "initialize_workspace")
        database = Settings(data_dir=demo).database_path
        code = None
        if real_link:
            async with client(other) as conn:
                await ok(conn, "initialize_workspace")
                await ok(conn, "create_person", full_name="Private fixture")
            database.unlink()
            try:
                os.link(other / "database" / "claimiq.db", database)
            except PermissionError as exc:
                code = getattr(exc, "winerror", exc.errno)
                pytest.skip(f"Hard-link creation denied ({code})")
        else:
            code = f"""
from pathlib import Path
from types import SimpleNamespace
from claimiq.mcp.server import main

original = Path.lstat

def report_link_count(path):
    info = original(path)
    if path == Path({str(database)!r}):
        return SimpleNamespace(
            st_mode=info.st_mode, st_nlink=2,
            st_file_attributes=getattr(info, 'st_file_attributes', 0),
        )
    return info

Path.lstat = report_link_count
main()
"""
        async with client(demo, code=code) as conn:
            assert not (await ok(conn, "get_workspace_status"))["sharing_enabled"]
            await error(conn, "search_people", "configuration_error")

    asyncio.run(scenario())


def test_mcp_workspace_rejects_redirected_database_directory(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "demo")
    assert designate_demo(settings.data_dir)
    settings.database_dir.mkdir()
    original = Path.lstat

    def report_reparse_point(path):
        info = original(path)
        if path == settings.database_dir:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )
        return info

    monkeypatch.setattr(Path, "lstat", report_reparse_point)
    assert not isolated_workspace(settings)


def test_mcp_inbox_rejects_hard_link_metadata(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "demo")
    assert designate_demo(settings.data_dir)
    inbox = settings.data_dir / "inbox"
    inbox.mkdir()
    source = inbox / "source.txt"
    source.write_bytes(b"Synthetic fixture")
    original = Path.lstat

    def report_link_count(path):
        info = original(path)
        if path == source:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=2,
                st_file_attributes=getattr(info, "st_file_attributes", 0),
            )
        return info

    monkeypatch.setattr(Path, "lstat", report_link_count)
    with pytest.raises(StorageError) as error:
        Workspace(settings, True, None).import_source(source.name)
    assert error.value.code == ErrorCode.INVALID_SOURCE


@pytest.mark.parametrize("replaced", ["file", "inbox"])
def test_mcp_import_rechecks_authorized_file_and_inbox_identity(tmp_path, replaced):
    settings = Settings(data_dir=tmp_path / "demo")
    assert designate_demo(settings.data_dir)
    inbox = settings.data_dir / "inbox"
    inbox.mkdir()
    source = inbox / "source.txt"
    source.write_bytes(b"Selected")
    selected = Workspace(settings, True, None).import_source(source.name)
    if replaced == "file":
        source.rename(inbox / "old.txt")
        source.write_bytes(b"Replacement")
    else:
        moved = inbox.rename(settings.data_dir / "old-inbox")
        inbox.mkdir()
        (moved / source.name).rename(source)

    storage = LocalStorage(settings)
    storage.initialize()
    with pytest.raises(StorageError) as error:
        storage.import_file(selected, DocumentCategory.CLAIM)
    assert error.value.code == ErrorCode.INVALID_SOURCE
    assert list(settings.claim_documents_dir.iterdir()) == []


def test_mcp_managed_demo(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            await ok(conn, "initialize_workspace")
            person = await ok(conn, "create_person", full_name="Synthetic Person")
            people = await ok(conn, "search_people", query="Synthetic")
            assert people["items"] == [
                {"id": person["id"], "full_name": "Synthetic Person"}
            ]
            policy = await ok(
                conn,
                "register_policy",
                display_name="Sample",
                insurer_name="Demo Insurer",
                policyholder_id=person["id"],
                period={
                    "start_date": "2026-01-01",
                    "end_date_exclusive": "2027-01-01",
                    "currency_code": "INR",
                },
            )
            assert (await ok(conn, "search_policies", query="Sample"))["items"][0][
                "id"
            ] == policy["policy"]["id"]
            period_id, version_id = policy["period"]["id"], policy["version"]["id"]
            pool = await ok(
                conn, "create_coverage_pool", period_id=period_id, name="Family"
            )
            change = {
                "kind": "entitlement",
                "version_id": version_id,
                "pool_id": pool["id"],
                "amount_minor": 125_000,
                "currency_code": "INR",
            }
            await error(
                conn,
                "configure_policy_draft",
                "not_found",
                change={
                    **change,
                    "version_id": str(uuid4()),
                },
            )
            separate = await ok(
                conn,
                "register_policy",
                display_name="Other",
                insurer_name="Demo",
                period={
                    "start_date": "2026-01-01",
                    "end_date_exclusive": "2027-01-01",
                    "currency_code": "INR",
                },
            )
            separate_pool = await ok(
                conn,
                "create_coverage_pool",
                period_id=separate["period"]["id"],
                name="Unrelated pool",
            )
            await error(
                conn,
                "configure_policy_draft",
                "domain_invalid",
                change={
                    **change,
                    "pool_id": separate_pool["id"],
                },
            )
            await ok(conn, "configure_policy_draft", change=change)
            await ok(
                conn,
                "configure_policy_draft",
                change={
                    "kind": "member",
                    "version_id": version_id,
                    "member": {
                        "person_id": person["id"],
                        "coverage_pool_id": pool["id"],
                    },
                },
            )
            await ok(
                conn,
                "configure_policy_draft",
                change={**change, "amount_minor": 150_000},
            )
            assert (
                len(
                    (await ok(conn, "get_policy_version", version_id=version_id))[
                        "members"
                    ]
                )
                == 1
            )
            inbox = tmp_path / "inbox"
            inbox.mkdir()
            (inbox / "wording.txt").write_text("Synthetic wording", encoding="utf-8")
            doc = {
                "target": "policy_version",
                "target_id": version_id,
                "document": {
                    "display_name": "Example",
                    "document_type": "POLICY_WORDING",
                },
            }
            await error(
                conn,
                "import_document",
                "domain_invalid",
                filename="../private.txt",
                **doc,
            )
            await error(
                conn, "import_document", "invalid_source", filename="missing.txt", **doc
            )
            await error(
                conn, "import_document", "domain_invalid", filename="bad\0.txt", **doc
            )
            imported = await ok(conn, "import_document", filename="wording.txt", **doc)
            assert set(imported) == {
                "document_id",
                "revision_id",
                "revision_number",
                "file_size_bytes",
                "sha256",
            }
            await ok(conn, "publish_policy_version", version_id=version_id)
            await error(
                conn, "configure_policy_draft", "domain_conflict", change=change
            )

            claim = await ok(
                conn, "create_claim", claim_reference="SYN-01", person_id=person["id"]
            )
            claim_id = claim["id"]
            await error(conn, "activate_claim", "domain_invalid", claim_id=claim_id)
            await ok(
                conn,
                "update_claim_facts",
                claim_id=claim_id,
                facts={
                    "hospital_name": "Synthetic hospital",
                    "diagnosis": "Synthetic diagnosis",
                    "admission_date": "2026-04-01",
                    "discharge_date": "2026-04-02",
                    "claimed_amount_minor": 12345,
                    "claimed_currency_code": "INR",
                },
            )
            updated = await ok(
                conn, "update_claim_facts", claim_id=claim_id, facts={"diagnosis": None}
            )
            assert (
                updated["diagnosis"] is None
                and updated["claimed_amount_minor"] == 12345
            )
            await ok(
                conn, "associate_claim_period", claim_id=claim_id, period_id=period_id
            )
            await ok(conn, "activate_claim", claim_id=claim_id)
            summary = (await ok(conn, "search_claims", person_id=person["id"]))[
                "items"
            ][0]
            assert summary["id"] == claim_id and "hospital_name" not in summary
            # Seed an existing ledger entry without widening the MCP write catalogue.
            with create_application(Settings(data_dir=tmp_path)) as app:
                app.services.coverage.record(
                    UUID(pool["id"]),
                    MovementInput(
                        transaction_type=CoverageTransactionType.UTILIZATION,
                        amount_minor=-100,
                        effective_date=date(2026, 4, 1),
                        source_type=SourceType.USER_REPORTED,
                    ),
                )
            run = (
                await ok(
                    conn,
                    "start_evaluation",
                    request={
                        "mode": "MANAGED",
                        "claim_id": claim_id,
                    },
                )
            )["evaluation"]["id"]
            with closing(sqlite3.connect(tmp_path / "database/claimiq.db")) as db:
                before = db.execute(
                    "SELECT payload_sha256 FROM evaluation_snapshots"
                ).fetchall()
                ledger = db.execute("SELECT * FROM coverage_transactions").fetchall()
                assert len(ledger) == 1
                await ok(
                    conn,
                    "update_claim_facts",
                    claim_id=claim_id,
                    facts={
                        "hospital_name": "Changed synthetic hospital",
                    },
                )
                for kind in ("coverage_limit", "cost_sharing"):
                    pending = await task(conn, run)
                    assert pending["task_type"] == kind and pending["evidence"] == []
                    await ok(conn, "submit_task_response", **response(pending))
                assert (
                    db.execute(
                        "SELECT payload_sha256 FROM evaluation_snapshots"
                    ).fetchall()
                    == before
                )
                assert (
                    db.execute("SELECT * FROM coverage_transactions").fetchall()
                    == ledger
                )
            result = (await ok(conn, "get_evaluation_result", evaluation_id=run))[
                "result"
            ]
            assert (
                result["coverage_limit"]["outcome"]
                == result["cost_sharing"]["outcome"]
                == "UNKNOWN"
            )

    asyncio.run(scenario())


def test_mcp_process_termination_and_restart(tmp_path):
    pidfile = tmp_path / "server.pid"
    root = tmp_path / "workspace"
    code = (
        "import os; from pathlib import Path; "
        f"Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "from claimiq.mcp.server import main; main()"
    )

    async def scenario():
        async with client(root, code=code) as conn:
            await ok(conn, "initialize_workspace")
            run = await start_quick(conn)
            first = await task(conn, run)
            await ok(conn, "submit_task_response", **response(first))
            second = await task(conn, run)
            os.kill(int(pidfile.read_text()), signal.SIGTERM)
        async with client(root) as conn:
            found = (await ok(conn, "list_evaluations"))["items"]
            assert [row["evaluation"]["id"] for row in found] == [run]
            assert await task(conn, run) == second
            await ok(conn, "submit_task_response", **response(first))
            await ok(conn, "submit_task_response", **response(second))
            assert (await ok(conn, "get_evaluation_result", evaluation_id=run))[
                "result"
            ]

    asyncio.run(scenario())


def test_mcp_import_and_stdout_isolation(tmp_path):
    root = tmp_path / "untouched"
    env = {**os.environ, "CLAIMIQ_DATA_DIR": str(root), "CLAIMIQ_MCP_DEMO": "1"}
    imported = subprocess.run(
        [sys.executable, "-c", "import claimiq.mcp.server"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert imported.stdout == imported.stderr == "" and not root.exists()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "stage-3d-test", "version": "1"},
        },
    }
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [sys.executable, "-m", "claimiq.mcp.server"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as served,
    ):
        try:
            served.stdin.write(json.dumps(request) + "\n")
            served.stdin.flush()
            message = json.loads(
                reader.submit(served.stdout.readline).result(timeout=30)
            )
            assert message["id"] == 1 and message["jsonrpc"] == "2.0"
            assert message["result"]["serverInfo"]["name"] == "ClaimIQ"
            served.stdin.close()
            assert served.wait(timeout=30) == 0
            assert served.stdout.read() == served.stderr.read() == ""
        finally:
            if served.poll() is None:
                served.kill()
                served.wait(timeout=15)
    logs = "".join(path.read_text() for path in (root / "logs").iterdir())
    assert "application_started" in logs and "application_stopped" in logs


def test_mcp_worker_coordination_and_interrupted_submit(tmp_path):
    root = tmp_path / "workspace"
    marker = tmp_path / "paused"
    pid = tmp_path / "server.pid"
    code = f"""
import os
import socket
import time
from pathlib import Path
import anyio
from langsmith import get_tracing_context
from mcp.server._otel import OpenTelemetryMiddleware
from claimiq.mcp.server import _serve
from claimiq.evaluation.checkpoints import Execution

os.environ['LANGSMITH_TRACING'] = 'true'
Path({str(pid)!r}).write_text(str(os.getpid()))

def no_network(*args, **kwargs):
    raise AssertionError('Unexpected network call')

original = Execution.invoke
first = None

def pause(self, context, command=None):
    global first
    assert get_tracing_context()['enabled'] is False
    if first is None:
        first = context.identity.evaluation_id
    if context.identity.evaluation_id == first and context.accepted:
        Path({str(marker)!r}).touch()
        time.sleep(25)
        raise AssertionError('Expected process termination')
    return original(self, context, command)

Execution.invoke = pause

async def isolated_stdio():
    socket.socket.connect = no_network
    socket.getaddrinfo = no_network
    OpenTelemetryMiddleware.__call__ = no_network
    await _serve()

anyio.run(isolated_stdio)
"""

    async def scenario():
        async with client(root, code=code, mode="legacy") as conn:
            await ok(conn, "initialize_workspace")
            run = await start_quick(conn)
            other = await start_quick(conn)
            pending = await task(conn, run)
            submit = asyncio.create_task(
                conn.call_tool("submit_task_response", response(pending))
            )
            try:
                async with asyncio.timeout(12):
                    while not marker.is_file():
                        await asyncio.sleep(0.05)
                    result = await ok(conn, "get_pending_task", evaluation_id=run)
                    assert result["task"] is None
                    assert result["next_step"] == "resume_evaluation"
                    submit.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await submit
                    await error(
                        conn, "cancel_evaluation", "database_busy", evaluation_id=run
                    )
                    await error(
                        conn, "resume_evaluation", "database_busy", evaluation_id=run
                    )
                    await error(
                        conn,
                        "submit_task_response",
                        "database_busy",
                        **response(pending),
                    )
                    await ok(
                        conn,
                        "submit_task_response",
                        **response(await task(conn, other)),
                    )
                    assert (await task(conn, other))["task_type"] == "cost_sharing"
            finally:
                os.kill(int(pid.read_text()), signal.SIGTERM)
                submit.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await submit
        async with client(root) as conn:
            await ok(conn, "resume_evaluation", evaluation_id=run)
            second = await task(conn, run)
            assert second["task_type"] == "cost_sharing"
            await ok(conn, "submit_task_response", **response(pending))
            assert await task(conn, run) == second
            await ok(conn, "cancel_evaluation", evaluation_id=run)
            assert (await ok(conn, "get_pending_task", evaluation_id=run))[
                "next_step"
            ] == "none"

    asyncio.run(scenario())


def test_mcp_graceful_disconnect_waits_for_accepted_submission(tmp_path):
    settings = Settings(data_dir=tmp_path / "demo")
    assert designate_demo(settings.data_dir)
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        service = app.services.evaluations
        run_id = service.start(StartQuick(currency_code="INR", evidence=())).id
        pending = service.get_pending_task(run_id).model_dump(mode="json")

    paused, release = tmp_path / "paused", tmp_path / "release"
    code = f"""
import time
from pathlib import Path
from claimiq.mcp.server import main
from claimiq.evaluation.checkpoints import Execution

original = Execution.invoke

def pause(self, context, command=None):
    if context.accepted:
        Path({str(paused)!r}).touch()
        deadline = time.monotonic() + 20
        while not Path({str(release)!r}).is_file():
            if time.monotonic() > deadline:
                raise TimeoutError('Test did not release the worker')
            time.sleep(0.05)
    return original(self, context, command)

Execution.invoke = pause
main()
"""
    env = {
        **os.environ,
        "CLAIMIQ_DATA_DIR": str(settings.data_dir),
        "CLAIMIQ_MCP_DEMO": "1",
    }
    with (
        ThreadPoolExecutor(1) as reader,
        subprocess.Popen(
            [sys.executable, "-c", code],
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as server,
    ):

        def send(method, **message):
            server.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": method, **message}) + "\n"
            )
            server.stdin.flush()

        try:
            send(
                "initialize",
                id=1,
                params={
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "shutdown-test", "version": "1"},
                },
            )
            handshake = reader.submit(server.stdout.readline).result(timeout=30)
            assert "result" in json.loads(handshake)
            send("notifications/initialized")
            send(
                "tools/call",
                id=2,
                params={
                    "name": "submit_task_response",
                    "arguments": response(pending),
                },
            )
            deadline = time.monotonic() + 15
            while not paused.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert paused.is_file()
            server.stdin.close()
            with pytest.raises(subprocess.TimeoutExpired):
                server.wait(timeout=0.3)
            release.touch()
            assert server.wait(timeout=15) == 0
        finally:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=15)

    with create_application(settings) as app:
        service = app.services.evaluations
        second = service.get_pending_task(run_id)
        assert second.task_type == "cost_sharing"
        service.submit_response(
            run_id, UUID(pending["task_id"]), response(pending)["response"]
        )
        assert service.get_pending_task(run_id) == second


def test_mcp_start_failure_preserves_evaluation_id_without_diagnostics(tmp_path):
    code = """
from claimiq.mcp.server import main
from claimiq.evaluation.checkpoints import Execution

def fail(*args):
    raise RuntimeError('PRIVATE_DIAGNOSTIC secret/path')

Execution.bootstrap = fail
main()
"""

    async def scenario():
        async with client(tmp_path, code=code) as conn:
            await ok(conn, "initialize_workspace")
            failure = await error(
                conn,
                "start_evaluation",
                "evaluation_execution_error",
                request={
                    "mode": "QUICK",
                    "currency_code": "INR",
                    "evidence": [],
                },
            )
            assert "PRIVATE_DIAGNOSTIC" not in json.dumps(failure)
            run = failure["evaluation_id"]
            assert (await ok(conn, "get_evaluation_status", evaluation_id=run))[
                "next_step"
            ] == "resume_evaluation"
        async with client(tmp_path) as conn:
            assert (await ok(conn, "resume_evaluation", evaluation_id=run))[
                "evaluation"
            ]["id"] == run

    asyncio.run(scenario())

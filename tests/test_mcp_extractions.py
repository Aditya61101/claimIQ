import asyncio
import json
import os
import signal
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from shutil import copyfile

from alembic import command
from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.migrations import MigrationManager
from claimiq.mcp.workspace import designate_demo
from jsonschema import Draft202012Validator

from fixtures.phase4.generate import materialize
from test_mcp import client, error, ok

_SOURCES = Path(__file__).parent / "fixtures/phase4/source"
_DOMAIN = (
    "documents",
    "document_revisions",
    "claim_documents",
    "policy_documents",
    "claims",
    "claim_settlements",
    "policy_versions",
    "policy_members",
    "coverage_transactions",
)


async def setup(conn, root):
    await ok(conn, "initialize_workspace")
    inbox = root / "inbox"
    inbox.mkdir(exist_ok=True)
    person = await ok(conn, "create_person", full_name="Morgan Sample")
    claim = await ok(conn, "create_claim", person_id=person["id"])
    registration = await ok(
        conn,
        "register_policy",
        display_name="Demo training policy",
        insurer_name="Sample Mutual",
        policyholder_id=person["id"],
        period={
            "start_date": "2026-01-01",
            "end_date_exclusive": "2027-01-01",
            "currency_code": "INR",
        },
    )
    return inbox, claim["id"], registration["version"]["id"]


async def import_doc(conn, target, owner, filename, kind):
    return await ok(
        conn,
        "import_document",
        target=target,
        target_id=owner,
        filename=filename,
        document={"display_name": filename, "document_type": kind},
    )


async def start(conn, revision, **options):
    result = await ok(
        conn,
        "start_document_extraction",
        revision_id=revision["revision_id"],
        **options,
    )
    return result["extraction_id"]


async def update(conn, key, action):
    return await ok(
        conn, "update_document_extraction", extraction_id=key, action=action
    )


def pdf_unit(number, text=None):
    return {
        "position": number,
        "key": f"page:{number}",
        "page_number": number,
        "state": "EXTRACTED" if text else "UNREADABLE",
        "segments": [{"text": text}] if text else [],
    }


def logical(text):
    return {
        "units": [
            {
                "key": "document",
                "position": 1,
                "state": "EXTRACTED",
                "segments": [{"text": text}],
            }
        ]
    }


def bill_facts():
    return {
        "document_type": "HOSPITAL_BILL",
        "schema_version": 1,
        "patient_name": "Morgan Sample",
        "hospital_name": "Northbank Demo Hospital",
        "invoice_number": "DEMO-B1",
        "currency_code": "INR",
        "line_item_coverage": "COMPLETE",
        "line_sum_basis": "REPORTED_GROSS",
        "reported_gross_minor": 200_000,
        "reported_paid_minor": 0,
        "line_items": [
            {
                "line_id": "ward",
                "original_description": "Ward accommodation",
                "quantity": "2",
                "reported_amount_minor": 150_000,
            },
            {
                "line_id": "tests",
                "original_description": "Blood panel",
                "reported_amount_minor": 30_000,
            },
            {
                "line_id": "supplies",
                "original_description": "Oral hydration supplies",
                "reported_amount_minor": 20_000,
            },
        ],
        "unresolved": [
            {"field_path": "/reported_billed_minor", "reason": "NOT_REPORTED"}
        ],
    }


def domain_rows(root):
    with closing(sqlite3.connect(root / "database/claimiq.db")) as db:
        return {
            name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
            for name in _DOMAIN
        }


def test_host_bill_receipts_schema_validation_and_corrections(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            inbox, claim, _ = await setup(conn, tmp_path)
            path = inbox / "hospital-bill.txt"
            copyfile(_SOURCES / path.name, path)
            rev = await import_doc(conn, "claim", claim, path.name, "HOSPITAL_BILL")
            domain = domain_rows(tmp_path)
            (discovered,) = (
                await ok(
                    conn,
                    "list_documents",
                    scope={
                        "kind": "sha256",
                        "sha256": sha256(path.read_bytes()).hexdigest(),
                    },
                )
            )["items"]
            assert discovered["document_id"] == rev["document_id"]
            assert discovered["revision_id"] == rev["revision_id"]
            assert not {"storage_id", "relative_path"}.intersection(discovered)
            assert (
                await ok(
                    conn, "list_documents", scope={"kind": "claim", "claim_id": claim}
                )
            )["items"] == [discovered]
            key = await start(conn, rev)
            assert await start(conn, rev) == key
            catalogue = await ok(conn, "get_extraction_schema")
            assert {item["document_type"] for item in catalogue["contracts"]} == {
                "HOSPITAL_BILL",
                "DISCHARGE_SUMMARY",
                "POLICY_SCHEDULE",
            }
            schema = await ok(
                conn, "get_extraction_schema", document_type="HOSPITAL_BILL"
            )
            assert {"document_type", "schema_version"} <= set(
                schema["json_schema"]["required"]
            )
            facts = bill_facts()
            validator = Draft202012Validator(schema["json_schema"])
            validator.validate(facts)
            assert not validator.is_valid(
                {k: v for k, v in facts.items() if k != "schema_version"}
            )
            assert not validator.is_valid(
                {
                    **facts,
                    "line_items": [{**facts["line_items"][0], "quantity": 2.5}],
                }
            )
            batch = logical(path.read_text(encoding="utf-8"))
            received = await ok(
                conn, "submit_extraction_raw", extraction_id=key, batch=batch
            )
            assert (
                await ok(conn, "submit_extraction_raw", extraction_id=key, batch=batch)
                == received
            )
            assert "Northbank Demo Hospital" not in json.dumps(received)
            assert received["mode"] == "FULL_CONTENT"
            (mapping,) = received["submitted"]
            link = {
                "unit_id": mapping["unit_id"],
                "segment_id": mapping["segment_ids"][0],
            }
            with_quote = {
                "anchor": link,
                "field_path": "/reported_gross_minor",
                "quote": "Reported gross INR 2000.00",
                "user_confirmed": True,
            }

            secret = "PRIVATE-INJECTED-CONTENT"
            broken = {
                **facts,
                "line_items": [
                    {**facts["line_items"][0], "reported_amount_minor": secret}
                ],
            }
            detail = await error(
                conn,
                "submit_extraction_facts",
                "domain_invalid",
                extraction_id=key,
                facts=broken,
            )
            assert (
                detail["details"][0]["path"]
                == "facts.line_items[0].reported_amount_minor"
            )
            assert secret not in json.dumps(detail)
            for patch in (
                {"quote": "INR 2000.0"},
                {"quote": "INR 2000.00", "field_path": "/reported_paid_minor"},
            ):
                reason = await error(
                    conn,
                    "submit_extraction_facts",
                    "domain_invalid",
                    extraction_id=key,
                    facts=facts,
                    evidence=[{**with_quote, **patch}],
                )
                assert reason["details"][0]["category"] == "money_token"
                assert reason["details"][0]["path"] == "evidence[0]"
            for overflowing in (["Private payload " + "z" * (600 * 1024)],):
                detail = await error(
                    conn,
                    "submit_extraction_raw",
                    "domain_invalid",
                    extraction_id=key,
                    batch={"units": overflowing},
                )
                assert "encoded size limit" in detail[
                    "message"
                ] and "Private payload" not in str(detail)
            await error(
                conn,
                "submit_extraction_raw",
                "domain_invalid",
                extraction_id=key,
                batch={**batch, "origin": "LOCAL"},
            )
            await error(
                conn,
                "submit_extraction_raw",
                "domain_conflict",
                extraction_id=key,
                batch=logical("Synthetic conflicting submission"),
            )

            data = {"extraction_id": key, "facts": facts, "evidence": [with_quote]}
            accepted = await ok(conn, "submit_extraction_facts", **data)
            assert accepted["derived_line_sum_minor"] == 200_000
            assert accepted["evidence_counts"]["MATCHED_HOST_CONTENT"] == 1
            assert accepted["evidence_counts"]["USER_CONFIRMED"] == 1
            assert {"facts", "evidence"}.isdisjoint(accepted)
            assert (await update(conn, key, "finalize"))["state"] == "FINALIZED"
            assert (await ok(conn, "submit_extraction_facts", **data))[
                "structured_id"
            ] == accepted["structured_id"]
            summary = await ok(conn, "get_extraction_facts", extraction_id=key)
            assert summary["facts"] is None and summary["evidence"] is None
            result = await ok(
                conn, "get_extraction_facts", extraction_id=key, view="full"
            )
            assert result["facts"]["reported_paid_minor"] == 0
            assert "reported_billed_minor" not in result["facts"]
            assert result["evidence"][0]["verification"] == "MATCHED_HOST_CONTENT"

            sequel = await ok(
                conn,
                "reprocess_document_extraction",
                extraction_id=key,
                retain_raw=True,
            )
            next_id = sequel["extraction_id"]
            assert sequel["version"] == 2
            await error(
                conn,
                "submit_extraction_facts",
                "domain_invalid",
                **{**data, "extraction_id": next_id},
            )
            copied = await ok(
                conn,
                "get_extraction_raw",
                extraction_id=next_id,
                position=1,
                segment_position=1,
            )
            assert copied["units"][0]["segments"][0]["id"] != link["segment_id"]
            diff = {**facts, "reported_gross_minor": 201_000}
            updated = await ok(
                conn, "submit_extraction_facts", extraction_id=next_id, facts=diff
            )
            assert "LINE_GROSS_DISCREPANCY" in {
                issue["code"] for issue in updated["issues"]
            }
            assert domain == domain_rows(tmp_path)
            assert secret not in (tmp_path / "logs/claimiq.log").read_text()

    asyncio.run(scenario())


def test_stdio_stages_and_finalizes_schedule_without_policy_version(tmp_path):
    original = tmp_path / "only-authorized-attachment.txt"
    copyfile(_SOURCES / "policy-schedule.txt", original)
    root = tmp_path / "workspace"

    async def scenario():
        async with client(root) as conn:
            await ok(conn, "initialize_workspace")
            assert (await ok(conn, "search_policies"))["items"] == []
            destination = await ok(conn, "prepare_document_inbox")
            assert await ok(conn, "prepare_document_inbox") == destination
            # Consumer discovery and byte transfer through the published destination.
            inbox = Path(destination["inbox_path"])
            assert original.stat().st_size <= destination["max_file_size_bytes"]
            staged = inbox / original.name
            copyfile(original, staged)
            digest = sha256(original.read_bytes()).hexdigest()
            args = {
                "filename": staged.name,
                "sha256": digest,
                "category": "policy",
                "document": {
                    "display_name": "Authorized schedule",
                    "document_type": "POLICY_SCHEDULE",
                },
            }
            failed = await error(
                conn,
                "import_unassociated_document",
                "source_checksum_mismatch",
                **{**args, "sha256": "0" * 64},
            )
            assert "hash" in failed["action"] and str(inbox) not in str(failed)
            traversal = await error(
                conn,
                "import_unassociated_document",
                "domain_invalid",
                **{**args, "filename": "../private.txt"},
            )
            assert "private.txt" not in str(traversal)
            assert (await ok(conn, "list_documents"))["items"] == []
            rev = await ok(conn, "import_unassociated_document", **args)
            records = await ok(conn, "list_documents", scope={"kind": "unassociated"})
            (found,) = records["items"]
            assert found["revision_id"] == rev["revision_id"]
            assert found["sha256"] == digest and not found["associated"]
            key = await start(conn, rev)
            assert (await update(conn, key, "local"))["submitted_units"] == 1
            (unit,) = (
                await ok(conn, "get_extraction_raw", extraction_id=key, position=1)
            )["units"]
            contract = await ok(
                conn, "get_extraction_schema", document_type="POLICY_SCHEDULE"
            )
            tools = {tool.name: tool for tool in (await conn.list_tools()).tools}
            assert tools["publish_policy_version"].annotations.destructive_hint
            assert "user approval" in tools["publish_policy_version"].description
            definitions = tools["submit_extraction_facts"].input_schema["$defs"]
            evidence_schema = Draft202012Validator(
                {"$defs": definitions, "$ref": "#/$defs/EvidenceInput"}
            )
            for specimen in contract["evidence_examples"]:
                evidence_schema.validate(specimen)
            anchor = {"unit_id": unit["id"], "segment_id": unit["segments"][0]["id"]}
            facts = {
                "document_type": "POLICY_SCHEDULE",
                "schema_version": 1,
                "insurer_name": "Sample Mutual",
                "policy_number": "DEMO-POL-10",
                "policyholder_name": "Morgan Sample",
                "coverage_start_date": "2026-01-01",
                "coverage_end_date_exclusive": "2027-01-01",
                "currency_code": "INR",
                "reported_sum_insured_minor": 50_000_000,
            }
            result = await ok(
                conn,
                "submit_extraction_facts",
                extraction_id=key,
                facts=facts,
                evidence=[{**contract["evidence_examples"][0], "anchor": anchor}],
            )
            assert result["evidence_counts"]["MATCHED_LOCAL_TEXT"] == 1
            assert (await update(conn, key, "finalize"))["indexing_ready"]
            assert (await ok(conn, "search_policies"))["items"] == []
            assert [
                row["revision_id"]
                for row in (
                    await ok(conn, "list_documents", scope={"kind": "unassociated"})
                )["items"]
            ] == [rev["revision_id"]]
        async with client(root, demo=False) as conn:
            blocked = await error(conn, "prepare_document_inbox", "configuration_error")
            assert str(root) not in str(blocked)

    asyncio.run(scenario())


def test_evidence_only_excerpt_with_unanchored_review_and_explicit_attachment(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            await ok(conn, "initialize_workspace")
            destination = await ok(conn, "prepare_document_inbox")
            source = Path(destination["inbox_path"]) / "synthetic.txt"
            body = b"Patient Morgan Sample. Reported gross INR 2000.00"
            source.write_bytes(body)
            rev = await ok(
                conn,
                "import_unassociated_document",
                filename=source.name,
                sha256=sha256(body).hexdigest(),
                category="claim",
                document={
                    "display_name": "Synthetic bill",
                    "document_type": "HOSPITAL_BILL",
                },
            )
            key = await start(conn, rev, mode="EVIDENCE_ONLY")
            accepted = await ok(
                conn,
                "submit_extraction_facts",
                extraction_id=key,
                facts=bill_facts(),
                evidence=[
                    {"field_path": "/reported_gross_minor", "quote": "INR 2000.00"}
                ],
            )
            assert accepted["evidence_counts"]["HOST_REPORTED"] == 1
            assert "UNANCHORED_EVIDENCE_WITH_RAW" not in {
                i["code"] for i in accepted["issues"]
            }
            raw = logical("Reported gross INR 2000.00")
            raw["units"][0]["content_limited"] = True
            received = await ok(
                conn, "submit_extraction_raw", extraction_id=key, batch=raw
            )
            codes = {i["code"] for i in received["issues"]}
            assert "RAW_CONTENT_UNAVAILABLE" not in codes
            assert "UNANCHORED_EVIDENCE_WITH_RAW" in codes
            assert (await update(conn, key, "finalize"))["state"] == "FINALIZED"
            details = await ok(conn, "get_document_extraction", extraction_id=key)
            assert details["coverage"]["limited_units"] == 1
            result = await ok(
                conn, "get_extraction_facts", extraction_id=key, view="evidence"
            )
            assert "UNANCHORED_EVIDENCE_WITH_RAW" in {
                i["code"] for i in result["issues"]
            }
            assert result["evidence"][0]["verification"] == "HOST_REPORTED"

            person = await ok(
                conn, "create_person", full_name="Authorized synthetic person"
            )
            claim = await ok(conn, "create_claim", person_id=person["id"])
            other = await ok(conn, "create_claim", person_id=person["id"])
            attachment = {
                "revision_id": rev["revision_id"],
                "target": "claim",
                "target_id": claim["id"],
            }
            pinned = await ok(conn, "associate_document", **attachment)
            assert await ok(conn, "associate_document", **attachment) == pinned
            await error(
                conn,
                "associate_document",
                "domain_conflict",
                **{**attachment, "target_id": other["id"]},
            )
            assert (await ok(conn, "list_documents", scope={"kind": "unassociated"}))[
                "items"
            ] == []
            assert (
                await ok(conn, "get_document_extraction", extraction_id=key)
            ) == details

    asyncio.run(scenario())


def test_policy_readiness_schedule_and_discharge_via_stdio(tmp_path):
    async def scenario():
        async with client(tmp_path) as conn:
            inbox, claim, policy = await setup(conn, tmp_path)
            materialize(inbox)
            wording = await import_doc(
                conn, "policy_version", policy, "policy-wording.pdf", "POLICY_WORDING"
            )
            key = await start(conn, wording)
            assert (await update(conn, key, "finalize"))["state"] == "REVIEW_REQUIRED"
            local = await update(conn, key, "local")
            assert local["submitted_units"] == local["independently_known_units"] == 12
            first = await ok(conn, "get_extraction_raw", extraction_id=key)
            assert first["next_offset"] == 1 and first["units"][0]["origin"] == "LOCAL"
            assert first["units"][0]["segments"][0]["method"] == "NATIVE"
            assert "4.1 Exceptions" in first["units"][0]["segments"][0]["text"]
            await error(
                conn, "get_extraction_raw", "domain_invalid", extraction_id=key, limit=8
            )
            page = await ok(
                conn,
                "get_extraction_raw",
                extraction_id=key,
                page={"offset": first["next_offset"], "limit": 8},
            )
            assert [unit["position"] for unit in page["units"]] == list(range(2, 10))
            assert page["next_offset"] == 9
            assert (await update(conn, key, "finalize"))["indexing_ready"]

            schedule = await import_doc(
                conn, "policy_version", policy, "policy-schedule.txt", "POLICY_SCHEDULE"
            )
            pinned = (
                await ok(
                    conn,
                    "list_documents",
                    scope={
                        "kind": "policy_version",
                        "policy_version_id": policy,
                    },
                )
            )["items"]
            assert {row["revision_id"] for row in pinned} == {
                wording["revision_id"],
                schedule["revision_id"],
            }
            key = await start(conn, schedule)
            await update(conn, key, "local")
            (unit,) = (await ok(conn, "get_extraction_raw", extraction_id=key))["units"]
            assert unit["key"] == "document" and unit["page_number"] is None
            anchor = {"unit_id": unit["id"], "segment_id": unit["segments"][0]["id"]}
            facts = {
                "document_type": "POLICY_SCHEDULE",
                "schema_version": 1,
                "insurer_name": "Sample Mutual",
                "policy_number": "DEMO-POL-10",
                "policyholder_name": "Morgan Sample",
                "coverage_start_date": "2026-01-01",
                "coverage_end_date_exclusive": "2027-01-01",
                "reported_coverage_end_date": "2026-12-31",
                "reported_end_date_basis": "INCLUSIVE",
                "currency_code": "INR",
                "entitlement_type": "SHARED",
                "reported_sum_insured_minor": 50_000_000,
            }
            domain = domain_rows(tmp_path)
            reply = await ok(
                conn,
                "submit_extraction_facts",
                extraction_id=key,
                facts=facts,
                evidence=[
                    {
                        "anchor": anchor,
                        "field_path": "/reported_sum_insured_minor",
                        "quote": "INR 500000.00",
                    }
                ],
            )
            assert reply["evidence_counts"]["MATCHED_LOCAL_TEXT"] == 1
            assert (await update(conn, key, "finalize"))["indexing_ready"]
            assert domain == domain_rows(tmp_path)

            doc = await import_doc(
                conn, "claim", claim, "discharge-summary.txt", "DISCHARGE_SUMMARY"
            )
            key = await start(conn, doc, mode="EVIDENCE_ONLY")
            await error(
                conn,
                "update_document_extraction",
                "domain_invalid",
                extraction_id=key,
                action="local",
            )
            await ok(
                conn,
                "submit_extraction_raw",
                extraction_id=key,
                batch=logical("Hospital: Northbank Demo Hospital"),
            )
            submitted = await ok(
                conn,
                "submit_extraction_facts",
                extraction_id=key,
                facts={
                    "document_type": "DISCHARGE_SUMMARY",
                    "schema_version": 1,
                    "patient_name": "Morgan Sample",
                    "hospital_name": "Northbank Demo Hospital",
                    "admission_date": "2026-04-02",
                    "discharge_date": "2026-04-04",
                    "unresolved": [
                        {"field_path": "/reported_diagnosis", "reason": "UNREADABLE"}
                    ],
                },
            )
            assert submitted["issues"][0]["blocking"] is False
            assert (await update(conn, key, "finalize"))["state"] == "FINALIZED"
            status = await ok(conn, "get_document_extraction", extraction_id=key)
            assert status["extraction"]["mode"] == "EVIDENCE_ONLY"
            assert not status["coverage"]["all_units_available"]

    asyncio.run(scenario())


def test_migrate_phase_three_terminate_and_resume_same_extraction(tmp_path):
    root, pidfile = tmp_path / "workspace", tmp_path / "pid"
    assert designate_demo(root)
    database = Database(Settings(data_dir=root))
    try:
        database.initialize()
        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            config = MigrationManager._config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0003_evaluation_schema")
    finally:
        database.close()

    code = (
        "import os; from pathlib import Path; "
        f"Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "from claimiq.mcp.server import main; main()"
    )

    async def scenario():
        async with client(root, code=code) as conn:
            phase_three = await ok(conn, "get_workspace_status")
            assert phase_three["current_revision"] == "0003_evaluation_schema"
            await error(conn, "list_documents", "incompatible_schema")
            inbox, _, policy = await setup(conn, root)
            materialize(inbox)
            wording = await import_doc(
                conn, "policy_version", policy, "policy-wording.pdf", "POLICY_WORDING"
            )
            key = await start(conn, wording)
            batch = {"units": [pdf_unit(1, "Synthetic first page")]}
            initial = await ok(
                conn, "submit_extraction_raw", extraction_id=key, batch=batch
            )
            os.kill(int(pidfile.read_text()), signal.SIGTERM)
        async with client(root) as conn:
            (found,) = (
                await ok(conn, "list_document_extractions", unfinished_only=True)
            )["items"]
            assert (
                found["extraction_id"] == key
                and found["revision_id"] == wording["revision_id"]
            )
            assert (
                await ok(conn, "submit_extraction_raw", extraction_id=key, batch=batch)
            )["submitted"] == initial["submitted"]
            anchors = await ok(
                conn, "get_extraction_raw", extraction_id=key, view="anchors"
            )
            assert anchors["anchors"] == initial["submitted"] and "units" not in anchors
            more = {
                "units": [pdf_unit(n, f"Synthetic page {n}") for n in range(2, 12)]
                + [pdf_unit(12)]
            }
            await ok(conn, "submit_extraction_raw", extraction_id=key, batch=more)
            done = await update(conn, key, "finalize")
            assert done["state"] == "FINALIZED" and not done["indexing_ready"]
            assert done["unreadable_units"] == 1
            assert (await ok(conn, "list_document_extractions", unfinished_only=True))[
                "items"
            ] == []
        async with client(root, demo=False) as conn:
            await error(conn, "list_documents", "configuration_error")
            await error(
                conn, "get_extraction_raw", "configuration_error", extraction_id=key
            )

    asyncio.run(scenario())


def test_stdio_local_worker_cancels_without_blocking_other_calls(tmp_path):
    root = tmp_path / "workspace"
    paused, release = tmp_path / "paused", tmp_path / "release"
    code = f"""
import time
from pathlib import Path
from claimiq.mcp.server import main
from claimiq.services import extraction
real = extraction.read_local
def slow(storage, revision, path, *, probe):
    if not probe:
        Path({str(paused)!r}).touch()
        until = time.monotonic() + 20
        while not Path({str(release)!r}).is_file():
            if time.monotonic() >= until:
                raise TimeoutError("Local test barrier timed out")
            time.sleep(0.05)
    return real(storage, revision, path, probe=probe)
extraction.read_local = slow
main()
"""

    async def scenario():
        async with client(root, code=code, mode="legacy") as conn:
            inbox, _, policy = await setup(conn, root)
            path = inbox / "policy-schedule.txt"
            copyfile(_SOURCES / path.name, path)
            doc = await import_doc(
                conn, "policy_version", policy, path.name, "POLICY_WORDING"
            )
            key = await start(conn, doc)
            local = asyncio.create_task(
                conn.call_tool(
                    "update_document_extraction",
                    {"extraction_id": key, "action": "local"},
                )
            )
            try:
                async with asyncio.timeout(12):
                    while not paused.exists():
                        await asyncio.sleep(0.05)
                    current = await ok(
                        conn, "get_document_extraction", extraction_id=key
                    )
                    assert current["extraction"]["state"] == "DRAFT"
                    assert (await update(conn, key, "cancel"))["state"] == "CANCELLED"
            finally:
                release.touch()
            late = await local
            assert (
                late.is_error
                and late.structured_content["error"]["code"] == "domain_conflict"
            )
            assert (await ok(conn, "get_extraction_raw", extraction_id=key))[
                "units"
            ] == []
        log = (root / "logs/claimiq.log").read_text()
        assert "application_stopped" in log
        async with client(root) as conn:
            restarted = await ok(conn, "get_document_extraction", extraction_id=key)
            assert restarted["extraction"]["state"] == "CANCELLED"
            assert restarted["coverage"]["submitted_units"] == 0

    asyncio.run(scenario())

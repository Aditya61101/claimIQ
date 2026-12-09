"""Exercise and measure Stage 5E through SDK stdio, including from a wheel."""

import asyncio
import json
import runpy
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import claimiq
from jsonschema import Draft202012Validator

from mcp import Client, StdioServerParameters

INSPECT = "inspect_policy_retrieval"
PREPARE = "prepare_policy_chunks"
INDEX = "manage_policy_index"
SEARCH = "search_policy_evidence"
EVIDENCE = "get_policy_evidence"
TOOLS = {INSPECT, PREPARE, INDEX, SEARCH, EVIDENCE}
FIXTURES = Path(__file__).parent / "fixtures/phase5e/generate.py"


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def client(root):
    return Client(
        StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "claimiq.mcp.server"],
            env={"CLAIMIQ_DATA_DIR": str(root), "CLAIMIQ_MCP_DEMO": "1"},
        ),
        read_timeout_seconds=45,
        mode="legacy",
    )


class Run:
    def __init__(self):
        self.client = None
        self.group = "setup"
        self.groups = defaultdict(lambda: defaultdict(int))
        self.seq = 1

    async def call(self, tool, /, *, error=None, retry=False, **args):
        self.seq += 1
        result = await self.client.call_tool(tool, args)
        assert bool(result.is_error) == bool(error), (
            tool,
            args,
            result.structured_content,
        )
        body = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        payload = result.structured_content
        assert json.loads(result.content[0].text) == payload
        counts = self.groups[self.group]
        counts["calls"] += 1
        counts["retries"] += retry
        counts["expected_errors"] += bool(error)
        counts["request_bytes"] += size(
            {
                "jsonrpc": "2.0",
                "id": self.seq,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        )
        counts["wire_response_bytes"] += size(
            {"jsonrpc": "2.0", "id": self.seq, "result": body}
        )
        counts["text_mirror_bytes"] += size(body) - size(
            {key: value for key, value in body.items() if key != "content"}
        )
        counts["structured_bytes"] += size(payload)
        counts["max_structured_bytes"] = max(
            counts["max_structured_bytes"], size(payload)
        )
        if "blocks" in payload:
            counts["catalog_response_bytes"] += size(payload)
            counts["catalog_source_text_bytes"] += sum(
                len(block["piece"]["text"].encode()) for block in payload["blocks"]
            )
        if "chunk_ids" in payload:
            counts["receipt_bytes"] += size(payload)
            counts["max_receipt_bytes"] = max(
                counts["max_receipt_bytes"], size(payload)
            )
        if error:
            assert payload["error"]["code"] == error, payload
            return payload["error"]
        return payload


async def intake(run, inbox, name, role, *, extract=True):
    doc = await run.call(
        "import_unassociated_document",
        category="policy",
        filename=name,
        sha256=sha256((inbox / name).read_bytes()).hexdigest(),
        document={"display_name": name, "document_type": role},
    )
    if extract:
        row = await run.call(
            "start_document_extraction", revision_id=doc["revision_id"]
        )
        key = row["extraction_id"]
        await run.call("update_document_extraction", action="local", extraction_id=key)
        row = await run.call(
            "update_document_extraction", action="finalize", extraction_id=key
        )
        assert row["indexing_ready"], row
        return doc, key
    return doc, None


def document_scope(gen):
    return {
        "kind": "document",
        "revision_id": gen["document_revision_id"],
        "generation_id": gen["id"],
    }


def proposal(first, last=None):
    return {"ranges": [{"kind": "blocks", "first": first, "last": last or first}]}


async def discover_published_scope(run, policy_number):
    found = await run.call("search_policies", query=policy_number)
    (policy,) = found["items"]
    periods = await run.call(INSPECT, action="policy_periods", policy_id=policy["id"])
    (period,) = periods["items"]
    history = await run.call(INSPECT, action="policy_versions", period_id=period["id"])
    (version,) = (row for row in history["items"] if row["status"] == "PUBLISHED")
    manifests = await run.call(
        INSPECT, action="manifests", policy_version_id=version["id"]
    )
    (manifest,) = manifests["items"]
    scope = {
        "kind": "published_policy",
        "policy_version_id": version["id"],
        "manifest_id": manifest["id"],
    }
    return scope, await run.call(INSPECT, action="scope", scope=scope)


async def scenario(root):
    run = Run()
    async with client(root) as conn:
        run.client = conn
        catalogue = await conn.list_tools()
        policy = {tool.name: tool for tool in catalogue.tools if tool.name in TOOLS}
        discovery = catalogue.model_dump(mode="json", by_alias=True, exclude_none=True)
        policy_list = {
            "tools": [tool for tool in discovery["tools"] if tool["name"] in TOOLS]
        }
        counts = {
            "tool_count": len(catalogue.tools),
            "catalogue_bytes": size(discovery),
            "policy_added_bytes": size(discovery)
            - size(
                {
                    "tools": [
                        tool for tool in discovery["tools"] if tool["name"] not in TOOLS
                    ]
                }
            ),
            "policy_tool_sizes": {
                tool["name"]: size(tool) for tool in policy_list["tools"]
            },
            "list_wire_bytes": size({"jsonrpc": "2.0", "id": 1, "result": discovery}),
        }
        assert counts["tool_count"] == 48
        assert policy.keys() == TOOLS
        assert counts["policy_added_bytes"] <= 14 * 1024, counts
        for tool in policy.values():
            Draft202012Validator.check_schema(tool.input_schema)
        run.group = "optional contracts"
        for name in (
            "policy_scope",
            "host_annotations",
            "inspect_result",
            "prepare_result",
            "index_result",
            "search_result",
            "evidence_result",
        ):
            schema = (await run.call(INSPECT, action="contract", name=name))[
                "json_schema"
            ]
            Draft202012Validator.check_schema(schema)
        run.group = "setup"
        await run.call("initialize_workspace")
        await run.call("prepare_document_inbox")
        inbox = root / "inbox"
        runpy.run_path(str(FIXTURES))["materialize"](inbox)
        doc, extraction = await intake(run, inbox, "wording.pdf", "POLICY_WORDING")
        endorse_doc, endorse_extraction = await intake(
            run, inbox, "endorsement.pdf", "ENDORSEMENT"
        )
        schedule, _ = await intake(
            run, inbox, "schedule.pdf", "POLICY_SCHEDULE", extract=False
        )
        rider, _ = await intake(
            run, inbox, "rider-placeholder.txt", "POLICY_WORDING", extract=False
        )
        assert (
            await run.call(
                "get_document_extraction",
                extraction_id=extraction,
            )
        )["coverage"]["indexing_ready"]

        run.group = "A local"
        local = await run.call(
            PREPARE,
            action="start",
            strategy="LOCAL",
            extraction_id=extraction,
            operation_key="local",
        )
        assert local["state"] == "FINALIZED"
        local_scope = document_scope(local)
        index_args = {
            "action": "build",
            "generation_id": local["id"],
            "profile": "source_only",
        }
        assert (await run.call(INDEX, **index_args))["state"] == "READY"
        query = {"text": "admission", "mode": "ANY_TERMS"}
        hit_args = {
            "action": "search",
            "scope": local_scope,
            "query": query,
            "limit": 1,
        }
        hits = await run.call(SEARCH, **hit_args)
        assert hits["hits"] and hits["next_cursor"]
        historical = hits["hits"][0]

        run.group = "B host"
        contract = await run.call(INSPECT, action="contract", name="chunk_proposals")
        schema = contract["json_schema"]
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate([proposal("v1:" + "0" * 32 + ":1")])
        host_args = {
            "action": "start",
            "strategy": "HOST",
            "extraction_id": extraction,
            "operation_key": "host",
            "host_profile": "scripted-demo",
        }
        host = await run.call(PREPARE, **host_args)
        host_id = host["id"]
        source = await run.call(
            INSPECT, action="source_catalog", generation_id=host_id, limit=2
        )
        first = source["blocks"][0]["ref"]
        batch = {
            "action": "submit",
            "generation_id": host_id,
            "batch_key": "prefix",
            "expected_edit_revision": 0,
            "chunks": [proposal(first)],
        }
        accepted = await run.call(PREPARE, **batch)
        assert accepted["next_block"] and accepted["edit_revision"] == 1

        run.group = "security"
        supplied = "PRIVATE_SENTINEL_5E"
        for bad in (
            {**batch, supplied: supplied},
            {**batch, "expected_edit_revision": "0"},
            {
                **batch,
                "chunks": [
                    {
                        "ranges": [
                            {
                                "kind": "blocks",
                                "first": first,
                                "last": first,
                                supplied: supplied,
                            }
                        ]
                    }
                ],
            },
            {**batch, "chunks": [{"ranges": [{"first": first, "last": first}]}]},
            {
                **batch,
                "chunks": [
                    {"ranges": [{"kind": "blocks", "first": supplied, "last": first}]}
                ],
            },
            {**batch, "chunks": [{"ranges": [], supplied: "X" * 65_536}]},
        ):
            result = await run.call(PREPARE, error="domain_invalid", **bad)
            assert supplied not in json.dumps(result)
        await run.call(
            SEARCH,
            **{
                **hit_args,
                "scope": {
                    key: value for key, value in local_scope.items() if key != "kind"
                },
            },
            error="domain_invalid",
        )
        await run.call(
            INSPECT,
            action="source_catalog",
            generation_id=host_id,
            limit=65,
            error="domain_invalid",
        )
        await run.call(
            INSPECT, action="generation", generation_id=str(uuid4()), error="not_found"
        )
        await run.call(
            INSPECT,
            action="source_catalog",
            generation_id=host_id,
            start=f"v1:{uuid4().hex}:1",
            error="domain_invalid",
        )

    async with client(root) as conn:
        run.client = conn
        run.seq = 1
        run.group = "C fresh-session recovery"
        work = await run.call(
            INSPECT,
            action="generations",
            extraction_id=extraction,
            unfinished_only=True,
        )
        assert [row["id"] for row in work["items"]] == [host_id]
        assert (await run.call(INSPECT, action="receipts", generation_id=host_id))[
            "items"
        ] == [accepted]
        assert (
            await run.call(
                INSPECT, action="receipt", generation_id=host_id, batch_key="prefix"
            )
            == accepted
        )
        assert await run.call(PREPARE, retry=True, **host_args) == work["items"][0]
        assert await run.call(PREPARE, retry=True, **batch) == accepted
        stale = await run.call(
            PREPARE,
            action="submit",
            generation_id=host_id,
            batch_key="wrong-revision",
            expected_edit_revision=0,
            chunks=[proposal(accepted["next_block"])],
            error="domain_conflict",
        )
        assert (
            stale["next_block"] == accepted["next_block"]
            and stale["edit_revision"] == 1
        )

        run.group = "B host"
        receipt = accepted
        while receipt["next_block"]:
            page = await run.call(
                INSPECT,
                action="source_catalog",
                generation_id=host_id,
                start=receipt["next_block"],
            )
            assert size(page) <= 12 * 1024
            receipt = await run.call(
                PREPARE,
                action="submit",
                generation_id=host_id,
                batch_key=f"window-{receipt['edit_revision']}",
                expected_edit_revision=receipt["edit_revision"],
                chunks=[proposal(block["ref"]) for block in page["blocks"]],
            )
        host = await run.call(
            PREPARE,
            action="finalize",
            generation_id=host_id,
            expected_edit_revision=receipt["edit_revision"],
        )
        assert host["state"] == "FINALIZED"
        assert (
            await run.call(
                INDEX, action="build", generation_id=host_id, profile="source_only"
            )
        )["state"] == "READY"

        run.group = "D selective and annotation-only"
        start_refinement = {
            "action": "start",
            "strategy": "REFINED",
            "extraction_id": extraction,
            "parent_generation_id": local["id"],
        }
        boundaries = await run.call(
            INSPECT, action="parent_boundaries", generation_id=local["id"]
        )
        offset = boundaries["next_offset"]
        while not any(row["first"] != row["last"] for row in boundaries["items"]):
            assert offset is not None, "Fixture requires a multi-block parent chunk."
            boundaries = await run.call(
                INSPECT,
                action="parent_boundaries",
                generation_id=local["id"],
                offset=offset,
            )
            offset = boundaries["next_offset"]
        parent_first = next(
            row for row in boundaries["items"] if row["first"] != row["last"]
        )
        split = await run.call(PREPARE, **start_refinement, operation_key="split")
        window = await run.call(
            INSPECT,
            action="source_catalog",
            generation_id=split["id"],
            start=parent_first["first"],
            limit=2,
        )
        split_block = window["blocks"][1]["ref"]
        assert split_block != parent_first["first"]
        selected = await run.call(
            PREPARE,
            action="refine",
            generation_id=split["id"],
            batch_key="split-one",
            expected_edit_revision=0,
            first_ordinal=parent_first["ordinal"],
            last_ordinal=parent_first["ordinal"],
            chunks=[
                proposal(parent_first["first"]),
                proposal(split_block, parent_first["last"]),
            ],
        )
        assert len(selected["chunk_ids"]) == 2
        assert (
            len(
                (
                    await run.call(
                        INSPECT, action="refinement_windows", generation_id=split["id"]
                    )
                )["items"]
            )
            == 1
        )
        child = await run.call(
            PREPARE,
            action="finalize",
            generation_id=split["id"],
            expected_edit_revision=1,
        )
        assert child["chunk_count"] == local["chunk_count"] + 1
        annotated = await run.call(
            PREPARE, **start_refinement, operation_key="annotations"
        )
        annotation = await run.call(
            PREPARE,
            action="annotate",
            generation_id=annotated["id"],
            ordinal=parent_first["ordinal"],
            batch_key="lay-term",
            expected_edit_revision=0,
            annotations={"search_terms": ["lodging reimbursement"]},
        )
        annotated = await run.call(
            PREPARE,
            action="finalize",
            generation_id=annotated["id"],
            expected_edit_revision=annotation["edit_revision"],
        )
        assert annotated["chunk_count"] == local["chunk_count"]
        assert (
            await run.call(INSPECT, action="generation", generation_id=local["id"])
        ) == local
        await run.call(
            INDEX, action="build", profile="enriched", generation_id=annotated["id"]
        )
        ann_scope = document_scope(annotated)
        comparison = {
            "action": "search",
            "query": {"text": "lodging reimbursement", "mode": "ALL_TERMS"},
        }
        assert not (await run.call(SEARCH, **comparison, scope=local_scope))["hits"]
        enriched = await run.call(SEARCH, **comparison, scope=ann_scope, enriched=True)
        assert enriched["hits"][0]["matched_channels"] == ["host_terms"], enriched
        assert (
            enriched["hits"][0]["heading_path"]
            == (
                await run.call(
                    EVIDENCE,
                    action="read_chunk",
                    scope=local_scope,
                    chunk_id=parent_first["chunk_id"],
                )
            )["evidence"]["heading_path"]
        )
        comparison_context = await run.call(
            EVIDENCE,
            action="expand",
            scope=ann_scope,
            chunk_ids=[enriched["hits"][0]["chunk_id"]],
        )
        assert comparison_context["items"]

        run.group = "setup"
        endorse = await run.call(
            PREPARE,
            action="start",
            strategy="LOCAL",
            extraction_id=endorse_extraction,
            operation_key="endorse",
        )
        other_scope = document_scope(endorse)
        assert (
            await run.call(SEARCH, action="search", scope=other_scope, query=query)
        )["scope_status"]["index_coverage"] == "UNAVAILABLE"
        await run.call(
            INDEX, action="build", generation_id=endorse["id"], profile="source_only"
        )
        person = await run.call("create_person", full_name="Taylor Sample")
        policy_number = "CEDAR-STDIO-01"
        registration = await run.call(
            "register_policy",
            display_name="Cedar Harbor training",
            insurer_name="Cedar Harbor Mutual",
            policy_number=policy_number,
            policyholder_id=person["id"],
            period={
                "start_date": "2026-01-01",
                "end_date_exclusive": "2027-01-01",
                "currency_code": "INR",
            },
        )
        version = registration["version"]["id"]
        pool = await run.call(
            "create_coverage_pool",
            period_id=registration["period"]["id"],
            name="Training benefit",
        )
        await run.call(
            "configure_policy_draft",
            change={
                "kind": "entitlement",
                "version_id": version,
                "pool_id": pool["id"],
                "amount_minor": 35_000_000,
                "currency_code": "INR",
            },
        )
        await run.call(
            "configure_policy_draft",
            change={
                "kind": "member",
                "version_id": version,
                "member": {"person_id": person["id"], "coverage_pool_id": pool["id"]},
            },
        )
        for pin in (doc, endorse_doc, schedule, rider):
            await run.call(
                "associate_document",
                target="policy_version",
                target_id=version,
                revision_id=pin["revision_id"],
            )
        selected = [
            {"revision_id": doc["revision_id"], "generation_id": local["id"]},
            {"revision_id": endorse_doc["revision_id"], "generation_id": endorse["id"]},
        ]
        draft = {
            "kind": "draft_policy",
            "policy_version_id": version,
            "selections": selected,
        }
        assert (await run.call(SEARCH, action="search", scope=draft, query=query))[
            "scope_status"
        ]["index_coverage"] == "PARTIAL"
        await run.call("publish_policy_version", version_id=version)

        run.group = "E published manifest"
        seal_args = {"action": "seal_manifest", "policy_version_id": version}
        await run.call(INDEX, **seal_args, selections=selected, error="domain_invalid")
        manifest = await run.call(
            INDEX,
            **seal_args,
            selections=selected
            + [
                {"revision_id": pin["revision_id"], "gap": gap}
                for pin, gap in [
                    (schedule, "NO_READY_EXTRACTION"),
                    (rider, "SOURCE_UNAVAILABLE"),
                ]
            ],
        )
        assert len(manifest["entries"]) == 4
        assert (await run.call(INSPECT, action="manifests", policy_version_id=version))[
            "items"
        ][0]["id"] == manifest["id"]
        assert (
            await run.call(INSPECT, action="manifest", manifest_id=manifest["id"])
            == manifest
        )
        run.group = "published discovery from policy number"
        scope, inventory = await discover_published_scope(run, policy_number)
        assert scope["policy_version_id"] == version
        assert scope["manifest_id"] == manifest["id"]
        assert len(inventory["pins"]) == 4
        published = await run.call(
            SEARCH,
            action="search",
            scope=scope,
            query=query,
            limit=3,
            revision_filter=doc["revision_id"],
        )
        assert published["scope_status"]["gap_count"] == 2
        assert published["hits"] and {
            hit["generation_id"] for hit in published["hits"]
        } == {local["id"]}

        run.group = "F search, read and expand"
        found = await run.call(
            SEARCH,
            action="search",
            scope=scope,
            limit=3,
            query={"mode": "PHRASE", "text": "room accommodation"},
        )
        seed = found["hits"][0]
        page = await run.call(
            EVIDENCE, action="read_chunk", scope=scope, chunk_id=seed["chunk_id"]
        )
        assert page["evidence"]["generation_id"] == local["id"]
        while page["next_cursor"]:
            page = await run.call(
                EVIDENCE,
                action="read_chunk",
                scope=scope,
                chunk_id=seed["chunk_id"],
                cursor=page["next_cursor"],
            )
        context = await run.call(
            EVIDENCE, action="expand", scope=scope, chunk_ids=[seed["chunk_id"]]
        )
        assert context["items"]
        assert any(
            link["origin"] == "SOURCE_EXPLICIT" for link in context["references"]
        )
        assert size(found) <= 16 * 1024 and size(context) <= 24 * 1024
        counts["search_plus_expansion_structured_bytes"] = size(found) + size(context)
        ambiguous = await run.call(
            SEARCH, action="lookup_clause", scope=scope, clause="3.2"
        )
        assert ambiguous["status"] == "AMBIGUOUS", ambiguous

        run.group = "security"
        changed = [
            {
                "revision_id": entry["document_revision_id"],
                "generation_id": annotated["id"]
                if entry["generation_id"] == local["id"]
                else entry["generation_id"],
                "gap": entry["gap"],
            }
            for entry in manifest["entries"]
        ]
        alternative = await run.call(INDEX, **seal_args, selections=changed)
        assert alternative["id"] != manifest["id"]
        alternative_scope = {**scope, "manifest_id": alternative["id"]}
        await run.call(
            EVIDENCE,
            action="replay",
            scope=alternative_scope,
            evidence_ref=seed["evidence_ref"],
            error="domain_invalid",
        )
        foreign = {**local_scope, "generation_id": endorse["id"]}
        for action, fields in (
            ("search", {"query": query}),
            ("lookup_clause", {"clause": "3.2"}),
        ):
            await run.call(
                SEARCH, action=action, scope=foreign, error="domain_invalid", **fields
            )
        await run.call(
            SEARCH,
            action="search",
            scope=local_scope,
            query=query,
            revision_filter=endorse_doc["revision_id"],
            error="domain_invalid",
        )
        await run.call(
            EVIDENCE,
            action="replay",
            scope=other_scope,
            evidence_ref=historical["evidence_ref"],
            error="domain_invalid",
        )
        await run.call(
            EVIDENCE,
            action="expand",
            scope=other_scope,
            chunk_ids=[seed["chunk_id"]],
            error="not_found",
        )
        await run.call(
            SEARCH,
            **hit_args,
            cursor=hits["next_cursor"][:-6] + "tamper",
            error="domain_invalid",
        )
        await run.call(
            EVIDENCE,
            action="replay",
            scope=local_scope,
            evidence_ref=historical["evidence_ref"][:-6] + "tamper",
            error="domain_invalid",
        )

    with closing(sqlite3.connect(root / "database/claimiq.db")) as database:
        database.execute("DROP TABLE policy_fts")
    async with client(root) as conn:
        run.client = conn
        run.seq = 1
        run.group = "G historical replay"
        replay = await run.call(
            EVIDENCE,
            action="replay",
            scope=local_scope,
            evidence_ref=historical["evidence_ref"],
        )
        assert (
            replay["method"] == "EXACT_REPLAY"
            and replay["excerpt"] == historical["excerpt"]
        )
        await run.call(SEARCH, **hit_args, error="incompatible_schema")

    return {"discovery": counts, "workflows": run.groups}


if __name__ == "__main__":
    installed = Path(claimiq.__file__).resolve()
    assert installed.is_relative_to(Path(sys.prefix).resolve()), installed
    assert not installed.is_relative_to(Path(__file__).resolve().parents[1]), installed
    with TemporaryDirectory(prefix="ciq-e-") as scratch:
        print(json.dumps(asyncio.run(scenario(Path(scratch))), indent=2))

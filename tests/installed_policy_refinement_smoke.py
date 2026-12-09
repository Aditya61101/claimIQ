"""Verify Stage 5F through a disposable SDK stdio server, including from a wheel."""

import asyncio
import json
import runpy
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import claimiq
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.policy_intelligence.context_contracts import ChunkRead, ChunkReads
from claimiq.policy_intelligence.retrieval_contracts import SearchQueries, SearchRequest

_stage = runpy.run_path(str(Path(__file__).with_name("installed_policy_mcp_smoke.py")))
Run, client, intake = (_stage[name] for name in ("Run", "client", "intake"))
size, proposal = (_stage[name] for name in ("size", "proposal"))
INSPECT, PREPARE, INDEX, SEARCH, EVIDENCE = (
    _stage[name] for name in ("INSPECT", "PREPARE", "INDEX", "SEARCH", "EVIDENCE")
)


def latency(root, scope, queries, selections):
    with create_application(Settings(data_dir=root)) as app:
        retrieval = app.services.policy_retrieval
        samples = {}
        operations = {
            "individual_search": lambda: tuple(
                retrieval.search(SearchRequest(scope=scope, query=query, limit=3))
                for query in queries
            ),
            "batch_search": lambda: retrieval.search_many(
                SearchQueries(scope=scope, queries=queries, limit=3)
            ),
            "individual_reads": lambda: tuple(
                retrieval.read_chunk(ChunkRead(scope=scope, **item))
                for item in selections
            ),
            "batch_reads": lambda: retrieval.read_chunks(
                ChunkReads(scope=scope, items=selections)
            ),
        }
        for name, operation in operations.items():
            operation()
            durations = []
            for _ in range(5):
                start = perf_counter()
                operation()
                durations.append((perf_counter() - start) * 1000)
            samples[name] = round(sorted(durations)[2], 2)
        return samples


async def scenario(scratch: Path):
    root = scratch / "workspace"
    handoff = scratch / "historical.json"
    run = Run()
    async with client(root) as conn:
        run.client = conn
        await run.call("initialize_workspace")
        await run.call("prepare_document_inbox")
        inbox = root / "inbox"
        runpy.run_path(str(_stage["FIXTURES"]))["materialize"](inbox)
        wording, extraction_id = await intake(
            run, inbox, "wording.pdf", "POLICY_WORDING"
        )
        endorsement, endorse_id = await intake(
            run, inbox, "endorsement.pdf", "ENDORSEMENT"
        )
        rider, _ = await intake(
            run, inbox, "rider-placeholder.txt", "POLICY_WORDING", extract=False
        )

        host = await run.call(
            PREPARE,
            action="start",
            strategy="HOST",
            extraction_id=extraction_id,
            operation_key="grouped-5f",
        )
        pages = []
        next_block = host["next_block"]
        while next_block:
            page = await run.call(
                INSPECT,
                action="source_catalog",
                generation_id=host["id"],
                start=next_block,
            )
            pages.extend(page["blocks"])
            next_block = page["next_block"]

        def anchor(text):
            return next(
                row["ref"]
                for row in pages
                if row["piece"]["text"].strip().startswith(text)
            )

        first = proposal(pages[0]["ref"], pages[-1]["ref"])
        first["printed_clauses"] = [
            {"label": "1.1", "anchor": anchor("1.1 A qualifying")},
            {"label": "1.2", "anchor": anchor("1.2 A monitored")},
            {
                "label": "3.2",
                "anchor": anchor("3.2 The facility"),
                "section_path": [
                    {"label": "3. Conditions", "anchor": anchor("3. Conditions")}
                ],
            },
            {
                "label": "3.2",
                "anchor": anchor("3.2 Overseas"),
                "section_path": [
                    {"label": "5. Overseas addendum", "anchor": anchor("5. Overseas")}
                ],
            },
            {"label": "4.1", "anchor": anchor("4.1 An observation")},
        ]
        submit_args = {
            "action": "submit",
            "generation_id": host["id"],
            "batch_key": "clauses",
            "expected_edit_revision": 0,
        }
        await run.call(
            PREPARE,
            **submit_args,
            chunks=[
                {
                    **first,
                    "printed_clauses": [
                        {"label": "8.5", "anchor": anchor("1.1 A qualifying")}
                    ],
                }
            ],
            error="domain_invalid",
        )
        receipt = await run.call(PREPARE, **submit_args, chunks=[first])
        assert (
            await run.call(PREPARE, **submit_args, chunks=[first], retry=True)
            == receipt
        )
        grouped = await run.call(
            PREPARE,
            action="finalize",
            generation_id=host["id"],
            expected_edit_revision=receipt["edit_revision"],
        )
        await run.call(
            INDEX, action="build", generation_id=grouped["id"], profile="source_only"
        )
        grouped_scope = _stage["document_scope"](grouped)
        for label in ("1.1", "1.2"):
            found = await run.call(
                SEARCH, action="lookup_clause", scope=grouped_scope, clause=label
            )
            assert found["status"] == "RESOLVED"
            assert found["candidates"][0]["label"]["text"] == label
            assert found["candidates"][0]["chunk_id"] == receipt["chunk_ids"][0]
        repeated = await run.call(
            SEARCH,
            action="lookup_clause",
            scope=grouped_scope,
            clause="3.2",
            document_hint=wording["document_id"],
        )
        assert repeated["status"] == "AMBIGUOUS"
        assert (
            len({row["label"]["span"]["start"] for row in repeated["candidates"]}) == 2
        )
        narrowed = await run.call(
            SEARCH,
            action="lookup_clause",
            scope=grouped_scope,
            clause="3.2",
            section_hint="5. Overseas addendum",
        )
        assert narrowed["status"] == "RESOLVED"
        context = await run.call(
            EVIDENCE,
            action="expand",
            scope=grouped_scope,
            chunk_ids=receipt["chunk_ids"],
        )
        assert any(
            ref["clause"] == "4.1"
            and ref["status"] == "RESOLVED"
            and "apply" in "".join(piece["text"] for piece in ref["anchor"])
            for ref in context["references"]
        ), context["references"]

        person = await run.call("create_person", full_name="Taylor Sample")
        registered = await run.call(
            "register_policy",
            display_name="Cedar Harbor lifecycle",
            insurer_name="Synthetic",
            policyholder_id=person["id"],
            period={
                "start_date": "2026-01-01",
                "end_date_exclusive": "2027-01-01",
                "currency_code": "INR",
            },
        )
        original, period = registered["version"]["id"], registered["period"]["id"]
        pool = await run.call(
            "create_coverage_pool", period_id=period, name="Training pool"
        )
        await run.call(
            "configure_policy_draft",
            change={
                "kind": "entitlement",
                "version_id": original,
                "pool_id": pool["id"],
                "amount_minor": 35000000,
                "currency_code": "INR",
            },
        )
        await run.call(
            "configure_policy_draft",
            change={
                "kind": "member",
                "version_id": original,
                "member": {"person_id": person["id"], "coverage_pool_id": pool["id"]},
            },
        )
        for pin in (wording, rider):
            await run.call(
                "associate_document",
                target="policy_version",
                target_id=original,
                revision_id=pin["revision_id"],
            )
        await run.call("publish_policy_version", version_id=original)
        choices = [
            {"revision_id": wording["revision_id"], "generation_id": grouped["id"]},
            {"revision_id": rider["revision_id"], "gap": "SOURCE_UNAVAILABLE"},
        ]
        manifest = await run.call(
            INDEX,
            action="seal_manifest",
            policy_version_id=original,
            selections=choices,
        )
        original_scope = {
            "kind": "published_policy",
            "policy_version_id": original,
            "manifest_id": manifest["id"],
        }
        status = await run.call(INSPECT, action="scope", scope=original_scope)
        assert status["status"]["index_coverage"] == "PARTIAL"
        assert status["status"]["gaps"][0]["gap"] == "SOURCE_UNAVAILABLE"
        lexical = (
            await run.call(
                SEARCH,
                action="search",
                scope=original_scope,
                query={"text": "qualifying admission"},
            )
        )["hits"][0]
        page = await run.call(
            EVIDENCE,
            action="read_chunk",
            scope=original_scope,
            chunk_id=lexical["chunk_id"],
        )
        assert page["next_cursor"]
        contextual = (
            await run.call(
                EVIDENCE,
                action="read_chunk",
                scope=original_scope,
                chunk_id=lexical["chunk_id"],
                cursor=page["next_cursor"],
            )
        )["evidence"]
        handoff.write_bytes(
            json.dumps(
                {
                    "scope": original_scope,
                    "hits": [lexical, contextual],
                },
                ensure_ascii=False,
            ).encode("utf-8")
        )

        successor = {
            "period_id": period,
            "predecessor_id": original,
            "kind": "ENDORSEMENT",
            "effective_from": "2026-07-01",
            "endorsement_reference": "DEMO-581-A",
        }
        await run.call(
            "create_policy_successor_draft",
            **{
                **successor,
                "effective_from": "2027-01-01",
            },
            error="domain_invalid",
        )
        draft = await run.call("create_policy_successor_draft", **successor)
        stale = await run.call("create_policy_successor_draft", **successor)
        assert draft["status"] == "DRAFT" and draft["supersedes_version_id"] == original
        assert (await run.call("get_policy_version", version_id=draft["id"]))["members"]
        await run.call(
            "associate_document",
            target="policy_version",
            target_id=draft["id"],
            revision_id=endorsement["revision_id"],
        )
        await run.call("publish_policy_version", version_id=draft["id"])
        await run.call(
            "publish_policy_version", version_id=stale["id"], error="domain_conflict"
        )
        endorsed = await run.call(
            PREPARE,
            action="start",
            strategy="LOCAL",
            extraction_id=endorse_id,
            operation_key="v2",
        )
        await run.call(
            INDEX, action="build", generation_id=endorsed["id"], profile="source_only"
        )
        choices = choices + [
            {
                "revision_id": endorsement["revision_id"],
                "generation_id": endorsed["id"],
            },
        ]
        later = await run.call(
            INDEX,
            action="seal_manifest",
            policy_version_id=draft["id"],
            selections=choices,
        )
        later_scope = {
            "kind": "published_policy",
            "policy_version_id": draft["id"],
            "manifest_id": later["id"],
        }
        lookup = {"action": "lookup_clause", "clause": "9.2"}
        assert (await run.call(SEARCH, **lookup, scope=later_scope))[
            "status"
        ] == "RESOLVED"
        assert (await run.call(SEARCH, **lookup, scope=original_scope))[
            "status"
        ] == "UNRESOLVED"
        correction = await run.call(
            "create_policy_successor_draft",
            **{
                **successor,
                "predecessor_id": draft["id"],
                "kind": "CORRECTION",
            },
        )
        await run.call("publish_policy_version", version_id=correction["id"])
        corrected = await run.call(
            INDEX,
            action="seal_manifest",
            policy_version_id=correction["id"],
            selections=choices,
        )
        assert len({corrected["id"], later["id"], manifest["id"]}) == 3
        history = await run.call(
            INSPECT, action="policy_versions", period_id=period, limit=2
        )
        more = await run.call(
            INSPECT,
            action="policy_versions",
            period_id=period,
            limit=2,
            offset=history["next_offset"],
        )
        assert {item["id"] for item in (*history["items"], *more["items"])} == {
            original,
            draft["id"],
            stale["id"],
            correction["id"],
        }

        child = await run.call(
            PREPARE,
            action="start",
            strategy="REFINED",
            extraction_id=extraction_id,
            operation_key="child-5f",
            parent_generation_id=grouped["id"],
        )
        annot = await run.call(
            PREPARE,
            action="annotate",
            generation_id=child["id"],
            ordinal=1,
            batch_key="ann",
            expected_edit_revision=0,
            annotations={"search_terms": ["hospital lodging"]},
        )
        child = await run.call(
            PREPARE,
            action="finalize",
            generation_id=child["id"],
            expected_edit_revision=annot["edit_revision"],
        )
        assert child["chunk_count"] == grouped["chunk_count"] == 1
        checked = await run.call(
            SEARCH,
            action="lookup_clause",
            scope=_stage["document_scope"](child),
            clause="3.2",
        )
        assert [item["label"] for item in checked["candidates"]] == [
            item["label"] for item in repeated["candidates"]
        ]
        local = await run.call(
            PREPARE,
            action="start",
            strategy="LOCAL",
            extraction_id=extraction_id,
            operation_key="local-5f",
        )
        await run.call(
            INDEX, action="build", generation_id=local["id"], profile="source_only"
        )
        local_scope = _stage["document_scope"](local)

    async with client(root) as conn:
        run.client = conn
        original_values = json.loads(handoff.read_bytes())
        for hit in original_values["hits"]:
            request = {
                "action": "replay",
                "scope": original_values["scope"],
                "evidence_ref": hit["evidence_ref"],
            }
            replay = await run.call(EVIDENCE, **request)
            assert replay["evidence_ref"] == hit["evidence_ref"]
            assert replay["excerpt"] == hit["excerpt"]
            for token, reason in (
                (hit["evidence_ref"] + "\n", "malformed_locator"),
                (
                    ("A" if hit["evidence_ref"][0] != "A" else "B")
                    + hit["evidence_ref"][1:],
                    "invalid_locator_signature",
                ),
            ):
                assert (
                    await run.call(
                        EVIDENCE,
                        **{
                            **request,
                            "evidence_ref": token,
                        },
                        error="domain_invalid",
                    )
                )["reason"] == reason
            assert (
                await run.call(
                    EVIDENCE,
                    **{
                        **request,
                        "scope": later_scope,
                    },
                    error="domain_invalid",
                )
            )["reason"] == "locator_scope_mismatch"

        queries = [
            {"text": "qualifying admission"},
            {"text": "monitored transfer"},
            {"text": "room accommodation"},
            {"text": "evacuation"},
        ]
        run.group = "individual_search"
        start = perf_counter()
        single = [
            await run.call(
                SEARCH, action="search", scope=local_scope, query=query, limit=3
            )
            for query in queries
        ]
        run.groups[run.group]["sdk_elapsed_ms"] = round(
            (perf_counter() - start) * 1000, 2
        )
        run.group = "batch_search"
        start = perf_counter()
        batch = await run.call(
            SEARCH, action="search_many", scope=local_scope, queries=queries, limit=3
        )
        run.groups[run.group]["sdk_elapsed_ms"] = round(
            (perf_counter() - start) * 1000, 2
        )
        assert size(batch) <= 24 * 1024 and not batch["response_truncated"]
        for group, expected in zip(batch["queries"], single, strict=True):
            assert [ref["rank"] for ref in group["hits"]] == [
                hit["rank"] for hit in expected["hits"]
            ]
            for ref, hit in zip(group["hits"], expected["hits"], strict=True):
                shared = batch["evidence"][ref["evidence_index"]]
                assert (shared["chunk_id"], shared["excerpt"]) == (
                    hit["chunk_id"],
                    hit["excerpt"],
                )
                assert ref["matched_channels"] == hit["matched_channels"]
        selections = [
            {"chunk_id": chunk}
            for chunk in list(
                dict.fromkeys(
                    hit["chunk_id"] for result in single for hit in result["hits"]
                )
            )[:4]
        ]
        assert len(selections) == 4
        run.group = "individual_reads"
        start = perf_counter()
        reads = [
            await run.call(EVIDENCE, action="read_chunk", scope=local_scope, **selector)
            for selector in selections
        ]
        run.groups[run.group]["sdk_elapsed_ms"] = round(
            (perf_counter() - start) * 1000, 2
        )
        run.group = "batch_reads"
        start = perf_counter()
        many = await run.call(
            EVIDENCE, action="read_chunks", scope=local_scope, items=selections
        )
        run.groups[run.group]["sdk_elapsed_ms"] = round(
            (perf_counter() - start) * 1000, 2
        )
        for actual, expected in zip(many["items"], reads, strict=True):
            assert actual["status"] == "RETURNED"
            assert (
                actual["page"]["evidence"]["evidence_ref"]
                == expected["evidence"]["evidence_ref"]
            )
            assert actual["page"]["next_cursor"] == expected["next_cursor"]
        run.group = "batch_validation"
        duplicates = await run.call(
            SEARCH,
            action="search_many",
            scope=local_scope,
            queries=[queries[0], queries[0]],
            limit=3,
        )
        assert duplicates["queries"][0]["hits"] == duplicates["queries"][1]["hits"]
        assert len(duplicates["evidence"]) == len(duplicates["queries"][0]["hits"])
        await run.call(
            SEARCH,
            action="search_many",
            scope=local_scope,
            queries=queries * 2,
            error="domain_invalid",
        )
        await run.call(
            SEARCH,
            action="search_many",
            scope=local_scope,
            queries=[{"text": "#"}],
            error="domain_invalid",
        )
        await run.call(
            EVIDENCE,
            action="read_chunks",
            scope=local_scope,
            items=selections * 2,
            error="domain_invalid",
        )
        await run.call(
            EVIDENCE,
            action="read_chunks",
            scope=local_scope,
            items=[*selections, {"chunk_id": lexical["chunk_id"]}],
            error="not_found",
        )
        bounded = await run.call(
            EVIDENCE,
            action="read_chunks",
            scope=grouped_scope,
            items=[{"chunk_id": lexical["chunk_id"]}] * 6,
        )
        assert size(bounded) <= 24 * 1024
    return {
        "workflows": {
            name: run.groups[name]
            for name in (
                "individual_search",
                "batch_search",
                "individual_reads",
                "batch_reads",
            )
        },
        "application_median_ms": latency(root, local_scope, queries, selections),
    }


if __name__ == "__main__":
    installed = Path(claimiq.__file__).resolve()
    assert installed.is_relative_to(Path(sys.prefix).resolve())
    assert not installed.is_relative_to(Path(__file__).resolve().parents[1])
    with TemporaryDirectory(prefix="ciq-f-") as scratch:
        print(json.dumps(asyncio.run(scenario(Path(scratch))), indent=2))

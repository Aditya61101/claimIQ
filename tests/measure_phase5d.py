"""Private-to-the-scorer synthetic cases. Runs only against disposable workspaces."""

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import DocumentType, PolicyVersionType
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit
from claimiq.extraction.structured import PolicySchedule, StructuredSubmission
from claimiq.extraction.types import UnitState
from claimiq.policy_intelligence.context_contracts import ContextExpansion
from claimiq.policy_intelligence.contracts import (
    BlockRange,
    CandidateRelation,
    ChunkProposal,
    FinalizeGeneration,
    HostAnnotations,
    HostBatch,
    PrintedLabel,
    RefinementBatch,
    RelationKind,
    StartGeneration,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    ManifestSelection,
    PublishedScope,
)
from claimiq.policy_intelligence.retrieval_types import GapReason, QueryMode
from claimiq.policy_intelligence.types import ChunkOrigin
from claimiq.services.contracts import DocumentInput
from reportlab.pdfgen import canvas
from sqlalchemy import event

from test_policy_intelligence import _blocks
from test_policy_retrieval import (
    document_scope,
    manifest,
    register,
    request,
    selection,
    source,
)

STRATEGIES = {
    "A": ("local", False, False),
    "B": ("host", False, False),
    "C": ("local", False, True),
    "D": ("host", True, True),
    "E": ("refine", True, True),
    "F": ("annotation_only", True, True),
}
FIXTURES = Path(__file__).parent / "fixtures" / "phase5b"


def contents(number):
    cap = 5000 + number * 125
    replacement = cap + 750
    wording = (
        f"SECTION BENEFITS\n1.1 Room rent and proportionate deduction\n"
        f"Room cap INR {cap} per day. See clause 7.1. The proportionate deduction",
        " uses the eligible tariff ratio.\n"
        "2.1 Co-payment and deductible\nMember pays 15% co-payment. "
        "Deductible INR 1,250.\n"
        "3.1 Waiting periods\nWaiting period is 24 months.\n"
        "4.1 Consumables and exclusions\n"
        "Consumables and non-medical items are excluded. "
        "See clause 6.1.\n"
        + ("The wording describes routine processing. " * 15)
        + "\nThe exclusion has an exception for emergency kits.\n"
        "5.1 Surgical sub-limits\nCataract sub-limit INR 22,000.\n"
        "6.1 Exception\nEmergency kits are covered after admission.\n"
        "7.1 Definition of eligible tariff\n"
        "Eligible tariff means the shared room rate.\n"
        "SECTION OTHER BENEFITS\n8.1 Additional terms\nSee clause 7.1.\n"
        "7.1 Definition of transfer tariff\nTransfer tariff means ambulance rate.",
    )
    schedule = (
        (
            ("Benefit", "Amount"),
            ("Room category", "Shared room"),
            ("Room rent limit", f"INR {cap} per day"),
            ("Co-payment", "15%"),
        ),
    )
    endorsement = (
        f"1.1 Room rent change\nThe new room cap is INR {replacement}. "
        "See clause 1.1 of the wording."
    )
    return wording, schedule, endorsement, cap, replacement


def cases(cap, replacement):
    # Values are source strings and exact source slots, never generation or chunk IDs.
    return [
        (
            "Room rent proportionate deduction",
            (
                ("wording", f"Room cap INR {cap} per day."),
                ("wording", "uses the eligible tariff ratio."),
            ),
            False,
        ),
        ("room category", (("schedule", "Shared room"),), False),
        (
            "co-payment deductible",
            (
                ("wording", "Member pays 15% co-payment."),
                ("wording", "Deductible INR 1,250."),
            ),
            False,
        ),
        ("waiting period", (("wording", "Waiting period is 24 months."),), False),
        (
            "consumables non-medical items",
            (
                ("wording", "Consumables and non-medical items are excluded."),
                ("wording", "Emergency kits are covered after admission."),
            ),
            False,
        ),
        (
            "cataract surgical sub-limit",
            (("wording", "Cataract sub-limit INR 22,000."),),
            False,
        ),
        (
            "eligible tariff definition",
            (("wording", "Eligible tariff means the shared room rate."),),
            False,
        ),
        (
            "emergency kits",
            (
                ("wording", "The exclusion has an exception for emergency kits."),
                ("wording", "Emergency kits are covered after admission."),
            ),
            False,
        ),
        (
            "new room cap",
            (("endorsement", f"The new room cap is INR {replacement}."),),
            False,
        ),
        ("lodging ceiling", (("wording", f"Room cap INR {cap} per day."),), True),
        ("patient contribution", (("wording", "Member pays 15% co-payment."),), True),
        ("eligibility delay", (("wording", "Waiting period is 24 months."),), True),
        (
            "disposable supplies",
            (("wording", "Consumables and non-medical items are excluded."),),
            True,
        ),
        (
            "eye operation allowance",
            (("wording", "Cataract sub-limit INR 22,000."),),
            True,
        ),
        (
            "transport pricing",
            (("wording", "Transfer tariff means ambulance rate."),),
            True,
        ),
        ("second hospital vacation", (), True),
        ("dental implant maximum", (), False),
        ("missing rider cap", (), False),
    ]


def annotations(text):
    lower = text.lower()
    concepts = {
        "room cap": ("lodging ceiling",),
        "co-payment": ("patient contribution",),
        "waiting period": ("eligibility delay",),
        "consumables": ("disposable supplies",),
    }
    topics = tuple(
        label for key, labels in concepts.items() if key in lower for label in labels
    )
    links = (
        (CandidateRelation(kind=RelationKind.EXCEPTION, clause="6.1"),)
        if "consumables" in lower
        else ()
    )
    return HostAnnotations(topics=topics, relationships=links)


def proposals(prep, parent, *, split):
    blocks = _blocks(prep, parent.id)
    result = []
    for row in prep.list_chunks(parent.id).items:
        view = prep.get_chunk(parent.id, row.id)
        label = view.metadata.printed_clause
        lower, upper = row.first_block, row.last_block
        windows = [(lower, upper)]
        if split and label and label.label == "1.1" and upper - lower >= 2:
            windows = [(lower, lower + 1), (lower + 2, upper)]
        group = []
        for first, last in windows:
            selected = blocks[first - 1 : last]
            anchored = None
            if label:
                for block in selected:
                    span = block.piece.span
                    if (
                        span.segment_id == label.span.segment_id
                        and span.start <= label.span.start < span.end
                    ):
                        anchored = PrintedLabel(label=label.label, anchor=block.ref)
                        break
            group.append(
                ChunkProposal(
                    ranges=(BlockRange(first=selected[0].ref, last=selected[-1].ref),),
                    printed_clause=anchored,
                    annotations=annotations(
                        "".join(block.piece.text for block in selected)
                    ),
                )
            )
        result.append(tuple(group))
    return result


def make_generations(app, extraction, *, annotation_only=False):
    prep = app.services.policy_intelligence
    local = prep.run_local(
        prep.start(
            extraction,
            StartGeneration(
                operation_key="local",
                origin=ChunkOrigin.LOCAL,
            ),
        ).id
    )
    candidate = proposals(prep, local, split=True)
    host = prep.start(
        extraction, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
    )
    chunks = tuple(p for group in candidate for p in group)
    revision = 0
    for offset in range(0, len(chunks), 32):
        receipt = prep.submit(
            host.id,
            HostBatch(
                batch_key=f"host-{offset}",
                expected_edit_revision=revision,
                chunks=chunks[offset : offset + 32],
            ),
        )
        revision = receipt.edit_revision
    host = prep.finalize(host.id, FinalizeGeneration(expected_edit_revision=revision))
    refined = prep.start(
        extraction,
        StartGeneration(
            operation_key="refined",
            origin=ChunkOrigin.REFINED,
            parent_generation_id=local.id,
        ),
    )
    staged = 0
    for ordinal, group in enumerate(candidate, 1):
        if len(group) > 1 or any(
            p.annotations.topics or p.annotations.relationships for p in group
        ):
            receipt = prep.submit_refinement(
                refined.id,
                RefinementBatch(
                    batch_key=f"window-{ordinal}",
                    expected_edit_revision=staged,
                    first_ordinal=ordinal,
                    last_ordinal=ordinal,
                    chunks=group,
                ),
            )
            staged = receipt.edit_revision
    refined = prep.finalize(
        refined.id, FinalizeGeneration(expected_edit_revision=staged)
    )
    generations = {"local": local, "host": host, "refine": refined}
    effort = (revision, staged, 0)
    if annotation_only:
        child = prep.start(
            extraction,
            StartGeneration(
                operation_key="benchmark-annotation-only",
                origin=ChunkOrigin.REFINED,
                parent_generation_id=local.id,
            ),
        )
        edit = 0
        for ordinal, group in enumerate(proposals(prep, local, split=False), 1):
            (unchanged,) = group
            if unchanged.annotations.topics or unchanged.annotations.relationships:
                receipt = prep.annotate(
                    child.id,
                    ordinal=ordinal,
                    batch_key=f"annotation-{ordinal}",
                    expected_edit_revision=edit,
                    annotations=unchanged.annotations,
                )
                edit = receipt.edit_revision
        child = prep.finalize(child.id, FinalizeGeneration(expected_edit_revision=edit))
        assert child.chunk_count == local.chunk_count
        generations["annotation_only"] = child
        effort = (revision, staged, edit)
    return generations, effort


def ingest(app, root, version, kind, text, table=None):
    svc = app.services
    paginated = len(text) > 1
    path = root / (kind + (".pdf" if paginated else ".txt"))
    if paginated:
        pdf = canvas.Canvas(str(path), invariant=True)
        for index, part in enumerate(text):
            pdf.drawString(20, 780, f"Synthetic page {index + 1}")
            for line, value in enumerate(part.splitlines(), 1):
                pdf.drawString(20, 780 - 12 * line, value[:150])
            pdf.showPage()
        pdf.save()
    else:
        path.write_text(text[0], encoding="utf-8")
    doc_type = {
        "wording": DocumentType.POLICY_WORDING,
        "schedule": DocumentType.POLICY_SCHEDULE,
        "endorsement": DocumentType.ENDORSEMENT,
        "missing": DocumentType.OTHER,
    }[kind]
    document = svc.documents.import_policy(
        version,
        path,
        DocumentInput(
            display_name=kind,
            document_type=doc_type,
        ),
    )
    if kind == "missing":
        return document.revision.id, None
    started = svc.extractions.start(document.revision.id)
    if paginated and started.coverage.independently_known_units is None:
        started = svc.extractions.new_version(started.extraction.id)
    extraction = started.extraction.id
    raw = tuple(
        SourceUnit(
            position=index,
            key=f"page:{index}" if paginated else "document",
            page_number=index if paginated else None,
            state=UnitState.EXTRACTED,
            segments=(Segment(text=value, table=table[0] if table else None),),
        )
        for index, value in enumerate(text, 1)
    )
    svc.extractions.submit_raw(extraction, RawBatch(units=raw))
    if kind == "schedule":
        svc.extractions.submit_structured(
            extraction,
            StructuredSubmission(
                facts=PolicySchedule(
                    insurer_name="Synthetic insurer",
                    policy_number=f"fixture-{root.name}",
                    policyholder_name="Synthetic holder",
                    currency_code="INR",
                    coverage_start_date="2026-01-01",
                    coverage_end_date_exclusive="2027-01-01",
                )
            ),
        )
    finalized = svc.extractions.finalize(extraction)
    assert finalized.coverage.indexing_ready, (
        root.name,
        kind,
        finalized.coverage,
        finalized.local_warnings,
    )
    return document.revision.id, extraction


def surfaces(app, extraction):
    result = {}
    for unit in app.services.extractions.get_content(extraction).units:
        for segment in unit.segments:
            if segment.text is not None:
                result[(segment.id, None, None)] = segment.text
            for row, cells in enumerate(segment.table or (), 1):
                for col, text in enumerate(cells, 1):
                    result[(segment.id, row, col)] = text
    return result


def family(app, root, number, *, development, annotation_only=False):
    root.mkdir()
    svc = app.services
    registration = register(
        app, f"Synthetic {'dev' if development else 'held'} family {number}"
    )
    version = registration.version.id
    word, schedule, endorsement, cap, replacement = contents(number)
    # Carry one source fixture into the family generator as development material.
    seed = json.loads((FIXTURES / "wording-source.json").read_text(encoding="utf-8"))
    word = (word[0], word[1] + "\n" + seed["pages"][1]) if development else word
    if number not in {0, 20}:
        word = ("\n".join(word),)
    extracted = {
        "wording": ingest(app, root, version, "wording", word),
        "schedule": ingest(
            app, root, version, "schedule", ("8.1 Schedule\nDaily benefits.",), schedule
        ),
    }
    svc.policies.publish(version)
    successor = svc.policies.create_version(
        registration.period.id,
        version,
        PolicyVersionType.ENDORSEMENT,
        registration.period.start_date.replace(month=6),
    )
    extracted["endorsement"] = ingest(
        app, root, successor.id, "endorsement", (endorsement,)
    )
    gap, _ = ingest(app, root, successor.id, "missing", ("Missing rider attachment.",))
    svc.policies.publish(successor.id)
    source = {role: surfaces(app, ext) for role, (_, ext) in extracted.items()}
    generations = {}
    effort = [0, 0, 0]
    for role, (_, ext) in extracted.items():
        generations[role], costs = make_generations(
            app, ext, annotation_only=annotation_only
        )
        for index in range(3):
            effort[index] += costs[index]
    choices = {}
    retrieval = svc.policy_retrieval
    for preparation in generations["wording"]:
        picks = tuple(items[preparation] for items in generations.values())
        sealed = manifest(
            retrieval,
            successor.id,
            *(selection(g) for g in picks),
            ManifestSelection(revision_id=gap, gap=GapReason.SOURCE_UNAVAILABLE),
        )
        choices[preparation] = (
            PublishedScope(policy_version_id=successor.id, manifest_id=sealed.id),
            picks,
        )
    old = manifest(
        retrieval,
        version,
        selection(generations["wording"]["local"]),
        selection(generations["schedule"]["local"]),
    )
    assert old.id != choices["local"][0].manifest_id
    correction = svc.extractions.new_version(
        extracted["wording"][1],
        retain_raw=True,
        exclude_positions=frozenset(range(1, len(word) + 1)),
    ).extraction.id
    svc.extractions.submit_raw(
        correction,
        RawBatch(
            units=tuple(
                SourceUnit(
                    position=index,
                    key=f"page:{index}" if len(word) > 1 else "document",
                    page_number=index if len(word) > 1 else None,
                    state=UnitState.EXTRACTED,
                    segments=(
                        Segment(
                            text=part.replace(f"INR {cap}", "INR 987654"),
                        ),
                    ),
                )
                for index, part in enumerate(word, 1)
            )
        ),
    )
    svc.extractions.finalize(correction)
    prep = svc.policy_intelligence
    corrected = prep.run_local(
        prep.start(
            correction,
            StartGeneration(
                operation_key="corrected",
                origin=ChunkOrigin.LOCAL,
            ),
        ).id
    )
    return (
        source,
        choices,
        cases(cap, replacement),
        effort,
        corrected,
        PublishedScope(
            policy_version_id=version,
            manifest_id=old.id,
        ),
    )


def anchors(source, requirements):
    result = []
    for role, text in requirements:
        matching = [
            (key, value.index(text), value.index(text) + len(text))
            for key, value in source[role].items()
            if text in value
        ]
        assert len(matching) == 1, (role, text, matching)
        result.append(matching[0])
    return result


def intervals(pieces):
    return [
        ((p.span.segment_id, p.span.row, p.span.column), p.span.start, p.span.end)
        for p in pieces
    ]


def covers(expected, observed):
    key, start, end = expected
    cursor = start
    for left, right in sorted((a, b) for k, a, b in observed if k == key):
        if left <= cursor < right:
            cursor = right
    return cursor >= end


def run_strategy(app, strategy, families):
    mode, enriched, context = STRATEGIES[strategy]
    svc = app.services.policy_retrieval
    prep = app.services.policy_intelligence
    builds = []
    for _, choices, _, _, corrected, _ in families:
        for item in (*choices[mode][1], corrected):
            started = perf_counter()
            svc.build_index(item.id, enriched=enriched)
            builds.append(perf_counter() - started)
    scores, misses = Counter(), Counter()
    latencies, sizes = [], []
    reference_states = Counter()
    for stored, choices, queries, effort, _, previous in families:
        scope, generations = choices[mode]
        scope_ids = {
            g.id: (g.document_revision_id, g.extraction_id) for g in generations
        }
        text = {key: value for role in stored.values() for key, value in role.items()}
        cost_index = {"host": 0, "refine": 1, "annotation_only": 2}
        scores["host_batches"] += 0 if mode == "local" else effort[cost_index[mode]]
        # An endorsement pinned in the successor is out of scope in the predecessor.
        assert not svc.search(
            request(previous, "new room cap", mode=QueryMode.PHRASE)
        ).hits
        for query, required, paraphrase in queries:
            expected = anchors(stored, required)
            started = perf_counter()
            response = svc.search(
                request(scope, query, mode=QueryMode.ANY_TERMS, enriched=enriched)
            )
            expansion = (
                svc.expand(
                    ContextExpansion(
                        scope=scope,
                        chunk_ids=tuple(h.chunk_id for h in response.hits),
                        include_inferred=enriched,
                    )
                )
                if context and response.hits
                else None
            )
            latencies.append(perf_counter() - started)
            sizes.append(
                len(response.model_dump_json().encode())
                + (len(expansion.model_dump_json().encode()) if expansion else 0)
            )
            if expansion:
                reference_states.update(item.status for item in expansion.references)
            actual = [h for h in response.hits]
            if expansion:
                actual.extend(item.evidence for item in expansion.items)
            for hit in actual:
                if scope_ids.get(hit.generation_id) != (
                    hit.document_revision_id,
                    hit.extraction_id,
                ):
                    scores["leakage"] += 1
                for piece in hit.excerpt:
                    ((key, a, b),) = intervals((piece,))
                    scores["returned_pieces"] += 1
                    if key not in text or text[key][a:b] != piece.text:
                        scores["bad_pieces"] += 1
            if not expected:
                assert response.interpretation == "UNASSESSED"
                scores["unestablished"] += 1
                scores["unestablished_with_candidates"] += bool(response.hits)
                continue
            scores["answered"] += 1
            scores["paraphrases"] += paraphrase
            initial = intervals(p for h in response.hits for p in h.excerpt)
            final = intervals(p for h in actual for p in h.excerpt)
            ranked_chunks = [
                intervals(prep.get_chunk(h.generation_id, h.chunk_id).pieces)
                for h in response.hits
            ]
            whole = [i for chunk in ranked_chunks for i in chunk]
            whole_count = sum(covers(group, whole) for group in expected)
            initial_count = sum(covers(group, initial) for group in expected)
            final_count = sum(covers(group, final) for group in expected)
            relevant = [
                i
                for i, spans in enumerate(ranked_chunks, 1)
                if any(covers(group, spans) for group in expected)
            ]
            scores["recall"] += initial_count / len(expected)
            scores["chunk_recall"] += whole_count / len(expected)
            scores["precision8"] += len(relevant) / 8
            scores["returned_precision"] += len(relevant) / max(1, len(ranked_chunks))
            scores["mrr"] += 1 / relevant[0] if relevant else 0
            complete = final_count == len(expected)
            scores["complete"] += complete
            scores["paraphrase_complete"] += complete and paraphrase
            if not complete:
                category = (
                    "terminology_no_hit"
                    if not ranked_chunks
                    else "preview_or_context"
                    if whole_count > final_count
                    else "candidate_selection"
                )
                misses[category] += 1
                if f"example_{category}" not in misses:
                    misses[f"example_{category}"] = query
    assert not scores["leakage"] and not scores["bad_pieces"], scores
    count = scores["answered"]
    return {
        **{
            name: round(scores[name] / count, 4)
            for name in (
                "recall",
                "chunk_recall",
                "precision8",
                "returned_precision",
                "mrr",
                "complete",
            )
        },
        "paraphrase_complete": round(
            scores["paraphrase_complete"] / scores["paraphrases"], 4
        ),
        "strict_and_effort": {
            name: scores[name]
            for name in (
                "leakage",
                "returned_pieces",
                "bad_pieces",
                "host_batches",
                "unestablished",
                "unestablished_with_candidates",
            )
        },
        "references": dict(reference_states),
        "misses": dict(misses),
        "build_ms_median": round(median(builds) * 1000, 2),
        "search_and_context_ms_median": round(median(latencies) * 1000, 2),
        "response_bytes_median": median(sizes),
        "response_bytes_max": max(sizes),
    }


def perf(root, size):
    config = Settings(data_dir=root / "performance")
    MigrationManager(config).upgrade_to_head()
    with create_application(config) as app:
        retrieval = app.services.policy_retrieval
        builds = []
        for doc in range(size):
            # A single logical unit with many otherwise competing common terms.
            repeated = "Synthetic room rent terms include routine processing. " * 4
            wording = "\n".join(
                f"{i}.1 Room rent and waiting period\n{repeated} INR {4000 + doc + i}."
                for i in range(1, 99)
            )
            _, generation = source(app, root, f"load-{doc}", wording)
            if doc == 0:
                scope = document_scope(generation)
                selected = generation
            started = perf_counter()
            retrieval.build_index(generation.id)
            builds.append(perf_counter() - started)
        prep = app.services.policy_intelligence
        target = prep.list_chunks(selected.id).items[0]
        begin = f"v1:{selected.extraction_id.hex}:{target.first_block}"
        end = f"v1:{selected.extraction_id.hex}:{target.last_block}"
        stage_times, finalize_times = [], []
        for run in range(3):
            child = prep.start(
                selected.extraction_id,
                StartGeneration(
                    operation_key=f"timed-refinement-{run}",
                    origin=ChunkOrigin.REFINED,
                    parent_generation_id=selected.id,
                ),
            )
            proposal = ChunkProposal(
                ranges=(BlockRange(first=begin, last=end),),
                annotations=HostAnnotations(topics=("lodging ceiling",)),
            )
            started = perf_counter()
            prep.submit_refinement(
                child.id,
                RefinementBatch(
                    batch_key="one-window",
                    expected_edit_revision=0,
                    first_ordinal=1,
                    last_ordinal=1,
                    chunks=(proposal,),
                ),
            )
            stage_times.append(perf_counter() - started)
            started = perf_counter()
            prep.finalize(child.id, FinalizeGeneration(expected_edit_revision=1))
            finalize_times.append(perf_counter() - started)
        timings = []
        for _ in range(15):
            started = perf_counter()
            hits = retrieval.search(request(scope))
            expanded = retrieval.expand(
                ContextExpansion(
                    scope=scope,
                    chunk_ids=tuple(hit.chunk_id for hit in hits.hits),
                )
            )
            timings.append(perf_counter() - started)
            assert all(
                item.evidence.generation_id == selected.id for item in expanded.items
            )
        with app.database.engine.connect() as db:
            rows = db.exec_driver_sql("SELECT count(*) FROM policy_fts").scalar_one()
            fts_bytes = db.exec_driver_sql(
                "SELECT sum(pgsize) FROM dbstat WHERE name GLOB 'policy_fts_*'"
            ).scalar_one()
        segment_reads = []

        def watch_segments(_con, _cursor, statement, *_args):
            if "extracted_segments" in statement.lower():
                segment_reads.append(statement)

        event.listen(app.database.engine, "before_cursor_execute", watch_segments)
        try:
            hits = retrieval.search(request(scope))
            search_reads = len(segment_reads)
            expanded = retrieval.expand(
                ContextExpansion(
                    scope=scope,
                    chunk_ids=tuple(hit.chunk_id for hit in hits.hits),
                )
            )
            expansion_reads = len(segment_reads) - search_reads
        finally:
            event.remove(app.database.engine, "before_cursor_execute", watch_segments)
        print(
            json.dumps(
                {
                    "sqlite": sqlite3.sqlite_version,
                    "documents": size,
                    "fts_rows": rows,
                    "logical_bytes_per_doc": len(wording.encode()),
                    "fts_bytes": fts_bytes,
                    "build_ms_median": round(median(builds) * 1000, 2),
                    "refine_window_ms_median": round(median(stage_times) * 1000, 2),
                    "refine_finalize_ms_median": round(
                        median(finalize_times) * 1000, 2
                    ),
                    "source_segment_reads_search": search_reads,
                    "source_segment_reads_expansion": expansion_reads,
                    "common_search_context_ms_median": round(median(timings) * 1000, 2),
                    "combined_response_bytes": len(hits.model_dump_json().encode())
                    + len(expanded.model_dump_json().encode()),
                }
            ),
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--families", type=int, default=4, choices=range(1, 9))
    parser.add_argument("--performance", type=int, choices=range(2, 33))
    parser.add_argument("--annotation-only-comparison", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="c5d-") as name:
        root = Path(name)
        if args.performance:
            perf(root, args.performance)
            return
        seed = Settings(data_dir=root / "seed")
        MigrationManager(seed).upgrade_to_head()
        with create_application(seed) as app:
            comparison = {"annotation_only": args.annotation_only_comparison}
            dev = [
                family(app, root / f"d{i}", i, development=True, **comparison)
                for i in range(2)
            ]
            held = [
                family(app, root / f"h{i}", i + 20, development=False, **comparison)
                for i in range(args.families)
            ]
        for stage, families in (("development", dev), ("held_out", held)):
            for strategy in "CF" if args.annotation_only_comparison else "ABCDE":
                config = Settings(data_dir=root / f"{stage}-{strategy}")
                config.database_dir.mkdir(parents=True)
                with (
                    sqlite3.connect(seed.database_path) as orig,
                    sqlite3.connect(config.database_path) as dest,
                ):
                    orig.backup(dest)
                orig.close()
                dest.close()
                with create_application(config) as app:
                    result = run_strategy(app, strategy, families)
                print(
                    json.dumps(
                        {
                            "split": stage,
                            "families": len(families),
                            "strategy": strategy,
                            **result,
                        }
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    main()

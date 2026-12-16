import base64
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from claimiq.application import create_application
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import DocumentType
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit
from claimiq.extraction.types import UnitState
from claimiq.models import ExtractedPage
from claimiq.policy_intelligence.context_contracts import (
    ChunkRead,
    ChunkReads,
    ClauseLookup,
    ContextExpansion,
)
from claimiq.policy_intelligence.contracts import (
    BlockRange,
    CandidateRelation,
    ChunkProposal,
    FinalizeGeneration,
    HostAnnotations,
    HostBatch,
    PrintedClause,
    PrintedLabel,
    RefinementBatch,
    RelationKind,
    StartGeneration,
)
from claimiq.policy_intelligence.evidence import EvidenceLocatorError
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    PublishedScope,
    SearchQueries,
)
from claimiq.policy_intelligence.source import canonical_bytes
from claimiq.policy_intelligence.types import ChunkOrigin
from claimiq.services import policy_context, policy_refinement, policy_retrieval
from claimiq.services.common import DomainError
from claimiq.services.contracts import DocumentInput
from claimiq.storage.local import DocumentCategory
from reportlab.pdfgen import canvas

from test_policy_intelligence import _blocks, _ready_text
from test_policy_retrieval import (
    _PATCH_REQUIRED,
    document_scope,
    manifest,
    register,
    request,
    selection,
    source,
)
from test_policy_retrieval import app as app


def _start(app, parent, key="refine"):
    return app.services.policy_intelligence.start(
        parent.extraction_id,
        StartGeneration(
            operation_key=key,
            origin=ChunkOrigin.REFINED,
            parent_generation_id=parent.id,
        ),
    )


def _proposal(blocks, first, last, *, label=None, **extra):
    return ChunkProposal(
        ranges=(BlockRange(first=blocks[first - 1].ref, last=blocks[last - 1].ref),),
        printed_clause=PrintedLabel(label=label, anchor=blocks[first - 1].ref)
        if label
        else None,
        **extra,
    )


def _refinement(key, edit, first, last, *proposals):
    return RefinementBatch(
        batch_key=key,
        expected_edit_revision=edit,
        first_ordinal=first,
        last_ordinal=last,
        chunks=proposals,
    )


def test_policy_evidence_requires_verified_raw_receipt(app, tmp_path):
    _, gen = source(app, tmp_path, "wording", "1.1 Room rent\nDaily cap applies.")
    service = app.services.policy_retrieval
    scope = document_scope(gen)
    service.build_index(gen.id)
    (hit,) = service.search(request(scope, "room rent")).hits
    read = ChunkRead(scope=scope, chunk_id=hit.chunk_id)
    lookup = ClauseLookup(scope=scope, clause="1.1")
    expansion = ContextExpansion(scope=scope, chunk_ids=(hit.chunk_id,))
    replay = EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref)
    assert service.read_chunk(read).evidence.excerpt
    assert service.lookup_clause(lookup).candidates
    assert service.expand(expansion).items
    assert service.replay(replay).excerpt == hit.excerpt
    with app.database.transaction() as session:
        session.get(ExtractedPage, hit.excerpt[0].span.unit_id).payload_bytes += 1
    operations = (
        lambda: service.search(request(scope, "room rent")),
        lambda: service.read_chunk(read),
        lambda: service.lookup_clause(lookup),
        lambda: service.expand(expansion),
        lambda: service.replay(replay),
    )
    for operation in operations:
        with pytest.raises(DomainError):
            operation()


def test_refinement_rejects_damaged_parent_identity(app, tmp_path):
    _, parent = source(app, tmp_path, "parent", "1.1 Room rent\nDaily cap applies.")
    prep = app.services.policy_intelligence
    child = _start(app, parent)
    first = prep.list_chunks(parent.id).items[0]
    blocks = _blocks(prep, child.id)
    replacement = _proposal(blocks, first.first_block, first.last_block)
    prep.submit_refinement(child.id, _refinement("replace", 0, 1, 1, replacement))
    before = prep.status(child.id)
    with app.database.engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE policy_chunk_generations SET generation_digest=? WHERE id=?",
            ("0" * 64, parent.id.hex),
        )
    with pytest.raises(DomainError):
        prep.finalize(child.id, FinalizeGeneration(expected_edit_revision=1))
    assert prep.status(child.id) == before


def test_complete_read_replays_each_exact_page_without_fts(app, tmp_path):
    text = "1.1 Room rent\r\n" + "Café e\u0301 and ₹5,000. " * 112 + "Final exception."
    _, gen = source(app, tmp_path, "wording", text)
    service = app.services.policy_retrieval
    scope = document_scope(gen)
    chunk = service.lookup_clause(ClauseLookup(scope=scope, clause="1.1")).candidates[0]
    original = "".join(
        piece.text
        for piece in app.services.policy_intelligence.get_chunk(
            gen.id,
            chunk.chunk_id,
        ).pieces
    )
    assert len(original) > 1200
    with app.database.engine.begin() as db:
        db.exec_driver_sql("DROP TABLE policy_fts")
    cursor = None
    seen = []
    while True:
        page = service.read_chunk(
            ChunkRead(scope=scope, chunk_id=chunk.chunk_id, cursor=cursor)
        )
        assert len(page.model_dump_json().encode()) <= 16 * 1024
        assert page.page_character_count <= 1200
        assert (
            page.evidence.excerpt
            == service.replay(
                EvidenceRequest(
                    scope=scope,
                    evidence_ref=page.evidence.evidence_ref,
                )
            ).excerpt
        )
        seen.extend(piece.text for piece in page.evidence.excerpt)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(seen) > 1 and "".join(seen) == original
    result = service.expand(ContextExpansion(scope=scope, chunk_ids=(chunk.chunk_id,)))
    assert result.items and result.items[0].headings
    with pytest.raises(DomainError):
        service.read_chunk(ChunkRead(scope=scope, chunk_id=gen.id))


def test_repeated_labels_transparent_roles_and_cyclic_references(app, tmp_path):
    svc = app.services
    policy = register(app, "Reference policy")
    pdf = tmp_path / "cross-page.pdf"
    writer = canvas.Canvas(str(pdf), invariant=True)
    for page in range(2):
        writer.drawString(20, 800, f"Synthetic page {page}")
        writer.showPage()
    writer.save()
    wording = svc.documents.import_policy(
        policy.version.id,
        pdf,
        DocumentInput(
            display_name="Wording",
            document_type=DocumentType.POLICY_WORDING,
        ),
    )
    extraction = svc.extractions.start(wording.revision.id).extraction.id
    pages = (
        "SECTION ALPHA\n1.1 Daily limits\nSee",
        " clause 4.2 of the endorsement; refer to clause 9.9.\n"
        "2.1 Other terms\nSee clause 4.2.\n4.2 Wording definition\n"
        "Use this definition.",
    )
    svc.extractions.submit_raw(
        extraction,
        RawBatch(
            units=tuple(
                SourceUnit(
                    position=i,
                    key=f"page:{i}",
                    page_number=i,
                    state=UnitState.EXTRACTED,
                    segments=(Segment(text=page),),
                )
                for i, page in enumerate(pages, 1)
            )
        ),
    )
    svc.extractions.finalize(extraction)
    gen = svc.policy_intelligence.run_local(
        svc.policy_intelligence.start(
            extraction, StartGeneration(operation_key="local", origin=ChunkOrigin.LOCAL)
        ).id
    )
    path = tmp_path / "endorsement.txt"
    path.write_text("4.2 Endorsement definition\nSee clause 1.1.", encoding="utf-8")
    endpoint = svc.documents.import_policy(
        policy.version.id,
        path,
        DocumentInput(
            display_name="Endorsement",
            document_type=DocumentType.ENDORSEMENT,
        ),
    )
    extraction2 = svc.extractions.start(endpoint.revision.id).extraction.id
    svc.extractions.run_local(extraction2)
    svc.extractions.finalize(extraction2)
    endorsed = svc.policy_intelligence.run_local(
        svc.policy_intelligence.start(
            extraction2,
            StartGeneration(operation_key="local", origin=ChunkOrigin.LOCAL),
        ).id
    )
    svc.policies.publish(policy.version.id)
    retrieval = svc.policy_retrieval
    sealed = manifest(retrieval, policy.version.id, selection(gen), selection(endorsed))
    scope = PublishedScope(policy_version_id=policy.version.id, manifest_id=sealed.id)
    assert (
        retrieval.lookup_clause(ClauseLookup(scope=scope, clause="4.2")).status
        == "AMBIGUOUS"
    )
    assert (
        retrieval.lookup_clause(
            ClauseLookup(
                scope=scope,
                clause="4.2",
                section_hint="SECTION ALPHA",
            )
        ).status
        == "RESOLVED"
    )
    a = retrieval.lookup_clause(ClauseLookup(scope=scope, clause="1.1")).candidates[0]
    b = retrieval.lookup_clause(ClauseLookup(scope=scope, clause="2.1")).candidates[0]
    result = retrieval.expand(
        ContextExpansion(scope=scope, chunk_ids=(a.chunk_id, b.chunk_id))
    )
    by_status = {item.status: item for item in result.references}
    assert {"RESOLVED", "AMBIGUOUS", "UNRESOLVED"} <= set(by_status)
    qualified = by_status["RESOLVED"]
    assert {piece.page_number for piece in qualified.anchor} == {1, 2}
    assert qualified.origin == "SOURCE_EXPLICIT"
    assert len(result.items) == len({item.evidence.chunk_id for item in result.items})
    cycle = retrieval.expand(
        ContextExpansion(scope=scope, chunk_ids=qualified.candidates)
    )
    assert len(cycle.references) == 1 and cycle.references[0].candidates == (
        a.chunk_id,
    )
    with pytest.raises(DomainError):
        retrieval.expand(
            ContextExpansion(scope=document_scope(gen), chunk_ids=qualified.candidates)
        )


def test_refinement_split_merge_and_enrichment_preserve_history(app, tmp_path):
    doc, parent = source(
        app,
        tmp_path,
        "policy",
        "1.1 Rooms\nDaily cap.\n2.1 Deductible\nSee clause 1.1.",
    )
    svc = app.services
    policy = register(app, "Explicit selection")
    svc.documents.associate(doc.revision.id, DocumentCategory.POLICY, policy.version.id)
    svc.policies.publish(policy.version.id)
    prep, retrieval = svc.policy_intelligence, svc.policy_retrieval
    retrieval.build_index(parent.id)
    sealed = manifest(retrieval, policy.version.id, selection(parent))
    historical = PublishedScope(
        policy_version_id=policy.version.id, manifest_id=sealed.id
    )
    original = retrieval.search(request(historical, "Daily cap")).hits[0]
    child = _start(app, parent)
    blocks = _blocks(prep, child.id)
    chunks = prep.list_chunks(parent.id).items
    first = chunks[0]
    assert first.last_block > first.first_block
    partial = _proposal(blocks, first.first_block, first.first_block, label="1.1")
    with pytest.raises(DomainError):
        prep.submit_refinement(child.id, _refinement("gap", 0, 1, 1, partial))
    enrichment = HostAnnotations(
        topics=("out-of-pocket threshold",),
        relationships=(CandidateRelation(kind=RelationKind.EXCEPTION, clause="2.1"),),
    )
    second = _proposal(
        blocks, first.first_block + 1, first.last_block, annotations=enrichment
    )
    operation = _refinement("split", 0, 1, 1, partial, second)
    receipt = prep.submit_refinement(child.id, operation)
    assert receipt == prep.submit_refinement(child.id, operation)
    with pytest.raises(DomainError) as overlap:
        prep.submit_refinement(
            child.id, _refinement("overlap", 1, 1, 1, partial, second)
        )
    assert overlap.value.code is ErrorCode.DOMAIN_CONFLICT
    with create_application(app.database.settings) as reopened:
        resumed = reopened.services.policy_intelligence
        assert resumed.refinement_windows(child.id)[0].batch_key == "split"
        final = resumed.finalize(child.id, FinalizeGeneration(expected_edit_revision=1))
    assert final.chunk_count == parent.chunk_count + 1
    assert prep.list_chunks(child.id).items[1].id == receipt.chunk_ids[1]
    assert set(c.id for c in chunks).isdisjoint(
        c.id for c in prep.list_chunks(child.id).items
    )
    retrieval.build_index(child.id, enriched=True)
    scoped = document_scope(child)
    assert not retrieval.search(request(scoped, "threshold")).hits
    (hit,) = retrieval.search(request(scoped, "threshold", enriched=True)).hits
    assert hit.matched_channels == ("host_terms",)
    assert "threshold" not in hit.excerpt[0].text
    following = retrieval.expand(
        ContextExpansion(scope=scoped, chunk_ids=(hit.chunk_id,))
    )
    assert any(r.origin == "HOST_INFERRED" for r in following.references)
    assert (
        retrieval.replay(
            EvidenceRequest(scope=historical, evidence_ref=original.evidence_ref)
        ).excerpt
        == original.excerpt
    )
    merged = _start(app, child, "merge")
    prep.submit_refinement(
        merged.id,
        _refinement(
            "merge",
            0,
            1,
            2,
            _proposal(blocks, 1, first.last_block, label="1.1"),
        ),
    )
    assert (
        prep.finalize(
            merged.id, FinalizeGeneration(expected_edit_revision=1)
        ).chunk_count
        == parent.chunk_count
    )


@_PATCH_REQUIRED
def test_refinement_race_and_cancel(app, tmp_path, monkeypatch):
    _, parent = source(app, tmp_path, "policy", "1.1 Rooms\nOne rule.")
    prep = app.services.policy_intelligence
    child = _start(app, parent)
    blocks = _blocks(prep, child.id)
    proposal = _proposal(blocks, 1, len(blocks), label="1.1")
    barrier = Barrier(2)
    replace = policy_refinement._replace

    def race(*args):
        result = replace(*args)
        barrier.wait(timeout=20)
        return result

    monkeypatch.setattr(policy_refinement, "_replace", race)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                prep.submit_refinement, child.id, _refinement(key, 0, 1, 1, proposal)
            )
            for key in ("a", "b")
        ]
        results = [f.exception(timeout=25) for f in futures]
    assert sum(item is None for item in results) == 1
    assert sum(isinstance(item, DomainError) for item in results) == 1
    prep.cancel(child.id)
    with pytest.raises(DomainError):
        prep.finalize(child.id, FinalizeGeneration(expected_edit_revision=2))
    assert prep.status(parent.id) == parent


def test_annotation_only_replacement_and_scoped_table_headers(app, tmp_path):
    extraction = _ready_text(
        app,
        tmp_path,
        "8.1 Benefit schedule\n",
        table=(("Benefit", "Daily limit"), ("Room rent", "INR 5000")),
    )
    prep, retrieval = app.services.policy_intelligence, app.services.policy_retrieval
    parent = prep.run_local(
        prep.start(
            extraction,
            StartGeneration(
                operation_key="parent",
                origin=ChunkOrigin.LOCAL,
            ),
        ).id
    )
    blocks = _blocks(prep, parent.id)
    split = _start(app, parent, "table")
    table = prep.list_chunks(parent.id).items[-1]
    prep.submit_refinement(
        split.id,
        _refinement(
            "rows",
            0,
            table.ordinal,
            table.ordinal,
            _proposal(blocks, table.first_block, table.first_block + 1),
            _proposal(blocks, table.first_block + 2, table.last_block),
        ),
    )
    final = prep.finalize(split.id, FinalizeGeneration(expected_edit_revision=1))
    child = _start(app, final, "annotations")
    item = prep.list_chunks(final.id).items[-1]
    replacement = _proposal(
        blocks,
        item.first_block,
        item.last_block,
        annotations=HostAnnotations(topics=("lodging allowance",)),
    )
    receipt = prep.submit_refinement(
        child.id,
        _refinement(
            "annotate",
            0,
            item.ordinal,
            item.ordinal,
            replacement,
        ),
    )
    enriched = prep.finalize(child.id, FinalizeGeneration(expected_edit_revision=1))
    assert enriched.chunk_count == final.chunk_count
    (chunk_id,) = receipt.chunk_ids
    scoped = document_scope(enriched)
    page = retrieval.read_chunk(
        ChunkRead(scope=scoped, chunk_id=chunk_id, channel="table_headers")
    )
    assert tuple(piece.text for piece in page.evidence.excerpt) == (
        "Benefit",
        "Daily limit",
    )
    assert (
        retrieval.replay(
            EvidenceRequest(
                scope=scoped,
                evidence_ref=page.evidence.evidence_ref,
            )
        ).excerpt
        == page.evidence.excerpt
    )
    with pytest.raises(DomainError):
        retrieval.read_chunk(ChunkRead(scope=document_scope(final), chunk_id=chunk_id))


@pytest.mark.parametrize("previous", ["0006_policy_retrieval", "0007_policy_context"])
def test_previous_head_rebuilds_clause_keys_and_keeps_manifest_and_locators(
    app, tmp_path, previous
):
    doc, gen = source(app, tmp_path, "old", "4.2 Waiting period\nTwelve months apply.")
    services = app.services
    policy = register(app, "Old retrieval")
    services.documents.associate(
        doc.revision.id, DocumentCategory.POLICY, policy.version.id
    )
    services.policies.publish(policy.version.id)
    retrieval = services.policy_retrieval
    sealed = manifest(retrieval, policy.version.id, selection(gen))
    scope = PublishedScope(policy_version_id=policy.version.id, manifest_id=sealed.id)
    indexed = retrieval.build_index(gen.id)
    (hit,) = retrieval.search(request(scope, "waiting period")).hits
    read = retrieval.read_chunk(ChunkRead(scope=scope, chunk_id=hit.chunk_id)).evidence
    with app.database.engine.begin() as db:
        db.exec_driver_sql("DROP TABLE coverage_history_revisions")
        db.exec_driver_sql("DROP TABLE coverage_history_attestations")
        db.exec_driver_sql("DROP TABLE evaluation_evidence_batches")
        db.exec_driver_sql("DROP TABLE policy_printed_clause_anchors")
        if previous == "0006_policy_retrieval":
            db.exec_driver_sql("DROP TABLE policy_refinement_windows")
            db.exec_driver_sql("DROP TABLE policy_printed_clause_keys")
        db.exec_driver_sql("UPDATE alembic_version SET version_num=?", (previous,))
    manager = MigrationManager(app.database.settings)
    state = manager.inspect()
    assert state.current_revision == previous
    assert state.status is SchemaStatus.OUTDATED
    assert manager.upgrade_to_head().current_revision == "0010_coverage_history"
    assert retrieval.get_manifest(sealed.id) == sealed
    assert retrieval.index_status(gen.id) == indexed
    assert (
        retrieval.lookup_clause(ClauseLookup(scope=scope, clause="4.2")).status
        == "RESOLVED"
    )
    for previous_hit in (hit, read):
        assert (
            retrieval.replay(
                EvidenceRequest(
                    scope=scope,
                    evidence_ref=previous_hit.evidence_ref,
                )
            ).excerpt
            == previous_hit.excerpt
        )


def test_repeated_label_occurrences_and_exact_anchor_validation(app, tmp_path):
    extraction = _ready_text(app, tmp_path, "1.1 text refers to 1.1 and 1.2 apply.")
    prep = app.services.policy_intelligence
    host = prep.start(
        extraction, StartGeneration(operation_key="printed", origin=ChunkOrigin.HOST)
    )
    blocks = _blocks(prep, host.id)
    anchor = blocks[0].ref
    chosen = tuple(
        PrintedClause(label="1.1", anchor=anchor, occurrence=i) for i in (1, 2)
    )
    for invalid in (
        (PrintedClause(label="1.1", anchor=anchor),),
        (PrintedClause(label="1.1", anchor=anchor, occurrence=3),),
        (chosen[0], chosen[0]),
    ):
        with pytest.raises(DomainError):
            prep.submit(
                host.id,
                HostBatch(
                    batch_key="invalid",
                    expected_edit_revision=0,
                    chunks=(_proposal(blocks, 1, 1, printed_clauses=invalid),),
                ),
            )
    receipt = prep.submit(
        host.id,
        HostBatch(
            batch_key="valid",
            expected_edit_revision=0,
            chunks=(_proposal(blocks, 1, 1, printed_clauses=chosen),),
        ),
    )
    final = prep.finalize(
        host.id, FinalizeGeneration(expected_edit_revision=receipt.edit_revision)
    )
    results = app.services.policy_retrieval.lookup_clause(
        ClauseLookup(scope=document_scope(final), clause="1.1")
    )
    assert results.status == "AMBIGUOUS"
    left, right = results.candidates
    assert left.chunk_id == right.chunk_id
    assert left.label.span.start == 0 < right.label.span.start


def test_printed_clause_inherits_heading_for_section_lookup(app, tmp_path):
    extraction = _ready_text(app, tmp_path, "SECTION ALPHA\n1.1 Room rent.")
    prep = app.services.policy_intelligence
    host = prep.start(
        extraction, StartGeneration(operation_key="heading", origin=ChunkOrigin.HOST)
    )
    blocks = _blocks(prep, host.id)
    proposal = _proposal(
        blocks,
        1,
        len(blocks),
        heading_path=(PrintedLabel(label="SECTION ALPHA", anchor=blocks[0].ref),),
        printed_clauses=(PrintedClause(label="1.1", anchor=blocks[1].ref),),
    )
    receipt = prep.submit(
        host.id,
        HostBatch(batch_key="heading", expected_edit_revision=0, chunks=(proposal,)),
    )
    final = prep.finalize(
        host.id, FinalizeGeneration(expected_edit_revision=receipt.edit_revision)
    )
    result = app.services.policy_retrieval.lookup_clause(
        ClauseLookup(
            scope=document_scope(final), clause="1.1", section_hint="SECTION ALPHA"
        )
    )
    assert result.status == "RESOLVED"


def test_context_checks_reference_even_when_target_is_deferred(app, tmp_path):
    _, gen = source(
        app, tmp_path, "reference", "1.1 Rooms\nSee clause 2.1.\n2.1 Limits\nDaily cap."
    )
    svc = app.services.policy_retrieval
    scope = document_scope(gen)
    seed = svc.lookup_clause(ClauseLookup(scope=scope, clause="1.1")).candidates[0]
    target = svc.lookup_clause(ClauseLookup(scope=scope, clause="2.1")).candidates[0]
    assert seed.chunk_id != target.chunk_id
    expansion = ContextExpansion(scope=scope, chunk_ids=(seed.chunk_id,), limit=1)
    assert any(ref.status == "RESOLVED" for ref in svc.expand(expansion).references)
    with app.database.engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE policy_chunks SET digest=? WHERE id=?",
            ("0" * 64, target.chunk_id.hex),
        )
    with pytest.raises(DomainError):
        svc.expand(expansion)


def test_short_previews_and_classified_locator_failures(app, tmp_path):
    wording = "1.1 Benefit terms\n" + "a short condition " * 10 + "rarekeyword."
    _, gen = source(app, tmp_path, "preview", wording)
    svc = app.services.policy_retrieval
    scope = document_scope(gen)
    svc.build_index(gen.id)
    (hit,) = svc.search(request(scope, "rarekeyword")).hits
    assert not hit.excerpt_truncated
    assert "".join(piece.text for piece in hit.excerpt) == wording
    with app.database.engine.connect() as db:
        key = db.exec_driver_sql(
            "SELECT token_key FROM policy_index_catalog"
        ).scalar_one()
    raw = base64.urlsafe_b64decode(hit.evidence_ref)
    payload = json.loads(raw[32:])
    newer = canonical_bytes({**payload, "version": 2})
    signed = hmac.digest(key, b"Locator:" + newer, "sha256") + newer
    for locator, reason in (
        ("not a locator", "malformed_locator"),
        (
            base64.urlsafe_b64encode(bytes(32) + raw[32:]).decode(),
            "invalid_locator_signature",
        ),
        (base64.urlsafe_b64encode(signed).decode(), "unsupported_locator_version"),
    ):
        with pytest.raises(EvidenceLocatorError) as caught:
            svc.replay(EvidenceRequest(scope=scope, evidence_ref=locator))
        assert caught.value.reason == reason
    with app.database.engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE policy_chunks SET digest=? WHERE id=?", ("0" * 64, hit.chunk_id.hex)
        )
    with pytest.raises(EvidenceLocatorError) as caught:
        svc.replay(EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref))
    assert caught.value.reason == "historical_source_unavailable"


def test_shared_batch_budgets_report_omissions(app, tmp_path, monkeypatch):
    text = "\n".join(f"{i}.1 accommodation room terms." for i in range(1, 9))
    _, gen = source(app, tmp_path, "batch", text)
    svc = app.services.policy_retrieval
    scope = document_scope(gen)
    svc.build_index(gen.id)
    single = request(scope, "accommodation")
    monkeypatch.setattr(policy_retrieval, "BATCH_RESPONSE_BYTES", 4500)
    result = svc.search_many(
        SearchQueries(scope=scope, queries=(single.query, single.query), limit=4)
    )
    assert result.response_truncated and result.evidence
    assert any(item.omitted_hits and not item.next_cursor for item in result.queries)
    assert len(result.model_dump_json().encode()) <= 4500
    chunk = result.evidence[0].chunk_id
    monkeypatch.setattr(policy_context, "BATCH_RESPONSE_BYTES", 4500)
    pages = svc.read_chunks(ChunkReads(scope=scope, items=({"chunk_id": chunk},) * 6))
    assert pages.response_truncated
    assert {entry.status for entry in pages.items} == {"RETURNED", "OMITTED"}
    assert len(pages.model_dump_json().encode()) <= 4500

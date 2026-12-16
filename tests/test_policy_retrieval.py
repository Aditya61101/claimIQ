import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from alembic import command
from claimiq.application import create_application
from claimiq.core import fts
from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.exceptions import ErrorCode, FTS5PrerequisiteError
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import DocumentType, PolicyVersionType
from claimiq.domain.money import Money
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit
from claimiq.extraction.types import UnitState
from claimiq.policy_intelligence.contracts import StartGeneration
from claimiq.policy_intelligence.evidence import Locator, decode, encode
from claimiq.policy_intelligence.lexical import compile_query
from claimiq.policy_intelligence.retrieval_contracts import (
    DocumentScope,
    DraftScope,
    EvidenceRequest,
    GenerationSelection,
    LexicalQuery,
    ManifestSelection,
    PublishedScope,
    SealManifest,
    SearchRequest,
)
from claimiq.policy_intelligence.retrieval_types import GapReason, IndexState, QueryMode
from claimiq.policy_intelligence.types import ChunkOrigin
from claimiq.services import policy_index
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    DocumentInput,
    MemberInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from claimiq.services.policy_scopes import _manifest_digest
from claimiq.storage.local import DocumentCategory

_PATCHED = (
    sqlite3.sqlite_version_info >= (3, 51, 3)
    or sqlite3.sqlite_version_info[:2] == (3, 50)
    and sqlite3.sqlite_version_info[2] >= 7
    or sqlite3.sqlite_version_info[:2] == (3, 44)
    and sqlite3.sqlite_version_info[2] >= 6
)
_PATCH_REQUIRED = pytest.mark.skipif(
    not _PATCHED, reason="Requires the SQLite WAL fix."
)


@pytest.fixture
def app(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as application:
        yield application


def generation(app, extraction, text, *, key="lexical-test"):
    app.services.extractions.submit_raw(
        extraction,
        RawBatch(
            units=(
                SourceUnit(
                    position=1,
                    key="document",
                    state=UnitState.EXTRACTED,
                    segments=(Segment(text=text),),
                ),
            )
        ),
    )
    assert app.services.extractions.finalize(extraction).coverage.indexing_ready
    service = app.services.policy_intelligence
    opened = service.start(
        extraction, StartGeneration(operation_key=key, origin=ChunkOrigin.LOCAL)
    )
    return service.run_local(opened.id)


def source(app, tmp_path, name, text, *, prepare=True):
    path = tmp_path / f"{name}.txt"
    path.write_bytes(text.encode("utf-8"))
    imported = app.services.documents.import_unassociated(
        path,
        DocumentInput(display_name=name, document_type=DocumentType.POLICY_WORDING),
        DocumentCategory.POLICY,
    )
    if not prepare:
        return imported, None
    extraction = app.services.extractions.start(imported.revision.id).extraction.id
    return imported, generation(app, extraction, text)


def document_scope(gen):
    return DocumentScope(revision_id=gen.document_revision_id, generation_id=gen.id)


def register(app, name):
    svc = app.services
    holder = svc.people.create(PersonInput(full_name=f"{name} holder"))
    policy = svc.policies.register(
        PolicyInput(
            display_name=name,
            insurer_name="Synthetic insurer",
            policyholder_id=holder.id,
            period=PeriodInput(
                start_date="2026-01-01",
                end_date_exclusive="2027-01-01",
                currency_code="INR",
            ),
        )
    )
    pool = svc.coverage.create_pool(policy.period.id, "Policy pool")
    svc.policies.set_entitlement(policy.version.id, pool.id, Money(100_000, "INR"))
    svc.policies.set_member(
        policy.version.id, MemberInput(person_id=holder.id, coverage_pool_id=pool.id)
    )
    return policy


def manifest(service, version, *selections):
    return service.seal_manifest(
        SealManifest(policy_version_id=version, selections=selections)
    )


def selection(gen):
    return ManifestSelection(revision_id=gen.document_revision_id, generation_id=gen.id)


def request(scope, text="room rent", *, mode=QueryMode.PHRASE, **options):
    return SearchRequest(
        scope=scope, query=LexicalQuery(mode=mode, text=text), **options
    )


@pytest.mark.parametrize("previous", [None, "0005_policy_chunks"])
def test_fts_probe_failure_leaves_schema_and_database_untouched(
    tmp_path, monkeypatch, previous
):
    settings = Settings(data_dir=tmp_path / "test")
    manager = MigrationManager(settings)
    if previous:
        db = Database(settings)
        try:
            db.initialize()
            with db.engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                config = manager._config()
                config.attributes["connection"] = connection
                command.upgrade(config, previous)
        finally:
            db.close()
        before = settings.database_path.read_bytes()
    connect = sqlite3.connect

    def unavailable(name, *args, **kwargs):
        if name == ":memory:":
            raise sqlite3.OperationalError("no such module: fts5")
        return connect(name, *args, **kwargs)

    monkeypatch.setattr(fts.sqlite3, "connect", unavailable)
    with pytest.raises(FTS5PrerequisiteError) as error:
        manager.upgrade_to_head()
    assert error.value.code is ErrorCode.FTS5_REQUIRED
    if previous:
        assert settings.database_path.read_bytes() == before
        assert manager.inspect().current_revision == previous
    else:
        assert not settings.database_path.exists()


@pytest.mark.parametrize("table", ["policy_fts", "policy_fts_content"])
def test_schema_drift_distinguishes_virtual_and_shadow_tables(app, table):
    manager = MigrationManager(app.database.settings)
    assert manager.inspect().virtual_tables == ("policy_fts",)
    assert len(manager.inspect().shadow_tables) == 5
    assert table not in manager.inspect().domain_tables
    with app.database.engine.begin() as db:
        db.exec_driver_sql(f"DROP TABLE {table}")
    assert manager.inspect().status is SchemaStatus.INCOMPATIBLE_SCHEMA


def test_manifests_isolate_versions_distractors_and_extraction_corrections(
    app, tmp_path
):
    svc = app.services
    retrieval = svc.policy_retrieval
    first = register(app, "First")
    other = register(app, "Other")
    wording, original = source(
        app, tmp_path, "wording", "Room rent is INR 5,000 per day."
    )
    foreign_doc, foreign = source(
        app, tmp_path, "distractor", "room rent room rent room rent"
    )
    missing, _ = source(app, tmp_path, "missing", "Missing endorsement", prepare=False)
    for document, version in (
        (wording, first.version.id),
        (missing, first.version.id),
        (foreign_doc, other.version.id),
    ):
        svc.documents.associate(document.revision.id, DocumentCategory.POLICY, version)
    svc.policies.publish(first.version.id)
    svc.policies.publish(other.version.id)
    gap = ManifestSelection(
        revision_id=missing.revision.id, gap=GapReason.NO_READY_EXTRACTION
    )
    with pytest.raises(DomainError):
        manifest(retrieval, first.version.id, selection(original))
    with pytest.raises(DomainError):
        manifest(retrieval, first.version.id, selection(foreign), gap)
    with pytest.raises(DomainError):
        manifest(retrieval, first.version.id, gap, gap)
    old = manifest(retrieval, first.version.id, selection(original), gap)
    assert manifest(retrieval, first.version.id, gap, selection(original)) == old
    assert retrieval.list_manifests(first.version.id).items[0].id == old.id
    scope = PublishedScope(policy_version_id=first.version.id, manifest_id=old.id)
    assert not retrieval.search(request(scope)).hits
    assert retrieval.search(request(scope)).scope_status.index_coverage == "UNAVAILABLE"
    retrieval.build_index(original.id)
    retrieval.build_index(foreign.id)
    with app.database.engine.connect() as db:
        best = db.exec_driver_sql("""
            SELECT c.generation_id FROM policy_fts f
            JOIN policy_chunks c ON c.row_key=f.rowid
            WHERE policy_fts MATCH '"room rent"'
            ORDER BY bm25(policy_fts, 1.0, 2.0, 0.15) LIMIT 1
        """).scalar_one()
        assert best == foreign.id.hex
    old_result = retrieval.search(request(scope, limit=1))
    (hit,) = old_result.hits
    assert hit.generation_id == original.id
    assert old_result.scope_status.index_coverage == "PARTIAL"
    assert old_result.scope_status.gaps[0].gap is GapReason.NO_READY_EXTRACTION
    assert not retrieval.search(
        request(scope, "unsupported benefit", mode=QueryMode.ALL_TERMS)
    ).hits
    assert retrieval.get_manifest(old.id) == old
    with pytest.raises(DomainError):
        retrieval.search(request(scope, revision_filter=foreign.document_revision_id))
    with pytest.raises(DomainError):
        retrieval.search(
            request(
                PublishedScope(policy_version_id=other.version.id, manifest_id=old.id)
            )
        )
    corrected = generation(
        app,
        svc.extractions.new_version(original.extraction_id).extraction.id,
        "Room rent is INR 7,500 per day.",
    )
    retrieval.build_index(corrected.id)
    corrected_manifest = manifest(
        retrieval, first.version.id, selection(corrected), gap
    )
    assert corrected_manifest.id != old.id
    correction_scope = scope.model_copy(update={"manifest_id": corrected_manifest.id})
    assert (
        "7,500" in retrieval.search(request(correction_scope)).hits[0].excerpt[0].text
    )
    assert (
        retrieval.replay(
            EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref)
        ).excerpt
        == hit.excerpt
    )
    successor = svc.policies.create_version(
        first.period.id,
        first.version.id,
        PolicyVersionType.ENDORSEMENT,
        first.period.start_date.replace(month=6),
    )
    svc.policies.publish(successor.id)
    version_manifest = manifest(retrieval, successor.id, selection(corrected), gap)
    with pytest.raises(DomainError):
        retrieval.replay(
            EvidenceRequest(
                scope=PublishedScope(
                    policy_version_id=successor.id, manifest_id=version_manifest.id
                ),
                evidence_ref=hit.evidence_ref,
            )
        )


def test_draft_stale_selections_empty_scopes_and_epoch_invalidates_cursor(
    app, tmp_path
):
    policy = register(app, "Draft")
    retrieval = app.services.policy_retrieval
    empty = DraftScope(policy_version_id=policy.version.id)
    assert retrieval.search(request(empty)).scope_status.index_coverage == "EMPTY"
    doc, gen = source(
        app, tmp_path, "wording", "1.1 Room rent\nA cap.\n2.2 Room rent\nB cap."
    )
    app.services.documents.associate(
        doc.revision.id, DocumentCategory.POLICY, policy.version.id
    )
    scope = DraftScope(
        policy_version_id=policy.version.id,
        selections=(
            GenerationSelection(revision_id=doc.revision.id, generation_id=gen.id),
        ),
    )
    retrieval.build_index(gen.id)
    assert (
        retrieval.search(request(empty)).scope_status.gaps[0].gap
        is GapReason.GENERATION_UNSELECTED
    )
    query = request(scope, limit=1)
    page = retrieval.search(query)
    assert page.next_cursor
    next_page = query.model_copy(update={"cursor": page.next_cursor})
    assert retrieval.search(next_page).hits[0].rank == 2
    _, unrelated = source(app, tmp_path, "unassociated", "Independent wording.")
    retrieval.build_index(unrelated.id)
    with pytest.raises(DomainError, match="conflicts"):
        retrieval.search(next_page)
    app.services.documents.unpin_policy_document(policy.version.id, doc.document.id)
    with pytest.raises(DomainError):
        retrieval.search(query)
    app.services.policies.publish(policy.version.id)
    sealed = manifest(retrieval, policy.version.id)
    assert not sealed.entries
    assert (
        retrieval.search(
            request(
                PublishedScope(
                    policy_version_id=policy.version.id, manifest_id=sealed.id
                )
            )
        ).scope_status.index_coverage
        == "EMPTY"
    )


def test_manifest_read_rejects_rehashed_missing_pin(app, tmp_path):
    doc, gen = source(app, tmp_path, "manifest", "1.1 Room rent. Daily cap applies.")
    svc = app.services
    policy = register(app, "Manifest inventory")
    svc.documents.associate(doc.revision.id, DocumentCategory.POLICY, policy.version.id)
    svc.policies.publish(policy.version.id)
    sealed = manifest(svc.policy_retrieval, policy.version.id, selection(gen))
    assert svc.policy_retrieval.get_manifest(sealed.id) == sealed
    checksum = _manifest_digest(policy.version.id, ())
    with app.database.engine.begin() as db:
        db.exec_driver_sql(
            "DELETE FROM policy_retrieval_manifest_entries WHERE manifest_id=?",
            (sealed.id.hex,),
        )
        db.exec_driver_sql(
            "UPDATE policy_retrieval_manifests SET digest=? WHERE id=?",
            (checksum, sealed.id.hex),
        )
    with pytest.raises(DomainError) as error:
        svc.policy_retrieval.get_manifest(sealed.id)
    assert error.value.code is ErrorCode.DOMAIN_CONFLICT


def test_index_build_rejects_damaged_source_catalog(app, tmp_path):
    _, gen = source(app, tmp_path, "catalog", "1.1 Room rent. Daily cap applies.")
    svc = app.services.policy_retrieval
    with app.database.engine.begin() as db:
        db.exec_driver_sql(
            "UPDATE policy_chunk_generations SET catalog_digest=? WHERE id=?",
            ("0" * 64, gen.id.hex),
        )
    with pytest.raises(DomainError):
        svc.build_index(gen.id)
    assert svc.index_status(gen.id).state is not IndexState.READY


def test_search_rejects_false_match_from_corrupt_projection(app, tmp_path):
    _, gen = source(app, tmp_path, "projection", "1.1 Room rent. Daily cap applies.")
    svc = app.services.policy_retrieval
    svc.build_index(gen.id)
    scope = document_scope(gen)
    (hit,) = svc.search(request(scope, "room rent")).hits
    with app.database.engine.begin() as db:
        db.exec_driver_sql("UPDATE policy_fts SET body='fabricated benefit'")
    with pytest.raises(DomainError) as error:
        svc.search(request(scope, "fabricated benefit"))
    assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    replay = EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref)
    assert svc.replay(replay).excerpt == hit.excerpt
    assert svc.rebuild_index(gen.id).state is IndexState.READY
    assert svc.search(request(scope, "room rent")).hits


def test_projection_audit_rebuild_and_exact_replay_without_index(app, tmp_path):
    _, gen = source(
        app, tmp_path, "source", "4.2(a) Co-payment\r\nCafé 🩺 ₹5,000.50 at 20%."
    )
    svc = app.services.policy_retrieval
    scope = document_scope(gen)
    ready = svc.build_index(gen.id)
    assert svc.build_index(gen.id) == ready
    for text, mode in (
        ("co payment", QueryMode.PHRASE),
        ("Cafe", QueryMode.ALL_TERMS),
        ("₹5,000.50 at 20%", QueryMode.PHRASE),
        ("4.2(a)", QueryMode.PHRASE),
        ("paym", QueryMode.PREFIX),
    ):
        assert svc.search(request(scope, text, mode=mode)).hits
    (hit,) = svc.search(request(scope, "café")).hits
    assert "\r\n" in hit.excerpt[0].text
    with app.database.engine.begin() as db:
        key = db.exec_driver_sql(
            "SELECT token_key FROM policy_index_catalog"
        ).scalar_one()
        db.exec_driver_sql("UPDATE policy_fts SET host_terms='hallucination'")
    assert not svc.search(request(scope, "hallucination")).hits
    token = decode(key, hit.evidence_ref, Locator)
    for bad in (
        hit.evidence_ref[:-3] + "zzz",
        encode(key, token.model_copy(update={"slices": ((99, 0, 1),)})),
        encode(key, token.model_copy(update={"excerpt_digest": "0" * 64})),
    ):
        with pytest.raises(DomainError):
            svc.replay(EvidenceRequest(scope=scope, evidence_ref=bad))
    assert svc.verify_index(gen.id).state is IndexState.UNAVAILABLE
    assert (
        svc.search(request(scope, "café")).scope_status.index_coverage == "UNAVAILABLE"
    )
    restored = svc.replay(EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref))
    assert restored.excerpt == hit.excerpt and restored.method == "EXACT_REPLAY"
    assert svc.rebuild_index(gen.id).projection_digest == ready.projection_digest
    with app.database.engine.begin() as db:
        db.exec_driver_sql("INSERT INTO policy_fts(rowid,body) VALUES (99999,'orphan')")
    assert svc.verify_index(gen.id).state is IndexState.UNAVAILABLE
    assert svc.rebuild_index(gen.id).state is IndexState.READY
    assert svc.verify_index(gen.id).state is IndexState.READY
    with app.database.engine.begin() as db:
        db.exec_driver_sql("DROP TABLE policy_fts")
    assert (
        MigrationManager(app.database.settings).inspect().status
        is SchemaStatus.INCOMPATIBLE_SCHEMA
    )
    assert (
        svc.replay(EvidenceRequest(scope=scope, evidence_ref=hit.evidence_ref)).excerpt
        == hit.excerpt
    )


@pytest.mark.parametrize(
    "text,mode",
    [
        ("%", QueryMode.PHRASE),
        ("one\n two", QueryMode.ALL_TERMS),
        ("abc*", QueryMode.PREFIX),
        ("aaaa bbbb cccc", QueryMode.PREFIX),
        ("x " * 17, QueryMode.ANY_TERMS),
        ("🏥" * 129, QueryMode.PHRASE),
    ],
)
def test_query_compiler_rejects_unbounded_or_nonlexical_inputs(text, mode):
    with pytest.raises(DomainError):
        compile_query(LexicalQuery(text=text, mode=mode))


def test_query_preserves_literal_mode_and_response_budget(app, tmp_path):
    compiled = compile_query(LexicalQuery(text='host_terms:foo OR (bar*) NOT "baz"'))
    assert compiled.expression == (
        '{body source_labels} : ("host" OR "terms" OR "foo" OR "or" '
        'OR "bar" OR "not" OR "baz")'
    )
    text = "\n".join(f"{idx}.1 Room rent\nCap. " + "🏥" * 240 for idx in range(1, 24))
    _, gen = source(app, tmp_path, "dense", text)
    svc = app.services.policy_retrieval
    svc.build_index(gen.id)
    query = request(document_scope(gen), limit=20)
    page = svc.search(query)
    assert page.response_truncated and page.next_cursor
    assert len(page.model_dump_json().encode("utf-8")) <= 16 * 1024
    follow = svc.search(query.model_copy(update={"cursor": page.next_cursor}))
    assert follow.hits[0].rank == len(page.hits) + 1


def test_rebuild_failure_rolls_back_and_preserves_known_good_projection(
    app, tmp_path, monkeypatch
):
    _, gen = source(app, tmp_path, "wording", "Room rent is a synthetic benefit.")
    svc = app.services.policy_retrieval
    ready = svc.build_index(gen.id)
    matches = policy_index._matches
    attempts = 0

    def reject_publication(*args):
        nonlocal attempts
        attempts += 1
        return False if attempts == 1 else matches(*args)

    monkeypatch.setattr(policy_index, "_matches", reject_publication)
    with pytest.raises(DomainError) as error:
        svc.rebuild_index(gen.id)
    assert error.value.code is ErrorCode.POLICY_INDEX_UNAVAILABLE
    assert svc.index_status(gen.id) == ready
    assert svc.search(request(document_scope(gen))).hits


@_PATCH_REQUIRED
def test_concurrent_builders_and_readers_observe_only_committed_projection(
    app, tmp_path, monkeypatch
):
    _, gen = source(app, tmp_path, "wording", "Room rent is a synthetic benefit.")
    project = policy_index.project
    started = Barrier(3)
    release = Event()
    with create_application(app.database.settings) as second:
        one = app.services.policy_retrieval
        two = second.services.policy_retrieval

        def simultaneous(*args):
            rows = project(*args)
            started.wait(timeout=20)
            assert release.wait(timeout=20)
            return rows

        monkeypatch.setattr(policy_index, "project", simultaneous)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(one.build_index, gen.id)
            second_build = executor.submit(two.build_index, gen.id)
            try:
                started.wait(timeout=20)
                assert not one.search(request(document_scope(gen))).hits
            finally:
                release.set()
            assert first.result(timeout=20) == second_build.result(timeout=20)
        assert len(two.search(request(document_scope(gen))).hits) == 1


@_PATCH_REQUIRED
def test_a_late_failed_builder_cannot_downgrade_new_readiness(
    app, tmp_path, monkeypatch
):
    _, gen = source(app, tmp_path, "wording", "Room rent is a synthetic benefit.")
    svc = app.services.policy_retrieval
    started = Event()
    release = Event()
    project = policy_index.project
    attempts = 0

    def delayed_failure(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            assert release.wait(timeout=20)
            raise DomainError(ErrorCode.POLICY_INDEX_UNAVAILABLE)
        return project(*args)

    monkeypatch.setattr(policy_index, "project", delayed_failure)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(svc.build_index, gen.id)
        try:
            assert started.wait(timeout=20)
            ready = svc.build_index(gen.id)
        finally:
            release.set()
        with pytest.raises(DomainError):
            pending.result(timeout=20)
    assert svc.index_status(gen.id) == ready


_INTERRUPTED = """
import sys
from pathlib import Path
from threading import Event
from uuid import UUID
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.services import policy_index

workspace, generation, marker = sys.argv[1:]
def pause(db, index):
    assert db.exec_driver_sql("SELECT count(*) FROM policy_fts").scalar_one() > 0
    Path(marker).write_text("FTS writes pending", encoding="utf-8")
    Event().wait()
policy_index._matches = pause
with create_application(Settings(data_dir=Path(workspace))) as app:
    app.services.policy_retrieval.build_index(UUID(generation))
"""


@_PATCH_REQUIRED
def test_process_termination_rolls_back_index_rows_and_epoch(app, tmp_path):
    _, gen = source(app, tmp_path, "wording", "Room rent is a synthetic benefit.")
    svc = app.services.policy_retrieval
    before = svc.index_status(gen.id)
    marker = tmp_path / "fts-pending"
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            _INTERRUPTED,
            str(app.database.settings.data_dir),
            str(gen.id),
            str(marker),
        ],
        stderr=subprocess.PIPE,
    ) as worker:
        deadline = monotonic() + 35
        try:
            while (
                not marker.exists() and worker.poll() is None and monotonic() < deadline
            ):
                sleep(0.05)
            assert marker.exists()
            assert svc.index_status(gen.id) == before
            assert not svc.search(request(document_scope(gen))).hits
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=10)
    with create_application(app.database.settings) as reopened:
        svc = reopened.services.policy_retrieval
        assert svc.index_status(gen.id) == before
        with reopened.database.engine.connect() as db:
            assert (
                db.exec_driver_sql("SELECT count(*) FROM policy_fts").scalar_one() == 0
            )
        assert svc.build_index(gen.id).corpus_epoch == before.corpus_epoch + 1
        assert svc.search(request(document_scope(gen))).hits

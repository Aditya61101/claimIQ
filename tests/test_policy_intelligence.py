import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import DocumentType
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit
from claimiq.extraction.types import Method, Origin, UnitState
from claimiq.policy_intelligence.contracts import (
    BlockRange,
    Cell,
    ChunkProposal,
    FinalizeGeneration,
    HostAnnotations,
    HostBatch,
    PrintedLabel,
    SourceWindow,
    StartGeneration,
    TableRange,
)
from claimiq.policy_intelligence.types import ChunkOrigin, ChunkState, SemanticReview
from claimiq.services import policy_intelligence
from claimiq.services.common import DomainError
from claimiq.services.contracts import DocumentInput, Page
from claimiq.storage.local import DocumentCategory
from reportlab.pdfgen import canvas
from sqlalchemy.exc import IntegrityError

_FIXTURE = Path(__file__).parent / "fixtures" / "phase5b" / "wording-source.json"
_VERSION = sqlite3.sqlite_version_info
_PATCHED = (
    _VERSION >= (3, 51, 3)
    or (_VERSION[:2] == (3, 50) and _VERSION[2] >= 7)
    or (_VERSION[:2] == (3, 44) and _VERSION[2] >= 6)
)
_PATCH_REQUIRED = pytest.mark.skipif(
    not _PATCHED, reason="Use a SQLite runtime with the WAL-reset fix."
)


@pytest.fixture
def settings(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    MigrationManager(settings).upgrade_to_head()
    return settings


@pytest.fixture
def app(settings):
    with create_application(settings) as application:
        yield application


def _import(app, path, category=DocumentCategory.POLICY):
    revision = app.services.documents.import_unassociated(
        path,
        DocumentInput(display_name=path.stem, document_type=DocumentType.OTHER),
        category,
    ).revision
    return app.services.extractions.start(revision.id).extraction.id


def _raw_text(text, table=None):
    return RawBatch(
        units=(
            SourceUnit(
                position=1,
                key="document",
                state=UnitState.EXTRACTED,
                segments=(
                    Segment(text=text, table=table, method=Method.TRANSCRIPTION),
                ),
            ),
        )
    )


def _ready_text(app, tmp_path, text, *, name="wording.txt", table=None):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    extraction = _import(app, path)
    app.services.extractions.submit_raw(extraction, _raw_text(text, table))
    assert app.services.extractions.finalize(extraction).coverage.indexing_ready
    return extraction


def _mixed(app, tmp_path):
    data = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    path = tmp_path / "wording.pdf"
    writer = canvas.Canvas(str(path), invariant=True)
    for page in data["pages"]:
        for index, line in enumerate(page.splitlines()):
            writer.drawString(24, 790 - index * 18, line)
        writer.showPage()
    for _ in range(data["blank_pages"]):
        writer.showPage()
    writer.save()
    extraction = _import(app, path)
    units = tuple(
        SourceUnit(
            position=index,
            key=f"page:{index}",
            page_number=index,
            state=UnitState.EXTRACTED,
            segments=(
                Segment(
                    text=page,
                    method=Method.TRANSCRIPTION,
                    table=data["table"] if index == 2 else None,
                ),
            ),
        )
        for index, page in enumerate(data["pages"], 1)
    )
    app.services.extractions.submit_raw(
        extraction,
        RawBatch(
            units=(
                *units,
                SourceUnit(
                    position=3, key="page:3", page_number=3, state=UnitState.BLANK
                ),
            ),
            origin=Origin.MANUAL,
            provider="synthetic-fixture",
        ),
    )
    assert app.services.extractions.finalize(extraction).coverage.indexing_ready
    return extraction, data


def _blocks(service, generation):
    start = None
    blocks = []
    while True:
        page = service.source_catalog(generation, SourceWindow(start=start, limit=64))
        assert len(page.model_dump_json().encode("utf-8")) <= 12 * 1024
        blocks.extend(page.blocks)
        if page.next_block is None:
            assert len(blocks) == page.block_count
            return blocks
        start = page.next_block


def _proposal(first, last=None, **metadata):
    return ChunkProposal(
        ranges=(BlockRange(first=first.ref, last=(last or first).ref),), **metadata
    )


def _batch(key, revision, *proposals):
    return HostBatch(batch_key=key, expected_edit_revision=revision, chunks=proposals)


def _channel_text(pieces):
    channels = {}
    for piece in pieces:
        span = piece.span
        key = (piece.page_number, piece.segment_position, span.row, span.column)
        assert span.start == len(channels.get(key, ""))
        channels[key] = channels.get(key, "") + piece.text
    return channels


def test_local_chunks_reconstruct_both_channels_and_repeat_deterministically(
    app, tmp_path
):
    extraction, data = _mixed(app, tmp_path)
    service = app.services.policy_intelligence
    start = StartGeneration(operation_key="local-a", origin=ChunkOrigin.LOCAL)
    generation = service.start(extraction, start)
    assert service.start(extraction, start) == generation
    assert app.services.documents.discover()[0].associated is False
    page = service.source_catalog(generation.id)
    assert page.blank_unit_positions == (3,)
    blocks = _blocks(service, generation.id)
    occurrences = [b for b in blocks if b.piece.text.strip() == "SECTION A BENEFITS"]
    assert len(occurrences) == 2 and occurrences[0].ref != occurrences[1].ref
    finished = service.run_local(generation.id)
    assert (
        finished == service.run_local(generation.id) == service.start(extraction, start)
    )
    assert finished.state is ChunkState.FINALIZED and finished.next_block is None
    assert finished.blocks_covered == len(blocks)
    views = [
        service.get_chunk(finished.id, item.id)
        for item in service.list_chunks(finished.id).items
    ]
    pieces = [piece for view in views for piece in view.pieces]
    assert _channel_text(pieces) == {
        (1, 1, None, None): data["pages"][0],
        (2, 1, None, None): data["pages"][1],
        **{
            (2, 1, row, col): cell
            for row, cells in enumerate(data["table"], 1)
            for col, cell in enumerate(cells, 1)
        },
    }
    assert all(
        piece.origin is Origin.MANUAL and piece.provider == "synthetic-fixture"
        for piece in pieces
    )
    clause = next(
        view
        for view in views
        if view.metadata.printed_clause and view.metadata.printed_clause.label == "1.1"
    )
    assert {piece.page_number for piece in clause.pieces} == {1, 2}
    assert [heading.label for heading in clause.metadata.heading_path][
        0
    ] == "SECTION A BENEFITS"
    for row in range(1, 4):
        assert (
            sum(any(piece.span.row == row for piece in view.pieces) for view in views)
            == 1
        )
    successor = service.start(
        extraction,
        StartGeneration(
            operation_key="local-b",
            origin=ChunkOrigin.LOCAL,
            parent_generation_id=finished.id,
        ),
    )
    repeated = service.run_local(successor.id)
    assert repeated.generation_digest == finished.generation_digest
    assert repeated.sequence == finished.sequence + 1
    assert service.list_chunks(repeated.id).items[0].id != views[0].chunk.id
    with pytest.raises(DomainError) as conflict:
        service.start(extraction, start.model_copy(update={"origin": ChunkOrigin.HOST}))
    assert conflict.value.code is ErrorCode.DOMAIN_CONFLICT


def test_host_validation_receipts_table_ranges_and_historical_reads(app, tmp_path):
    extraction, data = _mixed(app, tmp_path)
    service = app.services.policy_intelligence
    gen = service.start(
        extraction, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
    )
    blocks = _blocks(service, gen.id)
    first_cell = next(block for block in blocks if block.piece.span.row == 1)
    foreign = _ready_text(app, tmp_path, "Foreign extraction\n")
    other = service.start(
        foreign, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
    )
    with pytest.raises(DomainError, match="business rule"):
        service.submit(
            gen.id, _batch("foreign", 0, _proposal(_blocks(service, other.id)[0]))
        )
    for proposals in (
        (_proposal(blocks[1]),),
        (_proposal(blocks[0], blocks[1]), _proposal(blocks[1])),
        (_proposal(blocks[0], blocks[1]), _proposal(blocks[3])),
        (_proposal(blocks[1], blocks[0]),),
        (
            _proposal(
                blocks[0],
                printed_clause=PrintedLabel(label="1.1", anchor=blocks[0].ref),
            ),
        ),
    ):
        with pytest.raises(DomainError) as error:
            service.submit(gen.id, _batch("invalid", 0, *proposals))
        assert error.value.code is ErrorCode.DOMAIN_INVALID
        assert service.status(gen.id) == gen
    text = _proposal(
        blocks[0],
        blocks[first_cell.position - 2],
        printed_clause=PrintedLabel(label="1.1", anchor=blocks[1].ref),
        annotations=HostAnnotations(
            inferred_section="Room category", search_terms=("accommodation",)
        ),
    )
    first = _batch("wording", 0, text)
    receipt = service.submit(gen.id, first)
    with pytest.raises(DomainError):
        service.finalize(gen.id, FinalizeGeneration(expected_edit_revision=1))
    with pytest.raises(DomainError):
        service.submit(gen.id, _batch("wording", 0, _proposal(blocks[0])))
    with pytest.raises(policy_intelligence.ChunkEditConflict) as stale:
        service.submit(gen.id, _batch("stale", 0, text))
    assert stale.value.current.next_block == first_cell.ref == receipt.next_block
    table = first_cell.piece.span.segment_id
    with pytest.raises(DomainError):
        service.submit(
            gen.id,
            _batch(
                "absent-cell",
                1,
                ChunkProposal(
                    ranges=(
                        TableRange(
                            segment_id=table,
                            first=Cell(row=1, column=1),
                            last=Cell(row=3, column=3),
                        ),
                    )
                ),
            ),
        )
    for key, revision, first_row, last_row, last_column in (
        ("header", 1, 1, 1, 3),
        ("values", 2, 2, 3, 2),
    ):
        service.submit(
            gen.id,
            _batch(
                key,
                revision,
                ChunkProposal(
                    ranges=(
                        TableRange(
                            segment_id=table,
                            first=Cell(row=first_row, column=1),
                            last=Cell(row=last_row, column=last_column),
                        ),
                    )
                ),
            ),
        )
    params = FinalizeGeneration(
        expected_edit_revision=3, semantic_review=SemanticReview.HOST_DECLARED
    )
    finished = service.finalize(gen.id, params)
    assert finished == service.finalize(gen.id, params)
    assert finished.state is ChunkState.FINALIZED
    assert finished.semantic_review is SemanticReview.HOST_DECLARED
    assert (
        service.submit(gen.id, first) == service.receipt(gen.id, "wording") == receipt
    )
    with pytest.raises(DomainError):
        service.cancel(gen.id)
    with pytest.raises(DomainError):
        service.finalize(
            gen.id,
            params.model_copy(update={"semantic_review": SemanticReview.UNASSESSED}),
        )
    with pytest.raises(DomainError):
        service.get_chunk(other.id, receipt.chunk_ids[0])
    view = service.get_chunk(gen.id, receipt.chunk_ids[0])
    assert [piece.text for piece in view.pieces] == data["pages"]
    assert view.metadata.annotations.inferred_section == "Room category"
    assert view.metadata.printed_clause.label == "1.1"
    values = service.receipt(gen.id, "values").chunk_ids[0]
    assert [
        span.column
        for span in service.get_chunk(gen.id, values).metadata.table_header_candidates
    ] == [1, 2, 3]
    assert service.list_chunks(gen.id, page=Page(limit=1)).next_offset == 1
    assert not service.list(extraction_id=extraction, unfinished_only=True).items


def test_large_logical_units_unicode_resource_limits_and_exact_boundaries(
    app, tmp_path
):
    text = ("\r\n" + "e\u0301🏥" * 3_600 + "\r\n").removeprefix("\r\n")
    cell = "🛏" * 3_500
    extraction = _ready_text(
        app, tmp_path, text, table=(("header", "value"), ("", cell))
    )
    service = app.services.policy_intelligence
    local = service.start(
        extraction, StartGeneration(operation_key="local", origin=ChunkOrigin.LOCAL)
    )
    blocks = _blocks(service, local.id)
    assert not any(block.piece.text.startswith("\u0301") for block in blocks)
    host = service.start(
        extraction, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
    )
    for proposal in (
        _proposal(blocks[0], blocks[-1]),
        _proposal(
            blocks[0], annotations=HostAnnotations(search_terms=("🏥" * 80,) * 16)
        ),
    ):
        with pytest.raises(DomainError) as limit:
            service.submit(host.id, _batch("limit", 0, proposal))
        assert limit.value.code is ErrorCode.POLICY_CHUNK_LIMIT
    large = _proposal(
        blocks[0], annotations=HostAnnotations(search_terms=("🏥" * 80,) * 16)
    )
    with pytest.raises(DomainError) as limit:
        service.submit(host.id, _batch("big-batch", 0, *(large for _ in range(16))))
    assert limit.value.code is ErrorCode.POLICY_CHUNK_LIMIT
    finished = service.run_local(local.id)
    pieces = [
        piece
        for chunk in service.list_chunks(finished.id).items
        for piece in service.get_chunk(finished.id, chunk.id).pieces
    ]
    values = _channel_text(pieces)
    assert values[(None, 1, None, None)].encode("utf-8") == text.encode("utf-8")
    assert values[(None, 1, 2, 1)] == ""
    assert values[(None, 1, 2, 2)] == cell


def test_readiness_file_verification_and_extraction_successor_isolation(app, tmp_path):
    path = tmp_path / "claim.txt"
    path.write_text("Synthetic source", encoding="utf-8")
    claims = _import(app, path, DocumentCategory.CLAIM)
    local_path = tmp_path / "policy.txt"
    local_path.write_text("Synthetic policy wording", encoding="utf-8")
    policy = _import(app, local_path)
    app.services.extractions.submit_raw(claims, _raw_text("Synthetic claim"))
    app.services.extractions.finalize(claims)
    service = app.services.policy_intelligence
    start = StartGeneration(operation_key="start", origin=ChunkOrigin.LOCAL)
    for extraction in (claims, policy):
        with pytest.raises(DomainError) as invalid:
            service.start(extraction, start)
        assert invalid.value.code is ErrorCode.DOMAIN_INVALID
    app.services.extractions.submit_raw(policy, _raw_text("Old wording"))
    app.services.extractions.finalize(policy)
    before = service.run_local(service.start(policy, start).id)
    old_chunk = service.list_chunks(before.id).items[0]
    revised = app.services.extractions.new_version(policy).extraction.id
    app.services.extractions.submit_raw(revised, _raw_text("Corrected wording"))
    app.services.extractions.finalize(revised)
    with pytest.raises(DomainError):
        service.start(
            revised,
            StartGeneration(
                operation_key="bad-parent",
                origin=ChunkOrigin.LOCAL,
                parent_generation_id=before.id,
            ),
        )
    after = service.run_local(service.start(revised, start).id)
    assert (
        after.id != before.id
        and after.document_revision_id == before.document_revision_id
    )
    assert service.get_chunk(before.id, old_chunk.id).pieces[0].text == "Old wording"
    foreign = service.source_catalog(after.id).blocks[0].piece.span
    with pytest.raises(IntegrityError), app.database.transaction() as session:
        session.connection().exec_driver_sql(
            "UPDATE policy_chunk_spans SET unit_id = ?, segment_id = ? "
            "WHERE extraction_id = ?",
            (foreign.unit_id.hex, foreign.segment_id.hex, policy.hex),
        )
    managed = app.services.documents.lookup(before.document_revision_id)
    managed.write_bytes(b"tampered")
    with pytest.raises(StorageError) as changed:
        service.start(
            policy, start.model_copy(update={"operation_key": "verify-again"})
        )
    assert changed.value.code is ErrorCode.MANAGED_FILE_CHANGED
    assert service.get_chunk(before.id, old_chunk.id).pieces[0].text == "Old wording"


def test_cross_segment_range_and_cancelled_prefix(app, tmp_path):
    path = tmp_path / "two-segments.txt"
    path.write_bytes(b"4.1 and 4.1\r\ncontinued.")
    extraction = _import(app, path)
    app.services.extractions.submit_raw(
        extraction,
        RawBatch(
            units=(
                SourceUnit(
                    position=1,
                    key="document",
                    state=UnitState.EXTRACTED,
                    segments=(
                        Segment(text="4.1 and 4.1\r\n"),
                        Segment(text="continued."),
                    ),
                ),
            )
        ),
    )
    app.services.extractions.finalize(extraction)
    service = app.services.policy_intelligence
    gen = service.start(
        extraction,
        StartGeneration(operation_key="cross-segment", origin=ChunkOrigin.HOST),
    )
    first, second = service.source_catalog(gen.id).blocks
    with pytest.raises(DomainError):
        service.submit(
            gen.id,
            _batch(
                "ambiguous",
                0,
                _proposal(
                    first,
                    second,
                    printed_clause=PrintedLabel(label="4.1", anchor=first.ref),
                ),
            ),
        )
    batch = _batch("exact", 0, _proposal(first, second))
    receipt = service.submit(gen.id, batch)
    assert service.cancel(gen.id).state is ChunkState.CANCELLED
    assert service.submit(gen.id, batch) == receipt
    with pytest.raises(DomainError):
        service.submit(gen.id, _batch("new", 1, _proposal(first, second)))
    view = service.get_chunk(gen.id, receipt.chunk_ids[0])
    assert view.generation_state is ChunkState.CANCELLED
    assert len({piece.span.segment_id for piece in view.pieces}) == 2
    assert (
        "".join(piece.text for piece in view.pieces).encode("utf-8")
        == path.read_bytes()
    )


@_PATCH_REQUIRED
def test_concurrent_batches_serialize_and_retry_across_clients(
    settings, tmp_path, monkeypatch
):
    with create_application(settings) as first, create_application(settings) as second:
        extraction = _ready_text(first, tmp_path, "Room rent\nINR 5000\n")
        service = first.services.policy_intelligence
        gen = service.start(
            extraction, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
        )
        block = service.source_catalog(gen.id).blocks[0]
        barrier = Barrier(2)
        prepare = policy_intelligence.prepare

        def race(*args, **kwargs):
            result = prepare(*args, **kwargs)
            barrier.wait(timeout=10)
            return result

        monkeypatch.setattr(policy_intelligence, "prepare", race)
        alternate = second.services.policy_intelligence
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(service.submit, gen.id, _batch("a", 0, _proposal(block)))
            b = pool.submit(alternate.submit, gen.id, _batch("b", 0, _proposal(block)))
            outcomes = []
            for work in (a, b):
                try:
                    outcomes.append(work.result(timeout=20))
                except policy_intelligence.ChunkEditConflict as exc:
                    outcomes.append(exc)
        (stale,) = [
            item
            for item in outcomes
            if isinstance(item, policy_intelligence.ChunkEditConflict)
        ]
        (receipt,) = [item for item in outcomes if item is not stale]
        assert stale.current.edit_revision == receipt.edit_revision == 1
        assert stale.current.next_block == receipt.next_block
        assert (
            alternate.submit(gen.id, _batch(receipt.batch_key, 0, _proposal(block)))
            == receipt
        )
        assert len(service.list_chunks(gen.id).items) == 1


@_PATCH_REQUIRED
def test_late_local_worker_cannot_write_after_cancellation(
    settings, tmp_path, monkeypatch
):
    with create_application(settings) as first, create_application(settings) as second:
        extraction = _ready_text(first, tmp_path, "Room rent\nINR 5000\n")
        service = first.services.policy_intelligence
        gen = service.start(
            extraction, StartGeneration(operation_key="local", origin=ChunkOrigin.LOCAL)
        )
        entered = Event()
        release = Event()
        prepare = policy_intelligence.prepare

        def pause(*args, **kwargs):
            result = prepare(*args, **kwargs)
            entered.set()
            assert release.wait(timeout=15)
            return result

        monkeypatch.setattr(policy_intelligence, "prepare", pause)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(service.run_local, gen.id)
            try:
                assert entered.wait(timeout=15)
                cancelled = second.services.policy_intelligence.cancel(gen.id)
                assert cancelled.state is ChunkState.CANCELLED
            finally:
                release.set()
            with pytest.raises(DomainError) as error:
                pending.result(timeout=20)
        assert error.value.code is ErrorCode.DOMAIN_CONFLICT
        assert service.cancel(gen.id) == cancelled
        assert not service.list_chunks(gen.id).items


_CRASH_WORKER = """
import sys
from pathlib import Path
from threading import Event
from uuid import UUID
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.policy_intelligence.contracts import HostBatch
from claimiq.repositories.policy_intelligence import PolicyChunkRepository

workspace, generation, first, second, marker = sys.argv[1:]
with create_application(Settings(data_dir=Path(workspace))) as app:
    service = app.services.policy_intelligence
    service.submit(UUID(generation), HostBatch.model_validate_json(first))
    original = PolicyChunkRepository.append
    def hold_uncommitted(repo, generation, chunks):
        result = original(repo, generation, chunks)
        repo.session.flush()
        Path(marker).write_text("second transaction open", encoding="utf-8")
        Event().wait()
        return result
    PolicyChunkRepository.append = hold_uncommitted
    service.submit(UUID(generation), HostBatch.model_validate_json(second))
"""


@_PATCH_REQUIRED
def test_reopen_after_process_termination_preserves_only_committed_prefix(
    settings, tmp_path
):
    with create_application(settings) as app:
        extraction = _ready_text(app, tmp_path, "Room rent\nINR 5000\n")
        service = app.services.policy_intelligence
        gen = service.start(
            extraction, StartGeneration(operation_key="host", origin=ChunkOrigin.HOST)
        )
        first, second = service.source_catalog(gen.id).blocks
    first_batch = _batch("committed", 0, _proposal(first))
    second_batch = _batch("uncommitted", 1, _proposal(second))
    marker = tmp_path / "transaction-open.txt"
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CRASH_WORKER,
            str(settings.data_dir),
            str(gen.id),
            first_batch.model_dump_json(),
            second_batch.model_dump_json(),
            str(marker),
        ],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        stderr=subprocess.PIPE,
    ) as worker:
        deadline = monotonic() + 30
        try:
            while (
                not marker.exists() and worker.poll() is None and monotonic() < deadline
            ):
                sleep(0.05)
        finally:
            if worker.poll() is None:
                worker.kill()
            _, stderr = worker.communicate(timeout=10)
    assert marker.exists(), stderr.decode("utf-8")
    assert worker.returncode != 0
    with create_application(settings) as app:
        service = app.services.policy_intelligence
        (recovered,) = service.list(unfinished_only=True).items
        assert recovered.id == gen.id and recovered.next_block == second.ref
        assert recovered.blocks_covered == recovered.edit_revision == 1
        assert service.submit(gen.id, first_batch) == service.receipt(
            gen.id, "committed"
        )
        with pytest.raises(DomainError) as absent:
            service.receipt(gen.id, "uncommitted")
        assert absent.value.code is ErrorCode.NOT_FOUND
        assert len(service.list_chunks(gen.id).items) == 1
        assert service.submit(gen.id, second_batch).edit_revision == 2
        assert (
            service.finalize(gen.id, FinalizeGeneration(expected_edit_revision=2)).state
            is ChunkState.FINALIZED
        )

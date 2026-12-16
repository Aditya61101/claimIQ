"""Stage immutable-parent replacement windows until child finalization."""

from uuid import UUID, uuid4

from sqlalchemy import func, select

from claimiq.core.exceptions import ErrorCode
from claimiq.models.policy_context import PolicyRefinementWindow
from claimiq.models.policy_intelligence import (
    PolicyChunk,
    PolicyChunkGeneration,
    PolicyChunkReceipt,
)
from claimiq.policy_intelligence.chunking import PreparedChunk, prepare
from claimiq.policy_intelligence.contracts import (
    BatchReceipt,
    RefinementBatch,
    RefinementWindow,
)
from claimiq.policy_intelligence.source import SourceCatalog, canonical_bytes, digest
from claimiq.policy_intelligence.types import (
    MAX_BATCH_BYTES,
    MAX_CHUNKS,
    MAX_SPANS,
    ChunkOrigin,
)
from claimiq.repositories.policy_intelligence import PolicyChunkRepository
from claimiq.services.common import DomainError, conflict, insert, invalid, require

_WINDOW_LIMIT = 128


def _payload(batch: RefinementBatch) -> tuple[dict, str]:
    try:
        payload = batch.model_dump(mode="json")
        size = len(canonical_bytes(payload))
    except (UnicodeError, ValueError) as exc:
        raise invalid("The refinement must contain valid Unicode.") from exc
    if size > MAX_BATCH_BYTES:
        raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Refinement batch byte limit.")
    return payload, digest(payload)


def _replace(catalog: SourceCatalog, batch: RefinementBatch, first: int, last: int):
    chunks = prepare(catalog, batch.chunks, frontier=first - 1)
    if chunks[-1].last != last:
        raise invalid("Replacement chunks must cover their entire parent window.")
    return chunks


def _windows(generation_id: UUID):
    return select(PolicyRefinementWindow).where(
        PolicyRefinementWindow.generation_id == generation_id
    )


def list_windows(context, generation_id: UUID) -> tuple[RefinementWindow, ...]:
    with context.operation() as session:
        row = require(session, PolicyChunkGeneration, generation_id)
        if row.origin is not ChunkOrigin.REFINED:
            raise invalid("A refinement generation is required.")
        return tuple(
            RefinementWindow.model_validate(item)
            for item in session.scalars(
                _windows(row.id).order_by(PolicyRefinementWindow.first_ordinal)
            )
        )


def submit_window(context, generation_id: UUID, batch: RefinementBatch) -> BatchReceipt:
    # The base preparation service owns the shared revision and receipt semantics.
    from claimiq.services.policy_intelligence import (
        _catalog,
        _receipt,
        _require_edit,
        _retry,
        _touch,
        load_chunk_source,
    )

    payload, checksum = _payload(batch)
    with context.operation() as session:
        row = require(session, PolicyChunkGeneration, generation_id)
        repo = PolicyChunkRepository(session)
        if item := repo.receipt(row.id, batch.batch_key):
            return _retry(row, item, checksum)
        _require_edit(row, batch.expected_edit_revision, ChunkOrigin.REFINED)
        if not batch.first_ordinal <= batch.last_ordinal < batch.first_ordinal + 32:
            raise invalid(
                "Refinement requires an ordered window of up to 32 parent chunks."
            )
        parent = list(
            session.scalars(
                repo.chunks(row.parent_generation_id).where(
                    PolicyChunk.ordinal.between(batch.first_ordinal, batch.last_ordinal)
                )
            )
        )
        if len(parent) != batch.last_ordinal - batch.first_ordinal + 1:
            raise invalid("Refinement window is outside the finalized parent.")
        first, last = parent[0].first_block, parent[-1].last_block
        source = load_chunk_source(session, row.extraction_id)
    chunks = _replace(_catalog(row, source), batch, first, last)
    with context.operation(write=True) as session:
        row = require(session, PolicyChunkGeneration, generation_id)
        repo = PolicyChunkRepository(session)
        if item := repo.receipt(row.id, batch.batch_key):
            return _retry(row, item, checksum)
        _require_edit(row, batch.expected_edit_revision, ChunkOrigin.REFINED)
        window = PolicyRefinementWindow
        existing = _windows(row.id)
        if (
            session.scalar(
                existing.where(
                    window.first_ordinal <= batch.last_ordinal,
                    window.last_ordinal >= batch.first_ordinal,
                ).limit(1)
            )
            is not None
        ):
            raise conflict("Refinement windows must not overlap.")
        if (
            session.scalar(select(func.count()).select_from(existing.subquery()))
            >= _WINDOW_LIMIT
        ):
            raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Refinement window limit.")
        _touch(row)
        row.blocks_covered += last - first + 1
        item = insert(
            session,
            PolicyChunkReceipt(
                generation_id=row.id,
                batch_key=batch.batch_key,
                edit_revision=row.edit_revision,
                blocks_covered=row.blocks_covered,
                chunk_ids=[str(uuid4()) for _ in chunks],
                payload_digest=checksum,
            ),
        )
        session.add(
            window(
                generation_id=row.id,
                batch_key=batch.batch_key,
                first_ordinal=batch.first_ordinal,
                last_ordinal=batch.last_ordinal,
                proposals=payload["chunks"],
            )
        )
        return _receipt(row, item)


def compose(
    repo: PolicyChunkRepository, row: PolicyChunkGeneration, catalog: SourceCatalog
) -> tuple[tuple[PreparedChunk, ...], tuple[UUID | None, ...]]:
    from claimiq.services.policy_intelligence import verify_finalized_partition

    parent_row = require(repo.session, PolicyChunkGeneration, row.parent_generation_id)
    parent = repo.prepared_chunks(parent_row.id)
    verify_finalized_partition(parent_row, catalog, parent)
    windows = list(
        repo.session.scalars(
            _windows(row.id).order_by(PolicyRefinementWindow.first_ordinal)
        )
    )
    chunks = []
    ids = []
    position = 0
    for window in windows:
        receipt = repo.receipt(row.id, window.batch_key)
        if receipt is None:
            raise conflict("The staged refinement is missing its receipt.")
        batch = RefinementBatch(
            batch_key=window.batch_key,
            expected_edit_revision=receipt.edit_revision - 1,
            first_ordinal=window.first_ordinal,
            last_ordinal=window.last_ordinal,
            chunks=window.proposals,
        )
        start, end = window.first_ordinal - 1, window.last_ordinal
        if (
            not position <= start < end <= len(parent)
            or _payload(batch)[1] != receipt.payload_digest
        ):
            raise conflict("The staged refinement failed integrity checks.")
        chunks.extend(parent[position:start])
        ids.extend([None] * (start - position))
        replacement = _replace(
            catalog, batch, parent[start].first, parent[end - 1].last
        )
        if len(replacement) != len(receipt.chunk_ids):
            raise conflict("The staged refinement does not match its receipt.")
        chunks.extend(replacement)
        ids.extend(UUID(item) for item in receipt.chunk_ids)
        position = end
    chunks.extend(parent[position:])
    ids.extend([None] * (len(parent) - position))
    if (
        len(chunks) > MAX_CHUNKS
        or sum(len(chunk.spans) for chunk in chunks) > MAX_SPANS
    ):
        raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Finalized refinement size.")
    return tuple(chunks), tuple(ids)

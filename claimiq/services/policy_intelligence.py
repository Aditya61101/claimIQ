"""Application operations for local and host policy chunk preparation."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.extraction.types import MAX_UNITS, ExtractionState
from claimiq.models import DocumentExtraction, DocumentRevision
from claimiq.models.policy_intelligence import (
    PolicyChunk,
    PolicyChunkGeneration,
    PolicyChunkReceipt,
)
from claimiq.policy_intelligence.chunking import (
    PreparedChunk,
    check_partition,
    chunk_digest,
    local_proposals,
    prepare,
    recover_selector,
)
from claimiq.policy_intelligence.contracts import (
    BatchReceipt,
    BlockRange,
    ChunkMetadata,
    ChunkProposal,
    ChunkRecord,
    ChunkView,
    FinalizeGeneration,
    GenerationRecord,
    HostAnnotations,
    HostBatch,
    PrintedClause,
    RefinementBatch,
    RefinementWindow,
    ResultsPage,
    SourcePage,
    SourceWindow,
    StartGeneration,
)
from claimiq.policy_intelligence.source import (
    SourceCatalog,
    StoredSource,
    block_ref,
    canonical_bytes,
    digest,
)
from claimiq.policy_intelligence.types import (
    ADDRESS_VERSION,
    MAX_BATCH_BYTES,
    ChunkOrigin,
    ChunkState,
    SemanticReview,
)
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.repositories.policy_intelligence import PolicyChunkRepository
from claimiq.services.common import (
    DomainError,
    ServiceContext,
    conflict,
    insert,
    invalid,
    now,
    require,
)
from claimiq.services.contracts import DEFAULT_PAGE, Page
from claimiq.services.extraction import (
    recheck_managed_revision,
    verify_managed_revision,
)
from claimiq.services.extraction_content import describe_coverage, load_units
from claimiq.services.policy_refinement import compose, list_windows, submit_window
from claimiq.storage.local import LocalStorage

_DEFAULT_SOURCE_WINDOW = SourceWindow()


def _next_block(row: PolicyChunkGeneration, covered: int) -> str | None:
    return (
        block_ref(row.extraction_id, covered + 1)
        if row.origin is not ChunkOrigin.REFINED and covered < row.block_count
        else None
    )


def _record(row: PolicyChunkGeneration) -> GenerationRecord:
    return GenerationRecord.model_validate(row).model_copy(
        update={"next_block": _next_block(row, row.blocks_covered)}
    )


class ChunkEditConflict(DomainError):
    """A stale edit revision with the current resume location."""

    def __init__(self, row: PolicyChunkGeneration) -> None:
        self.current = _record(row)
        super().__init__(
            ErrorCode.DOMAIN_CONFLICT, "The expected edit revision is stale."
        )


def _ready_revision(session: Session, extraction_id: UUID) -> DocumentRevision:
    extraction = require(session, DocumentExtraction, extraction_id)
    revision = require(session, DocumentRevision, extraction.document_revision_id)
    coverage, _ = describe_coverage(
        extraction,
        ExtractionRepository(session).coverage(extraction_id),
        revision.document_category,
    )
    if not coverage.indexing_ready:
        raise invalid("Chunk preparation requires a Phase 4 indexing-ready extraction.")
    if extraction.raw_schema_version != 1:
        raise invalid("The extraction uses an unsupported raw source version.")
    return revision


def load_chunk_source(session: Session, extraction_id: UUID) -> StoredSource:
    units, next_offset = load_units(
        ExtractionRepository(session),
        extraction_id,
        offset=0,
        limit=MAX_UNITS,
        position=None,
        segment_position=None,
    )
    if next_offset is not None:
        raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Source unit limit.")
    return StoredSource(units)


def _catalog(row: PolicyChunkGeneration, source: StoredSource) -> SourceCatalog:
    if row.addressing_version != ADDRESS_VERSION:
        raise invalid("The generation uses an unsupported source addressing version.")
    catalog = SourceCatalog(row.extraction_id, row.document_revision_id, source)
    if catalog.digest != row.catalog_digest or len(catalog.blocks) != row.block_count:
        raise conflict("The stored source catalog differs from the started generation.")
    return catalog


def _check_start(row: PolicyChunkGeneration, request_digest: str) -> GenerationRecord:
    if row.operation_digest != request_digest:
        raise conflict(
            "The operation key already identifies different generation options."
        )
    return _record(row)


def _require_edit(
    row: PolicyChunkGeneration, expected: int, origin: ChunkOrigin
) -> None:
    if row.origin is not origin:
        raise invalid("The operation requires a different generation origin.")
    if row.state is not ChunkState.OPEN:
        raise conflict("Only an open generation accepts changes.")
    if row.edit_revision != expected:
        raise ChunkEditConflict(row)


def _receipt(row: PolicyChunkGeneration, item: PolicyChunkReceipt) -> BatchReceipt:
    return BatchReceipt(
        generation_id=row.id,
        batch_key=item.batch_key,
        edit_revision=item.edit_revision,
        blocks_covered=item.blocks_covered,
        next_block=_next_block(row, item.blocks_covered),
        chunk_ids=tuple(UUID(value) for value in item.chunk_ids),
    )


def _retry(
    row: PolicyChunkGeneration, item: PolicyChunkReceipt, payload_digest: str
) -> BatchReceipt:
    if item.payload_digest != payload_digest:
        raise conflict("The batch key already identifies a different submission.")
    return _receipt(row, item)


def _touch(row: PolicyChunkGeneration) -> None:
    row.edit_revision += 1
    row.updated_at = max(now(), row.updated_at)


def _finish(
    row: PolicyChunkGeneration,
    chunks: tuple[PreparedChunk, ...],
    review: SemanticReview,
) -> None:
    _touch(row)
    row.state = ChunkState.FINALIZED
    row.closed_at = row.updated_at
    row.semantic_review = review
    row.generation_digest = generation_digest(row, chunks, review)


def generation_digest(
    row: PolicyChunkGeneration,
    chunks: tuple[PreparedChunk, ...],
    review: SemanticReview,
) -> str:
    return digest(
        {
            "catalog": row.catalog_digest,
            "origin": row.origin,
            "profile": row.profile,
            "host_profile": row.host_profile,
            "review": review,
            "chunks": [[chunk.first, chunk.last, chunk.digest] for chunk in chunks],
        }
    )


def verify_finalized_partition(
    row: PolicyChunkGeneration,
    catalog: SourceCatalog,
    chunks: tuple[PreparedChunk, ...],
) -> None:
    if (
        row.state is not ChunkState.FINALIZED
        or row.extraction_id != catalog.extraction_id
        or row.document_revision_id != catalog.revision_id
        or row.addressing_version != ADDRESS_VERSION
        or row.catalog_digest != catalog.digest
        or row.block_count != len(catalog.blocks)
        or row.blocks_covered != row.block_count
        or row.chunk_count != len(chunks)
        or generation_digest(row, chunks, row.semantic_review) != row.generation_digest
    ):
        raise conflict("The finalized generation does not reconstruct its identity.")
    if check_partition(catalog, chunks) != row.span_count:
        raise conflict("The finalized generation has inconsistent span coverage.")


def _finished_retry(
    row: PolicyChunkGeneration, request: FinalizeGeneration
) -> GenerationRecord:
    if row.origin not in {ChunkOrigin.HOST, ChunkOrigin.REFINED}:
        raise invalid("Only a host generation accepts host finalization.")
    if (
        row.edit_revision != request.expected_edit_revision + 1
        or row.semantic_review is not request.semantic_review
    ):
        raise conflict("The generation was finalized with different options.")
    return _record(row)


class PolicyIntelligenceService:
    def __init__(self, context: ServiceContext, storage: LocalStorage) -> None:
        self._context = context
        self._storage = storage

    def start(self, extraction_id: UUID, request: StartGeneration) -> GenerationRecord:
        if (
            request.origin is ChunkOrigin.REFINED
            and request.parent_generation_id is None
        ):
            raise invalid("Refinement requires a finalized parent generation.")
        if request.origin == ChunkOrigin.LOCAL and request.host_profile is not None:
            raise invalid("Only a host generation accepts a host profile.")
        request_digest = digest(request.model_dump(mode="json"))
        with self._context.operation() as session:
            repo = PolicyChunkRepository(session)
            if row := repo.by_operation(extraction_id, request.operation_key):
                return _check_start(row, request_digest)
            revision = _ready_revision(session, extraction_id)
            source = load_chunk_source(session, extraction_id)
        checked = verify_managed_revision(self._storage, revision)
        catalog = SourceCatalog(extraction_id, revision.id, source)
        if not catalog.blocks:
            raise invalid("The indexing-ready extraction has no addressable source.")
        with self._context.operation(write=True) as session:
            repo = PolicyChunkRepository(session)
            if row := repo.by_operation(extraction_id, request.operation_key):
                return _check_start(row, request_digest)
            revision = _ready_revision(session, extraction_id)
            recheck_managed_revision(self._storage, revision, checked)
            if request.parent_generation_id is not None:
                parent = require(
                    session, PolicyChunkGeneration, request.parent_generation_id
                )
                if (
                    parent.extraction_id != extraction_id
                    or parent.state is not ChunkState.FINALIZED
                    or (
                        request.origin is ChunkOrigin.REFINED
                        and (
                            parent.addressing_version != ADDRESS_VERSION
                            or parent.catalog_digest != catalog.digest
                        )
                    )
                ):
                    raise invalid(
                        "A parent must be a finalized generation of this extraction."
                    )
            created = now()
            row = insert(
                session,
                PolicyChunkGeneration(
                    extraction_id=extraction_id,
                    document_revision_id=revision.id,
                    revision_sha256=revision.sha256,
                    sequence=repo.next_sequence(extraction_id),
                    operation_key=request.operation_key,
                    operation_digest=request_digest,
                    parent_generation_id=request.parent_generation_id,
                    origin=request.origin,
                    profile={
                        ChunkOrigin.LOCAL: "local-v1",
                        ChunkOrigin.HOST: "host-v1",
                        ChunkOrigin.REFINED: "refined-v1",
                    }[request.origin],
                    host_profile=request.host_profile,
                    addressing_version=ADDRESS_VERSION,
                    state=ChunkState.OPEN,
                    semantic_review=SemanticReview.UNASSESSED,
                    block_count=len(catalog.blocks),
                    catalog_digest=catalog.digest,
                    created_at=created,
                    updated_at=created,
                ),
            )
            return _record(row)

    def status(self, generation_id: UUID) -> GenerationRecord:
        with self._context.operation() as session:
            return _record(require(session, PolicyChunkGeneration, generation_id))

    def list(
        self,
        *,
        extraction_id: UUID | None = None,
        unfinished_only: bool = False,
        page: Page = DEFAULT_PAGE,
    ) -> ResultsPage[GenerationRecord]:
        with self._context.operation() as session:
            statement = select(PolicyChunkGeneration)
            if extraction_id is not None:
                require(session, DocumentExtraction, extraction_id)
                statement = statement.where(
                    PolicyChunkGeneration.extraction_id == extraction_id
                )
            if unfinished_only:
                statement = statement.where(
                    PolicyChunkGeneration.state == ChunkState.OPEN
                )
            rows = list(
                session.scalars(
                    statement.order_by(
                        PolicyChunkGeneration.created_at.desc(),
                        PolicyChunkGeneration.id.desc(),
                    )
                    .offset(page.offset)
                    .limit(page.limit + 1)
                )
            )
            return ResultsPage(
                items=tuple(_record(row) for row in rows[: page.limit]),
                next_offset=page.offset + page.limit
                if len(rows) > page.limit
                else None,
            )

    def source_catalog(
        self, generation_id: UUID, window: SourceWindow = _DEFAULT_SOURCE_WINDOW
    ) -> SourcePage:
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            source = load_chunk_source(session, row.extraction_id)
        return _catalog(row, source).page(window.start, window.limit)

    def run_local(self, generation_id: UUID) -> GenerationRecord:
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            if row.origin is ChunkOrigin.LOCAL and row.state is ChunkState.FINALIZED:
                return _record(row)
            expected = row.edit_revision
            _require_edit(row, expected, ChunkOrigin.LOCAL)
            revision = require(session, DocumentRevision, row.document_revision_id)
            source = load_chunk_source(session, row.extraction_id)
        checked = verify_managed_revision(self._storage, revision)
        catalog = _catalog(row, source)
        chunks = prepare(catalog, local_proposals(catalog))
        check_partition(catalog, chunks)
        with self._context.operation(write=True) as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            if row.origin is ChunkOrigin.LOCAL and row.state is ChunkState.FINALIZED:
                return _record(row)
            _require_edit(row, expected, ChunkOrigin.LOCAL)
            revision = _ready_revision(session, row.extraction_id)
            recheck_managed_revision(self._storage, revision, checked)
            PolicyChunkRepository(session).append(row, chunks)
            _finish(row, chunks, SemanticReview.UNASSESSED)
            return _record(row)

    def submit(self, generation_id: UUID, batch: HostBatch) -> BatchReceipt:
        try:
            payload = batch.model_dump(mode="json")
            payload_bytes = canonical_bytes(payload)
        except (UnicodeError, ValueError) as exc:
            raise invalid("The batch must contain valid Unicode.") from exc
        if len(payload_bytes) > MAX_BATCH_BYTES:
            raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Host batch byte limit.")
        payload_digest = digest(payload)
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            repo = PolicyChunkRepository(session)
            if item := repo.receipt(row.id, batch.batch_key):
                return _retry(row, item, payload_digest)
            _require_edit(row, batch.expected_edit_revision, ChunkOrigin.HOST)
            source = load_chunk_source(session, row.extraction_id)
        chunks = prepare(
            _catalog(row, source),
            batch.chunks,
            frontier=row.blocks_covered,
            chunk_count=row.chunk_count,
            span_count=row.span_count,
        )
        with self._context.operation(write=True) as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            repo = PolicyChunkRepository(session)
            if item := repo.receipt(row.id, batch.batch_key):
                return _retry(row, item, payload_digest)
            _require_edit(row, batch.expected_edit_revision, ChunkOrigin.HOST)
            chunk_ids = repo.append(row, chunks)
            _touch(row)
            item = insert(
                session,
                PolicyChunkReceipt(
                    generation_id=row.id,
                    batch_key=batch.batch_key,
                    edit_revision=row.edit_revision,
                    blocks_covered=row.blocks_covered,
                    chunk_ids=[str(value) for value in chunk_ids],
                    payload_digest=payload_digest,
                ),
            )
            return _receipt(row, item)

    def receipt(self, generation_id: UUID, batch_key: str) -> BatchReceipt:
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            item = require(session, PolicyChunkReceipt, (generation_id, batch_key))
            return _receipt(row, item)

    def list_receipts(
        self, generation_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> ResultsPage[BatchReceipt]:
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            receipts = list(
                session.scalars(
                    select(PolicyChunkReceipt)
                    .where(PolicyChunkReceipt.generation_id == row.id)
                    .order_by(PolicyChunkReceipt.edit_revision)
                    .offset(page.offset)
                    .limit(page.limit + 1)
                )
            )
            return ResultsPage(
                items=tuple(_receipt(row, item) for item in receipts[: page.limit]),
                next_offset=page.offset + page.limit
                if len(receipts) > page.limit
                else None,
            )

    def annotate(
        self,
        generation_id: UUID,
        *,
        ordinal: int,
        batch_key: str,
        expected_edit_revision: int,
        annotations: HostAnnotations,
    ) -> BatchReceipt:
        """Replace one parent chunk's annotations while retaining its source labels."""
        with self._context.operation() as session:
            child = require(session, PolicyChunkGeneration, generation_id)
            if child.origin is not ChunkOrigin.REFINED:
                raise invalid("A refinement generation is required.")
            parent = require(session, PolicyChunkGeneration, child.parent_generation_id)
            chunk = session.scalar(
                PolicyChunkRepository.chunks(parent.id).where(
                    PolicyChunk.ordinal == ordinal
                )
            )
            if chunk is None:
                raise invalid("Parent chunk ordinal is outside the finalized parent.")
            source = load_chunk_source(session, parent.extraction_id)
            catalog = _catalog(parent, source)
            metadata = ChunkMetadata.model_validate(chunk.metadata_payload)
            first, last = chunk.first_block, chunk.last_block
            extraction_id = parent.extraction_id

        def anchor(label):
            for block in catalog.blocks[:last]:
                if selector := recover_selector(block, label):
                    return selector
            raise invalid("An existing source label has no matching parent block.")

        return self.submit_refinement(
            generation_id,
            RefinementBatch(
                first_ordinal=ordinal,
                last_ordinal=ordinal,
                batch_key=batch_key,
                expected_edit_revision=expected_edit_revision,
                chunks=(
                    ChunkProposal(
                        ranges=(
                            BlockRange(
                                first=block_ref(extraction_id, first),
                                last=block_ref(extraction_id, last),
                            ),
                        ),
                        heading_path=tuple(
                            anchor(label) for label in metadata.heading_path
                        ),
                        printed_clause=anchor(metadata.printed_clause)
                        if metadata.printed_clause is not None
                        else None,
                        printed_clauses=tuple(
                            PrintedClause(
                                **anchor(label).model_dump(),
                                section_path=tuple(
                                    anchor(item) for item in label.section_path
                                ),
                            )
                            for label in metadata.printed_clauses
                        ),
                        annotations=annotations,
                    ),
                ),
            ),
        )

    def submit_refinement(
        self, generation_id: UUID, batch: RefinementBatch
    ) -> BatchReceipt:
        return submit_window(self._context, generation_id, batch)

    def refinement_windows(self, generation_id: UUID) -> tuple[RefinementWindow, ...]:
        return list_windows(self._context, generation_id)

    def finalize(
        self, generation_id: UUID, request: FinalizeGeneration
    ) -> GenerationRecord:
        with self._context.operation() as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            if row.state is ChunkState.FINALIZED:
                return _finished_retry(row, request)
            refined = row.origin is ChunkOrigin.REFINED
            origin = ChunkOrigin.REFINED if refined else ChunkOrigin.HOST
            _require_edit(row, request.expected_edit_revision, origin)
            if not refined and row.blocks_covered != row.block_count:
                raise conflict("The generation still has unassigned source blocks.")
            source = load_chunk_source(session, row.extraction_id)
            catalog = _catalog(row, source)
            repo = PolicyChunkRepository(session)
            if refined:
                chunks, identities = compose(repo, row, catalog)
            else:
                chunks = repo.prepared_chunks(row.id)
        span_count = check_partition(catalog, chunks)
        if not refined and (
            span_count != row.span_count or len(chunks) != row.chunk_count
        ):
            raise invalid("Stored chunk counts differ from the generation coverage.")
        with self._context.operation(write=True) as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            if row.state is ChunkState.FINALIZED:
                return _finished_retry(row, request)
            _require_edit(row, request.expected_edit_revision, origin)
            if refined:
                PolicyChunkRepository(session).append(
                    row, chunks, assigned_ids=identities
                )
            _finish(row, chunks, request.semantic_review)
            return _record(row)

    def cancel(self, generation_id: UUID) -> GenerationRecord:
        with self._context.operation(write=True) as session:
            row = require(session, PolicyChunkGeneration, generation_id)
            if row.state is ChunkState.FINALIZED:
                raise conflict("A finalized generation is immutable.")
            if row.state is ChunkState.OPEN:
                _touch(row)
                row.state = ChunkState.CANCELLED
                row.closed_at = row.updated_at
            return _record(row)

    def list_chunks(
        self, generation_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> ResultsPage[ChunkRecord]:
        with self._context.operation() as session:
            require(session, PolicyChunkGeneration, generation_id)
            statement = PolicyChunkRepository.chunks(generation_id)
            rows = list(
                session.scalars(statement.offset(page.offset).limit(page.limit + 1))
            )
            return ResultsPage(
                items=tuple(
                    ChunkRecord.model_validate(row) for row in rows[: page.limit]
                ),
                next_offset=page.offset + page.limit
                if len(rows) > page.limit
                else None,
            )

    def get_chunk(self, generation_id: UUID, chunk_id: UUID) -> ChunkView:
        with self._context.operation() as session:
            generation = require(session, PolicyChunkGeneration, generation_id)
            row = session.scalar(
                select(PolicyChunk).where(
                    PolicyChunk.generation_id == generation_id,
                    PolicyChunk.id == chunk_id,
                )
            )
            if row is None:
                raise DomainError(ErrorCode.NOT_FOUND)
            spans = PolicyChunkRepository(session).spans(row)
            source = load_chunk_source(session, generation.extraction_id)
            extraction = require(session, DocumentExtraction, generation.extraction_id)
            if extraction.state is not ExtractionState.FINALIZED:
                raise conflict("The chunk source extraction is no longer finalized.")
        metadata = ChunkMetadata.model_validate(row.metadata_payload)
        if not spans or chunk_digest(source, spans, metadata) != row.digest:
            raise conflict("The persisted chunk fails source reconstruction.")
        return ChunkView(
            chunk=ChunkRecord.model_validate(row),
            document_revision_id=generation.document_revision_id,
            generation_state=generation.state,
            generation_origin=generation.origin,
            metadata=metadata,
            pieces=tuple(source.piece(span) for span in spans),
        )

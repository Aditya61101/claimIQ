"""Application contracts for the policy source catalog and chunk generations."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StringConstraints

from claimiq.extraction.ingestion import Coordinates, Key
from claimiq.extraction.types import Method, Origin
from claimiq.policy_intelligence.types import (
    ADDRESS_VERSION,
    MAX_CHUNKS,
    ChunkOrigin,
    ChunkState,
    SemanticReview,
)
from claimiq.services.contracts import Input, Record

BlockRef = Annotated[
    str, StringConstraints(pattern=r"^v1:[0-9a-f]{32}:[1-9][0-9]{0,4}$")
]
LabelText = Annotated[str, StringConstraints(min_length=1, max_length=160)]
SearchTerm = Annotated[str, StringConstraints(min_length=1, max_length=80)]
Revision = Annotated[int, Field(strict=True, ge=0, le=MAX_CHUNKS + 1)]


class ChunkInput(Input):
    model_config = ConfigDict(hide_input_in_errors=True)


class StartGeneration(ChunkInput):
    operation_key: Key
    origin: ChunkOrigin
    host_profile: Key | None = None
    parent_generation_id: UUID | None = None


class BlockRange(ChunkInput):
    kind: Literal["blocks"] = "blocks"
    first: BlockRef
    last: BlockRef


class Cell(ChunkInput):
    row: Annotated[int, Field(strict=True, ge=1, le=128)]
    column: Annotated[int, Field(strict=True, ge=1, le=32)]


class TableRange(ChunkInput):
    kind: Literal["table"] = "table"
    segment_id: UUID
    first: Cell
    last: Cell


SourceRange = Annotated[BlockRange | TableRange, Field(discriminator="kind")]


class PrintedLabel(ChunkInput):
    label: LabelText
    anchor: BlockRef
    occurrence: Annotated[int, Field(strict=True, ge=1, le=640)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PrintedClause(PrintedLabel):
    section_path: tuple[PrintedLabel, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )


class RelationKind(StrEnum):
    DEFINITION = "DEFINITION"
    EXCEPTION = "EXCEPTION"
    EXCLUSION = "EXCLUSION"
    POSSIBLE_MODIFICATION = "POSSIBLE_MODIFICATION"


class CandidateRelation(ChunkInput):
    kind: RelationKind
    clause: LabelText
    revision_hint: UUID | None = None
    section_hint: LabelText | None = None


class HostAnnotations(ChunkInput):
    inferred_section: LabelText | None = None
    inferred_clause: LabelText | None = None
    search_terms: tuple[SearchTerm, ...] = Field(default=(), max_length=16)
    topics: tuple[SearchTerm, ...] = Field(
        default=(), max_length=8, exclude_if=lambda v: not v
    )
    relationships: tuple[CandidateRelation, ...] = Field(
        default=(),
        max_length=8,
        exclude_if=lambda v: not v,
    )


class ChunkProposal(ChunkInput):
    ranges: tuple[SourceRange, ...] = Field(min_length=1, max_length=32)
    heading_path: tuple[PrintedLabel, ...] = Field(default=(), max_length=8)
    printed_clause: PrintedLabel | None = None
    printed_clauses: tuple[PrintedClause, ...] = Field(
        default=(), max_length=16, exclude_if=lambda value: not value
    )
    annotations: HostAnnotations = Field(default_factory=HostAnnotations)


class HostBatch(ChunkInput):
    batch_key: Key
    expected_edit_revision: Revision
    chunks: tuple[ChunkProposal, ...] = Field(min_length=1, max_length=32)


class RefinementBatch(HostBatch):
    first_ordinal: Annotated[int, Field(strict=True, ge=1, le=MAX_CHUNKS)]
    last_ordinal: Annotated[int, Field(strict=True, ge=1, le=MAX_CHUNKS)]


class RefinementWindow(Record):
    first_ordinal: int
    last_ordinal: int
    batch_key: str


class FinalizeGeneration(ChunkInput):
    expected_edit_revision: Revision
    semantic_review: SemanticReview = SemanticReview.UNASSESSED


class SourceWindow(ChunkInput):
    start: BlockRef | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=64)] = 24


class SourceSpan(Record):
    unit_id: UUID
    segment_id: UUID
    start: int
    end: int
    row: int | None = None
    column: int | None = None


class SourcePiece(Record):
    span: SourceSpan
    text: str
    unit_position: int
    source_key: str
    page_number: int | None
    segment_position: int
    origin: Origin
    provider: str | None
    method: Method
    coordinates: Coordinates | None


class SourceBlock(Record):
    ref: BlockRef
    position: int
    piece: SourcePiece


class SourcePage(Record):
    extraction_id: UUID
    document_revision_id: UUID
    addressing_version: Literal[1] = ADDRESS_VERSION
    catalog_digest: str
    block_count: int
    blank_unit_positions: tuple[int, ...]
    blocks: tuple[SourceBlock, ...]
    next_block: BlockRef | None = None


class AnchoredLabel(Record):
    label: str
    span: SourceSpan


class AnchoredClause(AnchoredLabel):
    section_path: tuple[AnchoredLabel, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )


class ChunkMetadata(Record):
    heading_path: tuple[AnchoredLabel, ...] = ()
    printed_clause: AnchoredLabel | None = None
    printed_clauses: tuple[AnchoredClause, ...] = Field(
        default=(), max_length=16, exclude_if=lambda value: not value
    )
    annotations: HostAnnotations = Field(default_factory=HostAnnotations)
    table_header_candidates: tuple[SourceSpan, ...] = ()

    def source_labels(self) -> tuple[AnchoredLabel, ...]:
        legacy = (self.printed_clause,) if self.printed_clause is not None else ()
        return (
            *self.heading_path,
            *legacy,
            *self.printed_clauses,
            *(
                heading
                for clause in self.printed_clauses
                for heading in clause.section_path
            ),
        )


class GenerationRecord(Record):
    id: UUID
    extraction_id: UUID
    document_revision_id: UUID
    revision_sha256: str
    sequence: int
    parent_generation_id: UUID | None
    origin: ChunkOrigin
    profile: str
    host_profile: str | None
    addressing_version: int
    state: ChunkState
    semantic_review: SemanticReview
    edit_revision: int
    block_count: int
    blocks_covered: int
    next_block: BlockRef | None = None
    chunk_count: int
    span_count: int
    catalog_digest: str
    generation_digest: str | None
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None


class ChunkRecord(Record):
    id: UUID
    generation_id: UUID
    extraction_id: UUID
    ordinal: int
    first_block: int
    last_block: int
    digest: str


class ChunkView(Record):
    chunk: ChunkRecord
    document_revision_id: UUID
    generation_state: ChunkState
    generation_origin: ChunkOrigin
    metadata: ChunkMetadata
    pieces: tuple[SourcePiece, ...]


class BatchReceipt(Record):
    generation_id: UUID
    batch_key: str
    edit_revision: int
    blocks_covered: int
    next_block: BlockRef | None
    chunk_ids: tuple[UUID, ...]


class ResultsPage[T](Record):
    items: tuple[T, ...]
    next_offset: int | None

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from claimiq.policy_intelligence.contracts import ChunkInput, LabelText, SourcePiece
from claimiq.policy_intelligence.retrieval_contracts import (
    PolicyEvidence,
    RetrievalScope,
    ScopeIdentity,
    SharedEvidence,
    Token,
)
from claimiq.services.contracts import Record


class ClauseLookup(ChunkInput):
    scope: RetrievalScope
    clause: LabelText
    document_hint: UUID | None = Field(default=None, description="Exact document UUID.")
    section_hint: LabelText | None = None
    cursor: Token | None = None


class ClauseMatch(Record):
    chunk_id: UUID
    revision_id: UUID
    generation_id: UUID
    label: SourcePiece
    headings: tuple[str, ...]


Resolution = Literal["RESOLVED", "AMBIGUOUS", "UNRESOLVED"]


class ClauseResult(Record):
    scope: ScopeIdentity
    status: Resolution
    candidates: tuple[ClauseMatch, ...]
    truncated: bool = False
    next_cursor: str | None = None


class ChunkSelection(ChunkInput):
    chunk_id: UUID
    cursor: Token | None = None
    channel: Literal["chunk", "headings", "table_headers"] = "chunk"


class ChunkRead(ChunkSelection):
    scope: RetrievalScope


class ChunkReads(ChunkInput):
    scope: RetrievalScope
    items: tuple[ChunkSelection, ...] = Field(min_length=1, max_length=6)


class CompleteChunkPage(Record):
    evidence: PolicyEvidence
    canonical_piece_count: int
    canonical_character_count: int
    page_character_count: int
    next_cursor: str | None


class SharedChunkPage(CompleteChunkPage):
    evidence: SharedEvidence


class ChunkReadResult(Record):
    item_index: int
    chunk_id: UUID
    status: Literal["RETURNED", "OMITTED", "UNAVAILABLE"]
    page: SharedChunkPage | None = None


class ChunkReadsResult(Record):
    scope: ScopeIdentity
    items: tuple[ChunkReadResult, ...]
    response_truncated: bool


class ContextExpansion(ChunkInput):
    scope: RetrievalScope
    chunk_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)
    limit: Annotated[int, Field(strict=True, ge=1, le=12)] = 12
    include_inferred: bool = True


class ContextReason(Record):
    seed_chunk_id: UUID
    relation: Literal[
        "SEED",
        "PREVIOUS",
        "NEXT",
        "EXPLICIT_REFERENCE",
        "DEFINITION",
        "EXCEPTION",
        "EXCLUSION",
        "POSSIBLE_MODIFICATION",
    ]


class ContextItem(Record):
    evidence: PolicyEvidence
    reasons: tuple[ContextReason, ...]
    headings: tuple[SourcePiece, ...]
    table_headers: tuple[SourcePiece, ...]
    next_cursor: str | None
    source_context_truncated: bool = False


class ReferenceResolution(Record):
    seed_chunk_id: UUID
    origin: Literal["SOURCE_EXPLICIT", "HOST_INFERRED"]
    relation: str
    clause: str
    anchor: tuple[SourcePiece, ...]
    candidates: tuple[UUID, ...]
    status: Resolution
    truncated: bool = False


class ContextResult(Record):
    scope: ScopeIdentity
    items: tuple[ContextItem, ...] = ()
    references: tuple[ReferenceResolution, ...] = ()
    deferred_chunk_ids: tuple[UUID, ...] = ()
    omitted_references: int = 0
    deferred_chunk_count: int = 0
    response_truncated: bool = False

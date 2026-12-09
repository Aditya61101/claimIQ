"""Transport-independent policy index, scope and evidence contracts."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from claimiq.domain.enums import DocumentType
from claimiq.policy_intelligence.contracts import AnchoredLabel, ChunkInput, SourcePiece
from claimiq.policy_intelligence.retrieval_types import (
    MAX_PINS,
    GapReason,
    IndexIssue,
    IndexState,
    QueryMode,
)
from claimiq.services.contracts import Record

Token = Annotated[str, StringConstraints(min_length=1, max_length=2048)]


class GenerationSelection(ChunkInput):
    revision_id: UUID
    generation_id: UUID


class ManifestSelection(ChunkInput):
    revision_id: UUID
    generation_id: UUID | None = None
    gap: GapReason | None = None

    @model_validator(mode="after")
    def require_selection_or_gap(self) -> Self:
        if (self.generation_id is None) == (self.gap is None):
            raise ValueError("Choose a generation or an explicit gap.")
        return self


class SealManifest(ChunkInput):
    policy_version_id: UUID
    selections: tuple[ManifestSelection, ...] = Field(max_length=MAX_PINS)


class ManifestEntry(Record):
    document_id: UUID
    document_revision_id: UUID
    revision_sha256: str
    generation_id: UUID | None
    gap: GapReason | None


class ManifestHeader(Record):
    id: UUID
    policy_version_id: UUID
    contract_version: int
    digest: str
    created_at: datetime


class RetrievalManifest(ManifestHeader):
    entries: tuple[ManifestEntry, ...] = ()


class DocumentScope(ChunkInput):
    kind: Literal["document"] = "document"
    revision_id: UUID
    generation_id: UUID


class DraftScope(ChunkInput):
    kind: Literal["draft_policy"] = "draft_policy"
    policy_version_id: UUID
    selections: tuple[GenerationSelection, ...] = Field(default=(), max_length=MAX_PINS)


class PublishedScope(ChunkInput):
    kind: Literal["published_policy"] = "published_policy"
    policy_version_id: UUID
    manifest_id: UUID


RetrievalScope = Annotated[
    DocumentScope | DraftScope | PublishedScope, Field(discriminator="kind")
]


class ScopeIdentity(Record):
    kind: Literal["document", "draft_policy", "published_policy"]
    digest: str
    policy_version_id: UUID | None = None
    manifest_id: UUID | None = None
    revision_id: UUID | None = None
    generation_id: UUID | None = None


class PinStatus(ManifestEntry):
    role: DocumentType
    index_state: IndexState
    issue: str | None = None


class ScopeStatus(Record):
    pinned: int
    selected: int
    searchable: int
    index_coverage: Literal["EMPTY", "UNAVAILABLE", "PARTIAL", "COMPLETE"]
    inventory_basis: Literal["PERSISTED_PINS", "EXACT_DOCUMENT"]
    gap_count: int
    gaps: tuple[PinStatus, ...]
    omitted_gap_details: int


class ScopeInspection(Record):
    scope: ScopeIdentity
    status: ScopeStatus
    pins: tuple[PinStatus, ...]


class IndexStatus(Record):
    generation_id: UUID
    state: IndexState
    projection_version: int
    generation_digest: str | None
    projection_digest: str | None
    row_count: int
    corpus_epoch: int
    issue: IndexIssue | None


class LexicalQuery(ChunkInput):
    mode: QueryMode = QueryMode.ANY_TERMS
    text: Annotated[str, StringConstraints(min_length=1, max_length=512)]


class SearchRequest(ChunkInput):
    scope: RetrievalScope
    query: LexicalQuery
    limit: Annotated[int, Field(strict=True, ge=1, le=20)] = 8
    revision_filter: UUID | None = None
    cursor: Token | None = None
    enriched: bool = False


class SearchQueries(ChunkInput):
    scope: RetrievalScope
    queries: tuple[LexicalQuery, ...] = Field(min_length=1, max_length=4)
    limit: Annotated[int, Field(strict=True, ge=1, le=6)] = 4
    revision_filter: UUID | None = None
    enriched: bool = False


class EvidenceRequest(ChunkInput):
    scope: RetrievalScope
    evidence_ref: Token


class PolicyEvidence(Record):
    contract_version: Literal[1] = 1
    scope: ScopeIdentity
    evidence_ref: str
    document_id: UUID
    document_revision_id: UUID
    revision_sha256: str
    role: DocumentType
    extraction_id: UUID
    generation_id: UUID
    chunk_id: UUID
    heading_path: tuple[AnchoredLabel, ...]
    printed_clause: AnchoredLabel | None
    printed_clauses: tuple[AnchoredLabel, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    excerpt: tuple[SourcePiece, ...]
    excerpt_truncated: bool
    method: Literal["FTS5", "EXACT_REPLAY", "CONTEXT", "CHUNK_READ", "CLAUSE_LOOKUP"]
    rank: int | None
    matched_channels: tuple[Literal["body", "source_labels", "host_terms"], ...] = ()
    source_verification: Literal["EXACT_STORED_SLICE"] = "EXACT_STORED_SLICE"
    original_file_state: Literal["UNCHECKED"] = "UNCHECKED"


class SearchResponse(Record):
    contract_version: Literal[1] = 1
    scope: ScopeIdentity
    scope_status: ScopeStatus
    rank_profile: str
    corpus_epoch: int
    hits: tuple[PolicyEvidence, ...] = ()
    next_cursor: str | None = None
    more_ranked_hits: bool = False
    response_truncated: bool = False
    ranked_window_exhausted: bool = False
    interpretation: Literal["UNASSESSED"] = "UNASSESSED"


class SharedEvidence(PolicyEvidence):
    scope: ScopeIdentity = Field(exclude=True)
    rank: int | None = Field(exclude=True)
    matched_channels: tuple[Literal["body", "source_labels", "host_terms"], ...] = (
        Field(default=(), exclude=True)
    )


class QueryHit(Record):
    evidence_index: int
    rank: int
    matched_channels: tuple[Literal["body", "source_labels", "host_terms"], ...]


class QueryResult(Record):
    query_index: int
    hits: tuple[QueryHit, ...] = ()
    more_ranked_hits: bool = False
    next_cursor: str | None = None
    response_truncated: bool = False
    omitted_hits: int = 0
    status: Literal["RANKED", "QUERY_LIMIT"] = "RANKED"


class QueryBatchResult(Record):
    scope: ScopeIdentity
    scope_status: ScopeStatus
    rank_profile: str
    corpus_epoch: int
    evidence: tuple[SharedEvidence, ...] = ()
    queries: tuple[QueryResult, ...] = ()
    response_truncated: bool = False
    interpretation: Literal["UNASSESSED"] = "UNASSESSED"

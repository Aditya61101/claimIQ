"""Strict MCP actions for policy preparation and version-scoped evidence."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, WithJsonSchema

from claimiq.extraction.ingestion import Key
from claimiq.policy_intelligence.context_contracts import (
    ChunkRead,
    ChunkReads,
    ClauseLookup,
    ContextExpansion,
)
from claimiq.policy_intelligence.contracts import (
    BlockRef,
    ChunkInput,
    FinalizeGeneration,
    HostAnnotations,
    Revision,
    SourceWindow,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    RetrievalScope,
    SealManifest,
    SearchQueries,
    SearchRequest,
)
from claimiq.policy_intelligence.types import MAX_CHUNKS
from claimiq.services.contracts import Record

Ordinal = Annotated[int, Field(ge=1, le=MAX_CHUNKS)]
# Narrow the always-discovered schema. The full typed inputs are still validated
# on every call and published through inspection.
ScopeArgument = Annotated[
    RetrievalScope, WithJsonSchema({"type": "object", "required": ["kind"]})
]
AnnotationsArgument = Annotated[HostAnnotations, WithJsonSchema({"type": "object"})]


class Window(ChunkInput):
    limit: Annotated[int, Field(ge=1, le=12)] = 8
    offset: Annotated[int, Field(ge=0, le=1_000_000)] = 0


class GenerationId(ChunkInput):
    generation_id: UUID


class Generations(Window):
    action: Literal["generations"]
    extraction_id: UUID | None = None
    unfinished_only: bool = False


class Generation(GenerationId):
    action: Literal["generation"]


class Receipt(GenerationId):
    action: Literal["receipt"]
    batch_key: Key


class Receipts(GenerationId, Window):
    action: Literal["receipts"]


class Catalog(GenerationId, SourceWindow):
    action: Literal["source_catalog"]


class Boundaries(GenerationId, Window):
    action: Literal["parent_boundaries"]


class Refinements(GenerationId, Window):
    action: Literal["refinement_windows"]


class Readiness(GenerationId):
    action: Literal["index_status"]


class Manifests(Window):
    action: Literal["manifests"]
    policy_version_id: UUID


class Versions(Window):
    action: Literal["policy_versions"]
    period_id: UUID


class Periods(Window):
    action: Literal["policy_periods"]
    policy_id: UUID


class Manifest(ChunkInput):
    action: Literal["manifest"]
    manifest_id: UUID


class Scope(ChunkInput):
    action: Literal["scope"]
    scope: ScopeArgument


class Contract(ChunkInput):
    action: Literal["contract"]
    name: Literal[
        "chunk_proposals",
        "policy_scope",
        "host_annotations",
        "inspect_result",
        "prepare_result",
        "index_result",
        "search_result",
        "evidence_result",
    ]


Inspection = Annotated[
    Generations
    | Generation
    | Receipt
    | Receipts
    | Catalog
    | Boundaries
    | Refinements
    | Readiness
    | Manifests
    | Periods
    | Versions
    | Manifest
    | Scope
    | Contract,
    Field(discriminator="action"),
]


class Start(ChunkInput):
    action: Literal["start"]
    extraction_id: UUID
    operation_key: Key
    strategy: Literal["LOCAL", "HOST", "REFINED"]
    host_profile: Key | None = None
    parent_generation_id: UUID | None = None


class RunLocal(GenerationId):
    action: Literal["run_local"]


class Submission(GenerationId):
    # See inspect_policy_retrieval / contract / chunk_proposals for this array.
    batch_key: Key
    expected_edit_revision: Revision
    chunks: tuple[dict, ...] = Field(min_length=1, max_length=32)


class Submit(Submission):
    action: Literal["submit"]


class Refine(Submission):
    action: Literal["refine"]
    first_ordinal: Ordinal
    last_ordinal: Ordinal


class Annotate(GenerationId):
    action: Literal["annotate"]
    ordinal: Ordinal
    batch_key: Key
    expected_edit_revision: Revision
    annotations: AnnotationsArgument


class Finalize(GenerationId, FinalizeGeneration):
    action: Literal["finalize"]


class Cancel(GenerationId):
    action: Literal["cancel"]


Preparation = Annotated[
    Start | RunLocal | Submit | Refine | Annotate | Finalize | Cancel,
    Field(discriminator="action"),
]


class Build(GenerationId):
    action: Literal["build"]
    profile: Literal["source_only", "enriched"]


class Seal(SealManifest):
    action: Literal["seal_manifest"]


IndexManagement = Annotated[Build | Seal, Field(discriminator="action")]


class Search(SearchRequest):
    action: Literal["search"]
    scope: ScopeArgument


class Lookup(ClauseLookup):
    action: Literal["lookup_clause"]
    scope: ScopeArgument


class MultiSearch(SearchQueries):
    action: Literal["search_many"]
    scope: ScopeArgument


EvidenceSearch = Annotated[Search | Lookup | MultiSearch, Field(discriminator="action")]


class Replay(EvidenceRequest):
    action: Literal["replay"]
    scope: ScopeArgument


class Read(ChunkRead):
    action: Literal["read_chunk"]
    scope: ScopeArgument


class Expand(ContextExpansion):
    action: Literal["expand"]
    scope: ScopeArgument


class MultiRead(ChunkReads):
    action: Literal["read_chunks"]
    scope: ScopeArgument


EvidenceRead = Annotated[
    Replay | Read | Expand | MultiRead, Field(discriminator="action")
]


class Boundary(Record):
    chunk_id: UUID
    ordinal: int
    first: BlockRef
    last: BlockRef


class ContractSchema(Record):
    name: str
    json_schema: dict

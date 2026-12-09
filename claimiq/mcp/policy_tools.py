"""Stage 5E tool bindings over the policy application services."""

import json

from pydantic import TypeAdapter, ValidationError

from claimiq.core.exceptions import ErrorCode
from claimiq.mcp import policy_contracts as c
from claimiq.mcp.errors import DeferredValidationError
from claimiq.mcp.workspace import Workspace
from claimiq.policy_intelligence.context_contracts import (
    ChunkRead,
    ChunkReads,
    ChunkReadsResult,
    ClauseLookup,
    ClauseResult,
    CompleteChunkPage,
    ContextExpansion,
    ContextResult,
)
from claimiq.policy_intelligence.contracts import (
    BatchReceipt,
    ChunkProposal,
    FinalizeGeneration,
    GenerationRecord,
    HostAnnotations,
    HostBatch,
    RefinementBatch,
    RefinementWindow,
    ResultsPage,
    SourcePage,
    SourceWindow,
    StartGeneration,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    IndexStatus,
    ManifestHeader,
    PolicyEvidence,
    QueryBatchResult,
    RetrievalManifest,
    RetrievalScope,
    ScopeInspection,
    SealManifest,
    SearchQueries,
    SearchRequest,
    SearchResponse,
)
from claimiq.policy_intelligence.source import block_ref
from claimiq.policy_intelligence.types import MAX_BATCH_BYTES, ChunkOrigin, ChunkState
from claimiq.services.common import invalid
from claimiq.services.contracts import Page, PeriodRecord, VersionRecord

InspectionResult = (
    ResultsPage[GenerationRecord]
    | GenerationRecord
    | BatchReceipt
    | ResultsPage[BatchReceipt]
    | SourcePage
    | ResultsPage[c.Boundary]
    | ResultsPage[RefinementWindow]
    | IndexStatus
    | ResultsPage[ManifestHeader]
    | ResultsPage[PeriodRecord]
    | ResultsPage[VersionRecord]
    | RetrievalManifest
    | ScopeInspection
    | c.ContractSchema
)
PreparationResult = GenerationRecord | BatchReceipt
IndexResult = IndexStatus | RetrievalManifest
SearchResult = SearchResponse | ClauseResult | QueryBatchResult
EvidenceResult = PolicyEvidence | CompleteChunkPage | ContextResult | ChunkReadsResult

_PROPOSALS = TypeAdapter(tuple[ChunkProposal, ...])
_INPUT_CONTRACTS = {
    "chunk_proposals": _PROPOSALS,
    "policy_scope": TypeAdapter(RetrievalScope),
    "host_annotations": TypeAdapter(HostAnnotations),
}
_CONTRACTS = {
    "inspect_result": TypeAdapter(InspectionResult),
    "prepare_result": TypeAdapter(PreparationResult),
    "index_result": TypeAdapter(IndexResult),
    "search_result": TypeAdapter(SearchResult),
    "evidence_result": TypeAdapter(EvidenceResult),
}
_LIMITS = {"input_limit": 16 * 1024, "output_limit": 48 * 1024, "publish_output": False}
_ID_ACTION = "Check exact IDs using list_documents and inspect_policy_retrieval."
_PROPOSAL_ACTION = (
    'Use inspect_policy_retrieval with action="contract", name="chunk_proposals".'
)


def _data(args, *exclude):
    return args.model_dump(exclude={"action", *exclude})


def _page(args: c.Window) -> Page:
    return Page(limit=args.limit, offset=args.offset)


def _contract(name: str) -> c.ContractSchema:
    from claimiq.mcp.server import _input_schema, _without_titles

    schema = (
        _input_schema(_INPUT_CONTRACTS[name])
        if name in _INPUT_CONTRACTS
        else _CONTRACTS[name].json_schema(mode="serialization")
    )
    return c.ContractSchema(name=name, json_schema=_without_titles(schema))


def register_policy_tools(tool) -> None:
    @tool(read=True, **_LIMITS, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def inspect_policy_retrieval(
        workspace: Workspace, args: c.Inspection
    ) -> InspectionResult:
        """Use exact IDs when available. Discover policy_periods, policy_versions,
        then manifests. Lists accept up to 12 items. Follow next_offset.
        Inspect exact scope for pins, gaps and readiness. Also inspect preparation
        progress, receipts and contracts.
        """
        if isinstance(args, c.Contract):
            return _contract(args.name)
        prep = workspace.services.policy_intelligence
        retrieval = workspace.services.policy_retrieval
        match args:
            case c.Generations():
                return prep.list(
                    extraction_id=args.extraction_id,
                    unfinished_only=args.unfinished_only,
                    page=_page(args),
                )
            case c.Generation():
                return prep.status(args.generation_id)
            case c.Receipt():
                return prep.receipt(args.generation_id, args.batch_key)
            case c.Receipts():
                return prep.list_receipts(args.generation_id, page=_page(args))
            case c.Catalog():
                return prep.source_catalog(
                    args.generation_id, SourceWindow(start=args.start, limit=args.limit)
                )
            case c.Boundaries():
                generation = prep.status(args.generation_id)
                if generation.state is not ChunkState.FINALIZED:
                    raise invalid("Parent boundaries require a finalized generation.")
                page = prep.list_chunks(args.generation_id, page=_page(args))
                return ResultsPage[c.Boundary](
                    items=tuple(
                        c.Boundary(
                            chunk_id=row.id,
                            ordinal=row.ordinal,
                            first=block_ref(row.extraction_id, row.first_block),
                            last=block_ref(row.extraction_id, row.last_block),
                        )
                        for row in page.items
                    ),
                    next_offset=page.next_offset,
                )
            case c.Refinements():
                windows = prep.refinement_windows(args.generation_id)
                end = args.offset + args.limit
                return ResultsPage[RefinementWindow](
                    items=windows[args.offset : end],
                    next_offset=end if end < len(windows) else None,
                )
            case c.Readiness():
                return retrieval.index_status(args.generation_id)
            case c.Manifests():
                return retrieval.list_manifests(
                    args.policy_version_id, page=_page(args)
                )
            case c.Periods():
                periods = workspace.services.policies.periods(
                    args.policy_id, page=Page(limit=args.limit + 1, offset=args.offset)
                )
                return ResultsPage[PeriodRecord](
                    items=tuple(periods[: args.limit]),
                    next_offset=args.offset + args.limit
                    if len(periods) > args.limit
                    else None,
                )
            case c.Versions():
                versions = workspace.services.policies.versions(
                    args.period_id, page=Page(limit=args.limit + 1, offset=args.offset)
                )
                return ResultsPage[VersionRecord](
                    items=tuple(versions[: args.limit]),
                    next_offset=args.offset + args.limit
                    if len(versions) > args.limit
                    else None,
                )
            case c.Manifest():
                return retrieval.get_manifest(args.manifest_id)
            case c.Scope():
                return retrieval.inspect_scope(args.scope)

    @tool(
        destructive=True,
        idempotent=True,
        **{**_LIMITS, "input_limit": MAX_BATCH_BYTES},
        error_actions={ErrorCode.NOT_FOUND: _ID_ACTION},
    )
    def prepare_policy_chunks(
        workspace: Workspace, args: c.Preparation
    ) -> PreparationResult:
        """Prefer LOCAL for searchable wording. HOST submits ordered block ranges.
        REFINED edits parent windows. Inspect chunk_proposals before submitting.
        Reuse keys on retry.
        """
        prep = workspace.services.policy_intelligence
        match args:
            case c.Start():
                row = prep.start(
                    args.extraction_id,
                    StartGeneration(
                        operation_key=args.operation_key,
                        origin=ChunkOrigin(args.strategy),
                        host_profile=args.host_profile,
                        parent_generation_id=args.parent_generation_id,
                    ),
                )
                if row.origin is ChunkOrigin.LOCAL and row.state is ChunkState.OPEN:
                    return prep.run_local(row.id)
                return row
            case c.RunLocal():
                return prep.run_local(args.generation_id)
            case c.Submit() | c.Refine():
                try:
                    # The outer JSON was already checked strictly. Validate the deferred
                    # JSON contract so UUIDs and enums retain their wire semantics.
                    chunks = _PROPOSALS.validate_json(
                        json.dumps(args.chunks), strict=True
                    )
                except ValidationError as exc:
                    raise DeferredValidationError(
                        exc,
                        _contract("chunk_proposals").json_schema,
                        "chunks",
                        _PROPOSAL_ACTION,
                    ) from exc
                fields = _data(args, "generation_id", "chunks")
                if isinstance(args, c.Refine):
                    return prep.submit_refinement(
                        args.generation_id, RefinementBatch(chunks=chunks, **fields)
                    )
                return prep.submit(
                    args.generation_id, HostBatch(chunks=chunks, **fields)
                )
            case c.Annotate():
                return prep.annotate(args.generation_id, **_data(args, "generation_id"))
            case c.Finalize():
                return prep.finalize(
                    args.generation_id,
                    FinalizeGeneration(**_data(args, "generation_id")),
                )
            case c.Cancel():
                return prep.cancel(args.generation_id)

    @tool(idempotent=True, **_LIMITS, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def manage_policy_index(
        workspace: Workspace, args: c.IndexManagement
    ) -> IndexResult:
        """Index finalized chunks. Seal with user approval and supply a generation
        or typed gap for every published pin.
        """
        retrieval = workspace.services.policy_retrieval
        if isinstance(args, c.Build):
            return retrieval.build_index(
                args.generation_id, enriched=args.profile == "enriched"
            )
        return retrieval.seal_manifest(SealManifest(**_data(args)))

    @tool(read=True, **_LIMITS, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def search_policy_evidence(
        workspace: Workspace, args: c.EvidenceSearch
    ) -> SearchResult:
        """Use search_many for up to four related literal queries in one exact scope.
        Check ambiguity and gaps. Zero hits or partial coverage cannot establish
        absence. Stop when evidence suffices.
        """
        retrieval = workspace.services.policy_retrieval
        if isinstance(args, c.Search):
            return retrieval.search(SearchRequest(**_data(args)))
        if isinstance(args, c.MultiSearch):
            return retrieval.search_many(SearchQueries(**_data(args)))
        return retrieval.lookup_clause(ClauseLookup(**_data(args)))

    @tool(read=True, **_LIMITS, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def get_policy_evidence(
        workspace: Workspace, args: c.EvidenceRead
    ) -> EvidenceResult:
        """Pass original evidence_ref bytes and scope programmatically for replay.
        Reuse evidence. Read full chunks for truncated clause previews. Use
        read_chunks for up to six reads and follow chunk next_cursor as needed.
        Expand up to eight seeds and 12 items. Report gaps and unresolved links.
        """
        retrieval = workspace.services.policy_retrieval
        match args:
            case c.Replay():
                return retrieval.replay(EvidenceRequest(**_data(args)))
            case c.Read():
                return retrieval.read_chunk(ChunkRead(**_data(args)))
            case c.MultiRead():
                return retrieval.read_chunks(ChunkReads(**_data(args)))
            case c.Expand():
                return retrieval.expand(ContextExpansion(**_data(args)))

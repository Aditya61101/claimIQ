"""Version-scoped policy retrieval through the shared lexical index."""

from uuid import UUID

from sqlalchemy import select

from claimiq.core.exceptions import ErrorCode
from claimiq.models.policy_intelligence import PolicyChunk
from claimiq.models.policy_retrieval import PolicyRetrievalManifest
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
from claimiq.policy_intelligence.contracts import ResultsPage
from claimiq.policy_intelligence.evidence import (
    Cursor,
    EvidenceBatch,
    EvidenceLocatorError,
    decode,
    encode,
    evidence_token,
)
from claimiq.policy_intelligence.lexical import (
    BATCH_RESPONSE_BYTES,
    MAX_RANKED_HITS,
    MAX_RESPONSE_BYTES,
    compile_query,
    rank,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    IndexStatus,
    ManifestHeader,
    PolicyEvidence,
    QueryBatchResult,
    QueryHit,
    QueryResult,
    RetrievalManifest,
    RetrievalScope,
    ScopeInspection,
    SealManifest,
    SearchQueries,
    SearchRequest,
    SearchResponse,
    SharedEvidence,
)
from claimiq.policy_intelligence.retrieval_types import (
    ENRICHED_RANK_PROFILE,
    RANK_PROFILE,
    IndexState,
)
from claimiq.services.common import DomainError, ServiceContext, conflict, invalid
from claimiq.services.contracts import DEFAULT_PAGE, Page
from claimiq.services.policy_context import PolicyContext
from claimiq.services.policy_index import PolicyIndex, verify_ranked_projection
from claimiq.services.policy_scopes import catalog, read_manifest, resolve, seal


class PolicyRetrievalService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context
        self._index = PolicyIndex(context)
        self._contextual = PolicyContext(context)

    def lookup_clause(self, request: ClauseLookup) -> ClauseResult:
        return self._contextual.lookup(request)

    def read_chunk(self, request: ChunkRead) -> CompleteChunkPage:
        return self._contextual.read(request)

    def read_chunks(self, request: ChunkReads) -> ChunkReadsResult:
        return self._contextual.read_many(request)

    def expand(self, request: ContextExpansion) -> ContextResult:
        return self._contextual.expand(request)

    def build_index(
        self, generation_id: UUID, *, enriched: bool | None = None
    ) -> IndexStatus:
        return self._index.build(generation_id, enriched=enriched)

    def rebuild_index(
        self, generation_id: UUID, *, enriched: bool | None = None
    ) -> IndexStatus:
        return self._index.build(generation_id, replace=True, enriched=enriched)

    def verify_index(self, generation_id: UUID) -> IndexStatus:
        return self._index.verify(generation_id)

    def index_status(self, generation_id: UUID) -> IndexStatus:
        return self._index.readiness(generation_id)

    def seal_manifest(self, request: SealManifest) -> RetrievalManifest:
        with self._context.operation(write=True) as session:
            return seal(session, request)

    def get_manifest(self, manifest_id: UUID) -> RetrievalManifest:
        with self._context.operation() as session:
            return read_manifest(session, manifest_id)

    def list_manifests(
        self,
        policy_version_id: UUID,
        *,
        page: Page = DEFAULT_PAGE,
    ) -> ResultsPage[ManifestHeader]:
        with self._context.operation() as session:
            rows = list(
                session.scalars(
                    select(PolicyRetrievalManifest)
                    .where(
                        PolicyRetrievalManifest.policy_version_id == policy_version_id,
                    )
                    .order_by(
                        PolicyRetrievalManifest.created_at.desc(),
                        PolicyRetrievalManifest.id.desc(),
                    )
                    .offset(page.offset)
                    .limit(page.limit + 1)
                )
            )
            # Discovery returns manifest headers. Read a selected manifest for its pins.
            return ResultsPage(
                items=tuple(
                    ManifestHeader.model_validate(row) for row in rows[: page.limit]
                ),
                next_offset=page.offset + page.limit
                if len(rows) > page.limit
                else None,
            )

    def inspect_scope(self, scope: RetrievalScope) -> ScopeInspection:
        with self._context.operation() as session:
            resolved = resolve(session, scope, catalog(session))
            return ScopeInspection(
                scope=resolved.identity,
                status=resolved.status(),
                pins=resolved.pins,
            )

    def search(self, request: SearchRequest) -> SearchResponse:
        query = compile_query(request.query, enriched=request.enriched)
        profile = ENRICHED_RANK_PROFILE if request.enriched else RANK_PROFILE
        with self._context.operation() as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            return self._search(session, active, resolved, request, query, profile)

    def search_many(self, request: SearchQueries) -> QueryBatchResult:
        compiled = tuple(
            compile_query(query, enriched=request.enriched) for query in request.queries
        )
        profile = ENRICHED_RANK_PROFILE if request.enriched else RANK_PROFILE
        with self._context.operation() as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            base = QueryBatchResult(
                scope=resolved.identity,
                scope_status=resolved.status(),
                rank_profile=profile,
                corpus_epoch=active.epoch,
            )
            results = []
            for query, prepared in zip(request.queries, compiled, strict=True):
                try:
                    results.append(
                        self._search(
                            session,
                            active,
                            resolved,
                            SearchRequest(
                                scope=request.scope,
                                query=query,
                                limit=request.limit,
                                revision_filter=request.revision_filter,
                                enriched=request.enriched,
                            ),
                            prepared,
                            profile,
                        )
                    )
                except DomainError as exc:
                    if exc.code != ErrorCode.POLICY_QUERY_LIMIT:
                        raise
                    results.append(None)
            return self._pack_queries(base, results)

    @staticmethod
    def _pack_queries(base, results) -> QueryBatchResult:
        entries = [
            QueryResult(
                query_index=index,
                status="QUERY_LIMIT" if result is None else "RANKED",
                response_truncated=result is None or result.response_truncated,
                next_cursor=result.next_cursor if result else None,
                more_ranked_hits=bool(result and result.more_ranked_hits),
            )
            for index, result in enumerate(results)
        ]
        evidence = []
        offsets = {}
        blocked = set()
        envelope = base.model_copy(update={"queries": tuple(entries)})
        used = len(envelope.model_dump_json().encode()) + 256
        # Pack one rank from each query in turn so early queries do not fill the page.
        for position in range(
            max((len(item.hits) for item in results if item), default=0)
        ):
            for index, result in enumerate(results):
                if index in blocked or result is None or position >= len(result.hits):
                    continue
                hit = result.hits[position]
                identity = (hit.chunk_id, tuple(piece.span for piece in hit.excerpt))
                existing = offsets.get(identity)
                shared = (
                    SharedEvidence.model_validate(hit.model_dump())
                    if existing is None
                    else None
                )
                attribution = QueryHit(
                    evidence_index=len(evidence) if existing is None else existing,
                    rank=hit.rank,
                    matched_channels=hit.matched_channels,
                )
                size = len(attribution.model_dump_json().encode()) + 1
                if shared is not None:
                    size += len(shared.model_dump_json().encode()) + 1
                if used + size > BATCH_RESPONSE_BYTES:
                    blocked.add(index)
                    continue
                if shared is not None:
                    offsets[identity] = len(evidence)
                    evidence.append(shared)
                entry = entries[index]
                entries[index] = entry.model_copy(
                    update={"hits": (*entry.hits, attribution)}
                )
                used += size
        for index in blocked:
            entry = entries[index]
            entries[index] = entry.model_copy(
                update={
                    "omitted_hits": len(results[index].hits) - len(entry.hits),
                    "response_truncated": True,
                    "next_cursor": None,
                    "more_ranked_hits": True,
                }
            )
        return base.model_copy(
            update={
                "queries": tuple(entries),
                "evidence": tuple(evidence),
                "response_truncated": any(item.response_truncated for item in entries),
            }
        )

    @staticmethod
    def _search(session, active, resolved, request, query, profile) -> SearchResponse:
        response = SearchResponse(
            scope=resolved.identity,
            scope_status=resolved.status(),
            corpus_epoch=active.epoch,
            rank_profile=profile,
        )
        if request.revision_filter is not None and all(
            pin.document_revision_id != request.revision_filter for pin in resolved.pins
        ):
            raise invalid("The requested revision filter is outside the scope.")
        identity = {
            "scope": resolved.identity.digest,
            "query": query.identity,
            "revision_filter": request.revision_filter,
            "profile": profile,
            "epoch": active.epoch,
            "limit": request.limit,
        }
        offset = 0
        if request.cursor is not None:
            cursor = decode(active.token_key, request.cursor, Cursor)
            if cursor.model_dump(include=identity.keys()) != identity:
                raise conflict(
                    "The search cursor is stale or belongs to a different request."
                )
            offset = cursor.offset
        generations = tuple(
            gid
            for gid, pin in resolved.authorized.items()
            if pin.index_state is IndexState.READY
            and request.revision_filter in {None, pin.document_revision_id}
        )
        capacity = min(request.limit, MAX_RANKED_HITS - offset)
        ranked = rank(
            session.connection(),
            generations,
            query,
            limit=capacity + 1,
            offset=offset,
        )
        if not ranked:
            return response
        keys = [key for key, _ in ranked[:capacity]]
        rows = {
            row.row_key: row
            for row in session.scalars(
                select(PolicyChunk).where(PolicyChunk.row_key.in_(keys))
            )
        }
        batch = EvidenceBatch(session, tuple(rows.values()))
        verify_ranked_projection(session, batch, rows)
        hits: list[PolicyEvidence] = []
        budget = (
            MAX_RESPONSE_BYTES - len(response.model_dump_json().encode("utf-8")) - 1024
        )
        for position, (key, channels) in enumerate(ranked[:capacity], offset + 1):
            chunk = rows[key]
            evidence = batch.preview(
                resolved, chunk, active.token_key, position, query.terms
            ).model_copy(update={"matched_channels": channels})
            budget -= len(evidence.model_dump_json().encode("utf-8")) + 1
            if budget < 0:
                break
            hits.append(evidence)
        if not hits:
            raise DomainError(
                ErrorCode.POLICY_QUERY_LIMIT,
                "An evidence hit exceeds the response budget.",
            )
        next_offset = offset + len(hits)
        more = len(ranked) > len(hits)
        cursor_token = (
            encode(active.token_key, Cursor(**identity, offset=next_offset))
            if (more and next_offset < MAX_RANKED_HITS)
            else None
        )
        return response.model_copy(
            update={
                "hits": tuple(hits),
                "next_cursor": cursor_token,
                "more_ranked_hits": more,
                "response_truncated": len(hits) < min(capacity, len(keys)),
                "ranked_window_exhausted": more and next_offset >= MAX_RANKED_HITS,
            }
        )

    def replay(self, request: EvidenceRequest) -> PolicyEvidence:
        with self._context.operation(include_fts=False) as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            token = evidence_token(active.token_key, request.evidence_ref)
            if resolved.identity.digest != token.scope:
                raise EvidenceLocatorError("locator_scope_mismatch")
            chunk = session.scalar(
                select(PolicyChunk).where(
                    PolicyChunk.id == token.chunk_id,
                    PolicyChunk.generation_id.in_(resolved.authorized),
                )
            )
            if chunk is None:
                raise EvidenceLocatorError(
                    "historical_source_unavailable", ErrorCode.NOT_FOUND
                )
            try:
                return EvidenceBatch(session, (chunk,)).replay(
                    resolved, chunk, request.evidence_ref, token
                )
            except DomainError as exc:
                raise EvidenceLocatorError(
                    "historical_source_unavailable", exc.code
                ) from exc

"""Exact clause resolution and bounded, index-independent context."""

import re
from collections import defaultdict
from itertools import chain
from typing import Annotated, Literal
from unicodedata import category
from uuid import UUID

from pydantic import Field
from sqlalchemy import case, exists, func, literal, select, tuple_, union_all

from claimiq.core.exceptions import ErrorCode
from claimiq.domain.enums import DocumentType
from claimiq.models.policy_context import PrintedClauseAnchor, PrintedClauseKey
from claimiq.models.policy_intelligence import PolicyChunk
from claimiq.policy_intelligence.context_contracts import (
    ChunkRead,
    ChunkReadResult,
    ChunkReads,
    ChunkReadsResult,
    ClauseLookup,
    ClauseMatch,
    ClauseResult,
    CompleteChunkPage,
    ContextExpansion,
    ContextItem,
    ContextReason,
    ContextResult,
    ReferenceResolution,
    SharedChunkPage,
)
from claimiq.policy_intelligence.contracts import ChunkInput
from claimiq.policy_intelligence.evidence import EvidenceBatch, decode, encode
from claimiq.policy_intelligence.lexical import BATCH_RESPONSE_BYTES
from claimiq.policy_intelligence.retrieval_contracts import SharedEvidence
from claimiq.policy_intelligence.source import digest
from claimiq.services.common import DomainError, invalid
from claimiq.services.policy_scopes import catalog, resolve

_REFERENCE = re.compile(
    r"\b(?:see|refer\s+to|subject\s+to|as\s+defined\s+in|except\s+as\s+provided\s+in"
    r"|pursuant\s+to|in\s+accordance\s+with|as\s+(?:specified|described|set\s+out)\s+in"
    r"|excluded\s+(?:by|under)|(?P<applicability>in))"
    r"\s+(?:clause|section)\s+(?P<label>\d{1,4}(?:\.\d{1,4}){0,5}(?:\([a-z0-9]{1,6}\))*)"
    r"(?![\w(]|\.\d)"
    r"(?:\s+(?:of|in)\s+(?:the\s+)?(?P<role>policy\s+schedule|schedule|endorsement|wording)\b)?"
    r"(?(applicability)\s+(?:shall\s+apply|apply|applies|govern|governs)\b)",
    re.IGNORECASE,
)
_ROLES = {
    "schedule": DocumentType.POLICY_SCHEDULE,
    "endorsement": DocumentType.ENDORSEMENT,
    "wording": DocumentType.POLICY_WORDING,
}
_CONTEXT_BYTES = 24 * 1024


class ClauseCursor(ChunkInput):
    version: Literal[1] = 1
    identity: str
    offset: Annotated[int, Field(strict=True, ge=1, lt=100)]


def _scoped_chunks(resolved):
    return select(PolicyChunk).where(PolicyChunk.generation_id.in_(resolved.authorized))


def _one(session, resolved, chunk_id: UUID) -> PolicyChunk:
    row = session.scalar(_scoped_chunks(resolved).where(PolicyChunk.id == chunk_id))
    if row is None:
        raise DomainError(ErrorCode.NOT_FOUND)
    return row


def _candidates(
    session,
    resolved,
    label,
    *,
    document_id=None,
    revision_id=None,
    section=None,
    role=None,
    limit=9,
    offset=0,
):
    ids = [
        generation
        for generation, pin in resolved.authorized.items()
        if document_id in {None, pin.document_id}
        and revision_id in {None, pin.document_revision_id}
        and role in {None, pin.role}
    ]
    if not ids:
        return []
    keys = union_all(
        select(
            PrintedClauseKey.chunk_key,
            literal(0).label("ordinal"),
            PrintedClauseKey.label,
        ).where(PrintedClauseKey.label == label.strip()),
        select(
            PrintedClauseAnchor.chunk_key,
            PrintedClauseAnchor.ordinal,
            PrintedClauseAnchor.label,
        ).where(PrintedClauseAnchor.label == label.strip()),
    ).subquery()
    clause_path = func.printf("$.printed_clauses[%d]", keys.c.ordinal - 1)
    label_path = case(
        (keys.c.ordinal == 0, "$.printed_clause.label"),
        else_=func.printf("%s.label", clause_path),
    )
    query = (
        select(PolicyChunk, keys.c.ordinal)
        .join(keys, keys.c.chunk_key == PolicyChunk.row_key)
        .where(
            PolicyChunk.generation_id.in_(ids),
            func.json_extract(PolicyChunk.metadata_payload, label_path).collate(
                "NOCASE"
            )
            == keys.c.label,
        )
    )
    if section is not None:
        own_headings = case(
            (
                keys.c.ordinal > 0,
                func.nullif(
                    func.json_extract(
                        PolicyChunk.metadata_payload,
                        func.printf("%s.section_path", clause_path),
                    ),
                    "[]",
                ),
            )
        )
        heading = func.json_each(
            func.coalesce(
                own_headings,
                func.json_extract(PolicyChunk.metadata_payload, "$.heading_path"),
            )
        ).table_valued("value")
        query = query.where(
            exists(
                select(1)
                .select_from(heading)
                .where(
                    func.json_extract(heading.c.value, "$.label").collate("NOCASE")
                    == section.strip()
                )
            )
        )
    return list(
        session.execute(
            query.order_by(
                PolicyChunk.generation_id,
                PolicyChunk.ordinal,
                PolicyChunk.id,
                keys.c.ordinal,
            )
            .offset(offset)
            .limit(limit)
        )
    )


def _matches(text, section=None):
    if not text.strip() or any(category(c) in {"Cc", "Cs"} for c in text):
        raise invalid("A printed clause selector must be nonblank text.")
    if section is not None and (
        not section.strip() or any(category(c) in {"Cc", "Cs"} for c in section)
    ):
        raise invalid("A section selector must be nonblank text.")


def _references(batch, row):
    pieces = batch.canonical(row)
    text = "\n".join(piece.text for piece in pieces)
    for match in _REFERENCE.finditer(text):
        anchors = []
        position = 0
        for piece in pieces:
            start = max(position, match.start())
            end = min(position + len(piece.text), match.end())
            if start < end:
                span = piece.span.model_copy(
                    update={
                        "start": piece.span.start + start - position,
                        "end": piece.span.start + end - position,
                    }
                )
                anchors.append(batch.source.piece(span))
            position += len(piece.text) + 1
        qualifier = match["role"].lower().split()[-1] if match["role"] else None
        yield match["label"], _ROLES.get(qualifier), tuple(anchors)


class PolicyContext:
    def __init__(self, context):
        self._context = context

    def lookup(self, request: ClauseLookup) -> ClauseResult:
        _matches(request.clause, request.section_hint)
        with self._context.operation(include_fts=False) as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            if request.document_hint and not any(
                pin.document_id == request.document_hint for pin in resolved.pins
            ):
                raise invalid("The document hint is outside the selected scope.")
            identity = digest(
                [
                    resolved.identity.digest,
                    request.model_dump(mode="json", exclude={"scope", "cursor"}),
                ]
            )
            offset = 0
            if request.cursor:
                cursor = decode(active.token_key, request.cursor, ClauseCursor)
                if cursor.identity != identity:
                    raise invalid("The clause continuation belongs to another lookup.")
                offset = cursor.offset
            rows = _candidates(
                session,
                resolved,
                request.clause,
                document_id=request.document_hint,
                section=request.section_hint,
                limit=min(8, 100 - offset) + 1,
                offset=offset,
            )
            count = min(8, 100 - offset, len(rows))
            if not rows:
                return ClauseResult(
                    scope=resolved.identity, status="UNRESOLVED", candidates=()
                )
            batch = EvidenceBatch(session, tuple(row for row, _ in rows[:count]))
            candidates = []
            budget = 14 * 1024
            for row, ordinal in rows[:count]:
                batch.canonical(row)
                data = batch.metadata[row.row_key]
                printed = (
                    data.printed_clauses[ordinal - 1]
                    if ordinal
                    else data.printed_clause
                )
                if printed is None:
                    raise invalid("The printed clause key lacks its verified anchor.")
                headings = (
                    (printed.section_path or data.heading_path)
                    if ordinal
                    else data.heading_path
                )
                match = ClauseMatch(
                    chunk_id=row.id,
                    generation_id=row.generation_id,
                    revision_id=resolved.authorized[
                        row.generation_id
                    ].document_revision_id,
                    label=batch.source.piece(printed.span),
                    headings=tuple(heading.label for heading in headings),
                )
                budget -= len(match.model_dump_json().encode()) + 1
                if budget < 0:
                    break
                candidates.append(match)
            count = len(candidates)
            if not count:
                raise DomainError(
                    ErrorCode.POLICY_QUERY_LIMIT, "Clause response limit."
                )
            more = len(rows) > count
            return ClauseResult(
                scope=resolved.identity,
                status="AMBIGUOUS" if offset or len(rows) > 1 else "RESOLVED",
                candidates=tuple(candidates),
                truncated=more,
                next_cursor=encode(
                    active.token_key,
                    ClauseCursor(identity=identity, offset=offset + count),
                )
                if more and offset + count < 100
                else None,
            )

    def read(self, request: ChunkRead) -> CompleteChunkPage:
        with self._context.operation(include_fts=False) as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            row = _one(session, resolved, request.chunk_id)
            batch = EvidenceBatch(session, (row,))
            return self._read_page(resolved, row, batch, active.token_key, request)

    def read_many(self, request: ChunkReads) -> ChunkReadsResult:
        with self._context.operation(include_fts=False) as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            ids = {item.chunk_id for item in request.items}
            rows = {
                row.id: row
                for row in session.scalars(
                    _scoped_chunks(resolved).where(PolicyChunk.id.in_(ids))
                )
            }
            if set(rows) != ids:
                raise DomainError(ErrorCode.NOT_FOUND)
            batch = EvidenceBatch(session, tuple(rows.values()))
            items = [
                ChunkReadResult(
                    item_index=index, chunk_id=item.chunk_id, status="OMITTED"
                )
                for index, item in enumerate(request.items)
            ]
            base = ChunkReadsResult(
                scope=resolved.identity, items=tuple(items), response_truncated=False
            )
            used = len(base.model_dump_json().encode()) + 64
            for index, selector in enumerate(request.items):
                try:
                    page = self._read_page(
                        resolved,
                        rows[selector.chunk_id],
                        batch,
                        active.token_key,
                        selector,
                    )
                except DomainError as exc:
                    if exc.code != ErrorCode.NOT_FOUND:
                        raise
                    items[index] = items[index].model_copy(
                        update={"status": "UNAVAILABLE"}
                    )
                    continue
                shared = SharedChunkPage(
                    **page.model_dump(exclude={"evidence"}),
                    evidence=SharedEvidence.model_validate(page.evidence.model_dump()),
                )
                size = len(shared.model_dump_json().encode()) + 12
                if used + size <= BATCH_RESPONSE_BYTES:
                    items[index] = items[index].model_copy(
                        update={"page": shared, "status": "RETURNED"}
                    )
                    used += size
            return base.model_copy(
                update={
                    "items": tuple(items),
                    "response_truncated": any(
                        item.status == "OMITTED" for item in items
                    ),
                }
            )

    @staticmethod
    def _read_page(resolved, row, batch, key, request) -> CompleteChunkPage:
        evidence, cursor = batch.chunk_page(
            resolved,
            row,
            key,
            cursor=request.cursor,
            channel=request.channel,
        )
        if request.channel == "chunk":
            spans = batch.spans[row.row_key]
        else:
            metadata = batch.metadata[row.row_key]
            spans = (
                tuple(label.span for label in metadata.heading_path)
                if request.channel == "headings"
                else metadata.table_header_candidates
            )
        return CompleteChunkPage(
            evidence=evidence,
            next_cursor=cursor,
            canonical_piece_count=len(spans),
            canonical_character_count=sum(span.end - span.start for span in spans),
            page_character_count=sum(len(piece.text) for piece in evidence.excerpt),
        )

    def expand(self, request: ContextExpansion) -> ContextResult:
        with self._context.operation(include_fts=False) as session:
            active = catalog(session)
            resolved = resolve(session, request.scope, active)
            seeds = tuple(
                _one(session, resolved, key) for key in dict.fromkeys(request.chunk_ids)
            )
            batch = EvidenceBatch(session, seeds)
            rows = {row.id: row for row in seeds}
            reasons = defaultdict(list)
            refs = []
            omissions = 0
            for seed in seeds:
                reasons[seed.id].append(
                    ContextReason(seed_chunk_id=seed.id, relation="SEED")
                )
                explicit = tuple(_references(batch, seed))
                omissions += max(0, len(explicit) - 8)
                for ref in self._resolve_references(
                    session,
                    resolved,
                    batch,
                    seed,
                    explicit[:8],
                    request.include_inferred,
                ):
                    if len(refs) == 32:
                        omissions += 1
                        continue
                    record, matches = ref
                    refs.append(record)
                    if record.status == "RESOLVED":
                        (target,) = matches
                        rows[target.id] = target
                        why = ContextReason(
                            seed_chunk_id=seed.id, relation=record.relation
                        )
                        if why not in reasons[target.id]:
                            reasons[target.id].append(why)
            neighbor_keys = [
                (row.generation_id, row.ordinal + delta)
                for row in seeds
                for delta in (-1, 1)
            ]
            neighbors = {
                (row.generation_id, row.ordinal): row
                for row in session.scalars(
                    _scoped_chunks(resolved).where(
                        tuple_(PolicyChunk.generation_id, PolicyChunk.ordinal).in_(
                            neighbor_keys
                        )
                    )
                )
            }
            for seed in seeds:
                for delta, relation in ((-1, "PREVIOUS"), (1, "NEXT")):
                    if target := neighbors.get(
                        (seed.generation_id, seed.ordinal + delta)
                    ):
                        rows[target.id] = target
                        reasons[target.id].append(
                            ContextReason(seed_chunk_id=seed.id, relation=relation)
                        )
            return self._pack(
                session,
                resolved,
                active.token_key,
                rows,
                reasons,
                refs,
                request.limit,
                omissions,
            )

    @staticmethod
    def _resolve_references(session, resolved, batch, seed, explicit, inferred):
        printed = ((label, role, anchor, None) for label, role, anchor in explicit)
        relations = (
            batch.metadata[seed.row_key].annotations.relationships if inferred else ()
        )
        for label, role, anchor, relation in chain(
            printed, ((item.clause, None, (), item) for item in relations)
        ):
            matches = _candidates(
                session,
                resolved,
                label,
                role=role,
                revision_id=relation.revision_hint if relation else None,
                section=relation.section_hint if relation else None,
            )
            rows = tuple(row for row, _ in matches)
            if rows:
                candidates = EvidenceBatch(session, rows)
                for row in rows:
                    candidates.canonical(row)
            yield (
                ReferenceResolution(
                    seed_chunk_id=seed.id,
                    origin="HOST_INFERRED" if relation else "SOURCE_EXPLICIT",
                    relation=relation.kind.value if relation else "EXPLICIT_REFERENCE",
                    clause=label,
                    anchor=anchor,
                    candidates=tuple(dict.fromkeys(row.id for row in rows[:8])),
                    status="UNRESOLVED"
                    if not rows
                    else "RESOLVED"
                    if len(rows) == 1
                    else "AMBIGUOUS",
                    truncated=len(rows) > 8,
                ),
                rows,
            )

    @staticmethod
    def _pack(session, resolved, key, rows, reasons, refs, limit, omitted):
        base = ContextResult(scope=resolved.identity)
        budget = _CONTEXT_BYTES - len(base.model_dump_json().encode()) - 3200
        # Reserve at least half the response for evidence rather than reference reports.
        visible_refs = []
        for ref in refs:
            size = len(ref.model_dump_json().encode()) + 1
            if size > min(_CONTEXT_BYTES // 3, budget):
                break
            visible_refs.append(ref)
            budget -= size
            if (
                sum(len(item.model_dump_json().encode()) for item in visible_refs)
                >= _CONTEXT_BYTES // 3
            ):
                break
        selected = tuple(rows.values())[:limit]
        batch = EvidenceBatch(session, selected)
        items = []
        for row in selected:
            evidence, cursor = batch.chunk_page(resolved, row, key, method="CONTEXT")
            metadata = batch.metadata[row.row_key]
            headings = tuple(
                batch.source.piece(label.span) for label in metadata.heading_path
            )
            headers = tuple(
                batch.source.piece(span) for span in metadata.table_header_candidates
            )
            item = ContextItem(
                evidence=evidence,
                reasons=tuple(reasons[row.id]),
                headings=headings[:4],
                table_headers=headers[:8],
                next_cursor=cursor,
                source_context_truncated=len(headings) > 4 or len(headers) > 8,
            )
            size = len(item.model_dump_json().encode()) + 1
            if size > budget:
                item = item.model_copy(
                    update={
                        "headings": (),
                        "table_headers": (),
                        "source_context_truncated": True,
                    }
                )
                size = len(item.model_dump_json().encode()) + 1
            if size > budget:
                break
            items.append(item)
            budget -= size
        deferred = tuple(rows)[len(items) :]
        omitted += len(refs) - len(visible_refs)
        return base.model_copy(
            update={
                "items": tuple(items),
                "references": tuple(visible_refs),
                "deferred_chunk_ids": deferred[:32],
                "deferred_chunk_count": len(deferred),
                "omitted_references": omitted,
                "response_truncated": bool(deferred or omitted),
            }
        )

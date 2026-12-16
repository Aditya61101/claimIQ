"""Evidence preview and exact replay over immutable Phase 5B spans."""

import base64
import binascii
import hmac
import json
import re
from collections import defaultdict
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.models import ExtractedPage, ExtractedSegment
from claimiq.models.policy_intelligence import PolicyChunk, PolicyChunkSpan
from claimiq.policy_intelligence.chunking import chunk_digest
from claimiq.policy_intelligence.contracts import (
    AnchoredLabel,
    ChunkInput,
    ChunkMetadata,
    SourcePiece,
    SourceSpan,
)
from claimiq.policy_intelligence.retrieval_contracts import PolicyEvidence
from claimiq.policy_intelligence.retrieval_types import RANK_PROFILE
from claimiq.policy_intelligence.source import StoredSource, canonical_bytes, digest
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.services.common import DomainError, conflict, invalid
from claimiq.services.extraction_content import verify_units
from claimiq.services.policy_scopes import ResolvedScope

_PREVIEW_CHARACTERS = 480
_PREVIEW_PIECES = 4
CHUNK_PAGE_PIECES = 8
CHUNK_PAGE_CHARACTERS = 1200
Offset = Annotated[int, Field(strict=True, ge=0, le=32768)]
ChunkChannel = Literal["chunk", "headings", "table_headers"]


class Cursor(ChunkInput):
    version: Literal[1] = 1
    scope: str
    query: str
    revision_filter: UUID | None
    profile: Literal["source-bm25-v1", "enriched-bm25-v1"] = RANK_PROFILE
    epoch: int
    limit: int
    offset: Annotated[int, Field(strict=True, ge=1, lt=100)]


class Locator(ChunkInput):
    version: Literal[1] = 1
    scope: str
    chunk_id: UUID
    chunk_digest: str
    slices: tuple[tuple[Offset, Offset, Offset], ...] = Field(
        min_length=1,
        max_length=_PREVIEW_PIECES,
    )
    excerpt_digest: str
    rank: Annotated[int, Field(strict=True, ge=1, le=100)]


class ContextLocator(ChunkInput):
    version: Literal[1] = 1
    scope: str
    chunk_id: UUID
    chunk_digest: str
    slices: tuple[tuple[Offset, Offset, Offset], ...] = Field(
        min_length=1,
        max_length=CHUNK_PAGE_PIECES,
    )
    excerpt_digest: str
    rank: None = None
    channel: ChunkChannel = "chunk"


class ChunkCursor(ChunkInput):
    version: Literal[1] = 1
    scope: str
    chunk_id: UUID
    chunk_digest: str
    position: Offset
    offset: Offset
    channel: ChunkChannel = "chunk"


def encode(key: bytes, value: ChunkInput) -> str:
    data = canonical_bytes(value.model_dump(mode="json"))
    mac = hmac.digest(key, type(value).__name__.encode() + b":" + data, "sha256")
    return base64.urlsafe_b64encode(mac + data).decode("ascii")


def _envelope(token: str) -> tuple[bytes, bytes]:
    value = base64.b64decode(token, altchars=b"-_", validate=True)
    if len(value) <= 32 or base64.urlsafe_b64encode(value).decode("ascii") != token:
        raise ValueError("Non-canonical token")
    return value[:32], value[32:]


def _matches_mac(key, mac, data, contract) -> bool:
    expected = hmac.digest(key, contract.__name__.encode() + b":" + data, "sha256")
    return hmac.compare_digest(mac, expected)


def decode[T: ChunkInput](key: bytes, token: str, contract: type[T]) -> T:
    try:
        mac, data = _envelope(token)
        if not _matches_mac(key, mac, data, contract):
            raise ValueError("Token integrity")
        return contract.model_validate_json(data)
    except (ValueError, binascii.Error, ValidationError) as exc:
        raise invalid("The supplied policy retrieval token is invalid.") from exc


class EvidenceLocatorError(DomainError):
    def __init__(self, reason: str, code: ErrorCode = ErrorCode.DOMAIN_INVALID) -> None:
        self.reason = reason
        super().__init__(code)


def evidence_token(key: bytes, token: str) -> Locator | ContextLocator:
    try:
        mac, data = _envelope(token)
    except (ValueError, binascii.Error) as exc:
        raise EvidenceLocatorError("malformed_locator") from exc
    for contract in (Locator, ContextLocator):
        if _matches_mac(key, mac, data, contract):
            try:
                payload = json.loads(data)
                if isinstance(payload, dict) and payload.get("version", 1) != 1:
                    raise EvidenceLocatorError("unsupported_locator_version")
                return contract.model_validate_json(data)
            except (ValueError, ValidationError) as exc:
                raise EvidenceLocatorError("malformed_locator") from exc
    raise EvidenceLocatorError("invalid_locator_signature")


def _pieces_digest(pieces: tuple[SourcePiece, ...]) -> str:
    return digest([piece.model_dump(mode="json") for piece in pieces])


class EvidenceBatch:
    def __init__(self, session: Session, chunks: tuple[PolicyChunk, ...]) -> None:
        self.spans: dict[int, list[SourceSpan]] = defaultdict(list)
        self.metadata = {
            row.row_key: ChunkMetadata.model_validate(row.metadata_payload)
            for row in chunks
        }
        keys = {row.row_key: row.extraction_id for row in chunks}
        owners = {}
        for item in session.scalars(
            select(PolicyChunkSpan)
            .where(PolicyChunkSpan.chunk_key.in_(keys))
            .order_by(PolicyChunkSpan.chunk_key, PolicyChunkSpan.ordinal)
        ):
            if item.extraction_id != keys[item.chunk_key]:
                raise conflict("An evidence span belongs to another extraction.")
            self.spans[item.chunk_key].append(SourceSpan.model_validate(item))
            if (
                owners.setdefault(item.segment_id, item.extraction_id)
                != item.extraction_id
            ):
                raise conflict("An evidence segment has inconsistent ownership.")
        for row in chunks:
            metadata = self.metadata[row.row_key]
            for span in (
                *metadata.table_header_candidates,
                *(label.span for label in metadata.source_labels()),
            ):
                if (
                    owners.setdefault(span.segment_id, row.extraction_id)
                    != row.extraction_id
                ):
                    raise conflict("An evidence label has inconsistent ownership.")
        source_units = {}
        found = set()
        # Partition IN lists independently of the SQLite variable limit.
        segment_ids = tuple(owners)
        for start in range(0, len(segment_ids), 500):
            for unit, segment_id, extraction_id in session.execute(
                select(
                    ExtractedPage, ExtractedSegment.id, ExtractedSegment.extraction_id
                )
                .join(
                    ExtractedSegment,
                    ExtractedSegment.unit_id == ExtractedPage.id,
                )
                .where(ExtractedSegment.id.in_(segment_ids[start : start + 500]))
            ):
                if (
                    extraction_id != owners[segment_id]
                    or unit.extraction_id != extraction_id
                ):
                    raise conflict("An evidence anchor belongs to another extraction.")
                source_units[unit.id] = unit
                found.add(segment_id)
        if found != owners.keys():
            raise conflict("An evidence source segment is missing.")

        by_extraction = defaultdict(list)
        for unit in source_units.values():
            by_extraction[unit.extraction_id].append(unit)
        repo = ExtractionRepository(session)
        views = []
        for extraction_id, units in by_extraction.items():
            for unit in verify_units(repo, extraction_id, units):
                selected = tuple(
                    segment for segment in unit.segments if segment.id in owners
                )
                views.append(unit.model_copy(update={"segments": selected}))
        self.source = StoredSource(tuple(views))

    def canonical(self, chunk: PolicyChunk) -> tuple[SourcePiece, ...]:
        spans = tuple(self.spans[chunk.row_key])
        if (
            not spans
            or chunk_digest(self.source, spans, self.metadata[chunk.row_key])
            != chunk.digest
        ):
            raise conflict("The historical chunk failed source reconstruction.")
        return tuple(self.source.piece(span) for span in spans)

    def _selected(
        self, pieces, slices, *, cap: int = _PREVIEW_CHARACTERS
    ) -> tuple[SourcePiece, ...]:
        selected = []
        previous = -1
        size = 0
        for ordinal, start, end in slices:
            if not previous < ordinal < len(pieces):
                raise invalid(
                    "Evidence selectors are out of order or outside the chunk."
                )
            span = pieces[ordinal].span
            size += end - start
            if (
                not span.start <= start <= end <= span.end
                or (start == end and span.start != span.end)
                or size > cap
            ):
                raise invalid("An evidence selector is outside its canonical span.")
            selected.append(
                self.source.piece(span.model_copy(update={"start": start, "end": end}))
            )
            previous = ordinal
        return tuple(selected)

    def preview(
        self, scope, chunk, key, rank: int, terms: tuple[str, ...]
    ) -> PolicyEvidence:
        pieces = self.canonical(chunk)
        first = offset = 0
        if (
            len(pieces) > _PREVIEW_PIECES
            or sum(len(piece.text) for piece in pieces) > _PREVIEW_CHARACTERS
        ) and terms:
            pattern = re.compile(
                "|".join(re.escape(term) for term in dict.fromkeys(terms)),
                re.IGNORECASE,
            )
            for ordinal, piece in enumerate(pieces):
                if match := pattern.search(piece.text):
                    first = ordinal
                    if match.start() > 100:
                        lower = match.start() - 100
                        boundary = re.search(
                            r"[.!?]\s+|\s+", piece.text[lower : match.start()]
                        )
                        offset = lower + boundary.end() if boundary else lower
                    break
        remaining = _PREVIEW_CHARACTERS
        slices = []
        for ordinal in range(first, min(len(pieces), first + _PREVIEW_PIECES)):
            span = pieces[ordinal].span
            start = span.start + (offset if ordinal == first else 0)
            end = min(span.end, start + remaining)
            clipped = end < span.end
            if clipped and end - start > 48:
                tail = pieces[ordinal].text[end - span.start - 48 : end - span.start]
                boundaries = tuple(re.finditer(r"\s+", tail))
                if boundaries:
                    end -= len(tail) - boundaries[-1].start()
            slices.append((ordinal, start, end))
            remaining -= end - start
            if clipped or remaining == 0:
                break
        excerpt = self._selected(pieces, slices)
        token = Locator(
            scope=scope.identity.digest,
            chunk_id=chunk.id,
            chunk_digest=chunk.digest,
            slices=tuple(slices),
            excerpt_digest=_pieces_digest(excerpt),
            rank=rank,
        )
        return self._result(
            scope, chunk, encode(key, token), pieces, excerpt, token, "FTS5"
        )

    def replay(
        self, scope, chunk, reference: str, token: Locator | ContextLocator
    ) -> PolicyEvidence:
        if chunk.digest != token.chunk_digest:
            raise conflict("The immutable chunk identity differs from the locator.")
        pieces = self.channel(
            chunk, token.channel if isinstance(token, ContextLocator) else "chunk"
        )
        cap = (
            CHUNK_PAGE_CHARACTERS
            if isinstance(token, ContextLocator)
            else _PREVIEW_CHARACTERS
        )
        excerpt = self._selected(pieces, token.slices, cap=cap)
        if _pieces_digest(excerpt) != token.excerpt_digest:
            raise conflict("The historical excerpt differs from the locator.")
        return self._result(
            scope, chunk, reference, pieces, excerpt, token, "EXACT_REPLAY"
        )

    def channel(
        self, chunk: PolicyChunk, channel: ChunkChannel
    ) -> tuple[SourcePiece, ...]:
        pieces = self.canonical(chunk)
        if channel == "chunk":
            return pieces
        metadata = self.metadata[chunk.row_key]
        spans = (
            tuple(label.span for label in metadata.heading_path)
            if channel == "headings"
            else metadata.table_header_candidates
        )
        return tuple(self.source.piece(span) for span in spans)

    def chunk_page(
        self,
        scope,
        chunk,
        key,
        *,
        cursor: str | None = None,
        method: Literal["CHUNK_READ", "CONTEXT"] = "CHUNK_READ",
        channel: ChunkChannel = "chunk",
    ):
        pieces = self.channel(chunk, channel)
        if not pieces:
            raise DomainError(ErrorCode.NOT_FOUND)
        identity = {
            "scope": scope.identity.digest,
            "chunk_id": chunk.id,
            "chunk_digest": chunk.digest,
            "channel": channel,
        }
        position = 0
        offset = pieces[0].span.start
        if cursor:
            page = decode(key, cursor, ChunkCursor)
            if page.model_dump(include=identity.keys()) != identity:
                raise invalid("The continuation belongs to another scope or chunk.")
            position, offset = page.position, page.offset
            if position >= len(pieces) or not (
                pieces[position].span.start <= offset <= pieces[position].span.end
            ):
                raise invalid("Invalid chunk continuation.")
        remaining = CHUNK_PAGE_CHARACTERS
        slices = []
        while position < len(pieces) and remaining and len(slices) < CHUNK_PAGE_PIECES:
            span = pieces[position].span
            end = min(span.end, offset + remaining)
            slices.append((position, offset, end))
            remaining -= end - offset
            if end != span.end:
                offset = end
                break
            position += 1
            if position < len(pieces):
                offset = pieces[position].span.start
        excerpt = self._selected(pieces, slices, cap=CHUNK_PAGE_CHARACTERS)
        token = ContextLocator(
            **identity, slices=tuple(slices), excerpt_digest=_pieces_digest(excerpt)
        )
        continuation = (
            encode(key, ChunkCursor(**identity, position=position, offset=offset))
            if (position < len(pieces))
            else None
        )
        return self._result(
            scope, chunk, encode(key, token), pieces, excerpt, token, method
        ), continuation

    def _result(
        self,
        scope: ResolvedScope,
        chunk: PolicyChunk,
        reference: str,
        pieces: tuple[SourcePiece, ...],
        excerpt: tuple[SourcePiece, ...],
        token: Locator | ContextLocator,
        method: Literal["FTS5", "EXACT_REPLAY", "CHUNK_READ", "CONTEXT"],
    ) -> PolicyEvidence:
        pin = scope.authorized[chunk.generation_id]
        metadata = self.metadata[chunk.row_key]
        return PolicyEvidence(
            scope=scope.identity,
            evidence_ref=reference,
            document_id=pin.document_id,
            document_revision_id=pin.document_revision_id,
            revision_sha256=pin.revision_sha256,
            role=pin.role,
            extraction_id=chunk.extraction_id,
            generation_id=chunk.generation_id,
            chunk_id=chunk.id,
            heading_path=metadata.heading_path,
            printed_clause=metadata.printed_clause,
            printed_clauses=tuple(
                AnchoredLabel(label=entry.label, span=entry.span)
                for entry in metadata.printed_clauses
            ),
            excerpt=excerpt,
            excerpt_truncated=pieces != excerpt,
            method=method,
            rank=token.rank,
        )

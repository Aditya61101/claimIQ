"""Shared canonical chunk validation and deterministic local boundary selection."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby

from claimiq.core.exceptions import ErrorCode
from claimiq.policy_intelligence.contracts import (
    AnchoredClause,
    AnchoredLabel,
    BlockRange,
    ChunkMetadata,
    ChunkProposal,
    PrintedLabel,
    SourceBlock,
    SourceSpan,
)
from claimiq.policy_intelligence.source import (
    SourceCatalog,
    StoredSource,
    canonical_bytes,
    digest,
)
from claimiq.policy_intelligence.types import (
    MAX_ANNOTATION_BYTES,
    MAX_CHUNK_BYTES,
    MAX_CHUNK_CHARACTERS,
    MAX_CHUNK_SPANS,
    MAX_CHUNKS,
    MAX_SPANS,
)
from claimiq.services.common import DomainError, invalid

_CLAUSE = re.compile(
    r"^\s*(?P<label>(?:\d{1,3}(?:\.\d{1,3}){1,5}(?:\([A-Za-z0-9]+\))*"
    r"|\d{1,3}[.)]|\([A-Za-z0-9]{1,6}\)))(?=\s|$)"
)
_HEADING = re.compile(r"^(?:section|chapter|part|article)\s+[\w.-]+", re.IGNORECASE)
_TARGET = 1_600
_MIN_TARGET = 800


@dataclass(frozen=True, slots=True)
class PreparedChunk:
    first: int
    last: int
    spans: tuple[SourceSpan, ...]
    metadata: ChunkMetadata
    digest: str


def chunk_digest(
    source: StoredSource, spans: tuple[SourceSpan, ...], metadata: ChunkMetadata
) -> str:
    for label in metadata.source_labels():
        if source.piece(label.span).text != label.label:
            raise invalid("The stored label differs from its exact source slice.")
    return digest(
        {
            "pieces": [source.piece(span).model_dump(mode="json") for span in spans],
            "metadata": metadata.model_dump(mode="json"),
            "table_headers": [
                source.piece(span).text for span in metadata.table_header_candidates
            ],
        }
    )


def _label_positions(text: str, label: str) -> list[re.Match[str]]:
    return list(
        re.finditer(
            rf"(?<!\w)(?<!\d\.){re.escape(label)}(?!\w|\.\d|\([A-Za-z0-9]+\))",
            text,
        )
    )


def recover_selector(block: SourceBlock, label: AnchoredLabel) -> PrintedLabel | None:
    span = block.piece.span
    if (span.unit_id, span.segment_id, span.row, span.column) != (
        label.span.unit_id,
        label.span.segment_id,
        label.span.row,
        label.span.column,
    ) or not span.start <= label.span.start <= label.span.end <= span.end:
        return None
    positions = _label_positions(block.piece.text, label.label)
    for index, match in enumerate(positions, 1):
        if (match.start() + span.start, match.end() + span.start) == (
            label.span.start,
            label.span.end,
        ):
            return PrintedLabel(
                label=label.label,
                anchor=block.ref,
                occurrence=index if len(positions) > 1 else None,
            )
    return None


def _anchor(
    catalog: SourceCatalog, label: PrintedLabel, minimum: int, maximum: int
) -> AnchoredLabel:
    position = catalog.position(label.anchor)
    piece = catalog.blocks[position - 1].piece
    if (
        not minimum <= position <= maximum
        or piece.span.row is not None
        or label.label != label.label.strip()
        or any(char in label.label for char in "\r\n\0")
    ):
        raise invalid("A printed label requires an in-context text block.")
    positions = _label_positions(piece.text, label.label)
    if label.occurrence is None and len(positions) != 1:
        raise invalid("A repeated label requires its one-based block occurrence.")
    occurrence = label.occurrence or 1
    if occurrence > len(positions):
        raise invalid("The printed label occurrence is outside its block.")
    match = positions[occurrence - 1]
    return AnchoredLabel(
        label=label.label,
        span=piece.span.model_copy(
            update={
                "start": piece.span.start + match.start(),
                "end": piece.span.start + match.end(),
            }
        ),
    )


def _clauses(catalog, proposal, first, last):
    legacy = (
        _anchor(catalog, proposal.printed_clause, first, last)
        if proposal.printed_clause is not None
        else None
    )
    seen = {legacy.span} if legacy is not None else set()
    clauses = []
    for entry in proposal.printed_clauses:
        label = _anchor(catalog, entry, first, last)
        if label.span in seen:
            raise invalid("A printed clause anchor can be supplied only once.")
        seen.add(label.span)
        maximum = catalog.position(entry.anchor)
        positions = [catalog.position(heading.anchor) for heading in entry.section_path]
        if positions != sorted(positions):
            raise invalid("A clause section path must follow source order.")
        clauses.append(
            AnchoredClause(
                label=label.label,
                span=label.span,
                section_path=tuple(
                    _anchor(catalog, heading, 1, maximum)
                    for heading in entry.section_path
                ),
            )
        )
    return legacy, tuple(clauses)


def _spans(catalog: SourceCatalog, first: int, last: int) -> tuple[SourceSpan, ...]:
    spans: list[SourceSpan] = []
    characters = 0
    size = 0
    for index in range(first - 1, last):
        piece = catalog.blocks[index].piece
        span = piece.span
        characters += len(piece.text)
        size += len(piece.text.encode("utf-8"))
        previous = spans[-1] if spans else None
        if (
            previous is not None
            and previous.segment_id == span.segment_id
            and (previous.row, previous.column) == (span.row, span.column)
            and previous.end == span.start
        ):
            spans[-1] = previous.model_copy(update={"end": span.end})
        else:
            spans.append(span)
        if (
            characters > MAX_CHUNK_CHARACTERS
            or size > MAX_CHUNK_BYTES
            or len(spans) > MAX_CHUNK_SPANS
        ):
            raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Chunk text or span limit.")
    return tuple(spans)


def _table_headers(
    source: StoredSource, spans: tuple[SourceSpan, ...]
) -> tuple[SourceSpan, ...]:
    first = spans[0]
    if (
        first.row is None
        or first.row == 1
        or any(
            span.segment_id != first.segment_id or span.row is None for span in spans
        )
    ):
        return ()
    _, segment = source.segments[(first.unit_id, first.segment_id)]
    assert segment.table is not None
    header = segment.table[0]
    labels = [cell for cell in header if cell.strip()]
    if (
        len(labels) < 2
        or any(
            len(cell) > 120 or not any(char.isalpha() for char in cell)
            for cell in labels
        )
        or not any(
            char.isdigit() for cell in segment.table[first.row - 1] for char in cell
        )
    ):
        return ()
    return tuple(
        SourceSpan(
            unit_id=first.unit_id,
            segment_id=first.segment_id,
            row=1,
            column=column,
            start=0,
            end=len(cell),
        )
        for column, cell in enumerate(header, 1)
    )


def prepare(
    catalog: SourceCatalog,
    proposals: Iterable[ChunkProposal],
    *,
    frontier: int = 0,
    chunk_count: int = 0,
    span_count: int = 0,
) -> tuple[PreparedChunk, ...]:
    result = []
    for proposal in proposals:
        first = frontier + 1
        for selection in proposal.ranges:
            start, end = catalog.bounds(selection)
            if start != frontier + 1:
                raise invalid(
                    "Chunk ranges must partition the next source prefix in order."
                )
            frontier = end
        spans = _spans(catalog, first, frontier)
        annotations = proposal.annotations
        try:
            annotation_bytes = canonical_bytes(annotations.model_dump())
        except UnicodeError as exc:
            raise invalid("Annotations must contain valid Unicode.") from exc
        terms = (
            *annotations.search_terms,
            *annotations.topics,
            annotations.inferred_clause,
            annotations.inferred_section,
            *(rel.clause for rel in annotations.relationships),
            *(rel.section_hint for rel in annotations.relationships),
        )
        if len(annotation_bytes) > MAX_ANNOTATION_BYTES:
            raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Annotation byte limit.")
        if any(
            term is not None and (not term.strip() or "\0" in term) for term in terms
        ):
            raise invalid("Annotations contain invalid text.")
        printed_clause, printed_clauses = _clauses(catalog, proposal, first, frontier)
        metadata = ChunkMetadata(
            heading_path=tuple(
                _anchor(catalog, heading, 1, frontier)
                for heading in proposal.heading_path
            ),
            printed_clause=printed_clause,
            printed_clauses=printed_clauses,
            annotations=annotations,
            table_header_candidates=_table_headers(catalog.source, spans),
        )
        if any(
            catalog.position(a.anchor) > catalog.position(b.anchor)
            for a, b in zip(
                proposal.heading_path, proposal.heading_path[1:], strict=False
            )
        ):
            raise invalid("The source heading path must be in document order.")
        span_count += len(spans)
        chunk_count += 1
        if span_count > MAX_SPANS or chunk_count > MAX_CHUNKS:
            raise DomainError(
                ErrorCode.POLICY_CHUNK_LIMIT, "Generation chunk or span limit."
            )
        result.append(
            PreparedChunk(
                first,
                frontier,
                spans,
                metadata,
                chunk_digest(catalog.source, spans, metadata),
            )
        )
    return tuple(result)


def check_partition(catalog: SourceCatalog, chunks: Iterable[PreparedChunk]) -> int:
    frontier = 0
    span_count = 0
    for chunk in chunks:
        if (
            chunk.first != frontier + 1
            or not chunk.first <= chunk.last <= len(catalog.blocks)
            or _spans(catalog, chunk.first, chunk.last) != chunk.spans
            or chunk_digest(catalog.source, chunk.spans, chunk.metadata) != chunk.digest
        ):
            raise invalid(
                "Stored chunks do not reconstruct the next canonical source interval."
            )
        frontier = chunk.last
        span_count += len(chunk.spans)
    if frontier != len(catalog.blocks):
        raise invalid("Finalization requires complete stored source coverage.")
    return span_count


def _group_key(block: SourceBlock) -> tuple:
    span = block.piece.span
    if span.row is not None:
        return span.segment_id, span.row
    return (block.position,)


def _groups(catalog: SourceCatalog) -> Iterator[list[SourceBlock]]:
    for _, group in groupby(catalog.blocks, key=_group_key):
        row = list(group)
        if sum(len(block.piece.text) for block in row) > MAX_CHUNK_CHARACTERS:
            for block in row:
                yield [block]
        else:
            yield row


def _label(block: SourceBlock, value: str) -> PrintedLabel | None:
    if 0 < len(value) <= 160 and len(_label_positions(block.piece.text, value)) == 1:
        return PrintedLabel(label=value, anchor=block.ref)
    return None


def _structure(
    block: SourceBlock,
) -> tuple[int, PrintedLabel | None, PrintedLabel | None]:
    text = block.piece.text
    if block.piece.span.row is not None:
        return 0, None, None
    line = text.strip()
    clause = _CLAUSE.match(text)
    if clause is not None:
        value = clause["label"]
        level = min(8, 2 + value.rstrip(".").count(".") + value.count("("))
        heading = (
            _label(block, line)
            if len(line) <= 100 and not line.endswith((".", ";"))
            else None
        )
        occurrences = _label_positions(text, value)
        printed = (
            PrintedLabel(
                label=value,
                anchor=block.ref,
                occurrence=1 if len(occurrences) > 1 else None,
            )
            if occurrences and occurrences[0].start() == clause.start("label")
            else None
        )
        return level, heading, printed
    if len(line) <= 100 and (
        _HEADING.match(line)
        or (
            line.isupper()
            and 2 <= len(line.split()) <= 10
            and not line.endswith((".", ";"))
        )
    ):
        return 1, _label(block, line), None
    return 0, None, None


def local_proposals(catalog: SourceCatalog) -> Iterator[ChunkProposal]:
    pending: list[SourceBlock] = []
    characters = 0
    headings: list[tuple[int, PrintedLabel]] = []
    printed_clause: PrintedLabel | None = None

    def proposal() -> ChunkProposal:
        return ChunkProposal(
            ranges=(BlockRange(first=pending[0].ref, last=pending[-1].ref),),
            heading_path=tuple(heading for _, heading in headings),
            printed_clause=printed_clause,
        )

    for group in _groups(catalog):
        head = group[0]
        text = head.piece.text.strip()
        group_size = sum(len(block.piece.text) for block in group)
        preceding = (
            catalog.blocks[head.position - 2].piece if head.position > 1 else None
        )
        begins_line = head.piece.span.start == 0 or (
            preceding is not None
            and preceding.text.splitlines(keepends=False)
            != preceding.text.splitlines(keepends=True)
        )
        level, heading, clause = _structure(head) if begins_line else (0, None, None)
        if pending:
            previous = pending[-1].piece
            old_table = previous.span.row is not None
            new_table = head.piece.span.row is not None
            previous_text = previous.text.rstrip()
            new_unit = previous.span.unit_id != head.piece.span.unit_id
            boundary = (
                not previous_text
                or old_table
                or new_table
                or (new_unit and previous_text.endswith((".", "!", "?", ";")))
                or previous_text.endswith((".", "!", "?"))
            )
            if (
                level
                or old_table != new_table
                or (
                    old_table and previous.span.segment_id != head.piece.span.segment_id
                )
                or (new_unit and boundary and characters >= _MIN_TARGET and text)
                or (characters + group_size > _TARGET and boundary)
                or characters + group_size > MAX_CHUNK_CHARACTERS
                or len(pending) + len(group) > MAX_CHUNK_SPANS
            ):
                yield proposal()
                pending.clear()
                characters = 0
                printed_clause = None
        if level:
            while headings and headings[-1][0] >= level:
                headings.pop()
            if heading is not None:
                headings.append((level, heading))
            printed_clause = clause
        pending.extend(group)
        characters += group_size
    if pending:
        yield proposal()

"""Version 1 source addressing over immutable Phase 4 content."""

import json
from collections.abc import Iterator
from hashlib import sha256
from unicodedata import combining
from uuid import UUID

from claimiq.core.exceptions import ErrorCode
from claimiq.extraction.ingestion import StoredSegment, StoredUnit
from claimiq.extraction.types import UnitState
from claimiq.policy_intelligence.contracts import (
    BlockRange,
    SourceBlock,
    SourcePage,
    SourcePiece,
    SourceRange,
    SourceSpan,
)
from claimiq.policy_intelligence.types import (
    ADDRESS_VERSION,
    BLOCK_CHARACTERS,
    MAX_BLOCKS,
    MAX_SOURCE_PAGE_BYTES,
)
from claimiq.services.common import DomainError, invalid


def canonical_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def digest(payload: object) -> str:
    return sha256(canonical_bytes(payload)).hexdigest()


def block_ref(extraction_id: UUID, position: int) -> str:
    return f"v{ADDRESS_VERSION}:{extraction_id.hex}:{position}"


def _split(text: str) -> Iterator[tuple[int, int]]:
    start = 0
    while len(text) - start > BLOCK_CHARACTERS:
        boundary = start + BLOCK_CHARACTERS
        for candidate in range(boundary, start + BLOCK_CHARACTERS // 2, -1):
            if (
                not combining(text[candidate])
                and text[candidate] != "\n"
                and text[candidate - 1].isspace()
            ):
                boundary = candidate
                break
        else:
            candidate = boundary
            while candidate > start + BLOCK_CHARACTERS // 2 and combining(
                text[candidate]
            ):
                candidate -= 1
            if not combining(text[candidate]):
                boundary = candidate
            if text[boundary - 1 : boundary + 1] == "\r\n":
                boundary -= 1
        yield start, boundary
        start = boundary
    yield start, len(text)


def _segment_spans(unit: StoredUnit, segment: StoredSegment) -> Iterator[SourceSpan]:
    offset = 0
    if segment.text is not None:
        for line in segment.text.splitlines(keepends=True) or [""]:
            for start, end in _split(line):
                yield SourceSpan(
                    unit_id=unit.id,
                    segment_id=segment.id,
                    start=offset + start,
                    end=offset + end,
                )
            offset += len(line)
    for row, cells in enumerate(segment.table or (), 1):
        for column, cell in enumerate(cells, 1):
            for start, end in _split(cell):
                yield SourceSpan(
                    unit_id=unit.id,
                    segment_id=segment.id,
                    row=row,
                    column=column,
                    start=start,
                    end=end,
                )


class StoredSource:
    """Raw segments and unit provenance loaded from one extraction."""

    def __init__(self, units: tuple[StoredUnit, ...]) -> None:
        self.units = units
        self.segments = {
            (unit.id, segment.id): (unit, segment)
            for unit in units
            for segment in unit.segments
        }

    def piece(self, span: SourceSpan) -> SourcePiece:
        owner = self.segments.get((span.unit_id, span.segment_id))
        if owner is None:
            raise invalid("The source span belongs to another extraction.")
        unit, segment = owner
        if span.row is None and span.column is None:
            text = segment.text
        elif (
            span.row is not None
            and span.column is not None
            and segment.table is not None
            and 1 <= span.row <= len(segment.table)
            and 1 <= span.column <= len(segment.table[span.row - 1])
        ):
            text = segment.table[span.row - 1][span.column - 1]
        else:
            raise invalid("The source span identifies a missing table cell.")
        if (
            text is None
            or not 0 <= span.start <= span.end <= len(text)
            or (span.start == span.end and text)
        ):
            raise invalid("The source span is outside its stored text.")
        return SourcePiece(
            span=span,
            text=text[span.start : span.end],
            unit_position=unit.position,
            source_key=unit.key,
            page_number=unit.page_number,
            segment_position=segment.position,
            origin=unit.origin,
            provider=unit.provider,
            method=segment.method,
            coordinates=segment.coordinates,
        )


class SourceCatalog:
    def __init__(
        self, extraction_id: UUID, revision_id: UUID, source: StoredSource
    ) -> None:
        self.extraction_id = extraction_id
        self.revision_id = revision_id
        self.source = source
        self.blocks: list[SourceBlock] = []
        self.cells: dict[tuple[UUID, int, int], tuple[int, int]] = {}
        for unit in source.units:
            for segment in unit.segments:
                for span in _segment_spans(unit, segment):
                    position = len(self.blocks) + 1
                    if position > MAX_BLOCKS:
                        raise DomainError(
                            ErrorCode.POLICY_CHUNK_LIMIT, "Source catalog block limit."
                        )
                    self.blocks.append(
                        SourceBlock(
                            ref=block_ref(extraction_id, position),
                            position=position,
                            piece=source.piece(span),
                        )
                    )
                    if span.row is not None and span.column is not None:
                        key = (span.segment_id, span.row, span.column)
                        first, _ = self.cells.get(key, (position, position))
                        self.cells[key] = first, position
        self.blank_positions = tuple(
            unit.position for unit in source.units if unit.state is UnitState.BLANK
        )
        self.digest = digest(
            {
                "addressing_version": ADDRESS_VERSION,
                "extraction_id": str(extraction_id),
                "revision_id": str(revision_id),
                "units": [unit.model_dump(mode="json") for unit in source.units],
            }
        )

    def position(self, reference: str) -> int:
        version, extraction, offset = reference.split(":")
        if (
            version != f"v{ADDRESS_VERSION}"
            or extraction != self.extraction_id.hex
            or not 1 <= int(offset) <= len(self.blocks)
        ):
            raise invalid("The block reference is outside this source catalog.")
        return int(offset)

    def bounds(self, selection: SourceRange) -> tuple[int, int]:
        if isinstance(selection, BlockRange):
            first = self.position(selection.first)
            last = self.position(selection.last)
        else:
            first_cell = (
                selection.segment_id,
                selection.first.row,
                selection.first.column,
            )
            last_cell = (
                selection.segment_id,
                selection.last.row,
                selection.last.column,
            )
            if first_cell not in self.cells or last_cell not in self.cells:
                raise invalid("The table range contains an unknown boundary cell.")
            first = self.cells[first_cell][0]
            last = self.cells[last_cell][1]
        if first > last or (
            not isinstance(selection, BlockRange)
            and (selection.first.row, selection.first.column)
            > (selection.last.row, selection.last.column)
        ):
            raise invalid("Source range boundaries are reversed.")
        return first, last

    def page(self, start: str | None, limit: int) -> SourcePage:
        first = self.position(start) if start is not None else 1
        base = SourcePage(
            extraction_id=self.extraction_id,
            document_revision_id=self.revision_id,
            catalog_digest=self.digest,
            block_count=len(self.blocks),
            blank_unit_positions=self.blank_positions,
            blocks=(),
            next_block=None,
        )
        # Reserve space for a continuation reference and comma delimiters.
        size = len(base.model_dump_json().encode("utf-8")) + 64
        blocks = []
        for block in self.blocks[first - 1 : first - 1 + limit]:
            size += len(block.model_dump_json().encode("utf-8")) + 1
            if size > MAX_SOURCE_PAGE_BYTES:
                break
            blocks.append(block)
        next_position = first + len(blocks)
        if not blocks and next_position <= len(self.blocks):
            raise DomainError(ErrorCode.POLICY_CHUNK_LIMIT, "Source page byte limit.")
        return base.model_copy(
            update={
                "blocks": tuple(blocks),
                "next_block": block_ref(self.extraction_id, next_position)
                if next_position <= len(self.blocks)
                else None,
            }
        )

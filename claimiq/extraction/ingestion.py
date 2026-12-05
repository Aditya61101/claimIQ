"""Versioned application contracts for managed document content."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from claimiq.domain.enums import DocumentType
from claimiq.extraction.types import (
    MAX_UNIT_BYTES,
    MAX_UNITS,
    Classification,
    ContentMode,
    ExtractionState,
    Method,
    Origin,
    SourceLayout,
    UnitState,
)
from claimiq.services.contracts import Input, Record
from claimiq.storage.local import DocumentCategory

MAX_COORDINATE = 1_000_000

Position = Annotated[int, Field(strict=True, ge=1, le=MAX_UNITS)]
SchemaVersionOne = Annotated[
    int, Field(strict=True, ge=1, le=1, json_schema_extra={"const": 1})
]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.:-]{1,64}$")]
Warning = Annotated[str, StringConstraints(min_length=1, max_length=240)]
ContentText = Annotated[str, StringConstraints(max_length=32_768)]
CellText = Annotated[str, StringConstraints(max_length=4096)]
TableRow = Annotated[tuple[CellText, ...], Field(min_length=1, max_length=32)]
Table = Annotated[tuple[TableRow, ...], Field(min_length=1, max_length=128)]


class ExtractionInput(Input):
    model_config = ConfigDict(hide_input_in_errors=True)


class Coordinates(ExtractionInput):
    """Upper-left origin. PDF points or pixels in the source image."""

    space: Literal["PDF_POINTS", "IMAGE_PIXELS"]
    left: float = Field(ge=0, le=MAX_COORDINATE)
    top: float = Field(ge=0, le=MAX_COORDINATE)
    right: float = Field(gt=0, le=MAX_COORDINATE)
    bottom: float = Field(gt=0, le=MAX_COORDINATE)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.left >= self.right or self.top >= self.bottom:
            raise ValueError("Source coordinates must enclose a positive area.")
        return self


class Segment(ExtractionInput):
    model_config = ConfigDict(
        json_schema_extra={
            "anyOf": [
                {
                    "required": ["text"],
                    "properties": {"text": {"type": "string", "minLength": 1}},
                },
                {"required": ["table"], "properties": {"table": {"type": "array"}}},
            ]
        }
    )
    text: ContentText | None = None
    table: Table | None = None
    method: Method = Method.UNSPECIFIED
    coordinates: Coordinates | None = None

    @model_validator(mode="after")
    def has_content(self) -> Self:
        if not self.text and not self.table:
            raise ValueError("A segment needs text or table cells.")
        if self.table and not any(cell.strip() for row in self.table for cell in row):
            raise ValueError("A table must contain at least one nonblank cell.")
        if self.character_count > 32_768:
            raise ValueError("A segment exceeds its content limit.")
        try:
            (self.text or "").encode("utf-8")
            for row in self.table or ():
                for cell in row:
                    cell.encode("utf-8")
        except UnicodeError as exc:
            raise ValueError("Raw content must contain valid Unicode.") from exc
        return self

    @property
    def character_count(self) -> int:
        return len(self.text or "") + sum(
            len(cell) for row in self.table or () for cell in row
        )


class SourceUnit(ExtractionInput):
    model_config = ConfigDict(
        json_schema_extra={
            "if": {
                "properties": {"state": {"const": "EXTRACTED"}},
                "required": ["state"],
            },
            "then": {
                "required": ["segments"],
                "properties": {"segments": {"minItems": 1}},
            },
            "else": {
                "properties": {
                    "segments": {"maxItems": 0},
                    "content_limited": {"const": False},
                }
            },
        }
    )
    position: Position
    key: Key = Field(description="PDF: page:N. TXT/DOCX: document. Images: image.")
    page_number: Position | None = Field(
        default=None, description="Physical PDF page only. Same as position."
    )
    state: UnitState
    classification: DocumentType | None = None
    # Set for readable content known to omit part of its source unit.
    content_limited: bool = Field(default=False, description="Readable but incomplete.")
    warnings: tuple[Warning, ...] = Field(default=(), max_length=24)
    segments: tuple[Segment, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if bool(self.segments) != (self.state is UnitState.EXTRACTED):
            raise ValueError("Only an extracted source unit can contain segments.")
        if self.segments and not any(
            (segment.text or "").strip() or segment.table for segment in self.segments
        ):
            raise ValueError("An extracted source unit must contain nonblank content.")
        if self.content_limited and not self.segments:
            raise ValueError("Limited content requires an extracted source unit.")
        if sum(segment.character_count for segment in self.segments) > MAX_UNIT_BYTES:
            raise ValueError("A source unit exceeds its content limit.")
        return self


class RawBatch(ExtractionInput):
    schema_version: SchemaVersionOne = 1
    origin: Literal[Origin.HOST, Origin.MANUAL] = Origin.HOST
    provider: Key | None = None
    claimed_unit_count: Position | None = Field(
        default=None,
        description="Host-reported extent, checked against independent counts.",
    )
    units: tuple[SourceUnit, ...] = Field(min_length=1, max_length=32)


class StartExtraction(ExtractionInput):
    mode: ContentMode = ContentMode.FULL
    # A missing classification uses the externally declared document type.
    classification: Classification | None = None


class Issue(Record):
    code: str
    blocking: bool = False
    field_path: str | None = None


class Coverage(Record):
    independently_known_units: int | None
    host_claimed_units: int | None
    submitted_units: int
    extracted_units: int
    blank_units: int
    unreadable_units: int
    explicitly_missing_units: int
    limited_units: int
    unsubmitted_positions: tuple[int, ...]
    all_units_accounted_for: bool
    all_units_available: bool
    indexing_ready: bool


class ExtractionRecord(Record):
    id: UUID
    document_revision_id: UUID
    document_id: UUID
    document_category: DocumentCategory
    declared_type: DocumentType
    revision_sha256: str
    version: int
    raw_schema_version: int
    previous_extraction_id: UUID | None
    classification: Classification
    mode: ContentMode
    layout: SourceLayout
    state: ExtractionState
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None


class ExtractionStatus(Record):
    extraction: ExtractionRecord
    coverage: Coverage
    structured_status: Literal["NOT_SUPPORTED", "MISSING", "INCOMPLETE", "PRESENT"]
    evidence_counts: dict[str, int]
    issues: tuple[Issue, ...]
    local_warnings: tuple[str, ...]


class UnitReceipt(Record):
    position: int
    unit_id: UUID
    segment_ids: tuple[UUID, ...] = Field(
        description="IDs in submission order. Evidence segment position starts at 1."
    )


class RawReceipt(Record):
    status: ExtractionStatus
    submitted: tuple[UnitReceipt, ...]


class AnchorPage(Record):
    extraction_id: UUID
    document_revision_id: UUID
    schema_version: int
    units: tuple[UnitReceipt, ...]
    next_offset: int | None


class StoredSegment(Segment):
    id: UUID
    position: int


class StoredUnit(SourceUnit):
    model_config = ConfigDict(json_schema_extra=None)
    id: UUID
    origin: Origin
    provider: Key | None
    segments: tuple[StoredSegment, ...]

    @model_validator(mode="after")
    def check_state(self) -> Self:
        # A view can contain a single segment of a previously validated unit.
        return self


class ContentPage(Record):
    schema_version: Literal[1] = 1
    extraction: ExtractionRecord
    units: tuple[StoredUnit, ...]
    next_offset: int | None = None

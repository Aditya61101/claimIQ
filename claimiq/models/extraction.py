from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CHAR,
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from claimiq.core.database import Base
from claimiq.domain.enums import DocumentType
from claimiq.extraction.types import (
    MAX_UNIT_BYTES,
    MAX_UNITS,
    ContentMode,
    ExtractionState,
    Method,
    Origin,
    SourceLayout,
    UnitState,
    Verification,
)
from claimiq.models.common import (
    CreatedAt,
    UpdatedAt,
    UTCDateTime,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
)


def _digest_check(column: str) -> CheckConstraint:
    return CheckConstraint(
        f"length({column}) = 64 AND {column} NOT GLOB '*[^0-9a-f]*' "
        f"AND instr({column}, char(0)) = 0",
        name=f"{column}_format",
    )


class DocumentExtraction(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "document_extractions"
    __table_args__ = (
        UniqueConstraint("document_revision_id", "version"),
        UniqueConstraint("document_revision_id", "id"),
        ForeignKeyConstraint(
            ["document_revision_id", "previous_extraction_id"],
            ["document_extractions.document_revision_id", "document_extractions.id"],
            ondelete="RESTRICT",
        ),
        integer_check("version", "version > 0"),
        integer_check("raw_schema_version", "raw_schema_version > 0"),
        integer_check(
            "known_units", f"known_units BETWEEN 1 AND {MAX_UNITS}", nullable=True
        ),
        integer_check(
            "claimed_units", f"claimed_units BETWEEN 1 AND {MAX_UNITS}", nullable=True
        ),
        CheckConstraint(
            "(version = 1 AND previous_extraction_id IS NULL) OR "
            "(version > 1 AND previous_extraction_id IS NOT NULL "
            "AND previous_extraction_id <> id)",
            name="version_history",
        ),
        CheckConstraint(
            "(state IN ('CANCELLED', 'FINALIZED')) = (closed_at IS NOT NULL)",
            name="closing_state",
        ),
        CheckConstraint(
            "updated_at >= created_at "
            "AND (closed_at IS NULL OR closed_at = updated_at)",
            name="lifecycle_times",
        ),
        CheckConstraint("claimed_units = known_units", name="consistent_unit_counts"),
        CheckConstraint(
            "json_type(local_warnings) = 'array'", name="local_warning_array"
        ),
        _digest_check("local_result_sha256"),
        text_length("classification", 32, nonblank=True),
    )

    document_revision_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="RESTRICT")
    )
    version: Mapped[int]
    raw_schema_version: Mapped[int] = mapped_column(default=1)
    previous_extraction_id: Mapped[UUID | None]
    classification: Mapped[str] = mapped_column(String(32))
    mode: Mapped[ContentMode] = mapped_column(enum_column(ContentMode, "mode"))
    layout: Mapped[SourceLayout] = mapped_column(enum_column(SourceLayout, "layout"))
    state: Mapped[ExtractionState] = mapped_column(
        enum_column(ExtractionState, "state")
    )
    known_units: Mapped[int | None]
    claimed_units: Mapped[int | None]
    local_warnings: Mapped[list] = mapped_column(JSON)
    local_result_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ExtractedPage(UUIDPrimaryKey, CreatedAt, Base):
    """One ordered physical page or logical source unit."""

    __tablename__ = "extracted_pages"
    __table_args__ = (
        UniqueConstraint("extraction_id", "position"),
        UniqueConstraint("extraction_id", "source_key"),
        UniqueConstraint("extraction_id", "id"),
        integer_check("position", f"position BETWEEN 1 AND {MAX_UNITS}"),
        integer_check("page_number", "page_number = position", nullable=True),
        integer_check("payload_bytes", f"payload_bytes BETWEEN 1 AND {MAX_UNIT_BYTES}"),
        text_length("source_key", 64, nonblank=True),
        text_length("provider", 64, nonblank=True),
        CheckConstraint("json_type(warnings) = 'array'", name="warning_array"),
        _digest_check("payload_sha256"),
    )

    extraction_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_extractions.id", ondelete="RESTRICT")
    )
    position: Mapped[int]
    source_key: Mapped[str] = mapped_column(String(64))
    page_number: Mapped[int | None]
    state: Mapped[UnitState] = mapped_column(enum_column(UnitState, "state"))
    classification: Mapped[DocumentType | None] = mapped_column(
        enum_column(DocumentType, "classification")
    )
    origin: Mapped[Origin] = mapped_column(enum_column(Origin, "origin"))
    provider: Mapped[str | None] = mapped_column(String(64))
    content_limited: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="content_limited")
    )
    warnings: Mapped[list] = mapped_column(JSON)
    payload_sha256: Mapped[str] = mapped_column(CHAR(64))
    payload_bytes: Mapped[int]


class ExtractedSegment(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "extracted_segments"
    __table_args__ = (
        UniqueConstraint("extraction_id", "unit_id", "position"),
        UniqueConstraint("extraction_id", "unit_id", "id"),
        ForeignKeyConstraint(
            ["extraction_id", "unit_id"],
            ["extracted_pages.extraction_id", "extracted_pages.id"],
            ondelete="RESTRICT",
        ),
        integer_check("position", "position BETWEEN 1 AND 128"),
        CheckConstraint("text IS NOT NULL OR cells IS NOT NULL", name="has_content"),
        CheckConstraint(
            "cells IS NULL OR json_type(cells) = 'array'", name="table_array"
        ),
        CheckConstraint(
            "coordinates IS NULL OR json_type(coordinates) = 'object'",
            name="coordinates_object",
        ),
    )

    extraction_id: Mapped[UUID]
    unit_id: Mapped[UUID]
    position: Mapped[int]
    method: Mapped[Method] = mapped_column(enum_column(Method, "method"))
    text: Mapped[str | None] = mapped_column(Text)
    cells: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    coordinates: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class StructuredExtraction(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "structured_extractions"
    __table_args__ = (
        UniqueConstraint("extraction_id"),
        UniqueConstraint("extraction_id", "id"),
        integer_check("schema_version", "schema_version > 0"),
        CheckConstraint("json_type(payload) = 'object'", name="facts_object"),
        CheckConstraint("json_type(issues) = 'array'", name="issue_array"),
        _digest_check("payload_sha256"),
    )

    extraction_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_extractions.id", ondelete="RESTRICT")
    )
    document_type: Mapped[DocumentType] = mapped_column(
        enum_column(DocumentType, "document_type")
    )
    schema_version: Mapped[int]
    payload: Mapped[dict] = mapped_column(JSON)
    payload_sha256: Mapped[str] = mapped_column(CHAR(64))
    issues: Mapped[list] = mapped_column(JSON)
    derived_line_sum_minor: Mapped[int | None]


class ExtractionEvidence(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "extraction_evidence"
    __table_args__ = (
        UniqueConstraint("structured_id", "position"),
        ForeignKeyConstraint(
            ["extraction_id", "structured_id"],
            ["structured_extractions.extraction_id", "structured_extractions.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["extraction_id", "unit_id", "segment_id"],
            [
                "extracted_segments.extraction_id",
                "extracted_segments.unit_id",
                "extracted_segments.id",
            ],
            ondelete="RESTRICT",
        ),
        integer_check("position", "position BETWEEN 1 AND 256"),
        integer_check("cell_row", "cell_row BETWEEN 1 AND 128", nullable=True),
        integer_check("cell_column", "cell_column BETWEEN 1 AND 32", nullable=True),
        text_length("field_path", 160, nonblank=True),
        text_length("quote", 2048, nonblank=True),
        CheckConstraint(
            "(unit_id IS NULL) = (segment_id IS NULL)", name="paired_anchor"
        ),
        CheckConstraint(
            "(quote IS NOT NULL AND cell_row IS NULL AND cell_column IS NULL) OR "
            "(quote IS NULL AND cell_row IS NOT NULL AND cell_column IS NOT NULL "
            "AND segment_id IS NOT NULL)",
            name="quote_or_cell",
        ),
        CheckConstraint(
            "(verification = 'HOST_REPORTED') = (segment_id IS NULL)",
            name="anchored_verification",
        ),
    )

    extraction_id: Mapped[UUID]
    structured_id: Mapped[UUID]
    position: Mapped[int]
    unit_id: Mapped[UUID | None]
    segment_id: Mapped[UUID | None]
    field_path: Mapped[str] = mapped_column(String(160))
    quote: Mapped[str | None] = mapped_column(Text)
    cell_row: Mapped[int | None]
    cell_column: Mapped[int | None]
    verification: Mapped[Verification] = mapped_column(
        enum_column(Verification, "verification")
    )
    user_confirmed: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="user_confirmed")
    )

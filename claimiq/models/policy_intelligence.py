"""Relational chunk preparation history and canonical source spans."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CHAR,
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from claimiq.core.database import Base
from claimiq.models.common import (
    CreatedAt,
    UpdatedAt,
    UTCDateTime,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
)
from claimiq.models.extraction import _digest_check
from claimiq.policy_intelligence.types import (
    MAX_BLOCKS,
    MAX_CHUNK_SPANS,
    MAX_CHUNKS,
    MAX_SPANS,
    ChunkOrigin,
    ChunkState,
    SemanticReview,
)


class PolicyChunkGeneration(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "policy_chunk_generations"
    __table_args__ = (
        UniqueConstraint("extraction_id", "sequence"),
        UniqueConstraint("extraction_id", "operation_key"),
        UniqueConstraint("extraction_id", "id"),
        ForeignKeyConstraint(
            ["document_revision_id", "extraction_id"],
            ["document_extractions.document_revision_id", "document_extractions.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["extraction_id", "parent_generation_id"],
            ["policy_chunk_generations.extraction_id", "policy_chunk_generations.id"],
            ondelete="RESTRICT",
        ),
        Index("ix_policy_chunk_generations_state_created", "state", "created_at", "id"),
        Index(
            "uq_policy_chunk_generation_revision_id",
            "document_revision_id",
            "id",
            unique=True,
        ),
        integer_check("sequence", "sequence > 0"),
        integer_check("addressing_version", "addressing_version > 0"),
        integer_check("edit_revision", f"edit_revision BETWEEN 0 AND {MAX_CHUNKS + 1}"),
        integer_check("block_count", f"block_count BETWEEN 1 AND {MAX_BLOCKS}"),
        integer_check("blocks_covered", "blocks_covered BETWEEN 0 AND block_count"),
        integer_check("chunk_count", f"chunk_count BETWEEN 0 AND {MAX_CHUNKS}"),
        integer_check("span_count", f"span_count BETWEEN chunk_count AND {MAX_SPANS}"),
        text_length("operation_key", 64, nonblank=True),
        text_length("profile", 64, nonblank=True),
        text_length("host_profile", 64, nonblank=True),
        _digest_check("operation_digest"),
        _digest_check("revision_sha256"),
        _digest_check("catalog_digest"),
        _digest_check("generation_digest"),
        CheckConstraint("parent_generation_id <> id", name="distinct_parent"),
        CheckConstraint(
            "origin <> 'REFINED' OR parent_generation_id IS NOT NULL",
            name="refined_parent",
        ),
        CheckConstraint("(state = 'OPEN') = (closed_at IS NULL)", name="closing_state"),
        CheckConstraint(
            "updated_at >= created_at "
            "AND (closed_at IS NULL OR closed_at = updated_at)",
            name="lifecycle_times",
        ),
        CheckConstraint(
            "(state = 'FINALIZED') = (generation_digest IS NOT NULL)",
            name="finalized_digest",
        ),
        CheckConstraint(
            "state <> 'FINALIZED' OR blocks_covered = block_count",
            name="finalized_coverage",
        ),
        CheckConstraint(
            "semantic_review = 'UNASSESSED' "
            "OR (state = 'FINALIZED' AND origin <> 'LOCAL')",
            name="semantic_review_scope",
        ),
    )

    extraction_id: Mapped[UUID]
    document_revision_id: Mapped[UUID]
    revision_sha256: Mapped[str] = mapped_column(CHAR(64))
    sequence: Mapped[int]
    operation_key: Mapped[str] = mapped_column(String(64))
    operation_digest: Mapped[str] = mapped_column(CHAR(64))
    parent_generation_id: Mapped[UUID | None]
    origin: Mapped[ChunkOrigin] = mapped_column(enum_column(ChunkOrigin, "origin"))
    profile: Mapped[str] = mapped_column(String(64))
    host_profile: Mapped[str | None] = mapped_column(String(64))
    addressing_version: Mapped[int]
    state: Mapped[ChunkState] = mapped_column(enum_column(ChunkState, "state"))
    semantic_review: Mapped[SemanticReview] = mapped_column(
        enum_column(SemanticReview, "semantic_review")
    )
    edit_revision: Mapped[int] = mapped_column(default=0)
    block_count: Mapped[int]
    blocks_covered: Mapped[int] = mapped_column(default=0)
    chunk_count: Mapped[int] = mapped_column(default=0)
    span_count: Mapped[int] = mapped_column(default=0)
    catalog_digest: Mapped[str] = mapped_column(CHAR(64))
    generation_digest: Mapped[str | None] = mapped_column(CHAR(64))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class PolicyChunk(Base):
    __tablename__ = "policy_chunks"
    __table_args__ = (
        UniqueConstraint("id"),
        UniqueConstraint("row_key", "extraction_id"),
        UniqueConstraint("generation_id", "ordinal"),
        ForeignKeyConstraint(
            ["extraction_id", "generation_id"],
            ["policy_chunk_generations.extraction_id", "policy_chunk_generations.id"],
            ondelete="RESTRICT",
        ),
        integer_check("ordinal", f"ordinal BETWEEN 1 AND {MAX_CHUNKS}"),
        integer_check("first_block", f"first_block BETWEEN 1 AND {MAX_BLOCKS}"),
        integer_check("last_block", f"last_block BETWEEN first_block AND {MAX_BLOCKS}"),
        CheckConstraint(
            "json_type(metadata_payload) = 'object'", name="metadata_object"
        ),
        _digest_check("digest"),
    )

    row_key: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[UUID] = mapped_column(default=uuid4)
    generation_id: Mapped[UUID]
    extraction_id: Mapped[UUID]
    ordinal: Mapped[int]
    first_block: Mapped[int]
    last_block: Mapped[int]
    metadata_payload: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(CHAR(64))


class PolicyChunkSpan(Base):
    __tablename__ = "policy_chunk_spans"
    __table_args__ = (
        ForeignKeyConstraint(
            ["chunk_key", "extraction_id"],
            ["policy_chunks.row_key", "policy_chunks.extraction_id"],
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
        integer_check("ordinal", f"ordinal BETWEEN 1 AND {MAX_CHUNK_SPANS}"),
        integer_check("start", "start BETWEEN 0 AND 32768"),
        integer_check("end", "end BETWEEN start AND 32768"),
        integer_check("row", "row BETWEEN 1 AND 128", nullable=True),
        integer_check("column", '"column" BETWEEN 1 AND 32', nullable=True),
        CheckConstraint('(row IS NULL) = ("column" IS NULL)', name="cell_address"),
    )

    chunk_key: Mapped[int] = mapped_column(primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    extraction_id: Mapped[UUID]
    unit_id: Mapped[UUID]
    segment_id: Mapped[UUID]
    start: Mapped[int]
    end: Mapped[int]
    row: Mapped[int | None]
    column: Mapped[int | None]


class PolicyChunkReceipt(CreatedAt, Base):
    __tablename__ = "policy_chunk_receipts"
    __table_args__ = (
        UniqueConstraint("generation_id", "edit_revision"),
        integer_check("edit_revision", f"edit_revision BETWEEN 1 AND {MAX_CHUNKS}"),
        integer_check("blocks_covered", f"blocks_covered BETWEEN 1 AND {MAX_BLOCKS}"),
        text_length("batch_key", 64, nonblank=True),
        _digest_check("payload_digest"),
        CheckConstraint(
            "json_type(chunk_ids) = 'array' "
            "AND json_array_length(chunk_ids) BETWEEN 1 AND 32",
            name="chunk_id_array",
        ),
    )

    generation_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_chunk_generations.id", ondelete="RESTRICT"), primary_key=True
    )
    batch_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    edit_revision: Mapped[int]
    blocks_covered: Mapped[int]
    chunk_ids: Mapped[list[str]] = mapped_column(JSON)
    payload_digest: Mapped[str] = mapped_column(CHAR(64))

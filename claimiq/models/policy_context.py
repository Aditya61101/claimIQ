"""Relational label lookup and durable staging for selective refinement."""

from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from claimiq.core.database import Base
from claimiq.models.common import integer_check, text_length


class PrintedClauseKey(Base):
    __tablename__ = "policy_printed_clause_keys"
    __table_args__ = (
        Index("ix_policy_printed_clause_key", "label", "chunk_key"),
        text_length("label", 160, nonblank=True),
    )

    chunk_key: Mapped[int] = mapped_column(
        ForeignKey("policy_chunks.row_key", ondelete="RESTRICT"), primary_key=True
    )
    label: Mapped[str] = mapped_column(String(160, collation="NOCASE"))


class PrintedClauseAnchor(Base):
    __tablename__ = "policy_printed_clause_anchors"
    __table_args__ = (
        Index("ix_policy_printed_clause_anchor", "label", "chunk_key", "ordinal"),
        integer_check("ordinal", "ordinal BETWEEN 1 AND 16"),
        text_length("label", 160, nonblank=True),
    )

    chunk_key: Mapped[int] = mapped_column(
        ForeignKey("policy_chunks.row_key", ondelete="RESTRICT"), primary_key=True
    )
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(160, collation="NOCASE"))


class PolicyRefinementWindow(Base):
    __tablename__ = "policy_refinement_windows"
    __table_args__ = (
        ForeignKeyConstraint(
            ["generation_id", "batch_key"],
            ["policy_chunk_receipts.generation_id", "policy_chunk_receipts.batch_key"],
            ondelete="RESTRICT",
        ),
        integer_check("first_ordinal", "first_ordinal BETWEEN 1 AND 8192"),
        integer_check(
            "last_ordinal",
            "last_ordinal BETWEEN first_ordinal AND first_ordinal + 31 "
            "AND last_ordinal <= 8192",
        ),
        CheckConstraint("json_type(proposals) = 'array'", name="proposals_array"),
    )

    generation_id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_ordinal: Mapped[int]
    last_ordinal: Mapped[int]
    proposals: Mapped[list] = mapped_column(JSON)

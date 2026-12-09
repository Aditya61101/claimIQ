from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.domain.enums import DocumentType
from claimiq.models.common import (
    CreatedAt,
    UpdatedAt,
    UTCDateTime,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
)
from claimiq.storage.local import DocumentCategory

if TYPE_CHECKING:
    from claimiq.models.claim import Claim
    from claimiq.models.policy import PolicyVersion


class Document(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("id", "document_category"),
        text_length("display_name", 255, nonblank=True),
        CheckConstraint(
            "(document_category = 'policy' AND document_type IN "
            "('POLICY_SCHEDULE', 'POLICY_WORDING', 'ENDORSEMENT', 'OTHER')) OR "
            "(document_category = 'claim' AND document_type IN "
            "('HOSPITAL_BILL', 'PRESCRIPTION', 'DISCHARGE_SUMMARY', 'MEDICAL_REPORT', "
            "'PAYMENT_RECEIPT', 'SETTLEMENT_LETTER', 'OTHER'))",
            name="category_matches_type",
        ),
    )

    document_category: Mapped[DocumentCategory] = mapped_column(
        enum_column(DocumentCategory, "document_category")
    )
    document_type: Mapped[DocumentType] = mapped_column(
        enum_column(DocumentType, "document_type")
    )
    display_name: Mapped[str] = mapped_column(String(255))
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    revisions: Mapped[list[DocumentRevision]] = relationship(
        lazy="raise", back_populates="document", viewonly=True
    )


class DocumentRevision(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "document_revisions"
    __table_args__ = (
        UniqueConstraint("document_id", "revision_number"),
        UniqueConstraint("document_id", "id"),
        UniqueConstraint("document_category", "storage_id"),
        ForeignKeyConstraint(
            ["document_id", "document_category"],
            ["documents.id", "documents.document_category"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["document_id", "supersedes_revision_id"],
            ["document_revisions.document_id", "document_revisions.id"],
            ondelete="RESTRICT",
        ),
        integer_check("revision_number", "revision_number > 0"),
        integer_check("file_size_bytes", "file_size_bytes >= 0"),
        text_length("original_filename", 255, nonblank=True),
        text_length("media_type", 100),
        CheckConstraint(
            "length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-fA-F]*' "
            "AND instr(sha256, char(0)) = 0",
            name="sha256_format",
        ),
        CheckConstraint(
            "instr(storage_id, char(0)) = 0 AND length(storage_id) BETWEEN 32 AND 45 "
            "AND substr(storage_id, 1, 32) NOT GLOB '*[^0-9a-f]*' "
            "AND (length(storage_id) = 32 OR "
            "(length(storage_id) >= 34 AND substr(storage_id, 33, 1) = '.' "
            "AND substr(storage_id, 34) NOT GLOB '*[^0-9a-z]*'))",
            name="storage_id_format",
        ),
        CheckConstraint(
            "relative_path = CASE document_category "
            "WHEN 'policy' THEN 'documents/policies/' "
            "WHEN 'claim' THEN 'documents/claims/' END || storage_id",
            name="canonical_relative_path",
        ),
        CheckConstraint("id <> supersedes_revision_id", name="no_self_supersession"),
        Index("ix_document_revisions_sha256", "sha256"),
    )

    document_id: Mapped[UUID]
    document_category: Mapped[DocumentCategory] = mapped_column(
        enum_column(DocumentCategory, "document_category")
    )
    revision_number: Mapped[int]
    storage_id: Mapped[str] = mapped_column(String(45))
    relative_path: Mapped[str] = mapped_column(Text)
    original_filename: Mapped[str] = mapped_column(String(255))
    file_size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    media_type: Mapped[str | None] = mapped_column(String(100))
    supersedes_revision_id: Mapped[UUID | None]

    document: Mapped[Document] = relationship(
        lazy="raise", back_populates="revisions", viewonly=True
    )
    supersedes: Mapped[DocumentRevision | None] = relationship(
        lazy="raise",
        foreign_keys=lambda: [
            DocumentRevision.document_id,
            DocumentRevision.supersedes_revision_id,
        ],
        remote_side=lambda: [DocumentRevision.document_id, DocumentRevision.id],
        viewonly=True,
    )


class PolicyDocument(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "policy_documents"
    __table_args__ = (
        UniqueConstraint("policy_version_id", "document_id"),
        ForeignKeyConstraint(
            ["document_id", "document_revision_id"],
            ["document_revisions.document_id", "document_revisions.id"],
            ondelete="RESTRICT",
        ),
        Index("ix_policy_documents_document_revision_id", "document_revision_id"),
        Index(
            "uq_policy_document_version_document_revision",
            "policy_version_id",
            "document_id",
            "document_revision_id",
            unique=True,
        ),
    )

    policy_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_versions.id", ondelete="RESTRICT")
    )
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    document_revision_id: Mapped[UUID]

    policy_version: Mapped[PolicyVersion] = relationship(
        lazy="raise", back_populates="document_links"
    )
    document: Mapped[Document] = relationship(lazy="raise")
    document_revision: Mapped[DocumentRevision] = relationship(
        lazy="raise", viewonly=True
    )


class ClaimDocument(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "claim_documents"
    __table_args__ = (
        UniqueConstraint("document_id"),
        Index("ix_claim_documents_claim_id", "claim_id"),
    )

    claim_id: Mapped[UUID] = mapped_column(ForeignKey("claims.id", ondelete="RESTRICT"))
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )

    claim: Mapped[Claim] = relationship(lazy="raise", back_populates="document_links")
    document: Mapped[Document] = relationship(lazy="raise")

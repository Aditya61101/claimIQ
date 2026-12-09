"""Persistent selection of authoritative sources and derived index availability."""

from uuid import UUID

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    LargeBinary,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from claimiq.core.database import Base
from claimiq.models.common import CreatedAt, UUIDPrimaryKey, enum_column, integer_check
from claimiq.models.extraction import _digest_check
from claimiq.policy_intelligence.retrieval_types import (
    GapReason,
    IndexIssue,
    IndexState,
)


class PolicyRetrievalManifest(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "policy_retrieval_manifests"
    __table_args__ = (
        UniqueConstraint("id", "policy_version_id"),
        UniqueConstraint("policy_version_id", "digest"),
        integer_check("contract_version", "contract_version = 1"),
        _digest_check("digest"),
    )

    policy_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_versions.id", ondelete="RESTRICT")
    )
    contract_version: Mapped[int]
    digest: Mapped[str] = mapped_column(CHAR(64))


class PolicyRetrievalManifestEntry(Base):
    __tablename__ = "policy_retrieval_manifest_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["manifest_id", "policy_version_id"],
            [
                "policy_retrieval_manifests.id",
                "policy_retrieval_manifests.policy_version_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["policy_version_id", "document_id", "document_revision_id"],
            [
                "policy_documents.policy_version_id",
                "policy_documents.document_id",
                "policy_documents.document_revision_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["document_revision_id", "generation_id"],
            [
                "policy_chunk_generations.document_revision_id",
                "policy_chunk_generations.id",
            ],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "(generation_id IS NULL) <> (gap IS NULL)", name="selection_or_gap"
        ),
        _digest_check("revision_sha256"),
    )

    manifest_id: Mapped[UUID] = mapped_column(primary_key=True)
    document_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_version_id: Mapped[UUID]
    document_revision_id: Mapped[UUID]
    revision_sha256: Mapped[str] = mapped_column(CHAR(64))
    generation_id: Mapped[UUID | None]
    gap: Mapped[GapReason | None] = mapped_column(enum_column(GapReason, "gap"))


class PolicyIndexCatalog(Base):
    __tablename__ = "policy_index_catalog"
    __table_args__ = (
        integer_check("id", "id = 1"),
        integer_check("epoch", "epoch >= 0"),
        integer_check("projection_version", "projection_version > 0"),
        CheckConstraint("healthy IN (0, 1)", name="healthy_boolean"),
        CheckConstraint("length(token_key) = 32", name="token_key_size"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    epoch: Mapped[int]
    projection_version: Mapped[int]
    healthy: Mapped[bool]
    token_key: Mapped[bytes] = mapped_column(LargeBinary)


class PolicyChunkIndexState(Base):
    __tablename__ = "policy_chunk_index_state"
    __table_args__ = (
        integer_check("projection_version", "projection_version > 0"),
        integer_check("epoch", "epoch > 0"),
        integer_check("row_count", "row_count BETWEEN 0 AND 8192"),
        _digest_check("generation_digest"),
        _digest_check("projection_digest"),
        CheckConstraint("state IN ('READY', 'UNAVAILABLE')", name="materialized_state"),
        CheckConstraint(
            "state <> 'READY' OR (row_count > 0 AND projection_digest IS NOT NULL)",
            name="ready_projection",
        ),
    )

    generation_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_chunk_generations.id", ondelete="RESTRICT"), primary_key=True
    )
    state: Mapped[IndexState] = mapped_column(enum_column(IndexState, "state"))
    projection_version: Mapped[int]
    generation_digest: Mapped[str] = mapped_column(CHAR(64))
    projection_digest: Mapped[str | None] = mapped_column(CHAR(64))
    row_count: Mapped[int]
    epoch: Mapped[int]
    issue: Mapped[IndexIssue | None] = mapped_column(enum_column(IndexIssue, "issue"))

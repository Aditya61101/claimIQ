from __future__ import annotations

from datetime import date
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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.domain.enums import (
    CoverageHistoryStatus,
    CoveragePoolType,
    CoverageTransactionType,
    SourceType,
)
from claimiq.models.common import (
    CreatedAt,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
)

if TYPE_CHECKING:
    from claimiq.models.claim import ClaimSettlement
    from claimiq.models.document import DocumentRevision
    from claimiq.models.person import Person
    from claimiq.models.policy import PolicyPeriod, PolicyVersion


class CoveragePool(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "coverage_pools"
    __table_args__ = (
        UniqueConstraint("policy_period_id", "id"),
        text_length("display_name", 150, nonblank=True),
        CheckConstraint(
            "(pool_type = 'SHARED' AND person_id IS NULL) OR "
            "(pool_type = 'INDIVIDUAL' AND person_id IS NOT NULL)",
            name="owner_matches_type",
        ),
        CheckConstraint(
            "history_status <> 'COMPLETE' OR history_as_of_date IS NOT NULL",
            name="complete_history_as_of",
        ),
        Index(
            "uq_coverage_pools_shared",
            "policy_period_id",
            unique=True,
            sqlite_where=text("pool_type = 'SHARED'"),
        ),
        Index(
            "uq_coverage_pools_individual",
            "policy_period_id",
            "person_id",
            unique=True,
            sqlite_where=text("pool_type = 'INDIVIDUAL'"),
        ),
    )

    policy_period_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_periods.id", ondelete="RESTRICT")
    )
    pool_type: Mapped[CoveragePoolType] = mapped_column(
        enum_column(CoveragePoolType, "pool_type")
    )
    person_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("persons.id", ondelete="RESTRICT")
    )
    display_name: Mapped[str] = mapped_column(String(150))
    history_status: Mapped[CoverageHistoryStatus] = mapped_column(
        enum_column(CoverageHistoryStatus, "history_status"),
        default=CoverageHistoryStatus.UNKNOWN,
        server_default=CoverageHistoryStatus.UNKNOWN.value,
    )
    history_as_of_date: Mapped[date | None]

    period: Mapped[PolicyPeriod] = relationship(
        lazy="raise", back_populates="coverage_pools"
    )
    person: Mapped[Person | None] = relationship(lazy="raise")
    versions: Mapped[list[CoveragePoolVersion]] = relationship(
        lazy="raise", back_populates="coverage_pool", viewonly=True
    )
    transactions: Mapped[list[CoverageTransaction]] = relationship(
        lazy="raise", back_populates="coverage_pool", passive_deletes="all"
    )


class CoveragePoolVersion(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "coverage_pool_versions"
    __table_args__ = (
        UniqueConstraint("coverage_pool_id", "policy_version_id"),
        UniqueConstraint("policy_version_id", "id"),
        ForeignKeyConstraint(
            ["policy_period_id", "coverage_pool_id"],
            ["coverage_pools.policy_period_id", "coverage_pools.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["policy_period_id", "policy_version_id"],
            ["policy_versions.policy_period_id", "policy_versions.id"],
            ondelete="RESTRICT",
        ),
        integer_check(
            "base_sum_insured_minor", "base_sum_insured_minor >= 0", nullable=True
        ),
    )

    policy_period_id: Mapped[UUID]
    coverage_pool_id: Mapped[UUID]
    policy_version_id: Mapped[UUID]
    base_sum_insured_minor: Mapped[int | None] = mapped_column(BigInteger)

    coverage_pool: Mapped[CoveragePool] = relationship(
        lazy="raise", back_populates="versions", viewonly=True
    )
    policy_version: Mapped[PolicyVersion] = relationship(lazy="raise", viewonly=True)


class CoverageTransaction(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "coverage_transactions"
    __table_args__ = (
        UniqueConstraint("coverage_pool_id", "id"),
        UniqueConstraint("reverses_transaction_id"),
        ForeignKeyConstraint(
            ["coverage_pool_id", "reverses_transaction_id"],
            ["coverage_transactions.coverage_pool_id", "coverage_transactions.id"],
            ondelete="RESTRICT",
        ),
        integer_check("amount_minor", "amount_minor <> 0"),
        CheckConstraint(
            "transaction_type <> 'UTILIZATION' OR amount_minor < 0",
            name="utilization_negative",
        ),
        CheckConstraint(
            "transaction_type <> 'RESTORATION' OR amount_minor > 0",
            name="restoration_positive",
        ),
        CheckConstraint(
            "(transaction_type = 'REVERSAL') = (reverses_transaction_id IS NOT NULL)",
            name="reversal_reference",
        ),
        CheckConstraint("id <> reverses_transaction_id", name="no_self_reversal"),
        CheckConstraint(
            "source_type <> 'INSURER_DOCUMENT' OR source_revision_id IS NOT NULL",
            name="insurer_document_evidence",
        ),
        text_length("external_reference", 150),
        Index(
            "ix_coverage_transactions_pool_effective",
            "coverage_pool_id",
            "effective_date",
        ),
        Index("ix_coverage_transactions_claim_settlement_id", "claim_settlement_id"),
    )

    coverage_pool_id: Mapped[UUID] = mapped_column(
        ForeignKey("coverage_pools.id", ondelete="RESTRICT")
    )
    claim_settlement_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("claim_settlements.id", ondelete="RESTRICT")
    )
    transaction_type: Mapped[CoverageTransactionType] = mapped_column(
        enum_column(CoverageTransactionType, "transaction_type")
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    effective_date: Mapped[date]
    source_type: Mapped[SourceType] = mapped_column(
        enum_column(SourceType, "source_type")
    )
    source_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="RESTRICT")
    )
    reverses_transaction_id: Mapped[UUID | None]
    external_reference: Mapped[str | None] = mapped_column(String(150))
    notes: Mapped[str | None] = mapped_column(Text)

    coverage_pool: Mapped[CoveragePool] = relationship(
        lazy="raise", back_populates="transactions"
    )
    claim_settlement: Mapped[ClaimSettlement | None] = relationship(
        lazy="raise", back_populates="coverage_transactions"
    )
    source_revision: Mapped[DocumentRevision | None] = relationship(lazy="raise")
    reverses: Mapped[CoverageTransaction | None] = relationship(
        lazy="raise",
        foreign_keys=lambda: [
            CoverageTransaction.coverage_pool_id,
            CoverageTransaction.reverses_transaction_id,
        ],
        remote_side=lambda: [
            CoverageTransaction.coverage_pool_id,
            CoverageTransaction.id,
        ],
        viewonly=True,
    )


class CoverageHistoryAttestation(UUIDPrimaryKey, CreatedAt, Base):
    """Immutable receipt for an explicitly reviewed completeness assertion."""

    __tablename__ = "coverage_history_attestations"
    __table_args__ = (
        UniqueConstraint("coverage_pool_id", "id"),
        CheckConstraint(
            "length(review_digest) = 64 "
            "AND review_digest NOT GLOB '*[^0-9a-f]*' "
            "AND instr(review_digest, char(0)) = 0",
            name="review_digest_format",
        ),
        text_length("basis", 1000, nonblank=True),
    )

    coverage_pool_id: Mapped[UUID] = mapped_column(
        ForeignKey("coverage_pools.id", ondelete="RESTRICT")
    )
    currency_code: Mapped[str] = mapped_column(
        CHAR(3), ForeignKey("currencies.code", ondelete="RESTRICT")
    )
    cutoff: Mapped[date]
    review_digest: Mapped[str] = mapped_column(CHAR(64))
    basis: Mapped[str] = mapped_column(String(1000))


class CoverageHistoryRevision(Base):
    """Mutable per-pool review generation and current receipt pointer."""

    __tablename__ = "coverage_history_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["coverage_pool_id", "active_attestation_id"],
            [
                "coverage_history_attestations.coverage_pool_id",
                "coverage_history_attestations.id",
            ],
            ondelete="RESTRICT",
        ),
    )

    coverage_pool_id: Mapped[UUID] = mapped_column(
        ForeignKey("coverage_pools.id", ondelete="RESTRICT"), primary_key=True
    )
    revision_id: Mapped[UUID]
    active_attestation_id: Mapped[UUID | None]

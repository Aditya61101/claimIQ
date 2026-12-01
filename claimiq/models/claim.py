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
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.domain.enums import ClaimStatus, ClaimType, SettlementOutcome, SourceType
from claimiq.models.common import (
    CreatedAt,
    UpdatedAt,
    UUIDPrimaryKey,
    enum_column,
    integer_check,
    text_length,
)

if TYPE_CHECKING:
    from claimiq.models.coverage import CoverageTransaction
    from claimiq.models.currency import Currency
    from claimiq.models.document import ClaimDocument, DocumentRevision
    from claimiq.models.person import Person
    from claimiq.models.policy import PolicyPeriod


class Claim(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "claims"
    __table_args__ = (
        UniqueConstraint("claim_reference"),
        text_length("claim_reference", 40, nonblank=True),
        text_length("hospital_name", 255),
        text_length("insurer_claim_reference", 150),
        integer_check(
            "claimed_amount_minor", "claimed_amount_minor >= 0", nullable=True
        ),
        CheckConstraint(
            "(claimed_amount_minor IS NULL) = (claimed_currency_code IS NULL)",
            name="claimed_money_pair",
        ),
        CheckConstraint(
            "discharge_date >= admission_date", name="hospitalization_dates"
        ),
        Index("ix_claims_person_created", "person_id", "created_at"),
        Index("ix_claims_policy_period_id", "policy_period_id"),
    )

    claim_reference: Mapped[str] = mapped_column(String(40))
    person_id: Mapped[UUID] = mapped_column(
        ForeignKey("persons.id", ondelete="RESTRICT")
    )
    policy_period_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("policy_periods.id", ondelete="RESTRICT")
    )
    claim_type: Mapped[ClaimType] = mapped_column(enum_column(ClaimType, "claim_type"))
    status: Mapped[ClaimStatus] = mapped_column(
        enum_column(ClaimStatus, "status"),
        default=ClaimStatus.DRAFT,
        server_default=ClaimStatus.DRAFT.value,
    )
    hospital_name: Mapped[str | None] = mapped_column(String(255))
    diagnosis: Mapped[str | None] = mapped_column(Text)
    admission_date: Mapped[date | None]
    discharge_date: Mapped[date | None]
    claimed_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    claimed_currency_code: Mapped[str | None] = mapped_column(
        CHAR(3), ForeignKey("currencies.code", ondelete="RESTRICT")
    )
    insurer_claim_reference: Mapped[str | None] = mapped_column(String(150))

    person: Mapped[Person] = relationship(lazy="raise", back_populates="claims")
    policy_period: Mapped[PolicyPeriod | None] = relationship(
        lazy="raise", back_populates="claims"
    )
    claimed_currency: Mapped[Currency | None] = relationship(lazy="raise")
    settlements: Mapped[list[ClaimSettlement]] = relationship(
        lazy="raise", back_populates="claim", passive_deletes="all"
    )
    document_links: Mapped[list[ClaimDocument]] = relationship(
        lazy="raise", back_populates="claim", passive_deletes="all"
    )


class ClaimSettlement(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "claim_settlements"
    __table_args__ = (
        UniqueConstraint("claim_id", "id"),
        ForeignKeyConstraint(
            ["claim_id", "supersedes_settlement_id"],
            ["claim_settlements.claim_id", "claim_settlements.id"],
            ondelete="RESTRICT",
        ),
        text_length("settlement_reference", 150),
        integer_check(
            "settled_amount_minor", "settled_amount_minor >= 0", nullable=True
        ),
        CheckConstraint(
            "(settled_amount_minor IS NULL) = (settlement_currency_code IS NULL)",
            name="settlement_money_pair",
        ),
        CheckConstraint("id <> supersedes_settlement_id", name="no_self_supersession"),
        CheckConstraint(
            "source_type <> 'INSURER_DOCUMENT' OR source_revision_id IS NOT NULL",
            name="insurer_document_evidence",
        ),
    )

    claim_id: Mapped[UUID] = mapped_column(ForeignKey("claims.id", ondelete="RESTRICT"))
    settlement_reference: Mapped[str | None] = mapped_column(String(150))
    outcome: Mapped[SettlementOutcome] = mapped_column(
        enum_column(SettlementOutcome, "outcome")
    )
    settled_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    settlement_currency_code: Mapped[str | None] = mapped_column(
        CHAR(3), ForeignKey("currencies.code", ondelete="RESTRICT")
    )
    settlement_date: Mapped[date | None]
    source_type: Mapped[SourceType] = mapped_column(
        enum_column(SourceType, "source_type")
    )
    source_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="RESTRICT")
    )
    supersedes_settlement_id: Mapped[UUID | None]
    notes: Mapped[str | None] = mapped_column(Text)

    claim: Mapped[Claim] = relationship(lazy="raise", back_populates="settlements")
    settlement_currency: Mapped[Currency | None] = relationship(lazy="raise")
    source_revision: Mapped[DocumentRevision | None] = relationship(lazy="raise")
    supersedes: Mapped[ClaimSettlement | None] = relationship(
        lazy="raise",
        foreign_keys=lambda: [
            ClaimSettlement.claim_id,
            ClaimSettlement.supersedes_settlement_id,
        ],
        remote_side=lambda: [ClaimSettlement.claim_id, ClaimSettlement.id],
        viewonly=True,
    )
    coverage_transactions: Mapped[list[CoverageTransaction]] = relationship(
        lazy="raise", back_populates="claim_settlement", passive_deletes="all"
    )

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from claimiq.core.database import Base
from claimiq.domain.enums import (
    PolicyVersionStatus,
    PolicyVersionType,
    RelationshipToHolder,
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

if TYPE_CHECKING:
    from claimiq.models.claim import Claim
    from claimiq.models.coverage import CoveragePool, CoveragePoolVersion
    from claimiq.models.currency import Currency
    from claimiq.models.document import PolicyDocument
    from claimiq.models.person import Person


class Policy(UUIDPrimaryKey, UpdatedAt, Base):
    __tablename__ = "policies"
    __table_args__ = (
        text_length("insurer_name", 255, nonblank=True),
        text_length("policy_number", 150),
        text_length("product_name", 255),
        text_length("display_name", 255, nonblank=True),
        Index("ix_policies_policyholder_id", "policyholder_id"),
        Index("ix_policies_insurer_number", "insurer_name", "policy_number"),
    )

    policyholder_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("persons.id", ondelete="RESTRICT")
    )
    insurer_name: Mapped[str] = mapped_column(String(255))
    policy_number: Mapped[str | None] = mapped_column(String(150))
    product_name: Mapped[str | None] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(255))
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    policyholder: Mapped[Person | None] = relationship(
        lazy="raise", back_populates="policies"
    )
    periods: Mapped[list[PolicyPeriod]] = relationship(
        lazy="raise", back_populates="policy", passive_deletes="all"
    )


class PolicyPeriod(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "policy_periods"
    __table_args__ = (
        UniqueConstraint("policy_id", "period_number"),
        integer_check("period_number", "period_number > 0"),
        CheckConstraint("start_date < end_date_exclusive", name="valid_dates"),
        text_length("policy_number", 150),
        CheckConstraint(
            "length(jurisdiction_country_code) = 2 "
            "AND jurisdiction_country_code GLOB '[A-Z][A-Z]' "
            "AND instr(jurisdiction_country_code, char(0)) = 0",
            name="jurisdiction_country_format",
        ),
        CheckConstraint(
            "jurisdiction_subdivision IS NULL OR jurisdiction_country_code IS NOT NULL",
            name="subdivision_requires_country",
        ),
        text_length("jurisdiction_subdivision", 20, nonblank=True),
        Index("ix_policy_periods_policy_start", "policy_id", "start_date"),
    )

    policy_id: Mapped[UUID] = mapped_column(
        ForeignKey("policies.id", ondelete="RESTRICT")
    )
    period_number: Mapped[int]
    policy_number: Mapped[str | None] = mapped_column(String(150))
    start_date: Mapped[date]
    end_date_exclusive: Mapped[date]
    currency_code: Mapped[str] = mapped_column(
        CHAR(3), ForeignKey("currencies.code", ondelete="RESTRICT")
    )
    jurisdiction_country_code: Mapped[str | None] = mapped_column(CHAR(2))
    jurisdiction_subdivision: Mapped[str | None] = mapped_column(String(20))

    policy: Mapped[Policy] = relationship(lazy="raise", back_populates="periods")
    currency: Mapped[Currency] = relationship(lazy="raise")
    versions: Mapped[list[PolicyVersion]] = relationship(
        lazy="raise", back_populates="period", passive_deletes="all"
    )
    coverage_pools: Mapped[list[CoveragePool]] = relationship(
        lazy="raise", back_populates="period", passive_deletes="all"
    )
    claims: Mapped[list[Claim]] = relationship(
        lazy="raise", back_populates="policy_period", passive_deletes="all"
    )


class PolicyVersion(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "policy_versions"
    __table_args__ = (
        UniqueConstraint("policy_period_id", "version_number"),
        UniqueConstraint("policy_period_id", "id"),
        ForeignKeyConstraint(
            ["policy_period_id", "supersedes_version_id"],
            ["policy_versions.policy_period_id", "policy_versions.id"],
            ondelete="RESTRICT",
        ),
        integer_check("version_number", "version_number > 0"),
        CheckConstraint("id <> supersedes_version_id", name="no_self_supersession"),
        CheckConstraint(
            "(status = 'PUBLISHED' AND published_at IS NOT NULL) OR "
            "(status = 'DRAFT' AND published_at IS NULL)",
            name="publication_status",
        ),
        text_length("endorsement_reference", 150),
        Index(
            "ix_policy_versions_applicable",
            "policy_period_id",
            "status",
            "effective_from",
            "version_number",
        ),
    )

    policy_period_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_periods.id", ondelete="RESTRICT")
    )
    version_number: Mapped[int]
    effective_from: Mapped[date]
    version_type: Mapped[PolicyVersionType] = mapped_column(
        enum_column(PolicyVersionType, "version_type")
    )
    status: Mapped[PolicyVersionStatus] = mapped_column(
        enum_column(PolicyVersionStatus, "status")
    )
    endorsement_reference: Mapped[str | None] = mapped_column(String(150))
    supersedes_version_id: Mapped[UUID | None]
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    period: Mapped[PolicyPeriod] = relationship(lazy="raise", back_populates="versions")
    supersedes: Mapped[PolicyVersion | None] = relationship(
        lazy="raise",
        foreign_keys=lambda: [
            PolicyVersion.policy_period_id,
            PolicyVersion.supersedes_version_id,
        ],
        remote_side=lambda: [PolicyVersion.policy_period_id, PolicyVersion.id],
        viewonly=True,
    )
    members: Mapped[list[PolicyMember]] = relationship(
        lazy="raise", back_populates="policy_version", passive_deletes="all"
    )
    document_links: Mapped[list[PolicyDocument]] = relationship(
        lazy="raise", back_populates="policy_version", passive_deletes="all"
    )


class PolicyMember(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "policy_members"
    __table_args__ = (
        UniqueConstraint("policy_version_id", "person_id"),
        ForeignKeyConstraint(
            ["policy_version_id", "coverage_pool_version_id"],
            ["coverage_pool_versions.policy_version_id", "coverage_pool_versions.id"],
            ondelete="RESTRICT",
        ),
        text_length("membership_number", 150),
        Index("ix_policy_members_person_id", "person_id"),
    )

    policy_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("policy_versions.id", ondelete="RESTRICT")
    )
    person_id: Mapped[UUID] = mapped_column(
        ForeignKey("persons.id", ondelete="RESTRICT")
    )
    coverage_pool_version_id: Mapped[UUID | None]
    membership_number: Mapped[str | None] = mapped_column(String(150))
    relationship_to_holder: Mapped[RelationshipToHolder | None] = mapped_column(
        enum_column(RelationshipToHolder, "relationship_to_holder")
    )
    coverage_start_date: Mapped[date | None]

    policy_version: Mapped[PolicyVersion] = relationship(
        lazy="raise", back_populates="members"
    )
    person: Mapped[Person] = relationship(lazy="raise")
    coverage_pool_version: Mapped[CoveragePoolVersion | None] = relationship(
        lazy="raise", viewonly=True
    )

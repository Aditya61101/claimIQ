from datetime import date
from uuid import UUID

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from claimiq.domain.enums import PolicyVersionStatus
from claimiq.models import (
    CoveragePoolVersion,
    Policy,
    PolicyDocument,
    PolicyMember,
    PolicyPeriod,
    PolicyVersion,
)


class PolicyRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def member_policy_ids(person_id: UUID) -> Select[tuple[UUID]]:
        return (
            select(PolicyPeriod.policy_id)
            .join(PolicyVersion, PolicyVersion.policy_period_id == PolicyPeriod.id)
            .join(PolicyMember, PolicyMember.policy_version_id == PolicyVersion.id)
            .where(
                PolicyMember.person_id == person_id,
                PolicyVersion.status == PolicyVersionStatus.PUBLISHED,
            )
        )

    def search(
        self, *, query: str | None, person_id: UUID | None, limit: int, offset: int
    ) -> list[Policy]:
        statement = select(Policy)
        if query:
            period_number = select(PolicyPeriod.policy_id).where(
                PolicyPeriod.policy_number.icontains(query, autoescape=True)
            )
            statement = statement.where(
                or_(
                    Policy.display_name.icontains(query, autoescape=True),
                    Policy.insurer_name.icontains(query, autoescape=True),
                    Policy.policy_number.icontains(query, autoescape=True),
                    Policy.id.in_(period_number),
                )
            )
        if person_id is not None:
            statement = statement.where(
                or_(
                    Policy.policyholder_id == person_id,
                    Policy.id.in_(self.member_policy_ids(person_id)),
                )
            )
        return list(
            self.session.scalars(
                statement.order_by(func.lower(Policy.display_name), Policy.id)
                .limit(limit)
                .offset(offset)
            )
        )

    def overlaps(self, policy_id: UUID, start: date, end: date) -> bool:
        return (
            self.session.scalar(
                select(PolicyPeriod.id)
                .where(
                    PolicyPeriod.policy_id == policy_id,
                    PolicyPeriod.start_date < end,
                    PolicyPeriod.end_date_exclusive > start,
                )
                .limit(1)
            )
            is not None
        )

    def published(
        self, period_id: UUID, as_of: date | None = None, *, limit: int | None = None
    ) -> list[PolicyVersion]:
        statement = select(PolicyVersion).where(
            PolicyVersion.policy_period_id == period_id,
            PolicyVersion.status == PolicyVersionStatus.PUBLISHED,
        )
        if as_of is not None:
            statement = statement.where(PolicyVersion.effective_from <= as_of)
        return list(
            self.session.scalars(
                statement.order_by(
                    PolicyVersion.effective_from.desc(),
                    PolicyVersion.version_number.desc(),
                ).limit(limit)
            )
        )

    def snapshots(
        self, version_id: UUID
    ) -> tuple[list[PolicyMember], list[CoveragePoolVersion], list[PolicyDocument]]:
        members = list(
            self.session.scalars(
                select(PolicyMember)
                .where(PolicyMember.policy_version_id == version_id)
                .order_by(PolicyMember.person_id)
            )
        )
        entitlements = list(
            self.session.scalars(
                select(CoveragePoolVersion)
                .where(CoveragePoolVersion.policy_version_id == version_id)
                .order_by(CoveragePoolVersion.coverage_pool_id)
            )
        )
        documents = list(
            self.session.scalars(
                select(PolicyDocument)
                .where(PolicyDocument.policy_version_id == version_id)
                .order_by(PolicyDocument.document_id)
            )
        )
        return members, entitlements, documents

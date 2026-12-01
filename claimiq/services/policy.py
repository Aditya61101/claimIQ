from __future__ import annotations

from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from claimiq.domain.enums import (
    CoveragePoolType,
    PolicyVersionStatus,
    PolicyVersionType,
)
from claimiq.domain.money import Money
from claimiq.models import (
    CoveragePool,
    CoveragePoolVersion,
    Document,
    Person,
    Policy,
    PolicyDocument,
    PolicyMember,
    PolicyPeriod,
    PolicyVersion,
)
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.common import (
    ServiceContext,
    conflict,
    currency,
    insert,
    invalid,
    now,
    require,
)
from claimiq.services.contracts import (
    DEFAULT_PAGE,
    DocumentPin,
    EntitlementRecord,
    MemberInput,
    MemberRecord,
    Page,
    PeriodInput,
    PeriodRecord,
    PolicyAssociation,
    PolicyInput,
    PolicyRecord,
    PolicyRegistration,
    VersionRecord,
    VersionSnapshot,
)


def in_period(period: PolicyPeriod, day: date) -> bool:
    return period.start_date <= day < period.end_date_exclusive


def applicable(
    repository: PolicyRepository, period: PolicyPeriod, day: date
) -> PolicyVersion | None:
    if not in_period(period, day):
        return None
    return applicable_from_versions(repository.published(period.id, day), day)


def applicable_from_versions(
    published: list[PolicyVersion], day: date
) -> PolicyVersion | None:
    published = [v for v in published if v.effective_from <= day]
    if not published:
        return None
    best = published[0]
    same_day = {v.id: v for v in published if v.effective_from == best.effective_from}
    current = best
    visited: set[UUID] = set()
    while (previous_id := current.supersedes_version_id) in same_day:
        if current.version_type != PolicyVersionType.CORRECTION:
            raise conflict("The same-date version history is ambiguous.")
        visited.add(current.id)
        if previous_id in visited:
            raise conflict("The same-date version history contains a cycle.")
        current = same_day[previous_id]
    if set(same_day) != visited | {current.id}:
        raise conflict("The same-date version history is ambiguous.")
    return best


def editable_policy(session: Session, policy_id: UUID) -> Policy:
    policy = require(session, Policy, policy_id)
    if policy.archived_at is not None:
        raise conflict("An archived policy cannot be changed.")
    return policy


def draft_version(
    session: Session, version_id: UUID
) -> tuple[PolicyVersion, PolicyPeriod]:
    version = require(session, PolicyVersion, version_id)
    if version.status != PolicyVersionStatus.DRAFT:
        raise conflict("A published policy snapshot cannot be changed.")
    period = require(session, PolicyPeriod, version.policy_period_id)
    editable_policy(session, period.policy_id)
    return version, period


def covered_member(
    session: Session, version_id: UUID, person_id: UUID, day: date
) -> PolicyMember | None:
    row = session.scalar(
        select(PolicyMember).where(
            PolicyMember.policy_version_id == version_id,
            PolicyMember.person_id == person_id,
        )
    )
    if row is None or (
        row.coverage_start_date is not None and row.coverage_start_date > day
    ):
        return None
    return row


class PolicyService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    @staticmethod
    def _create_period(
        session: Session,
        policy: Policy,
        data: PeriodInput,
    ) -> tuple[PolicyPeriod, PolicyVersion]:
        currency(session, data.currency_code)
        if PolicyRepository(session).overlaps(
            policy.id, data.start_date, data.end_date_exclusive
        ):
            raise conflict("Policy periods cannot overlap.")
        latest_number = (
            session.scalar(
                select(func.max(PolicyPeriod.period_number)).where(
                    PolicyPeriod.policy_id == policy.id
                )
            )
            or 0
        )
        period = insert(
            session,
            PolicyPeriod(
                policy_id=policy.id,
                period_number=latest_number + 1,
                **data.model_dump(),
            ),
        )
        version = insert(
            session,
            PolicyVersion(
                policy_period_id=period.id,
                version_number=1,
                effective_from=period.start_date,
                version_type=PolicyVersionType.INITIAL,
                status=PolicyVersionStatus.DRAFT,
            ),
        )
        return period, version

    @staticmethod
    def _registration(
        policy: Policy, period: PolicyPeriod, version: PolicyVersion
    ) -> PolicyRegistration:
        return PolicyRegistration(
            policy=PolicyRecord.model_validate(policy),
            period=PeriodRecord.model_validate(period),
            version=VersionRecord.model_validate(version),
        )

    def register(self, data: PolicyInput) -> PolicyRegistration:
        with self._context.operation(write=True) as session:
            if data.policyholder_id is not None:
                require(session, Person, data.policyholder_id)
            policy = insert(session, Policy(**data.model_dump(exclude={"period"})))
            period, version = self._create_period(session, policy, data.period)
            return self._registration(policy, period, version)

    def get(self, policy_id: UUID) -> PolicyRecord:
        with self._context.operation() as session:
            return PolicyRecord.model_validate(require(session, Policy, policy_id))

    def list(
        self, *, query: str | None = None, page: Page = DEFAULT_PAGE
    ) -> list[PolicyRecord]:
        with self._context.operation() as session:
            rows = PolicyRepository(session).search(
                query=query, person_id=None, limit=page.limit, offset=page.offset
            )
            return [PolicyRecord.model_validate(row) for row in rows]

    def for_person(
        self, person_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[PolicyAssociation]:
        with self._context.operation() as session:
            require(session, Person, person_id)
            repo = PolicyRepository(session)
            rows = repo.search(
                query=None, person_id=person_id, limit=page.limit, offset=page.offset
            )
            insured = set(
                session.scalars(
                    repo.member_policy_ids(person_id).where(
                        PolicyPeriod.policy_id.in_([row.id for row in rows])
                    )
                )
            )
            return [
                PolicyAssociation(
                    policy=PolicyRecord.model_validate(row),
                    is_policyholder=row.policyholder_id == person_id,
                    is_insured_member=row.id in insured,
                )
                for row in rows
            ]

    def renew(self, policy_id: UUID, data: PeriodInput) -> PolicyRegistration:
        with self._context.operation(write=True) as session:
            policy = editable_policy(session, policy_id)
            period, version = self._create_period(session, policy, data)
            return self._registration(policy, period, version)

    def periods(
        self, policy_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[PeriodRecord]:
        with self._context.operation() as session:
            require(session, Policy, policy_id)
            rows = session.scalars(
                select(PolicyPeriod)
                .where(PolicyPeriod.policy_id == policy_id)
                .order_by(PolicyPeriod.start_date, PolicyPeriod.id)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [PeriodRecord.model_validate(row) for row in rows]

    @staticmethod
    def _validate_successor(
        repository: PolicyRepository,
        period: PolicyPeriod,
        predecessor: PolicyVersion,
        kind: PolicyVersionType,
        effective_from: date,
    ) -> None:
        if not in_period(period, effective_from):
            raise invalid("Version date must fall within its coverage period.")
        resolved = applicable(repository, period, effective_from)
        if resolved is None or resolved.id != predecessor.id:
            raise conflict(
                "Select the published version applicable on the effective date."
            )
        if kind == PolicyVersionType.CORRECTION:
            if effective_from != predecessor.effective_from:
                raise invalid(
                    "A correction must keep its predecessor's effective date."
                )
        elif kind == PolicyVersionType.ENDORSEMENT:
            latest = repository.published(period.id)[0]
            if effective_from <= latest.effective_from:
                raise invalid(
                    "An endorsement must follow the latest published effective date."
                )
        else:
            raise invalid("A successor must be an endorsement or correction.")

    def create_version(
        self,
        period_id: UUID,
        predecessor_id: UUID,
        kind: PolicyVersionType,
        effective_from: date,
        *,
        endorsement_reference: str | None = None,
    ) -> VersionRecord:
        with self._context.operation(write=True) as session:
            period = require(session, PolicyPeriod, period_id)
            editable_policy(session, period.policy_id)
            repo = PolicyRepository(session)
            predecessor = require(session, PolicyVersion, predecessor_id)
            self._validate_successor(repo, period, predecessor, kind, effective_from)
            latest_number = (
                session.scalar(
                    select(func.max(PolicyVersion.version_number)).where(
                        PolicyVersion.policy_period_id == period.id
                    )
                )
                or 0
            )
            version = insert(
                session,
                PolicyVersion(
                    policy_period_id=period.id,
                    version_number=latest_number + 1,
                    version_type=kind,
                    status=PolicyVersionStatus.DRAFT,
                    effective_from=effective_from,
                    supersedes_version_id=predecessor.id,
                    endorsement_reference=endorsement_reference,
                ),
            )
            members, entitlements, documents = repo.snapshots(predecessor.id)
            replacements = {row.id: uuid4() for row in entitlements}
            session.add_all(
                [
                    CoveragePoolVersion(
                        id=replacements[row.id],
                        policy_period_id=period.id,
                        coverage_pool_id=row.coverage_pool_id,
                        policy_version_id=version.id,
                        base_sum_insured_minor=row.base_sum_insured_minor,
                    )
                    for row in entitlements
                ]
            )
            session.flush()
            session.add_all(
                [
                    PolicyMember(
                        policy_version_id=version.id,
                        person_id=row.person_id,
                        coverage_pool_version_id=replacements.get(
                            row.coverage_pool_version_id
                        ),
                        membership_number=row.membership_number,
                        relationship_to_holder=row.relationship_to_holder,
                        coverage_start_date=row.coverage_start_date,
                    )
                    for row in members
                ]
                + [
                    PolicyDocument(
                        policy_version_id=version.id,
                        document_id=row.document_id,
                        document_revision_id=row.document_revision_id,
                    )
                    for row in documents
                ]
            )
            return VersionRecord.model_validate(version)

    def set_entitlement(
        self,
        version_id: UUID,
        pool_id: UUID,
        amount: Money | None,
    ) -> EntitlementRecord:
        with self._context.operation(write=True) as session:
            version, period = draft_version(session, version_id)
            pool = require(session, CoveragePool, pool_id)
            if pool.policy_period_id != period.id:
                raise invalid("The pool belongs to another period.")
            if amount is not None:
                currency(session, period.currency_code)
                if (
                    amount.currency_code != period.currency_code
                    or amount.amount_minor < 0
                ):
                    raise invalid(
                        "Entitlement must be nonnegative and in the period currency."
                    )
            row = session.scalar(
                select(CoveragePoolVersion).where(
                    CoveragePoolVersion.policy_version_id == version.id,
                    CoveragePoolVersion.coverage_pool_id == pool_id,
                )
            )
            if row is None:
                row = insert(
                    session,
                    CoveragePoolVersion(
                        policy_period_id=period.id,
                        coverage_pool_id=pool_id,
                        policy_version_id=version.id,
                    ),
                )
            row.base_sum_insured_minor = (
                amount.amount_minor if amount is not None else None
            )
            session.flush()
            return EntitlementRecord.model_validate(row)

    def set_member(self, version_id: UUID, data: MemberInput) -> MemberRecord:
        with self._context.operation(write=True) as session:
            version, period = draft_version(session, version_id)
            require(session, Person, data.person_id)
            pool = require(session, CoveragePool, data.coverage_pool_id)
            if pool.policy_period_id != period.id or (
                pool.pool_type == CoveragePoolType.INDIVIDUAL
                and pool.person_id != data.person_id
            ):
                raise invalid(
                    "The pool does not cover this member in the selected period."
                )
            if data.coverage_start_date and not in_period(
                period, data.coverage_start_date
            ):
                raise invalid("Member coverage start must fall within the period.")
            entitlement = session.scalar(
                select(CoveragePoolVersion).where(
                    CoveragePoolVersion.policy_version_id == version.id,
                    CoveragePoolVersion.coverage_pool_id == pool.id,
                )
            )
            if entitlement is None:
                raise invalid(
                    "Create a pool entitlement entry before assigning members."
                )
            member = session.scalar(
                select(PolicyMember).where(
                    PolicyMember.policy_version_id == version.id,
                    PolicyMember.person_id == data.person_id,
                )
            )
            if member is None:
                member = PolicyMember(
                    policy_version_id=version.id, person_id=data.person_id
                )
                session.add(member)
            member.coverage_pool_version_id = entitlement.id
            member.membership_number = data.membership_number
            member.relationship_to_holder = data.relationship_to_holder
            member.coverage_start_date = data.coverage_start_date
            session.flush()
            return MemberRecord.model_validate(member)

    def remove_member(self, version_id: UUID, person_id: UUID) -> None:
        with self._context.operation(write=True) as session:
            draft_version(session, version_id)
            member = session.scalar(
                select(PolicyMember).where(
                    PolicyMember.policy_version_id == version_id,
                    PolicyMember.person_id == person_id,
                )
            )
            if member is not None:
                session.delete(member)

    def remove_entitlement(self, version_id: UUID, pool_id: UUID) -> None:
        with self._context.operation(write=True) as session:
            draft_version(session, version_id)
            entitlement = session.scalar(
                select(CoveragePoolVersion).where(
                    CoveragePoolVersion.policy_version_id == version_id,
                    CoveragePoolVersion.coverage_pool_id == pool_id,
                )
            )
            if entitlement is not None:
                if (
                    session.scalar(
                        select(PolicyMember.id)
                        .where(PolicyMember.coverage_pool_version_id == entitlement.id)
                        .limit(1)
                    )
                    is not None
                ):
                    raise conflict(
                        "Remove the member assignment before deleting its entitlement."
                    )
                session.delete(entitlement)

    def publish(self, version_id: UUID) -> VersionRecord:
        with self._context.operation(write=True) as session:
            version, period = draft_version(session, version_id)
            currency(session, period.currency_code)
            repo = PolicyRepository(session)
            if version.version_type == PolicyVersionType.INITIAL:
                if (
                    version.version_number != 1
                    or repo.published(period.id)
                    or version.effective_from != period.start_date
                    or version.supersedes_version_id
                ):
                    raise conflict(
                        "The initial version must be first and start with the period."
                    )
            else:
                if version.supersedes_version_id is None:
                    raise invalid("A successor requires a published predecessor.")
                predecessor = require(
                    session, PolicyVersion, version.supersedes_version_id
                )
                if predecessor.version_number >= version.version_number:
                    raise conflict("A successor must follow its predecessor.")
                self._validate_successor(
                    repo,
                    period,
                    predecessor,
                    version.version_type,
                    version.effective_from,
                )

            members, entitlements, _ = repo.snapshots(version.id)
            if (
                session.scalar(
                    select(Document.id)
                    .join(PolicyDocument, PolicyDocument.document_id == Document.id)
                    .where(
                        PolicyDocument.policy_version_id == version.id,
                        Document.archived_at.is_not(None),
                    )
                    .limit(1)
                )
                is not None
            ):
                raise conflict("A policy version cannot publish an archived document.")
            by_entitlement = {value.id: value for value in entitlements}
            pools = {
                pool.id: pool
                for pool in session.scalars(
                    select(CoveragePool).where(
                        CoveragePool.id.in_(
                            [value.coverage_pool_id for value in entitlements]
                        )
                    )
                )
            }
            if not members or {row.coverage_pool_version_id for row in members} != set(
                by_entitlement
            ):
                raise invalid(
                    "Publication requires complete member and entitlement assignments."
                )
            for member in members:
                assigned = pools[
                    by_entitlement[member.coverage_pool_version_id].coverage_pool_id
                ]
                if (
                    assigned.pool_type == CoveragePoolType.INDIVIDUAL
                    and assigned.person_id != member.person_id
                ):
                    raise invalid(
                        "An individual coverage pool belongs to a different member."
                    )
                if member.coverage_start_date and not in_period(
                    period, member.coverage_start_date
                ):
                    raise invalid("Member coverage start must fall within the period.")
            version.status = PolicyVersionStatus.PUBLISHED
            version.published_at = now()
            session.flush()
            return VersionRecord.model_validate(version)

    def resolve(self, policy_id: UUID, as_of: date) -> VersionRecord | None:
        with self._context.operation() as session:
            require(session, Policy, policy_id)
            periods = list(
                session.scalars(
                    select(PolicyPeriod)
                    .where(
                        PolicyPeriod.policy_id == policy_id,
                        PolicyPeriod.start_date <= as_of,
                        PolicyPeriod.end_date_exclusive > as_of,
                    )
                    .limit(2)
                )
            )
            if len(periods) > 1:
                raise conflict("The date matches overlapping policy periods.")
            matched = (
                applicable(PolicyRepository(session), periods[0], as_of)
                if periods
                else None
            )
            return VersionRecord.model_validate(matched) if matched else None

    def version(self, version_id: UUID) -> VersionSnapshot:
        with self._context.operation() as session:
            version = require(session, PolicyVersion, version_id)
            members, entitlements, documents = PolicyRepository(session).snapshots(
                version.id
            )
            return VersionSnapshot(
                version=VersionRecord.model_validate(version),
                members=tuple(MemberRecord.model_validate(row) for row in members),
                entitlements=tuple(
                    EntitlementRecord.model_validate(row) for row in entitlements
                ),
                documents=tuple(DocumentPin.model_validate(row) for row in documents),
            )

    def versions(
        self, period_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[VersionRecord]:
        with self._context.operation() as session:
            require(session, PolicyPeriod, period_id)
            rows = session.scalars(
                select(PolicyVersion)
                .where(PolicyVersion.policy_period_id == period_id)
                .order_by(PolicyVersion.version_number.desc())
                .limit(page.limit)
                .offset(page.offset)
            )
            return [VersionRecord.model_validate(row) for row in rows]

    def archive(self, policy_id: UUID) -> PolicyRecord:
        with self._context.operation(write=True) as session:
            policy = editable_policy(session, policy_id)
            policy.archived_at = now()
            session.flush()
            return PolicyRecord.model_validate(policy)

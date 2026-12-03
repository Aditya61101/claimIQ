from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from claimiq.domain.enums import ClaimStatus, ClaimType
from claimiq.models import (
    Claim,
    ClaimDocument,
    ClaimSettlement,
    CoveragePoolVersion,
    CoverageTransaction,
    DocumentRevision,
    Person,
    PolicyMember,
    PolicyPeriod,
)
from claimiq.repositories.claim import ClaimRepository
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.common import (
    ServiceContext,
    conflict,
    currency,
    insert,
    invalid,
    require,
)
from claimiq.services.contracts import (
    DEFAULT_PAGE,
    ClaimFacts,
    ClaimInput,
    ClaimRecord,
    Page,
)
from claimiq.services.policy import applicable_from_versions, covered_member, in_period


def editable_claim(session: Session, claim_id: UUID) -> Claim:
    claim = require(session, Claim, claim_id)
    if claim.status not in {ClaimStatus.DRAFT, ClaimStatus.ACTIVE}:
        raise conflict("An archived or cancelled claim cannot be changed.")
    return claim


def _facts(session: Session, claim: Claim, *, check_active_currency: bool) -> None:
    admission, discharge = claim.admission_date, claim.discharge_date
    if admission is not None and discharge is not None and discharge < admission:
        raise invalid("Discharge cannot precede admission.")
    code = claim.claimed_currency_code
    if (claim.claimed_amount_minor is None) != (code is None):
        raise invalid("An amount and currency must be supplied together.")
    if code is not None:
        currency(session, code, active=check_active_currency)


def _record(claim: Claim, period: PolicyPeriod | None) -> ClaimRecord:
    crosses = period is not None and any(
        day is not None and not in_period(period, day)
        for day in (claim.admission_date, claim.discharge_date)
    )
    return ClaimRecord.model_validate(claim).model_copy(
        update={"requires_period_review": crosses}
    )


def _compatible_period(
    session: Session,
    claim: Claim,
    period: PolicyPeriod,
) -> None:
    admission = claim.admission_date
    if admission is None:
        return
    if not in_period(period, admission):
        raise invalid("Admission must fall within the selected policy period.")
    published = PolicyRepository(session).published(period.id, admission)
    first = applicable_from_versions(published, admission)
    if first and covered_member(session, first.id, claim.person_id, admission) is None:
        raise invalid("The person is not an insured member at admission.")


def stay_memberships(
    session: Session, claim: Claim, period: PolicyPeriod
) -> list[PolicyMember]:
    admission, discharge = claim.admission_date, claim.discharge_date
    if admission is None or discharge is None or not in_period(period, admission):
        raise invalid(
            "The stay requires admission and discharge dates in its selected period."
        )
    if not in_period(period, discharge):
        raise invalid("A hospitalization spanning periods requires further review.")
    published = PolicyRepository(session).published(period.id, discharge)

    dates = {
        admission,
        *(
            row.effective_from
            for row in published
            if admission < row.effective_from <= discharge
        ),
    }
    versions = {}
    for day in sorted(dates):
        version = applicable_from_versions(published, day)
        if version is None:
            raise invalid(
                "No published policy version covers part of the hospitalization."
            )
        versions[day] = version.id
    memberships = {
        row.policy_version_id: row
        for row in session.scalars(
            select(PolicyMember).where(
                PolicyMember.policy_version_id.in_(versions.values()),
                PolicyMember.person_id == claim.person_id,
            )
        )
    }
    result = []
    for day, version_id in versions.items():
        member = memberships.get(version_id)
        if (
            member is None
            or member.coverage_pool_version_id is None
            or (
                member.coverage_start_date is not None
                and member.coverage_start_date > day
            )
        ):
            raise invalid("Policy membership is incomplete for the hospitalization.")
        result.append(member)
    return result


def _require_activation(
    session: Session, claim: Claim, period: PolicyPeriod | None
) -> None:
    if (
        period is None
        or not claim.hospital_name
        or claim.admission_date is None
        or claim.discharge_date is None
    ):
        raise invalid(
            "Activation requires a period, hospital, and both hospitalization dates."
        )
    stay_memberships(session, claim, period)


def stay_pool_ids(session: Session, claim: Claim, period: PolicyPeriod) -> set[UUID]:
    ids = {
        member.coverage_pool_version_id
        for member in stay_memberships(session, claim, period)
    }
    return set(
        session.scalars(
            select(CoveragePoolVersion.coverage_pool_id).where(
                CoveragePoolVersion.id.in_(ids)
            )
        )
    )


def _preserve_financial_links(
    session: Session, claim: Claim, period: PolicyPeriod | None
) -> None:
    if (
        claim.admission_date is not None
        and session.scalar(
            select(ClaimSettlement.id)
            .where(
                ClaimSettlement.claim_id == claim.id,
                ClaimSettlement.settlement_date < claim.admission_date,
            )
            .limit(1)
        )
        is not None
    ):
        raise conflict("Admission cannot move past a recorded settlement date.")
    movements = session.execute(
        select(CoverageTransaction.coverage_pool_id, CoverageTransaction.effective_date)
        .outerjoin(
            ClaimSettlement,
            ClaimSettlement.id == CoverageTransaction.claim_settlement_id,
        )
        .outerjoin(
            DocumentRevision,
            DocumentRevision.id == CoverageTransaction.source_revision_id,
        )
        .outerjoin(
            ClaimDocument, ClaimDocument.document_id == DocumentRevision.document_id
        )
        .where(
            or_(
                ClaimSettlement.claim_id == claim.id, ClaimDocument.claim_id == claim.id
            )
        )
    ).all()
    if not movements:
        return
    if period is None or claim.admission_date is None or claim.discharge_date is None:
        raise conflict("Linked coverage movements require a complete associated stay.")
    if any(day < claim.admission_date for _, day in movements):
        raise conflict("Admission cannot move past a linked coverage movement.")
    linked_pools = {pool_id for pool_id, _ in movements}
    if len(linked_pools) != 1 or stay_pool_ids(session, claim, period) != linked_pools:
        raise conflict("The stay cannot change the pool of a linked coverage movement.")


class ClaimService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def create(self, data: ClaimInput) -> ClaimRecord:
        with self._context.operation(write=True) as session:
            require(session, Person, data.person_id)
            facts = data.model_dump(exclude={"claim_reference"})
            claim = Claim(
                **facts,
                claim_reference=data.claim_reference or f"CLM-{uuid4().hex}",
                claim_type=ClaimType.HOSPITALIZATION,
                status=ClaimStatus.DRAFT,
            )
            _facts(session, claim, check_active_currency=True)
            return _record(insert(session, claim), None)

    def get(self, claim_id: UUID) -> ClaimRecord:
        with self._context.operation() as session:
            claim = require(session, Claim, claim_id)
            period = (
                session.get(PolicyPeriod, claim.policy_period_id)
                if claim.policy_period_id
                else None
            )
            return _record(claim, period)

    def list(
        self,
        *,
        query: str | None = None,
        person_id: UUID | None = None,
        policy_id: UUID | None = None,
        page: Page = DEFAULT_PAGE,
    ) -> list[ClaimRecord]:
        with self._context.operation() as session:
            rows = ClaimRepository(session).search(
                query=query,
                person_id=person_id,
                policy_id=policy_id,
                limit=page.limit,
                offset=page.offset,
            )
            ids = {
                row.policy_period_id for row in rows if row.policy_period_id is not None
            }
            periods = {
                period.id: period
                for period in session.scalars(
                    select(PolicyPeriod).where(PolicyPeriod.id.in_(ids))
                )
            }
            return [_record(row, periods.get(row.policy_period_id)) for row in rows]

    def update(self, claim_id: UUID, facts: ClaimFacts) -> ClaimRecord:
        with self._context.operation(write=True) as session:
            claim = editable_claim(session, claim_id)
            changes = facts.model_dump(exclude_unset=True)
            dates_changed = any(
                field in changes and changes[field] != getattr(claim, field)
                for field in ("admission_date", "discharge_date")
            )
            money_changed = any(
                field in changes and changes[field] != getattr(claim, field)
                for field in ("claimed_amount_minor", "claimed_currency_code")
            )
            for field, value in changes.items():
                setattr(claim, field, value)
            _facts(session, claim, check_active_currency=money_changed)
            period = (
                session.get(PolicyPeriod, claim.policy_period_id)
                if claim.policy_period_id
                else None
            )
            if claim.status == ClaimStatus.ACTIVE:
                _require_activation(session, claim, period)
            elif period is not None:
                _compatible_period(session, claim, period)
            if dates_changed:
                _preserve_financial_links(session, claim, period)
            session.flush()
            return _record(claim, period)

    def associate(self, claim_id: UUID, period_id: UUID | None) -> ClaimRecord:
        with self._context.operation(write=True) as session:
            claim = editable_claim(session, claim_id)
            if claim.status != ClaimStatus.DRAFT:
                raise conflict(
                    "Only a draft claim can change its selected policy period."
                )
            period = require(session, PolicyPeriod, period_id) if period_id else None
            if period is not None:
                _compatible_period(session, claim, period)
            if period_id != claim.policy_period_id:
                _preserve_financial_links(session, claim, period)
            claim.policy_period_id = period_id
            session.flush()
            return _record(claim, period)

    def activate(self, claim_id: UUID) -> ClaimRecord:
        with self._context.operation(write=True) as session:
            claim = editable_claim(session, claim_id)
            if claim.status != ClaimStatus.DRAFT:
                raise conflict("Only a draft claim can be activated.")
            period = (
                session.get(PolicyPeriod, claim.policy_period_id)
                if claim.policy_period_id
                else None
            )
            _facts(session, claim, check_active_currency=False)
            _require_activation(session, claim, period)
            claim.status = ClaimStatus.ACTIVE
            session.flush()
            return _record(claim, period)

    def _terminate(self, claim_id: UUID, status: ClaimStatus) -> ClaimRecord:
        with self._context.operation(write=True) as session:
            claim = editable_claim(session, claim_id)
            claim.status = status
            session.flush()
            period = (
                session.get(PolicyPeriod, claim.policy_period_id)
                if claim.policy_period_id
                else None
            )
            return _record(claim, period)

    def archive(self, claim_id: UUID) -> ClaimRecord:
        return self._terminate(claim_id, ClaimStatus.ARCHIVED)

    def cancel(self, claim_id: UUID) -> ClaimRecord:
        return self._terminate(claim_id, ClaimStatus.CANCELLED)

from bisect import bisect_left
from datetime import date
from itertools import accumulate
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from claimiq.domain.money import MAX_MINOR_AMOUNT, MIN_MINOR_AMOUNT
from claimiq.evaluation.contracts import (
    ApplicableFacts,
    ClaimFacts,
    CoverageFacts,
    DocumentFacts,
    ManagedSnapshot,
    MoneyValue,
    PeriodFacts,
    QuickSnapshot,
    StartManaged,
    StartQuick,
)
from claimiq.evaluation.coverage_history import freeze_history_provenance
from claimiq.models import (
    Claim,
    ClaimDocument,
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
    DocumentRevision,
    PolicyDocument,
    PolicyMember,
    PolicyPeriod,
)
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.common import DomainError, currency, invalid, require
from claimiq.services.policy import applicable_from_versions, in_period


def _claim_documents(session: Session, claim: Claim) -> tuple[DocumentFacts, ...]:
    latest = (
        select(
            DocumentRevision.document_id,
            func.max(DocumentRevision.revision_number).label("number"),
        )
        .join(ClaimDocument, ClaimDocument.document_id == DocumentRevision.document_id)
        .where(ClaimDocument.claim_id == claim.id)
        .group_by(DocumentRevision.document_id)
        .subquery()
    )
    rows = session.scalars(
        select(DocumentRevision)
        .join(
            latest,
            (latest.c.document_id == DocumentRevision.document_id)
            & (latest.c.number == DocumentRevision.revision_number),
        )
        .order_by(DocumentRevision.document_id)
        .limit(129)
    )
    return tuple(
        DocumentFacts(
            document_id=row.document_id, revision_id=row.id, sha256=row.sha256
        )
        for row in rows
    )


def _policy_documents(session: Session, version_ids: set) -> tuple[DocumentFacts, ...]:
    rows = session.execute(
        select(PolicyDocument.policy_version_id, DocumentRevision)
        .join(
            DocumentRevision, PolicyDocument.document_revision_id == DocumentRevision.id
        )
        .where(PolicyDocument.policy_version_id.in_(version_ids))
        .order_by(PolicyDocument.policy_version_id, DocumentRevision.document_id)
        .limit(129)
    )
    return tuple(
        DocumentFacts(
            document_id=revision.document_id,
            revision_id=revision.id,
            sha256=revision.sha256,
            policy_version_id=version_id,
        )
        for version_id, revision in rows
    )


def _movement_totals(
    session: Session, pools: set[UUID], days: tuple[date, ...]
) -> dict[UUID, dict[date, int]]:
    """Bucket streamed movements once, retaining exact Python integer totals."""
    if not pools or not days:
        return {}
    buckets = {pool: [0] * len(days) for pool in pools}
    for pool_id, day, amount in session.execute(
        select(
            CoverageTransaction.coverage_pool_id,
            CoverageTransaction.effective_date,
            CoverageTransaction.amount_minor,
        )
        .where(
            CoverageTransaction.coverage_pool_id.in_(pools),
            CoverageTransaction.effective_date <= days[-1],
        )
        .execution_options(yield_per=256)
    ):
        buckets[pool_id][bisect_left(days, day)] += amount
    return {
        pool: dict(zip(days, accumulate(amounts), strict=True))
        for pool, amounts in buckets.items()
    }


def _applicability(
    session: Session, claim: Claim, period: PolicyPeriod, flags: set[str]
):
    admission, discharge = claim.admission_date, claim.discharge_date
    if admission is None or discharge is None:
        flags.add("hospitalization_dates_incomplete")
        return ()
    if not in_period(period, admission) or not in_period(period, discharge):
        flags.add("hospitalization_crosses_selected_period")
        return ()
    history = PolicyRepository(session).published(period.id, discharge)
    dates = {
        admission,
        discharge,
        *(
            row.effective_from
            for row in history
            if admission < row.effective_from <= discharge
        ),
    }
    if len(dates) > 64:
        raise invalid("The hospitalization spans too many policy snapshot boundaries.")
    resolved = {}
    for day in sorted(dates):
        try:
            version = applicable_from_versions(history, day)
        except DomainError:
            flags.add("ambiguous_policy_applicability")
            return ()
        if version is None:
            flags.add("published_version_missing")
        else:
            resolved[day] = version.id
    assignments = {
        member.policy_version_id: (member, entitlement, pool)
        for member, entitlement, pool in session.execute(
            select(PolicyMember, CoveragePoolVersion, CoveragePool)
            .outerjoin(
                CoveragePoolVersion,
                CoveragePoolVersion.id == PolicyMember.coverage_pool_version_id,
            )
            .outerjoin(
                CoveragePool, CoveragePool.id == CoveragePoolVersion.coverage_pool_id
            )
            .where(
                PolicyMember.person_id == claim.person_id,
                PolicyMember.policy_version_id.in_(set(resolved.values())),
            )
        )
    }
    pools = {pool.id for _, _, pool in assignments.values() if pool is not None}
    provenance = freeze_history_provenance(
        session,
        {pool.id: (pool, period) for _, _, pool in assignments.values() if pool},
    )
    movements = _movement_totals(session, pools, tuple(sorted(resolved)))
    result = []
    for day, version_id in resolved.items():
        member, entitlement, pool = assignments.get(version_id, (None, None, None))
        covered = member is not None and (
            member.coverage_start_date is None or member.coverage_start_date <= day
        )
        coverage = None
        if (
            covered
            and pool is not None
            and entitlement is not None
            and (pool.person_id is None or pool.person_id == claim.person_id)
        ):
            total = movements[pool.id][day]
            if MIN_MINOR_AMOUNT <= total <= MAX_MINOR_AMOUNT:
                complete = (
                    pool.history_status == "COMPLETE"
                    and pool.history_as_of_date is not None
                    and pool.history_as_of_date >= day
                    and provenance[pool.id].kind == "USER_ATTESTED"
                )
                coverage = CoverageFacts(
                    pool_id=pool.id,
                    base_minor=entitlement.base_sum_insured_minor,
                    movements_minor=total,
                    history_status=pool.history_status,
                    history_as_of=pool.history_as_of_date,
                    complete_through_business_date=complete,
                    history_provenance=provenance[pool.id],
                )
                if not complete:
                    flags.add("coverage_history_incomplete")
                if entitlement.base_sum_insured_minor is None:
                    flags.add("base_entitlement_unknown")
            else:
                flags.add("coverage_movement_sum_out_of_range")
        else:
            flags.add("membership_or_pool_unresolved")
        result.append(
            ApplicableFacts(
                business_date=day,
                policy_version_id=version_id,
                member_id=member.id if covered else None,
                coverage_start_date=member.coverage_start_date if covered else None,
                pool_version_id=entitlement.id
                if covered and entitlement is not None
                else None,
                coverage=coverage,
            )
        )
    return tuple(result)


def build_snapshot(
    session: Session,
    request: StartQuick | StartManaged,
) -> QuickSnapshot | ManagedSnapshot:
    if isinstance(request, StartQuick):
        spec = currency(session, request.currency_code)
        return QuickSnapshot(**request.model_dump(), currency_precision=spec.minor_unit)
    claim = require(session, Claim, request.claim_id)
    flags = {"document_interpretation_unavailable"}
    period_facts = None
    applicability = ()
    if claim.policy_period_id is None:
        flags.add("selected_period_missing")
    else:
        period = require(session, PolicyPeriod, claim.policy_period_id)
        spec = currency(session, period.currency_code, active=False)
        period_facts = PeriodFacts(
            id=period.id,
            policy_id=period.policy_id,
            start_date=period.start_date,
            end_date_exclusive=period.end_date_exclusive,
            currency_code=spec.code,
            currency_precision=spec.minor_unit,
        )
        applicability = _applicability(session, claim, period, flags)
    amount, precision = None, None
    if (
        claim.claimed_amount_minor is not None
        and claim.claimed_currency_code is not None
    ):
        spec = currency(session, claim.claimed_currency_code, active=False)
        amount = MoneyValue(
            amount_minor=claim.claimed_amount_minor, currency_code=spec.code
        )
        precision = spec.minor_unit
        if period_facts and spec.code != period_facts.currency_code:
            flags.add("claim_and_policy_currency_mismatch")
    if claim.diagnosis and len(claim.diagnosis) > 2000:
        flags.add("claim_text_truncated")
    return ManagedSnapshot(
        claim_id=claim.id,
        claim=ClaimFacts(
            claim_id=claim.id,
            person_id=claim.person_id,
            claim_reference=claim.claim_reference,
            claim_type=claim.claim_type,
            status=claim.status,
            admission_date=claim.admission_date,
            discharge_date=claim.discharge_date,
            hospital_name=claim.hospital_name,
            diagnosis=claim.diagnosis[:2000] if claim.diagnosis else None,
            claimed_amount=amount,
            claimed_currency_precision=precision,
        ),
        period=period_facts,
        applicability=applicability,
        policy_documents=_policy_documents(
            session, {row.policy_version_id for row in applicability}
        ),
        claim_documents=_claim_documents(session, claim),
        unresolved=tuple(sorted(flags)),
    )

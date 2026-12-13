"""Frozen calendar, manifest, membership and coverage-accounting decisions."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from claimiq.domain.enums import CoverageHistoryStatus, CoverageTransactionType
from claimiq.domain.money import Money
from claimiq.evaluation.contracts import Contract, MoneyValue
from claimiq.extraction.structured import CalendarDate
from claimiq.policy_intelligence.retrieval_contracts import PublishedScope
from claimiq.services.common import DomainError
from claimiq.services.policy import applicable_from_versions

from .contracts import (
    EvidenceRefs,
    Issue,
    Key,
    PeriodInput,
    PolicyVersionInput,
    ReconciledClaimV1,
    ReimbursementInputsV1,
    stable_id,
)


class CalendarWindow(Contract):
    from_date: CalendarDate
    through_date: CalendarDate
    period_id: UUID | None
    version_id: UUID | None
    membership: Literal["RECORDED", "NOT_STARTED", "MISSING", "OUTSIDE_PERIOD"]
    issues: tuple[Issue, ...] = ()


class AccountingSelection(Contract):
    cutoff: CalendarDate
    version_id: UUID
    evidence: EvidenceRefs
    same_claim_basis: Literal["UNRESOLVED", "AS_RECORDED"] = "UNRESOLVED"


class CoverageAccounting(Contract):
    id: Key
    cutoff: CalendarDate | None = None
    version_id: UUID | None = None
    pool_id: UUID | None = None
    entitlement_id: UUID | None = None
    history: CoverageHistoryStatus | None = None
    history_as_of: CalendarDate | None = None
    movement_total: MoneyValue | None = None
    entitlement: MoneyValue | None = None
    recorded_balance: MoneyValue | None = None
    available: MoneyValue | None = None
    evidence: tuple[Key, ...] = ()
    same_claim_movements: Annotated[tuple[UUID, ...], Field(max_length=4096)] = ()
    issues: tuple[Issue, ...] = ()


def calendar_version(period: PeriodInput, day: date) -> PolicyVersionInput | None:
    if not period.start <= day < period.end_exclusive:
        return None
    published = sorted(
        period.versions,
        key=lambda item: (item.effective_from, item.number),
        reverse=True,
    )
    # The Phase 2 resolver only uses the immutable version fields carried here.
    return applicable_from_versions(published, day)


def calendar_windows(
    inputs: ReimbursementInputsV1, claim: ReconciledClaimV1
) -> tuple[CalendarWindow, ...]:
    first, last = claim.episode.admission, claim.episode.discharge
    if first is None or last is None or not inputs.periods:
        return ()
    boundaries = {first}
    for period in inputs.periods:
        boundaries.update(
            day
            for day in (
                period.start,
                period.end_exclusive,
                *(item.effective_from for item in period.versions),
                *(
                    item.coverage_start
                    for item in period.versions
                    if item.coverage_start
                ),
            )
            if first < day <= last
        )
    ordered = sorted(boundaries)
    result = []
    for index, day in enumerate(ordered):
        through = (
            date.fromordinal(ordered[index + 1].toordinal() - 1)
            if index + 1 < len(ordered)
            else last
        )
        period = next(
            (item for item in inputs.periods if item.start <= day < item.end_exclusive),
            None,
        )
        version = None
        issues = []
        if period:
            try:
                version = calendar_version(period, day)
            except DomainError:
                issues.append(
                    Issue(
                        code="AMBIGUOUS_VERSION_HISTORY",
                        affects=(str(period.id), "benefit-trigger"),
                    )
                )
            if version is None and not issues:
                issues.append(
                    Issue(
                        code="PUBLISHED_VERSION_MISSING",
                        affects=(str(period.id), "benefit-trigger"),
                    )
                )
        if period is None:
            issues.append(
                Issue(code="OUTSIDE_FROZEN_PERIODS", affects=("benefit-trigger",))
            )
        membership = "OUTSIDE_PERIOD" if period is None else "MISSING"
        if (
            version
            and version.verified_person_id == inputs.person_id
            and version.member_id
        ):
            membership = (
                "NOT_STARTED"
                if version.coverage_start and day < version.coverage_start
                else "RECORDED"
            )
            if version.pool_version_id is None:
                issues.append(
                    Issue(
                        code="MEMBER_ENTITLEMENT_MISSING",
                        affects=(str(version.id), "coverage"),
                    )
                )
        elif period is not None:
            issues.append(
                Issue(
                    code="MEMBERSHIP_UNRESOLVED",
                    affects=(str(period.id), "eligibility"),
                )
            )
        result.append(
            CalendarWindow(
                from_date=day,
                through_date=through,
                period_id=period.id if period else None,
                version_id=version.id if version else None,
                membership=membership,
                issues=tuple(issues),
            )
        )
    return tuple(result)


def elected_scopes(
    inputs: ReimbursementInputsV1,
    selections: tuple[PublishedScope, ...] = (),
) -> tuple[tuple[PublishedScope, ...], tuple[Issue, ...]]:
    """Choose only frozen candidates. Elected scopes authorize reads, not benefits."""
    requested = {item.policy_version_id: item.manifest_id for item in selections}
    if len(requested) != len(selections):
        raise ValueError("Only one manifest can be elected per version.")
    elected, issues = [], []
    for period in inputs.periods:
        for version in period.versions:
            additional = requested.pop(version.id, None)
            if (
                additional
                and version.selected_manifest_id
                and additional != version.selected_manifest_id
            ):
                raise ValueError("A frozen exact selection cannot be changed.")
            pick = version.selected_manifest_id or additional
            candidates = {candidate.id: candidate for candidate in version.manifests}
            if pick is None and len(candidates) == 1:
                pick = next(iter(candidates))
            if pick is None:
                issues.append(
                    Issue(
                        code="MANIFEST_SELECTION_REQUIRED"
                        if candidates
                        else "ELIGIBLE_MANIFEST_MISSING",
                        affects=(str(version.id), "policy-evidence"),
                    )
                )
                continue
            candidate = candidates.get(pick)
            if (
                not candidate
                or candidate.inspection.scope.policy_version_id != version.id
            ):
                raise ValueError(
                    "The selected manifest is outside its frozen policy version."
                )
            elected.append(
                PublishedScope(policy_version_id=version.id, manifest_id=pick)
            )
            inspection = candidate.inspection
            if inspection.status.index_coverage != "COMPLETE":
                issues.append(
                    Issue(
                        code="POLICY_INDEX_" + inspection.status.index_coverage,
                        affects=(str(version.id), str(pick)),
                        material=False,
                        detail="Searchable inventory and contractual material differ.",
                    )
                )
            for pin in inspection.pins:
                if pin.gap is not None:
                    issues.append(
                        Issue(
                            code="POLICY_PIN_GAP",
                            affects=(str(pick), str(pin.document_revision_id)),
                            detail=pin.gap.value,
                            material=False,
                        )
                    )
    if requested:
        raise ValueError("A policy version is outside the frozen scope.")
    return tuple(elected), tuple(issues)


def accounting(
    inputs: ReimbursementInputsV1,
    selection: AccountingSelection | None = None,
    *,
    evidence_ids: tuple[Key, ...] = (),
) -> CoverageAccounting:
    """Compute a frozen ledger observation, independently of the benefit trigger."""
    identifier = stable_id(
        "accounting",
        inputs.digest,
        selection.model_dump(mode="json") if selection else None,
    )
    fields = {"id": identifier}

    def issue(code):
        return Issue(code=code, affects=(identifier, "coverage"))

    if selection is None:
        return CoverageAccounting(
            **fields, issues=(issue("ACCOUNTING_CUTOFF_UNRESOLVED"),)
        )
    fields.update(
        cutoff=selection.cutoff,
        version_id=selection.version_id,
        evidence=selection.evidence,
    )
    if set(selection.evidence) - (
        {item.id for item in inputs.evidence} | set(evidence_ids)
    ):
        raise ValueError("Unknown accounting cutoff evidence.")
    versions = {
        version.id: (period, version)
        for period in inputs.periods
        for version in period.versions
    }
    if selection.version_id not in versions:
        raise ValueError("Accounting version is outside the frozen scope.")
    period, version = versions[selection.version_id]
    try:
        applicable = calendar_version(period, selection.cutoff)
    except DomainError:
        applicable = None
    if applicable is None or applicable.id != version.id:
        return CoverageAccounting(
            **fields, issues=(issue("ACCOUNTING_VERSION_UNRESOLVED"),)
        )
    if (
        not version.member_id
        or version.verified_person_id != inputs.person_id
        or version.coverage_start
        and version.coverage_start > selection.cutoff
    ):
        return CoverageAccounting(
            **fields, issues=(issue("ACCOUNTING_MEMBERSHIP_UNRESOLVED"),)
        )
    entitlement = next(
        (item for item in inputs.entitlements if item.id == version.pool_version_id),
        None,
    )
    if entitlement is None or entitlement.version_id != version.id:
        return CoverageAccounting(
            **fields, issues=(issue("MEMBER_ENTITLEMENT_MISSING"),)
        )
    pool = next((item for item in inputs.pools if item.id == entitlement.pool_id), None)
    if (
        pool is None
        or pool.period_id != period.id
        or pool.currency_code != inputs.currency_code
        or pool.kind == "INDIVIDUAL"
        and pool.owner_id != inputs.person_id
    ):
        raise ValueError("Invalid frozen accounting ownership or currency.")
    fields.update(
        pool_id=pool.id,
        entitlement_id=entitlement.id,
        history=pool.history,
        history_as_of=pool.history_as_of,
    )
    if pool.omitted:
        return CoverageAccounting(
            **fields, issues=(issue("ACCOUNTING_MOVEMENTS_OMITTED"),)
        )
    movements = [
        item for item in pool.movements if item.effective_on <= selection.cutoff
    ]
    linked = tuple(item.id for item in movements if item.same_claim)
    fields["same_claim_movements"] = linked
    issues = []
    if any(
        item.kind
        not in {
            CoverageTransactionType.UTILIZATION,
            CoverageTransactionType.RESTORATION,
            CoverageTransactionType.REVERSAL,
            CoverageTransactionType.ADJUSTMENT,
        }
        for item in movements
    ):
        issues.append(issue("ACCOUNTING_MOVEMENT_UNSUPPORTED"))
    try:
        total = Money(sum(item.amount_minor for item in movements), pool.currency_code)
        fields["movement_total"] = MoneyValue(
            amount_minor=total.amount_minor, currency_code=pool.currency_code
        )
        if entitlement.base_minor is None:
            issues.append(issue("BASE_ENTITLEMENT_UNKNOWN"))
        else:
            base = Money(entitlement.base_minor, pool.currency_code)
            fields["entitlement"] = MoneyValue(
                amount_minor=base.amount_minor, currency_code=pool.currency_code
            )
            balance = base + total
            fields["recorded_balance"] = MoneyValue(
                amount_minor=balance.amount_minor, currency_code=pool.currency_code
            )
            if balance.amount_minor < 0:
                issues.append(issue("NEGATIVE_RECORDED_BALANCE"))
    except OverflowError:
        issues.append(issue("ACCOUNTING_AMOUNT_OUT_OF_RANGE"))
    if (
        pool.history is not CoverageHistoryStatus.COMPLETE
        or not pool.history_as_of
        or pool.history_as_of < selection.cutoff
    ):
        issues.append(issue("COVERAGE_HISTORY_INCOMPLETE"))
    elif (
        pool.history_provenance is not None
        and pool.history_provenance.kind != "USER_ATTESTED"
    ):
        issues.append(issue("COVERAGE_HISTORY_UNVERIFIED"))
    if linked and selection.same_claim_basis != "AS_RECORDED":
        issues.append(issue("SAME_CLAIM_POSTING_UNRESOLVED"))
    if not issues:
        fields["available"] = fields["recorded_balance"]
    return CoverageAccounting(**fields, issues=tuple(issues))

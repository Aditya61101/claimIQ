import hashlib
import json
from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.domain.enums import (
    CoverageHistoryStatus,
    CoveragePoolType,
    CoverageTransactionType,
    PolicyVersionStatus,
    SourceType,
)
from claimiq.domain.money import MIN_MINOR_AMOUNT, Money
from claimiq.models import (
    Claim,
    ClaimSettlement,
    CoverageHistoryAttestation,
    CoverageHistoryRevision,
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
    DocumentRevision,
    Person,
    PolicyDocument,
    PolicyPeriod,
    PolicyVersion,
)
from claimiq.repositories.coverage import CoverageRepository
from claimiq.repositories.document import DocumentRepository
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.claim import stay_pool_ids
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
    CoverageBalance,
    CoverageHistoryReview,
    HistoryAttestationInput,
    HistoryAttestationRecord,
    MovementInput,
    MovementRecord,
    Page,
    PoolRecord,
)
from claimiq.services.policy import (
    applicable,
    covered_member,
    editable_policy,
    in_period,
)
from claimiq.storage.local import DocumentCategory


def _claim_uses_pool(
    session: Session, claim: Claim, pool: CoveragePool, period: PolicyPeriod
) -> None:
    if claim.policy_period_id != period.id:
        raise invalid("The claim must have dates within the pool's policy period.")
    assigned = stay_pool_ids(session, claim, period)
    if assigned != {pool.id} or (
        pool.pool_type == CoveragePoolType.INDIVIDUAL
        and pool.person_id != claim.person_id
    ):
        raise invalid("The claim uses a different coverage pool.")


class CoverageService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def create_pool(
        self,
        period_id: UUID,
        name: str,
        *,
        person_id: UUID | None = None,
    ) -> PoolRecord:
        if not name.strip():
            raise invalid("A pool needs a display name.")
        with self._context.operation(write=True) as session:
            period = require(session, PolicyPeriod, period_id)
            editable_policy(session, period.policy_id)
            if person_id is not None:
                require(session, Person, person_id)
            row = insert(
                session,
                CoveragePool(
                    policy_period_id=period.id,
                    person_id=person_id,
                    display_name=name.strip(),
                    pool_type=CoveragePoolType.INDIVIDUAL
                    if person_id
                    else CoveragePoolType.SHARED,
                ),
            )
            return PoolRecord.model_validate(row)

    def pools(self, period_id: UUID, *, page: Page = DEFAULT_PAGE) -> list[PoolRecord]:
        with self._context.operation() as session:
            require(session, PolicyPeriod, period_id)
            rows = session.scalars(
                select(CoveragePool)
                .where(CoveragePool.policy_period_id == period_id)
                .order_by(CoveragePool.display_name, CoveragePool.id)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [PoolRecord.model_validate(row) for row in rows]

    @staticmethod
    def _history_review(
        session: Session, pool: CoveragePool, period: PolicyPeriod, cutoff: date
    ) -> CoverageHistoryReview:
        if not in_period(period, cutoff):
            raise invalid("The history cutoff must fall within the coverage period.")

        # Version and frame the hash input so concatenated fields cannot collide.
        digest = hashlib.sha256()

        def feed(value: object) -> None:
            digest.update(
                json.dumps(
                    value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
                ).encode("utf-8")
            )
            digest.update(b"\n")

        record = PoolRecord.model_validate(pool)
        state = session.get(CoverageHistoryRevision, pool.id)
        active_id = state.active_attestation_id if state else None
        feed(
            {
                "format": "claimiq.coverage-history-review.v2",
                "generation": str(state.revision_id) if state else None,
                "active_attestation": str(active_id) if active_id else None,
                "pool": record.model_dump(mode="json"),
                "currency": period.currency_code,
                "period_start": period.start_date.isoformat(),
                "period_end_exclusive": period.end_date_exclusive.isoformat(),
                "cutoff": cutoff.isoformat(),
            }
        )
        count = 0
        total = 0
        rows = session.scalars(
            CoverageRepository(session)
            .movements(pool.id, cutoff)
            .order_by(None)
            .order_by(CoverageTransaction.id)
            .execution_options(yield_per=200)
        )
        for row in rows:
            feed(MovementRecord.model_validate(row).model_dump(mode="json"))
            count += 1
            total += row.amount_minor
        return CoverageHistoryReview(
            pool=record,
            currency_code=period.currency_code,
            cutoff=cutoff,
            movement_count=count,
            movements_total=Money(total, period.currency_code),
            review_digest=digest.hexdigest(),
            active_attestation_id=active_id,
        )

    def review_history(self, pool_id: UUID, cutoff: date) -> CoverageHistoryReview:
        """Return a read-only fingerprint, not an assertion of completeness."""
        with self._context.operation() as session:
            pool = require(session, CoveragePool, pool_id)
            period = require(session, PolicyPeriod, pool.policy_period_id)
            return self._history_review(session, pool, period, cutoff)

    @staticmethod
    def _advance_history(
        session: Session, pool_id: UUID, active_id: UUID | None
    ) -> None:
        state = session.get(CoverageHistoryRevision, pool_id)
        if state is None:
            session.add(
                CoverageHistoryRevision(
                    coverage_pool_id=pool_id,
                    revision_id=uuid4(),
                    active_attestation_id=active_id,
                )
            )
        else:
            state.revision_id = uuid4()
            state.active_attestation_id = active_id

    def attest_history(
        self, pool_id: UUID, data: HistoryAttestationInput
    ) -> HistoryAttestationRecord:
        """Record a user-confirmed assertion, never an inferred completeness fact."""
        if data.confirmed is not True:
            raise invalid("A history attestation needs explicit user confirmation.")
        if not data.basis.strip() or chr(0) in data.basis:
            raise invalid("A history attestation needs a valid assertion basis.")
        with self._context.operation(write=True) as session:
            pool = require(session, CoveragePool, pool_id)
            values = data.model_dump(exclude={"operation_id", "confirmed"})
            previous = session.get(CoverageHistoryAttestation, data.operation_id)
            if previous is not None:
                if previous.coverage_pool_id != pool.id or any(
                    getattr(previous, key) != value for key, value in values.items()
                ):
                    raise conflict("The attestation operation has different inputs.")
                return HistoryAttestationRecord.model_validate(previous)

            period = require(session, PolicyPeriod, pool.policy_period_id)
            if period.currency_code != data.currency_code:
                raise invalid("The supplied currency differs from the pool currency.")
            review = self._history_review(session, pool, period, data.cutoff)
            if review.review_digest != data.review_digest:
                raise conflict("Coverage history changed; review it again.")
            receipt = insert(
                session,
                CoverageHistoryAttestation(
                    id=data.operation_id, coverage_pool_id=pool.id, **values
                ),
            )
            pool.history_status = CoverageHistoryStatus.COMPLETE
            pool.history_as_of_date = data.cutoff
            self._advance_history(session, pool.id, receipt.id)
            session.flush()
            return HistoryAttestationRecord.model_validate(receipt)

    @staticmethod
    def _invalidate_history(
        session: Session, pool: CoveragePool, effective_date: date
    ) -> None:
        state = session.get(CoverageHistoryRevision, pool.id)
        if state is None or state.active_attestation_id is None:
            return
        receipt = require(
            session, CoverageHistoryAttestation, state.active_attestation_id
        )
        if effective_date <= receipt.cutoff:
            pool.history_status = CoverageHistoryStatus.UNKNOWN
            pool.history_as_of_date = None
            CoverageService._advance_history(session, pool.id, None)

    def set_history(
        self,
        pool_id: UUID,
        status: CoverageHistoryStatus,
        *,
        as_of: date | None = None,
    ) -> PoolRecord:
        with self._context.operation(write=True) as session:
            pool = require(session, CoveragePool, pool_id)
            period = require(session, PolicyPeriod, pool.policy_period_id)
            if (status == CoverageHistoryStatus.COMPLETE and as_of is None) or (
                as_of is not None and not in_period(period, as_of)
            ):
                raise invalid(
                    "Complete history needs an as-of date in the coverage period."
                )
            pool.history_status = status
            pool.history_as_of_date = as_of
            # Legacy writes cannot preserve or manufacture reviewed provenance.
            self._advance_history(session, pool.id, None)
            session.flush()
            return PoolRecord.model_validate(pool)

    @staticmethod
    def _verify_evidence(
        session: Session,
        pool: CoveragePool,
        period: PolicyPeriod,
        data: MovementInput,
        *,
        original: CoverageTransaction | None,
    ) -> None:
        selected_claim_id = None
        if data.claim_settlement_id is not None:
            settlement = require(session, ClaimSettlement, data.claim_settlement_id)
            selected_claim_id = settlement.claim_id
            if original is None:
                claim = require(session, Claim, selected_claim_id)
                _claim_uses_pool(session, claim, pool, period)
                if data.effective_date < claim.admission_date:
                    raise invalid(
                        "A settlement-linked movement cannot precede admission."
                    )
                if (
                    session.scalar(
                        select(ClaimSettlement.id).where(
                            ClaimSettlement.supersedes_settlement_id == settlement.id
                        )
                    )
                    is not None
                ):
                    raise invalid(
                        "New movements must reference an effective settlement."
                    )
        elif original is not None and original.source_revision_id is not None:
            prior_evidence = require(
                session, DocumentRevision, original.source_revision_id
            )
            if prior_evidence.document_category == DocumentCategory.CLAIM:
                selected_claim_id = DocumentRepository(session).claim_owner(
                    prior_evidence.document_id
                )
        if data.source_revision_id is None:
            if data.source_type == SourceType.INSURER_DOCUMENT:
                raise invalid("An insurer-documented movement requires evidence.")
            return
        revision = require(session, DocumentRevision, data.source_revision_id)
        if revision.document_category == DocumentCategory.CLAIM:
            owner_id = DocumentRepository(session).claim_owner(revision.document_id)
            if owner_id is None or (
                selected_claim_id is not None and selected_claim_id != owner_id
            ):
                raise invalid("Movement evidence belongs to a different claim.")
            if original is None or selected_claim_id is None:
                owner = require(session, Claim, owner_id)
                _claim_uses_pool(session, owner, pool, period)
                if data.effective_date < owner.admission_date:
                    raise invalid(
                        "A claim-evidenced movement cannot precede admission."
                    )
        else:
            pinned = session.scalar(
                select(PolicyDocument.id)
                .join(
                    PolicyVersion, PolicyDocument.policy_version_id == PolicyVersion.id
                )
                .where(
                    PolicyDocument.document_revision_id == revision.id,
                    PolicyVersion.policy_period_id == period.id,
                    PolicyVersion.status == PolicyVersionStatus.PUBLISHED,
                )
                .limit(1)
            )
            if pinned is None:
                raise invalid(
                    "Policy evidence must be pinned in this published period."
                )

    @staticmethod
    def _matching_retry(
        session: Session,
        pool: CoveragePool,
        data: MovementInput,
        original: CoverageTransaction | None,
    ) -> MovementRecord | None:
        # Called only inside the same BEGIN IMMEDIATE transaction as insertion.
        rows = session.scalars(
            select(CoverageTransaction)
            .where(
                CoverageTransaction.coverage_pool_id == pool.id,
                CoverageTransaction.source_type == data.source_type,
                CoverageTransaction.external_reference == data.external_reference,
            )
            .limit(2)
        ).all()
        if not rows:
            return None
        if (
            len(rows) != 1
            or rows[0].reverses_transaction_id != (original.id if original else None)
            or any(
                getattr(rows[0], field) != value
                for field, value in data.model_dump().items()
            )
        ):
            raise conflict("The movement reference belongs to different inputs.")
        return MovementRecord.model_validate(rows[0])

    def _post(
        self,
        session: Session,
        pool: CoveragePool,
        data: MovementInput,
        *,
        original: CoverageTransaction | None = None,
        retry_existing: bool = False,
        expected_currency: str | None = None,
    ) -> MovementRecord:
        period = require(session, PolicyPeriod, pool.policy_period_id)
        if expected_currency is not None and expected_currency != period.currency_code:
            raise invalid("The supplied currency differs from the pool currency.")
        if retry_existing:
            if expected_currency is None or data.external_reference is None:
                raise invalid("A retryable movement requires a reference and currency.")
            previous = self._matching_retry(session, pool, data, original)
            if previous is not None:
                # Return the immutable receipt even if live ownership or policy
                # conditions have since changed. No new posting is authorized.
                return previous
        if original is not None and (
            session.scalar(
                select(CoverageTransaction.id).where(
                    CoverageTransaction.reverses_transaction_id == original.id
                )
            )
            is not None
        ):
            raise conflict("This movement has already been reversed.")
        currency(session, period.currency_code, active=original is None)
        amount = Money(data.amount_minor, period.currency_code)
        if amount.amount_minor == MIN_MINOR_AMOUNT:
            raise OverflowError("The movement has no representable reversal.")
        if not in_period(period, data.effective_date):
            raise invalid("A movement date must fall within its accounting period.")
        if (
            amount.amount_minor == 0
            or (
                data.transaction_type == CoverageTransactionType.UTILIZATION
                and amount.amount_minor > 0
            )
            or (
                data.transaction_type == CoverageTransactionType.RESTORATION
                and amount.amount_minor < 0
            )
        ):
            raise invalid("The amount has an invalid sign for this coverage movement.")
        self._verify_evidence(session, pool, period, data, original=original)
        if (
            data.external_reference is not None
            and session.scalar(
                select(CoverageTransaction.id)
                .where(
                    CoverageTransaction.coverage_pool_id == pool.id,
                    CoverageTransaction.source_type == data.source_type,
                    CoverageTransaction.external_reference == data.external_reference,
                )
                .limit(1)
            )
            is not None
        ):
            raise conflict(
                "The movement reference already exists for this pool and source."
            )
        row = insert(
            session,
            CoverageTransaction(
                coverage_pool_id=pool.id,
                reverses_transaction_id=original.id if original is not None else None,
                **data.model_dump(),
            ),
        )
        self._invalidate_history(session, pool, data.effective_date)
        session.flush()
        return MovementRecord.model_validate(row)

    def record(
        self,
        pool_id: UUID,
        data: MovementInput,
        *,
        retry_existing: bool = False,
        expected_currency: str | None = None,
    ) -> MovementRecord:
        """Post once, or explicitly retry using the original reference and inputs."""
        if data.transaction_type == CoverageTransactionType.REVERSAL:
            raise invalid("Use the reversal operation to undo an existing movement.")
        with self._context.operation(write=True) as session:
            return self._post(
                session,
                require(session, CoveragePool, pool_id),
                data,
                retry_existing=retry_existing,
                expected_currency=expected_currency,
            )

    def reverse(
        self,
        transaction_id: UUID,
        *,
        effective_date: date,
        source_type: SourceType,
        source_revision_id: UUID | None = None,
        external_reference: str | None = None,
        notes: str | None = None,
        retry_existing: bool = False,
        expected_currency: str | None = None,
    ) -> MovementRecord:
        """Reverse once; an explicit retry must match the original reversal."""
        with self._context.operation(write=True) as session:
            original = require(session, CoverageTransaction, transaction_id)
            if (
                original.transaction_type == CoverageTransactionType.REVERSAL
                or effective_date < original.effective_date
            ):
                raise invalid(
                    "A reversal must follow its original non-reversal movement."
                )
            pool = require(session, CoveragePool, original.coverage_pool_id)
            period = require(session, PolicyPeriod, pool.policy_period_id)
            negated = Money(0, period.currency_code) - Money(
                original.amount_minor, period.currency_code
            )
            data = MovementInput(
                transaction_type=CoverageTransactionType.REVERSAL,
                amount_minor=negated.amount_minor,
                effective_date=effective_date,
                source_type=source_type,
                source_revision_id=source_revision_id,
                claim_settlement_id=original.claim_settlement_id,
                external_reference=external_reference,
                notes=notes,
            )
            return self._post(
                session,
                pool,
                data,
                original=original,
                retry_existing=retry_existing,
                expected_currency=expected_currency,
            )

    def movements(
        self,
        pool_id: UUID,
        *,
        as_of: date | None = None,
        page: Page = DEFAULT_PAGE,
    ) -> list[MovementRecord]:
        with self._context.operation() as session:
            require(session, CoveragePool, pool_id)
            rows = session.scalars(
                CoverageRepository(session)
                .movements(pool_id, as_of)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [MovementRecord.model_validate(row) for row in rows]

    @staticmethod
    def _version_on(
        session: Session, version_id: UUID, as_of: date
    ) -> tuple[PolicyVersion, PolicyPeriod]:
        version = require(session, PolicyVersion, version_id)
        period = require(session, PolicyPeriod, version.policy_period_id)
        resolved = applicable(PolicyRepository(session), period, as_of)
        if resolved is None or resolved.id != version.id:
            raise invalid("Select the published version applicable on the as-of date.")
        return version, period

    @staticmethod
    def _balance(
        session: Session,
        pool: CoveragePool,
        entitlement: CoveragePoolVersion,
        period: PolicyPeriod,
        as_of: date,
    ) -> CoverageBalance:
        movements = CoverageRepository(session).movements(pool.id, as_of)
        amounts = session.scalars(
            movements.with_only_columns(CoverageTransaction.amount_minor).order_by(None)
        )
        # Sum integers first so intermediate ordering cannot introduce overflow.
        total = Money(sum(amounts), period.currency_code)
        base = entitlement.base_sum_insured_minor
        base_money = Money(base, period.currency_code) if base is not None else None
        return CoverageBalance(
            pool=PoolRecord.model_validate(pool),
            policy_version_id=entitlement.policy_version_id,
            as_of=as_of,
            currency_code=period.currency_code,
            entitlement=base_money,
            movements_total=total,
            recorded_available=base_money + total if base_money is not None else None,
            history_complete_as_of=pool.history_status == CoverageHistoryStatus.COMPLETE
            and pool.history_as_of_date is not None
            and pool.history_as_of_date >= as_of,
        )

    def balance(self, pool_id: UUID, version_id: UUID, as_of: date) -> CoverageBalance:
        with self._context.operation() as session:
            version, period = self._version_on(session, version_id, as_of)
            pool = require(session, CoveragePool, pool_id)
            entitlement = session.scalar(
                select(CoveragePoolVersion).where(
                    CoveragePoolVersion.coverage_pool_id == pool.id,
                    CoveragePoolVersion.policy_version_id == version.id,
                )
            )
            if entitlement is None:
                raise invalid("The version has no entitlement entry for this pool.")
            return self._balance(session, pool, entitlement, period, as_of)

    def for_member(
        self, version_id: UUID, person_id: UUID, as_of: date
    ) -> CoverageBalance | None:
        with self._context.operation() as session:
            require(session, Person, person_id)
            version, period = self._version_on(session, version_id, as_of)
            member = covered_member(session, version.id, person_id, as_of)
            if member is None or member.coverage_pool_version_id is None:
                return None
            entitlement = require(
                session, CoveragePoolVersion, member.coverage_pool_version_id
            )
            pool = require(session, CoveragePool, entitlement.coverage_pool_id)
            if (
                pool.pool_type == CoveragePoolType.INDIVIDUAL
                and pool.person_id != person_id
            ):
                raise invalid("The individual pool belongs to a different person.")
            return self._balance(session, pool, entitlement, period, as_of)

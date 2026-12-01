from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select

from claimiq.domain.enums import SettlementOutcome, SourceType
from claimiq.domain.money import Money
from claimiq.models import Claim, ClaimSettlement, DocumentRevision
from claimiq.repositories.claim import ClaimRepository
from claimiq.repositories.document import DocumentRepository
from claimiq.services.claim import editable_claim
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
    Page,
    Record,
    SettlementInput,
    SettlementRecord,
)
from claimiq.storage.local import DocumentCategory


class SettlementTotals(Record):
    amounts: tuple[Money, ...]
    missing_amount_count: int


class SettlementService:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def _record(
        self,
        claim_id: UUID,
        data: SettlementInput,
        supersedes: UUID | None,
    ) -> SettlementRecord:
        with self._context.operation(write=True) as session:
            claim = editable_claim(session, claim_id)
            amount, code = data.settled_amount_minor, data.settlement_currency_code
            if (amount is None) != (code is None):
                raise invalid(
                    "A settlement amount and currency must be supplied together."
                )
            if data.outcome == SettlementOutcome.REJECTED and amount not in (None, 0):
                raise invalid("A rejected settlement cannot report a payment.")
            if (
                data.outcome
                in {SettlementOutcome.APPROVED, SettlementOutcome.PARTIALLY_APPROVED}
                and amount == 0
            ):
                raise invalid(
                    "An approved payment must be positive when its amount is known."
                )
            if (
                data.settlement_date
                and claim.admission_date
                and data.settlement_date < claim.admission_date
            ):
                raise invalid("A settlement cannot precede admission.")
            if (
                data.source_type == SourceType.INSURER_DOCUMENT
                and data.source_revision_id is None
            ):
                raise invalid("An insurer-documented settlement requires evidence.")
            if data.source_revision_id is not None:
                revision = require(session, DocumentRevision, data.source_revision_id)
                if revision.document_category != DocumentCategory.CLAIM or (
                    DocumentRepository(session).claim_owner(revision.document_id)
                    != claim.id
                ):
                    raise invalid("Settlement evidence must belong to the same claim.")
            if supersedes is not None:
                previous = require(session, ClaimSettlement, supersedes)
                if previous.claim_id != claim.id:
                    raise invalid("A correction must belong to the same claim.")
                if (
                    session.scalar(
                        select(ClaimSettlement.id)
                        .where(ClaimSettlement.supersedes_settlement_id == supersedes)
                        .limit(1)
                    )
                    is not None
                ):
                    raise conflict("Correct the effective settlement record.")
            if code is not None:
                unchanged_historical = supersedes is not None and (amount, code) == (
                    previous.settled_amount_minor,
                    previous.settlement_currency_code,
                )
                currency(session, code, active=not unchanged_historical)
            row = insert(
                session,
                ClaimSettlement(
                    claim_id=claim.id,
                    supersedes_settlement_id=supersedes,
                    **data.model_dump(),
                ),
            )
            return SettlementRecord.model_validate(row)

    def record(self, claim_id: UUID, data: SettlementInput) -> SettlementRecord:
        """Record a payment, supplementary payment, or reported outcome."""
        return self._record(claim_id, data, None)

    def correct(
        self,
        claim_id: UUID,
        settlement_id: UUID,
        data: SettlementInput,
    ) -> SettlementRecord:
        return self._record(claim_id, data, settlement_id)

    def list(
        self,
        claim_id: UUID,
        *,
        effective: bool = False,
        page: Page = DEFAULT_PAGE,
    ) -> list[SettlementRecord]:
        with self._context.operation() as session:
            require(session, Claim, claim_id)
            statement = ClaimRepository(session).settlements(
                claim_id, effective=effective
            )
            rows = session.scalars(statement.limit(page.limit).offset(page.offset))
            return [SettlementRecord.model_validate(row) for row in rows]

    def totals(self, claim_id: UUID) -> SettlementTotals:
        with self._context.operation() as session:
            require(session, Claim, claim_id)
            totals: dict[str, int] = defaultdict(int)
            unknown = 0
            for row in session.scalars(
                ClaimRepository(session).settlements(claim_id, effective=True)
            ):
                if (
                    row.settled_amount_minor is None
                    or row.settlement_currency_code is None
                ):
                    unknown += 1
                else:
                    totals[row.settlement_currency_code] += row.settled_amount_minor
            return SettlementTotals(
                amounts=tuple(
                    Money(amount, code) for code, amount in sorted(totals.items())
                ),
                missing_amount_count=unknown,
            )

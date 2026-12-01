from uuid import UUID

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from claimiq.models import Claim, ClaimSettlement, PolicyPeriod


class ClaimRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def search(
        self,
        *,
        query: str | None,
        person_id: UUID | None,
        policy_id: UUID | None,
        limit: int,
        offset: int,
    ) -> list[Claim]:
        statement = select(Claim)
        if query:
            statement = statement.where(
                or_(
                    Claim.claim_reference.icontains(query, autoescape=True),
                    Claim.insurer_claim_reference.icontains(query, autoescape=True),
                    Claim.hospital_name.icontains(query, autoescape=True),
                )
            )
        if person_id is not None:
            statement = statement.where(Claim.person_id == person_id)
        if policy_id is not None:
            statement = statement.where(
                Claim.policy_period_id.in_(
                    select(PolicyPeriod.id).where(PolicyPeriod.policy_id == policy_id)
                )
            )
        return list(
            self.session.scalars(
                statement.order_by(Claim.created_at.desc(), Claim.id)
                .limit(limit)
                .offset(offset)
            )
        )

    def settlements(
        self, claim_id: UUID, *, effective: bool = False
    ) -> Select[tuple[ClaimSettlement]]:
        statement = select(ClaimSettlement).where(ClaimSettlement.claim_id == claim_id)
        if effective:
            statement = statement.where(
                ClaimSettlement.id.not_in(
                    select(ClaimSettlement.supersedes_settlement_id).where(
                        ClaimSettlement.claim_id == claim_id,
                        ClaimSettlement.supersedes_settlement_id.is_not(None),
                    )
                )
            )
        return statement.order_by(ClaimSettlement.created_at, ClaimSettlement.id)

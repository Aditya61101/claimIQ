from datetime import date
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from claimiq.models import CoverageTransaction


class CoverageRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def movements(
        self, pool_id: UUID, as_of: date | None = None
    ) -> Select[tuple[CoverageTransaction]]:
        statement = select(CoverageTransaction).where(
            CoverageTransaction.coverage_pool_id == pool_id
        )
        if as_of is not None:
            statement = statement.where(CoverageTransaction.effective_date <= as_of)
        return statement.order_by(
            CoverageTransaction.effective_date,
            CoverageTransaction.created_at,
            CoverageTransaction.id,
        )

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.evaluation.types import EvaluationStatus
from claimiq.models import EvaluationRun, ReasoningTask


class EvaluationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def tasks(self, evaluation_id: UUID, *, limit: int = 3) -> list[ReasoningTask]:
        return list(
            self.session.scalars(
                select(ReasoningTask)
                .where(
                    ReasoningTask.evaluation_id == evaluation_id,
                )
                .order_by(ReasoningTask.sequence_number)
                .limit(limit)
            )
        )

    def list(
        self,
        claim_id: UUID | None,
        status: EvaluationStatus | None,
        limit: int,
        offset: int,
    ) -> list[EvaluationRun]:
        statement = select(EvaluationRun)
        if claim_id is not None:
            statement = statement.where(EvaluationRun.claim_id == claim_id)
        if status is not None:
            statement = statement.where(EvaluationRun.status == status)
        return list(
            self.session.scalars(
                statement.order_by(
                    EvaluationRun.created_at.desc(),
                    EvaluationRun.id,
                )
                .limit(limit)
                .offset(offset)
            )
        )

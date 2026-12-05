from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from claimiq.extraction.types import ExtractionState, UnitState, Verification
from claimiq.models import (
    DocumentExtraction,
    ExtractedPage,
    ExtractedSegment,
    ExtractionEvidence,
    StructuredExtraction,
)


class ExtractionRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def versions(self, revision_id: UUID):
        return select(DocumentExtraction).where(
            DocumentExtraction.document_revision_id == revision_id
        )

    def latest(self, revision_id: UUID) -> DocumentExtraction | None:
        return self.session.scalar(
            self.versions(revision_id)
            .order_by(DocumentExtraction.version.desc())
            .limit(1)
        )

    def units(
        self,
        extraction_id: UUID,
        *,
        offset: int = 0,
        limit: int | None = None,
        position: int | None = None,
    ) -> list[ExtractedPage]:
        statement = (
            select(ExtractedPage)
            .where(ExtractedPage.extraction_id == extraction_id)
            .order_by(ExtractedPage.position)
            .offset(offset)
            .limit(limit)
        )
        if position is not None:
            statement = statement.where(ExtractedPage.position == position)
        return list(self.session.scalars(statement))

    def segments(
        self, extraction_id: UUID, unit_ids: list[UUID], *, position: int | None = None
    ) -> dict[UUID, list[ExtractedSegment]]:
        grouped = {unit_id: [] for unit_id in unit_ids}
        if not grouped:
            return grouped
        statement = (
            select(ExtractedSegment)
            .where(
                ExtractedSegment.extraction_id == extraction_id,
                ExtractedSegment.unit_id.in_(grouped),
            )
            .order_by(ExtractedSegment.position)
        )
        if position is not None:
            statement = statement.where(ExtractedSegment.position == position)
        for row in self.session.scalars(statement):
            grouped[row.unit_id].append(row)
        return grouped

    def coverage(self, extraction_id: UUID) -> list[tuple[int, UnitState, bool]]:
        return [
            (position, state, limited)
            for position, state, limited in self.session.execute(
                select(
                    ExtractedPage.position,
                    ExtractedPage.state,
                    ExtractedPage.content_limited,
                ).where(ExtractedPage.extraction_id == extraction_id)
            )
        ]

    def has_readable(self, extraction_id: UUID) -> bool:
        return bool(
            self.session.scalar(
                select(ExtractedPage.id)
                .where(
                    ExtractedPage.extraction_id == extraction_id,
                    ExtractedPage.state == UnitState.EXTRACTED,
                )
                .limit(1)
            )
        )

    def anchors(
        self, extraction_id: UUID, unit_ids: list[UUID]
    ) -> dict[UUID, list[UUID]]:
        grouped = {unit_id: [] for unit_id in unit_ids}
        if grouped:
            for unit_id, segment_id in self.session.execute(
                select(ExtractedSegment.unit_id, ExtractedSegment.id)
                .where(
                    ExtractedSegment.extraction_id == extraction_id,
                    ExtractedSegment.unit_id.in_(grouped),
                )
                .order_by(ExtractedSegment.position)
            ):
                grouped[unit_id].append(segment_id)
        return grouped

    def summaries(self, revision_id: UUID | None, *, unfinished_only: bool):
        statement = select(DocumentExtraction)
        if revision_id is not None:
            statement = statement.where(
                DocumentExtraction.document_revision_id == revision_id
            )
        if unfinished_only:
            statement = statement.where(
                DocumentExtraction.state.in_(
                    (
                        ExtractionState.DRAFT,
                        ExtractionState.INGESTING,
                        ExtractionState.REVIEW_REQUIRED,
                    )
                )
            )
        return statement

    def segment_count(self, extraction_id: UUID) -> int:
        return (
            self.session.scalar(
                select(func.count())
                .select_from(ExtractedSegment)
                .where(ExtractedSegment.extraction_id == extraction_id)
            )
            or 0
        )

    def structured(self, extraction_id: UUID) -> StructuredExtraction | None:
        return self.session.scalar(
            select(StructuredExtraction).where(
                StructuredExtraction.extraction_id == extraction_id
            )
        )

    def structured_issues(self, extraction_id: UUID) -> list | None:
        return self.session.scalar(
            select(StructuredExtraction.issues).where(
                StructuredExtraction.extraction_id == extraction_id
            )
        )

    def evidence_counts(self, extraction_id: UUID) -> dict[str, int]:
        counts = {kind.value: 0 for kind in Verification} | {"USER_CONFIRMED": 0}
        for kind, confirmed, number in self.session.execute(
            select(
                ExtractionEvidence.verification,
                ExtractionEvidence.user_confirmed,
                func.count(),
            )
            .where(ExtractionEvidence.extraction_id == extraction_id)
            .group_by(
                ExtractionEvidence.verification, ExtractionEvidence.user_confirmed
            )
        ):
            counts[kind.value] += number
            if confirmed:
                counts["USER_CONFIRMED"] += number
        return counts

    def evidence(self, extraction_id: UUID) -> list[ExtractionEvidence]:
        return list(
            self.session.scalars(
                select(ExtractionEvidence)
                .where(ExtractionEvidence.extraction_id == extraction_id)
                .order_by(ExtractionEvidence.position)
            )
        )

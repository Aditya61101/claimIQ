from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.models import (
    ClaimDocument,
    DocumentRevision,
    PolicyDocument,
    PolicyPeriod,
    PolicyVersion,
)
from claimiq.storage.local import DocumentCategory


class DocumentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def latest(self, document_id: UUID) -> DocumentRevision | None:
        return self.session.scalar(
            select(DocumentRevision)
            .where(DocumentRevision.document_id == document_id)
            .order_by(DocumentRevision.revision_number.desc())
            .limit(1)
        )

    def claim_owner(self, document_id: UUID) -> UUID | None:
        return self.session.scalar(
            select(ClaimDocument.claim_id).where(
                ClaimDocument.document_id == document_id
            )
        )

    def policy_owners(self, document_id: UUID) -> set[UUID]:
        return set(
            self.session.scalars(
                select(PolicyPeriod.policy_id)
                .join(PolicyVersion, PolicyVersion.policy_period_id == PolicyPeriod.id)
                .join(
                    PolicyDocument, PolicyDocument.policy_version_id == PolicyVersion.id
                )
                .where(PolicyDocument.document_id == document_id)
                .distinct()
            )
        )

    def policy_pin(self, version_id: UUID, document_id: UUID) -> PolicyDocument | None:
        return self.session.scalar(
            select(PolicyDocument).where(
                PolicyDocument.policy_version_id == version_id,
                PolicyDocument.document_id == document_id,
            )
        )

    def has_managed_file(self, category: DocumentCategory, storage_id: str) -> bool:
        return (
            self.session.scalar(
                select(DocumentRevision.id).where(
                    DocumentRevision.document_category == category,
                    DocumentRevision.storage_id == storage_id,
                )
            )
            is not None
        )

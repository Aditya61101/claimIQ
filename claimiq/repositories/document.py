from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from claimiq.models import (
    ClaimDocument,
    Document,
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

    def discover(
        self,
        *,
        claim_id: UUID | None,
        policy_version_id: UUID | None,
        document_id: UUID | None,
        sha256: str | None,
        unassociated_only: bool,
        limit: int,
        offset: int,
    ) -> list[tuple[Document, DocumentRevision, bool]]:
        latest = aliased(DocumentRevision)
        associated = (
            select(ClaimDocument.id)
            .where(ClaimDocument.document_id == Document.id)
            .correlate(Document)
            .exists()
            | select(PolicyDocument.id)
            .where(PolicyDocument.document_id == Document.id)
            .correlate(Document)
            .exists()
        )
        statement = select(Document, DocumentRevision, associated).join(
            DocumentRevision, DocumentRevision.document_id == Document.id
        )
        if unassociated_only:
            statement = statement.where(~associated)
        if policy_version_id is not None:
            statement = statement.join(
                PolicyDocument,
                PolicyDocument.document_revision_id == DocumentRevision.id,
            ).where(PolicyDocument.policy_version_id == policy_version_id)
        elif document_id is not None:
            statement = statement.where(Document.id == document_id)
        elif sha256 is not None:
            statement = statement.where(DocumentRevision.sha256 == sha256)
        else:
            statement = statement.where(
                DocumentRevision.revision_number
                == select(func.max(latest.revision_number))
                .where(latest.document_id == Document.id)
                .scalar_subquery()
            )
            if claim_id is not None:
                statement = statement.join(
                    ClaimDocument, ClaimDocument.document_id == Document.id
                ).where(ClaimDocument.claim_id == claim_id)
        rows = self.session.execute(
            statement.order_by(
                Document.display_name,
                Document.id,
                DocumentRevision.revision_number.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        return [(document, revision, linked) for document, revision, linked in rows]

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

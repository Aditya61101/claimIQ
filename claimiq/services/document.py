from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.domain.enums import DocumentType, PolicyVersionStatus
from claimiq.models import (
    Claim,
    ClaimDocument,
    Document,
    DocumentRevision,
    PolicyDocument,
    PolicyVersion,
)
from claimiq.repositories.document import DocumentRepository
from claimiq.services.claim import editable_claim
from claimiq.services.common import (
    DomainError,
    ServiceContext,
    conflict,
    insert,
    invalid,
    now,
    require,
)
from claimiq.services.contracts import (
    DEFAULT_PAGE,
    DocumentInput,
    DocumentRecord,
    Page,
    Record,
    RevisionRecord,
)
from claimiq.services.policy import draft_version
from claimiq.storage.local import (
    DocumentCategory,
    LocalStorage,
    ManagedFile,
    SelectedSource,
)

_POLICY_TYPES = frozenset(
    {
        DocumentType.POLICY_SCHEDULE,
        DocumentType.POLICY_WORDING,
        DocumentType.ENDORSEMENT,
        DocumentType.OTHER,
    }
)
_CLAIM_TYPES = frozenset(
    {
        DocumentType.HOSPITAL_BILL,
        DocumentType.PRESCRIPTION,
        DocumentType.DISCHARGE_SUMMARY,
        DocumentType.MEDICAL_REPORT,
        DocumentType.PAYMENT_RECEIPT,
        DocumentType.SETTLEMENT_LETTER,
        DocumentType.OTHER,
    }
)


class ImportedDocument(Record):
    document: DocumentRecord
    revision: RevisionRecord


class PinnedDocument(Record):
    document: DocumentRecord
    revision_id: UUID


class DocumentCatalogueEntry(Record):
    document_id: UUID
    revision_id: UUID
    revision_number: int
    category: DocumentCategory
    declared_type: DocumentType
    display_name: str
    original_filename: str
    sha256: str
    file_size_bytes: int
    archived: bool
    associated: bool


class DocumentAssociation(Record):
    document_id: UUID
    revision_id: UUID
    target_id: UUID
    category: DocumentCategory


def _open_document(session: Session, document_id: UUID) -> Document:
    document = require(session, Document, document_id)
    if document.archived_at is not None:
        raise conflict("An archived document cannot be changed.")
    return document


class DocumentService:
    def __init__(self, context: ServiceContext, storage: LocalStorage) -> None:
        self._context = context
        self._storage = storage

    def _compensate(
        self,
        category: DocumentCategory,
        managed: ManagedFile,
        original: BaseException,
    ) -> None:
        # An independent writer snapshot waits out any ambiguous commit. Keep the
        # file if a revision exists or if committed state cannot be established.
        try:
            with self._context.operation(write=True) as session:
                if not DocumentRepository(session).has_managed_file(
                    category, managed.storage_id
                ):
                    self._storage.delete(category, managed.storage_id)
        except StorageError as exc:
            if exc.code != ErrorCode.MANAGED_FILE_NOT_FOUND:
                original.add_note("Managed file cleanup could not be confirmed.")
        except BaseException:
            original.add_note("Managed file cleanup could not be confirmed.")

    @staticmethod
    def _revision(
        session: Session,
        document: Document,
        managed: ManagedFile,
        media_type: str | None,
        previous: DocumentRevision | None = None,
    ) -> DocumentRevision:
        return insert(
            session,
            DocumentRevision(
                document_id=document.id,
                document_category=document.document_category,
                revision_number=previous.revision_number + 1 if previous else 1,
                supersedes_revision_id=previous.id if previous else None,
                storage_id=managed.storage_id,
                relative_path=managed.relative_path.as_posix(),
                original_filename=managed.original_filename,
                file_size_bytes=managed.size_bytes,
                sha256=managed.sha256,
                media_type=media_type,
            ),
        )

    @staticmethod
    def _result(document: Document, revision: DocumentRevision) -> ImportedDocument:
        return ImportedDocument(
            document=DocumentRecord.model_validate(document),
            revision=RevisionRecord.model_validate(revision),
        )

    def _import(
        self,
        target_id: UUID | None,
        source: str | Path | SelectedSource,
        data: DocumentInput,
        category: DocumentCategory,
        *,
        expected_sha256: str | None = None,
    ) -> ImportedDocument:
        policy = category == DocumentCategory.POLICY
        if data.document_type not in (_POLICY_TYPES if policy else _CLAIM_TYPES):
            raise invalid("The document type does not match its ownership category.")
        with self._context.operation() as session:
            self._validate_target(session, category, target_id)
        managed = (
            self._storage.import_file(source, category)
            if expected_sha256 is None
            else self._storage.import_file(
                source, category, expected_sha256=expected_sha256
            )
        )
        try:
            with self._context.operation(write=True) as session:
                self._validate_target(session, category, target_id)
                document = insert(
                    session,
                    Document(
                        document_category=category,
                        document_type=data.document_type,
                        display_name=data.display_name,
                    ),
                )
                revision = self._revision(session, document, managed, data.media_type)
                if target_id is not None:
                    if policy:
                        self._pin(session, target_id, revision)
                    else:
                        session.add(
                            ClaimDocument(claim_id=target_id, document_id=document.id)
                        )
                return self._result(document, revision)
        except BaseException as exc:
            self._compensate(category, managed, exc)
            raise

    @staticmethod
    def _validate_target(
        session: Session, category: DocumentCategory, target_id: UUID | None
    ) -> None:
        if target_id is None:
            return
        if category == DocumentCategory.POLICY:
            draft_version(session, target_id)
        else:
            editable_claim(session, target_id)

    def import_unassociated(
        self,
        source: str | Path | SelectedSource,
        data: DocumentInput,
        category: DocumentCategory,
        *,
        expected_sha256: str | None = None,
    ) -> ImportedDocument:
        """Create a managed revision without granting ownership to a domain record."""
        return self._import(
            None, source, data, category, expected_sha256=expected_sha256
        )

    def import_policy(
        self,
        version_id: UUID,
        source: str | Path | SelectedSource,
        data: DocumentInput,
    ) -> ImportedDocument:
        return self._import(version_id, source, data, DocumentCategory.POLICY)

    def import_claim(
        self,
        claim_id: UUID,
        source: str | Path | SelectedSource,
        data: DocumentInput,
    ) -> ImportedDocument:
        return self._import(claim_id, source, data, DocumentCategory.CLAIM)

    def associate(
        self, revision_id: UUID, category: DocumentCategory, target_id: UUID
    ) -> DocumentAssociation:
        """Attach explicitly. Claims follow the latest revision and policies pin one."""
        with self._context.operation(write=True) as session:
            revision = require(session, DocumentRevision, revision_id)
            document = _open_document(session, revision.document_id)
            if document.document_category != category:
                raise invalid(
                    "The document category must match the association target."
                )
            repo = DocumentRepository(session)
            claim_id = repo.claim_owner(document.id)
            policy_ids = repo.policy_owners(document.id)
            if category == DocumentCategory.CLAIM:
                editable_claim(session, target_id)
                if policy_ids or claim_id not in {None, target_id}:
                    raise conflict("The document already belongs to another owner.")
                latest = repo.latest(document.id)
                if latest is None or latest.id != revision.id:
                    raise conflict(
                        "A claim association must select the latest revision."
                    )
                if claim_id is None:
                    session.add(
                        ClaimDocument(claim_id=target_id, document_id=document.id)
                    )
            else:
                _, period = draft_version(session, target_id)
                if claim_id is not None or policy_ids - {period.policy_id}:
                    raise conflict("The document already belongs to another owner.")
                pinned = repo.policy_pin(target_id, document.id)
                if pinned is not None and pinned.document_revision_id != revision.id:
                    raise conflict("This draft already pins a different revision.")
                if pinned is None:
                    self._pin(session, target_id, revision)
            return DocumentAssociation(
                document_id=document.id,
                revision_id=revision.id,
                target_id=target_id,
                category=category,
            )

    @staticmethod
    def _replacement_target(
        session: Session,
        document_id: UUID,
        policy_version_id: UUID | None,
    ) -> Document:
        document = _open_document(session, document_id)
        repo = DocumentRepository(session)
        owner = repo.claim_owner(document.id)
        policy_owners = repo.policy_owners(document.id)
        if document.document_category == DocumentCategory.CLAIM:
            if owner is None or policy_owners or policy_version_id is not None:
                raise invalid("The document must belong exclusively to its claim.")
            editable_claim(session, owner)
        else:
            if owner is not None or policy_version_id is None:
                raise invalid("Select a draft version of the document's policy.")
            _, period = draft_version(session, policy_version_id)
            if policy_owners != {period.policy_id}:
                raise invalid("A policy document can only be shared within one policy.")
        return document

    @staticmethod
    def _pin(session: Session, version_id: UUID, revision: DocumentRevision) -> None:
        link = DocumentRepository(session).policy_pin(version_id, revision.document_id)
        if link is None:
            session.add(
                PolicyDocument(
                    policy_version_id=version_id,
                    document_id=revision.document_id,
                    document_revision_id=revision.id,
                )
            )
        else:
            link.document_revision_id = revision.id

    def replace(
        self,
        document_id: UUID,
        source: str | Path,
        *,
        policy_version_id: UUID | None = None,
        media_type: str | None = None,
    ) -> RevisionRecord:
        if media_type is not None and (not media_type.strip() or len(media_type) > 100):
            raise invalid("Media type must contain 1 to 100 characters.")
        with self._context.operation() as session:
            category = self._replacement_target(
                session, document_id, policy_version_id
            ).document_category
        managed = self._storage.import_file(source, category)
        try:
            with self._context.operation(write=True) as session:
                document = self._replacement_target(
                    session, document_id, policy_version_id
                )
                previous = DocumentRepository(session).latest(document.id)
                if previous is None:
                    raise conflict("A replacement requires an existing revision.")
                revision = self._revision(
                    session, document, managed, media_type, previous
                )
                if policy_version_id is not None:
                    self._pin(session, policy_version_id, revision)
                return RevisionRecord.model_validate(revision)
        except BaseException as exc:
            self._compensate(category, managed, exc)
            raise

    def pin_policy_revision(
        self, version_id: UUID, revision_id: UUID
    ) -> RevisionRecord:
        with self._context.operation(write=True) as session:
            revision = require(session, DocumentRevision, revision_id)
            if revision.document_category != DocumentCategory.POLICY:
                raise invalid("A policy version can only pin policy documents.")
            self._replacement_target(session, revision.document_id, version_id)
            self._pin(session, version_id, revision)
            return RevisionRecord.model_validate(revision)

    def unpin_policy_document(self, version_id: UUID, document_id: UUID) -> None:
        """Remove only the specified draft pin. A missing association is not found."""
        with self._context.operation(write=True) as session:
            _, period = draft_version(session, version_id)
            # Archived documents must remain eligible for draft repair.
            document = require(session, Document, document_id)
            repository = DocumentRepository(session)
            owners = repository.policy_owners(document.id)
            if (
                document.document_category != DocumentCategory.POLICY
                or repository.claim_owner(document.id) is not None
                or (owners and owners != {period.policy_id})
            ):
                raise invalid("The document does not belong to the draft's policy.")
            pin = repository.policy_pin(version_id, document.id)
            if pin is None:
                raise DomainError(ErrorCode.NOT_FOUND)
            session.delete(pin)

    def get(self, document_id: UUID) -> DocumentRecord:
        with self._context.operation() as session:
            return DocumentRecord.model_validate(
                require(session, Document, document_id)
            )

    def discover(
        self,
        *,
        claim_id: UUID | None = None,
        policy_version_id: UUID | None = None,
        document_id: UUID | None = None,
        sha256: str | None = None,
        unassociated_only: bool = False,
        page: Page = DEFAULT_PAGE,
    ) -> list[DocumentCatalogueEntry]:
        """Find latest, pinned, or historical managed revisions."""
        if (
            sum(
                value is not None
                for value in (claim_id, policy_version_id, document_id, sha256)
            )
            + unassociated_only
            > 1
        ):
            raise invalid("Choose one document discovery scope.")
        with self._context.operation() as session:
            if claim_id is not None:
                require(session, Claim, claim_id)
            if policy_version_id is not None:
                require(session, PolicyVersion, policy_version_id)
            if document_id is not None:
                require(session, Document, document_id)
            return [
                DocumentCatalogueEntry(
                    document_id=document.id,
                    revision_id=revision.id,
                    revision_number=revision.revision_number,
                    category=document.document_category,
                    declared_type=document.document_type,
                    display_name=document.display_name,
                    original_filename=revision.original_filename,
                    sha256=revision.sha256,
                    file_size_bytes=revision.file_size_bytes,
                    archived=document.archived_at is not None,
                    associated=associated,
                )
                for document, revision, associated in DocumentRepository(
                    session
                ).discover(
                    claim_id=claim_id,
                    policy_version_id=policy_version_id,
                    document_id=document_id,
                    sha256=sha256,
                    unassociated_only=unassociated_only,
                    limit=page.limit,
                    offset=page.offset,
                )
            ]

    def for_claim(
        self, claim_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[DocumentRecord]:
        with self._context.operation() as session:
            require(session, Claim, claim_id)
            rows = session.scalars(
                select(Document)
                .join(ClaimDocument, ClaimDocument.document_id == Document.id)
                .where(ClaimDocument.claim_id == claim_id)
                .order_by(Document.display_name, Document.id)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [DocumentRecord.model_validate(row) for row in rows]

    def for_policy_version(
        self, version_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[PinnedDocument]:
        with self._context.operation() as session:
            require(session, PolicyVersion, version_id)
            rows = session.execute(
                select(Document, PolicyDocument.document_revision_id)
                .join(PolicyDocument, PolicyDocument.document_id == Document.id)
                .where(PolicyDocument.policy_version_id == version_id)
                .order_by(Document.display_name, Document.id)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [
                PinnedDocument(
                    document=DocumentRecord.model_validate(row), revision_id=revision_id
                )
                for row, revision_id in rows
            ]

    def revisions(
        self, document_id: UUID, *, page: Page = DEFAULT_PAGE
    ) -> list[RevisionRecord]:
        with self._context.operation() as session:
            require(session, Document, document_id)
            rows = session.scalars(
                select(DocumentRevision)
                .where(DocumentRevision.document_id == document_id)
                .order_by(DocumentRevision.revision_number.desc())
                .limit(page.limit)
                .offset(page.offset)
            )
            return [RevisionRecord.model_validate(row) for row in rows]

    def revision(self, revision_id: UUID) -> RevisionRecord:
        with self._context.operation() as session:
            return RevisionRecord.model_validate(
                require(session, DocumentRevision, revision_id)
            )

    def current_claim_revision(self, document_id: UUID) -> RevisionRecord:
        with self._context.operation() as session:
            document = require(session, Document, document_id)
            repo = DocumentRepository(session)
            if (
                document.document_category != DocumentCategory.CLAIM
                or repo.claim_owner(document_id) is None
            ):
                raise invalid("Only a claim document has a current claim revision.")
            revision = repo.latest(document_id)
            if revision is None:
                raise conflict("The document has no revision.")
            return RevisionRecord.model_validate(revision)

    def lookup(self, revision_id: UUID) -> Path:
        revision = self.revision(revision_id)
        return self._storage.verify(
            revision.document_category,
            revision.storage_id,
            size=revision.file_size_bytes,
            checksum=revision.sha256,
        )

    def archive(self, document_id: UUID) -> DocumentRecord:
        with self._context.operation(write=True) as session:
            document = _open_document(session, document_id)
            repo = DocumentRepository(session)
            claim_id = repo.claim_owner(document_id)
            if document.document_category == DocumentCategory.CLAIM:
                if repo.policy_owners(document_id):
                    raise invalid(
                        "A claim document must be owned exclusively by its claim."
                    )
                if claim_id is not None:
                    editable_claim(session, claim_id)
            else:
                if claim_id is not None or len(repo.policy_owners(document_id)) > 1:
                    raise invalid("A policy document must be owned by one policy.")
                if (
                    session.scalar(
                        select(PolicyDocument.id)
                        .join(
                            PolicyVersion,
                            PolicyDocument.policy_version_id == PolicyVersion.id,
                        )
                        .where(
                            PolicyDocument.document_id == document_id,
                            PolicyVersion.status == PolicyVersionStatus.PUBLISHED,
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    raise conflict(
                        "A document pinned to a published version cannot be archived."
                    )
            document.archived_at = now()
            session.flush()
            return DocumentRecord.model_validate(document)

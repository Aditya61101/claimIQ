"""Application operations for persisted extraction of managed revisions."""

import stat
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.domain.enums import DocumentType
from claimiq.extraction.ingestion import (
    AnchorPage,
    ContentPage,
    ExtractionRecord,
    ExtractionStatus,
    Issue,
    RawBatch,
    RawReceipt,
    StartExtraction,
    UnitReceipt,
)
from claimiq.extraction.local import (
    LOCAL_PROVIDER,
    canonical_bytes,
    layout_for,
    read_local,
    verify,
)
from claimiq.extraction.structured import (
    CONTRACTS,
    StructuredContract,
    StructuredReceipt,
    StructuredResult,
    StructuredSubmission,
)
from claimiq.extraction.types import (
    MAX_UNITS,
    ClassificationState,
    ContentMode,
    ExtractionState,
    Origin,
    Verification,
)
from claimiq.models import Document, DocumentExtraction, DocumentRevision, ExtractedPage
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.services.common import (
    ServiceContext,
    conflict,
    insert,
    invalid,
    now,
    require,
)
from claimiq.services.contracts import DEFAULT_PAGE, Page
from claimiq.services.extraction_content import (
    accept_units,
    copy_units,
    describe_coverage,
    load_units,
    verify_units,
)
from claimiq.services.extraction_facts import (
    UNANCHORED_REVIEW,
    accept_facts,
    facts_result,
)
from claimiq.storage.local import DocumentCategory, LocalStorage

_CONTENT_PAGE = Page(limit=8)
_DEFAULT_START = StartExtraction()
_TRANSITIONS = {
    ExtractionState.DRAFT: {
        ExtractionState.INGESTING,
        ExtractionState.REVIEW_REQUIRED,
        ExtractionState.CANCELLED,
    },
    ExtractionState.INGESTING: {
        ExtractionState.REVIEW_REQUIRED,
        ExtractionState.FINALIZED,
        ExtractionState.CANCELLED,
    },
    ExtractionState.REVIEW_REQUIRED: {
        ExtractionState.INGESTING,
        ExtractionState.FINALIZED,
        ExtractionState.CANCELLED,
    },
    ExtractionState.FINALIZED: set(),
    ExtractionState.CANCELLED: set(),
}


def _transition(row: DocumentExtraction, state: ExtractionState) -> None:
    if state is row.state:
        return
    if state not in _TRANSITIONS[row.state]:
        raise conflict("The current extraction state does not permit this transition.")
    row.state = state
    row.updated_at = now()
    if state in {ExtractionState.FINALIZED, ExtractionState.CANCELLED}:
        row.closed_at = row.updated_at


def _ingesting(row: DocumentExtraction) -> None:
    _transition(row, ExtractionState.INGESTING)
    row.updated_at = now()


def _check_content_selector(
    page: Page, position: int | None, segment_position: int | None = None
) -> None:
    if page.limit > _CONTENT_PAGE.limit:
        raise invalid("Read at most eight source units per content page.")
    if (
        (position is not None and not 1 <= position <= MAX_UNITS)
        or (
            segment_position is not None
            and (position is None or not 1 <= segment_position <= 128)
        )
        or (position is not None and page.offset != 0)
    ):
        raise invalid("Select a valid unit and segment position without an offset.")


def _unit_receipts(
    repo: ExtractionRepository, extraction_id: UUID, units: list[ExtractedPage]
) -> tuple[UnitReceipt, ...]:
    anchors = repo.anchors(extraction_id, [unit.id for unit in units])
    return tuple(
        UnitReceipt(
            position=unit.position, unit_id=unit.id, segment_ids=anchors[unit.id]
        )
        for unit in units
    )


def _revision_key(revision: DocumentRevision) -> tuple:
    return (
        revision.id,
        revision.document_id,
        revision.document_category,
        revision.storage_id,
        revision.relative_path,
        revision.file_size_bytes,
        revision.sha256,
    )


def _file_key(path: Path) -> tuple:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND) from None
    except OSError as exc:
        raise StorageError() from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True, slots=True)
class _VerifiedRevision:
    path: Path
    revision_key: tuple
    file_key: tuple


def verify_managed_revision(
    storage: LocalStorage, revision: DocumentRevision
) -> _VerifiedRevision:
    path = storage.lookup(revision.document_category, revision.storage_id)
    before = _file_key(path)
    path = verify(storage, revision)
    if _file_key(path) != before:
        raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
    return _VerifiedRevision(path, _revision_key(revision), before)


def recheck_managed_revision(
    storage: LocalStorage, revision: DocumentRevision, checked: _VerifiedRevision
) -> None:
    path = storage.lookup(revision.document_category, revision.storage_id)
    if (
        checked.revision_key != _revision_key(revision)
        or checked.path != path
        or checked.file_key != _file_key(path)
    ):
        raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)


def _record(
    document: Document, row: DocumentExtraction, revision: DocumentRevision
) -> ExtractionRecord:
    return ExtractionRecord(
        id=row.id,
        document_id=revision.document_id,
        document_revision_id=row.document_revision_id,
        document_category=revision.document_category,
        declared_type=document.document_type,
        revision_sha256=revision.sha256,
        version=row.version,
        raw_schema_version=row.raw_schema_version,
        previous_extraction_id=row.previous_extraction_id,
        classification=row.classification,
        mode=row.mode,
        layout=row.layout,
        state=row.state,
        created_at=row.created_at,
        updated_at=row.updated_at,
        closed_at=row.closed_at,
    )


def _status(
    session: Session, row: DocumentExtraction, revision: DocumentRevision
) -> ExtractionStatus:
    repo = ExtractionRepository(session)
    coverage, issues = describe_coverage(
        row, repo.coverage(row.id), revision.document_category
    )
    stored_issues = repo.structured_issues(row.id)
    if stored_issues is None:
        supported = (row.classification, 1) in CONTRACTS
        structured_status = "MISSING" if supported else "NOT_SUPPORTED"
        if supported:
            issues.append(Issue(code="STRUCTURED_FACTS_MISSING", blocking=True))
    else:
        structured_issues = [Issue.model_validate(item) for item in stored_issues]
        structured_status = (
            "INCOMPLETE"
            if any(issue.blocking for issue in structured_issues)
            else "PRESENT"
        )
        issues.extend(structured_issues)
    if row.mode is ContentMode.EVIDENCE_ONLY and not (
        coverage.extracted_units or stored_issues is not None
    ):
        issues.append(Issue(code="EVIDENCE_ONLY_EMPTY", blocking=True))
    if row.classification == ClassificationState.COMBINED:
        issues.append(Issue(code="COMBINED_DOCUMENT_RAW_ONLY"))
    counts = repo.evidence_counts(row.id)
    if (
        coverage.extracted_units
        and counts[Verification.HOST_REPORTED]
        and not any(
            counts[kind]
            for kind in Verification
            if kind is not Verification.HOST_REPORTED
        )
    ):
        issues.append(UNANCHORED_REVIEW)
    return ExtractionStatus(
        extraction=_record(
            require(session, Document, revision.document_id), row, revision
        ),
        coverage=coverage,
        structured_status=structured_status,
        issues=tuple(issues),
        evidence_counts=counts,
        local_warnings=tuple(row.local_warnings),
    )


def _initial_version(
    session: Session,
    revision: DocumentRevision,
    data: StartExtraction,
) -> ExtractionStatus | None:
    repo = ExtractionRepository(session)
    first = session.scalar(
        repo.versions(revision.id).where(DocumentExtraction.version == 1)
    )
    if first is None:
        return None
    document = require(session, Document, revision.document_id)
    if (first.mode, first.classification) != (
        data.mode,
        data.classification or document.document_type,
    ):
        raise conflict(
            "Use a new extraction version to change the processing contract."
        )
    return _status(session, first, revision)


class ExtractionService:
    def __init__(self, context: ServiceContext, storage: LocalStorage) -> None:
        self._context = context
        self._storage = storage

    def _verify(self, revision: DocumentRevision) -> _VerifiedRevision:
        return verify_managed_revision(self._storage, revision)

    def _recheck(self, revision: DocumentRevision, checked: _VerifiedRevision) -> None:
        recheck_managed_revision(self._storage, revision, checked)

    @staticmethod
    def _get(
        session: Session, extraction_id: UUID
    ) -> tuple[DocumentExtraction, DocumentRevision]:
        row = require(session, DocumentExtraction, extraction_id)
        return row, require(session, DocumentRevision, row.document_revision_id)

    def _get_for_submission(
        self, extraction_id: UUID
    ) -> tuple[DocumentExtraction, DocumentRevision]:
        with self._context.operation() as session:
            row, revision = self._get(session, extraction_id)
            self._require_open(row)
            return row, revision

    @staticmethod
    def _require_open(row: DocumentExtraction, *, local: bool = False) -> None:
        if row.state is ExtractionState.CANCELLED or (
            local and row.state is ExtractionState.FINALIZED
        ):
            raise conflict("The extraction is closed.")

    def _create(
        self,
        revision_id: UUID,
        data: StartExtraction | None,
        *,
        parent_id: UUID | None = None,
        retain_raw: bool = False,
        exclude_positions: frozenset[int] = frozenset(),
    ) -> ExtractionStatus:
        with self._context.operation() as session:
            revision = require(session, DocumentRevision, revision_id)
            if parent_id is None:
                assert data is not None
                if existing := _initial_version(session, revision, data):
                    self._verify(revision)
                    return existing
        checked = self._verify(revision)
        probe = read_local(self._storage, revision, checked.path, probe=True)
        checked = self._verify(revision)
        with self._context.operation(write=True) as session:
            revision = require(session, DocumentRevision, revision_id)
            self._recheck(revision, checked)
            parent = (
                require(session, DocumentExtraction, parent_id) if parent_id else None
            )
            document = require(session, Document, revision.document_id)
            mode = data.mode if data else parent.mode
            classification = (
                (data.classification or document.document_type)
                if data
                else parent.classification
            )
            if (
                mode is ContentMode.EVIDENCE_ONLY
                and revision.document_category is DocumentCategory.POLICY
            ):
                raise invalid("Policy documents require full-content processing.")
            repo = ExtractionRepository(session)
            latest = repo.latest(revision.id)
            if parent is None and latest is not None:
                assert data is not None
                existing = _initial_version(session, revision, data)
                if existing is None:
                    raise conflict(
                        "The extraction history is missing its initial version."
                    )
                return existing
            created_at = now()
            row = insert(
                session,
                DocumentExtraction(
                    document_revision_id=revision.id,
                    version=latest.version + 1 if latest else 1,
                    previous_extraction_id=parent_id,
                    mode=mode,
                    classification=classification,
                    layout=layout_for(checked.path),
                    state=ExtractionState.DRAFT,
                    created_at=created_at,
                    updated_at=created_at,
                    local_warnings=list(probe.warnings),
                    known_units=probe.unit_count
                    or (parent.known_units if parent else None),
                    claimed_units=parent.claimed_units
                    if parent and retain_raw
                    else None,
                ),
            )
            if retain_raw and copy_units(session, parent, row, exclude_positions):
                _ingesting(row)
            session.flush()
            return _status(session, row, revision)

    def start(
        self, revision_id: UUID, data: StartExtraction = _DEFAULT_START
    ) -> ExtractionStatus:
        return self._create(revision_id, data)

    def new_version(
        self,
        extraction_id: UUID,
        data: StartExtraction | None = None,
        *,
        retain_raw: bool = False,
        exclude_positions: frozenset[int] = frozenset(),
    ) -> ExtractionStatus:
        if (exclude_positions and not retain_raw) or any(
            type(value) is not int or not 1 <= value <= MAX_UNITS
            for value in exclude_positions
        ):
            raise invalid(
                "Excluded positions must be valid positions in retained raw content."
            )
        with self._context.operation() as session:
            row = require(session, DocumentExtraction, extraction_id)
            revision_id = row.document_revision_id
        return self._create(
            revision_id,
            data,
            parent_id=extraction_id,
            retain_raw=retain_raw,
            exclude_positions=exclude_positions,
        )

    def status(self, extraction_id: UUID) -> ExtractionStatus:
        with self._context.operation() as session:
            return _status(session, *self._get(session, extraction_id))

    def list(
        self,
        revision_id: UUID | None = None,
        *,
        unfinished_only: bool = False,
        page: Page = DEFAULT_PAGE,
    ) -> list[ExtractionRecord]:
        with self._context.operation() as session:
            if revision_id is not None:
                require(session, DocumentRevision, revision_id)
            repo = ExtractionRepository(session)
            order = (
                (DocumentExtraction.version.desc(),)
                if revision_id is not None
                else (
                    DocumentExtraction.updated_at.desc(),
                    DocumentExtraction.id,
                )
            )
            rows = session.execute(
                repo.summaries(revision_id, unfinished_only=unfinished_only)
                .add_columns(DocumentRevision, Document)
                .join(
                    DocumentRevision,
                    DocumentRevision.id == DocumentExtraction.document_revision_id,
                )
                .join(Document, Document.id == DocumentRevision.document_id)
                .order_by(*order)
                .limit(page.limit)
                .offset(page.offset)
            )
            return [
                _record(document, row, revision) for row, revision, document in rows
            ]

    def submit_raw(self, extraction_id: UUID, batch: RawBatch) -> ExtractionStatus:
        return self._submit_raw(extraction_id, batch, include_anchors=False).status

    def submit_raw_with_receipt(
        self, extraction_id: UUID, batch: RawBatch
    ) -> RawReceipt:
        return self._submit_raw(extraction_id, batch, include_anchors=True)

    def _submit_raw(
        self, extraction_id: UUID, batch: RawBatch, *, include_anchors: bool
    ) -> RawReceipt:
        _, revision = self._get_for_submission(extraction_id)
        checked = self._verify(revision)
        with self._context.operation(write=True) as session:
            row, revision = self._get(session, extraction_id)
            self._require_open(row)
            self._recheck(revision, checked)
            changed, accepted = accept_units(
                session,
                row,
                batch.units,
                origin=batch.origin,
                provider=batch.provider,
                claimed=batch.claimed_unit_count,
            )
            if changed:
                _ingesting(row)
                session.flush()
            submitted = (
                _unit_receipts(ExtractionRepository(session), row.id, accepted)
                if include_anchors
                else ()
            )
            return RawReceipt(
                status=_status(session, row, revision), submitted=submitted
            )

    def run_local(self, extraction_id: UUID) -> ExtractionStatus:
        row, revision = self._get_for_submission(extraction_id)
        self._require_open(row, local=True)
        if row.mode is not ContentMode.FULL:
            raise invalid("Local extraction processes full-content versions.")
        checked = self._verify(revision)
        if row.local_result_sha256:
            return self.status(extraction_id)
        result = read_local(self._storage, revision, checked.path, probe=False)
        checked = self._verify(revision)
        digest = sha256(canonical_bytes(result.model_dump(mode="json"))).hexdigest()
        with self._context.operation(write=True) as session:
            row, revision = self._get(session, extraction_id)
            self._require_open(row, local=True)
            self._recheck(revision, checked)
            if row.local_result_sha256:
                if row.local_result_sha256 != digest:
                    raise conflict(
                        "A concurrent local extraction recorded different content."
                    )
                return _status(session, row, revision)
            changed, _ = accept_units(
                session,
                row,
                result.units,
                origin=Origin.LOCAL,
                provider=LOCAL_PROVIDER,
                known=result.unit_count,
            )
            warnings = list(dict.fromkeys((*row.local_warnings, *result.warnings)))
            if warnings != row.local_warnings or changed:
                row.local_warnings = warnings
                _ingesting(row)
            if result.units:
                row.local_result_sha256 = digest
            session.flush()
            return _status(session, row, revision)

    def get_content(
        self,
        extraction_id: UUID,
        *,
        page: Page = _CONTENT_PAGE,
        position: int | None = None,
        segment_position: int | None = None,
    ) -> ContentPage:
        _check_content_selector(page, position, segment_position)
        with self._context.operation() as session:
            row, revision = self._get(session, extraction_id)
            units, next_offset = load_units(
                ExtractionRepository(session),
                extraction_id,
                offset=page.offset,
                limit=page.limit,
                position=position,
                segment_position=segment_position,
            )
            return ContentPage(
                extraction=_record(
                    require(session, Document, revision.document_id), row, revision
                ),
                units=units,
                next_offset=next_offset,
            )

    def get_anchors(
        self,
        extraction_id: UUID,
        *,
        page: Page = _CONTENT_PAGE,
        position: int | None = None,
    ) -> AnchorPage:
        _check_content_selector(page, position)
        with self._context.operation() as session:
            row = require(session, DocumentExtraction, extraction_id)
            repo = ExtractionRepository(session)
            units = repo.units(
                row.id, offset=page.offset, limit=page.limit + 1, position=position
            )
            return AnchorPage(
                extraction_id=row.id,
                document_revision_id=row.document_revision_id,
                schema_version=row.raw_schema_version,
                units=_unit_receipts(repo, row.id, units[: page.limit]),
                next_offset=page.offset + page.limit
                if len(units) > page.limit
                else None,
            )

    @staticmethod
    def structured_contracts() -> tuple[StructuredContract, ...]:
        return tuple(
            ExtractionService.structured_contract(kind, version)
            for kind, version in CONTRACTS
        )

    @staticmethod
    def structured_contract_keys() -> tuple[tuple[DocumentType, int], ...]:
        return tuple(CONTRACTS)

    @staticmethod
    def structured_contract(kind: DocumentType, version: int = 1) -> StructuredContract:
        contract = CONTRACTS.get((kind, version))
        if contract is None:
            raise invalid(
                "This classification and schema version have no structured contract."
            )
        return StructuredContract(
            document_type=kind,
            schema_version=version,
            json_schema=contract.model_json_schema(),
        )

    def submit_structured(
        self, extraction_id: UUID, data: StructuredSubmission
    ) -> StructuredResult:
        with self._accept_structured(extraction_id, data) as (session, row, _, facts):
            return facts_result(ExtractionRepository(session), row, facts)

    def submit_structured_with_receipt(
        self, extraction_id: UUID, data: StructuredSubmission
    ) -> StructuredReceipt:
        with self._accept_structured(extraction_id, data) as (
            session,
            row,
            revision,
            facts,
        ):
            return StructuredReceipt(
                id=facts.id,
                status=_status(session, row, revision),
                derived_line_sum_minor=facts.derived_line_sum_minor,
            )

    @contextmanager
    def _accept_structured(self, extraction_id: UUID, data: StructuredSubmission):
        _, revision = self._get_for_submission(extraction_id)
        checked = self._verify(revision)
        with self._context.operation(write=True) as session:
            row, revision = self._get(session, extraction_id)
            self._require_open(row)
            self._recheck(revision, checked)
            facts, changed = accept_facts(session, row, data)
            if changed:
                _ingesting(row)
                session.flush()
            yield session, row, revision, facts

    def get_structured(self, extraction_id: UUID) -> StructuredResult | None:
        with self._context.operation() as session:
            row, _ = self._get(session, extraction_id)
            repo = ExtractionRepository(session)
            facts = repo.structured(extraction_id)
            return facts_result(repo, row, facts) if facts else None

    def finalize(self, extraction_id: UUID) -> ExtractionStatus:
        _, revision = self._get_for_submission(extraction_id)
        checked = self._verify(revision)
        with self._context.operation(write=True) as session:
            row, revision = self._get(session, extraction_id)
            self._require_open(row)
            self._recheck(revision, checked)
            repo = ExtractionRepository(session)
            verify_units(repo, row.id, repo.units(row.id))
            status = _status(session, row, revision)
            if row.state is ExtractionState.FINALIZED:
                return status
            state = (
                ExtractionState.REVIEW_REQUIRED
                if any(issue.blocking for issue in status.issues)
                else ExtractionState.FINALIZED
            )
            _transition(row, state)
            session.flush()
            return _status(session, row, revision)

    def cancel(self, extraction_id: UUID) -> ExtractionStatus:
        with self._context.operation(write=True) as session:
            row, revision = self._get(session, extraction_id)
            _transition(row, ExtractionState.CANCELLED)
            session.flush()
            return _status(session, row, revision)

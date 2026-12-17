"""Resolve exact document and policy pin inventories inside service transactions."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.domain.enums import PolicyVersionStatus
from claimiq.extraction.types import ExtractionState
from claimiq.models import (
    Document,
    DocumentExtraction,
    DocumentRevision,
    PolicyDocument,
    PolicyVersion,
)
from claimiq.models.policy_intelligence import PolicyChunkGeneration
from claimiq.models.policy_retrieval import (
    PolicyChunkIndexState,
    PolicyIndexCatalog,
    PolicyRetrievalManifest,
    PolicyRetrievalManifestEntry,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    DocumentScope,
    DraftScope,
    IndexStatus,
    ManifestEntry,
    PinStatus,
    RetrievalManifest,
    RetrievalScope,
    ScopeIdentity,
    ScopeStatus,
    SealManifest,
)
from claimiq.policy_intelligence.retrieval_types import (
    MAX_PINS,
    PROJECTION_VERSION,
    PROJECTION_VERSIONS,
    GapReason,
    IndexIssue,
    IndexState,
)
from claimiq.policy_intelligence.source import digest
from claimiq.policy_intelligence.types import ChunkState
from claimiq.services.common import DomainError, conflict, insert, invalid, require
from claimiq.storage.local import DocumentCategory


def catalog(session: Session) -> PolicyIndexCatalog:
    row = require(session, PolicyIndexCatalog, 1)
    if row.projection_version != PROJECTION_VERSION:
        raise DomainError(
            ErrorCode.POLICY_INDEX_UNAVAILABLE, "Unsupported index profile."
        )
    return row


def index_status(
    index: PolicyChunkIndexState | None,
    generation: PolicyChunkGeneration,
    active: PolicyIndexCatalog,
) -> IndexStatus:
    state = IndexState.UNINDEXED if index is None else index.state
    issue = None if index is None else index.issue
    if index is not None and not active.healthy:
        state, issue = IndexState.UNAVAILABLE, IndexIssue.SHARED_INDEX_CORRUPT
    elif (
        index is not None
        and (
            index.projection_version not in PROJECTION_VERSIONS
            or index.generation_digest != generation.generation_digest
            or index.row_count != generation.chunk_count
        )
        and index.state is IndexState.READY
    ):
        state, issue = IndexState.UNAVAILABLE, IndexIssue.PROJECTION_MISMATCH
    return IndexStatus(
        generation_id=generation.id,
        state=state,
        projection_version=active.projection_version
        if index is None
        else index.projection_version,
        generation_digest=generation.generation_digest,
        corpus_epoch=active.epoch,
        issue=issue,
        projection_digest=None if index is None else index.projection_digest,
        row_count=0 if index is None else index.row_count,
    )


def _pins(
    session: Session,
    version_id: UUID,
    status: PolicyVersionStatus,
) -> tuple[tuple[Document, DocumentRevision], ...]:
    version = require(session, PolicyVersion, version_id)
    if version.status is not status:
        raise conflict(
            "The specified policy version does not have the requested status."
        )
    rows = session.execute(
        select(Document, DocumentRevision)
        .select_from(PolicyDocument)
        .join(Document, Document.id == PolicyDocument.document_id)
        .join(
            DocumentRevision, DocumentRevision.id == PolicyDocument.document_revision_id
        )
        .where(PolicyDocument.policy_version_id == version_id)
        .order_by(PolicyDocument.document_id)
        .limit(MAX_PINS + 1)
    ).all()
    if len(rows) > MAX_PINS:
        raise DomainError(ErrorCode.POLICY_QUERY_LIMIT, "Policy pin inventory limit.")
    if any(
        revision.document_category is not DocumentCategory.POLICY
        for _, revision in rows
    ):
        raise conflict("A policy pin has an invalid category.")
    return tuple((document, revision) for document, revision in rows)


def _generations(
    session: Session, entries: tuple[ManifestEntry, ...]
) -> dict[UUID, PolicyChunkGeneration]:
    selected = [
        entry.generation_id for entry in entries if entry.generation_id is not None
    ]
    if not selected:
        return {}
    rows = {
        generation.id: generation
        for generation in session.scalars(
            select(PolicyChunkGeneration)
            .join(
                DocumentExtraction,
                DocumentExtraction.id == PolicyChunkGeneration.extraction_id,
            )
            .where(
                PolicyChunkGeneration.id.in_(selected),
                PolicyChunkGeneration.state == ChunkState.FINALIZED,
                DocumentExtraction.state == ExtractionState.FINALIZED,
            )
        )
    }
    for entry in entries:
        if entry.generation_id is None:
            continue
        row = rows.get(entry.generation_id)
        if (
            row is None
            or row.generation_digest is None
            or row.document_revision_id != entry.document_revision_id
            or row.revision_sha256 != entry.revision_sha256
        ):
            raise invalid(
                "A selection must identify a finalized generation of its exact pin."
            )
    return rows


def _entry(
    document: Document, revision: DocumentRevision, generation, gap
) -> ManifestEntry:
    return ManifestEntry(
        document_id=document.id,
        document_revision_id=revision.id,
        revision_sha256=revision.sha256,
        generation_id=generation,
        gap=gap,
    )


def _manifest_digest(version: UUID, entries: tuple[ManifestEntry, ...]) -> str:
    return digest(
        [1, str(version), [entry.model_dump(mode="json") for entry in entries]]
    )


def seal(session: Session, request: SealManifest) -> RetrievalManifest:
    pins = _pins(session, request.policy_version_id, PolicyVersionStatus.PUBLISHED)
    choices = {choice.revision_id: choice for choice in request.selections}
    if len(choices) != len(request.selections) or set(choices) != {
        rev.id for _, rev in pins
    }:
        raise invalid(
            "A manifest requires one explicit selection or gap for every exact pin."
        )
    entries = tuple(
        _entry(doc, rev, choices[rev.id].generation_id, choices[rev.id].gap)
        for doc, rev in pins
    )
    _generations(session, entries)
    checksum = _manifest_digest(request.policy_version_id, entries)
    row = session.scalar(
        select(PolicyRetrievalManifest).where(
            PolicyRetrievalManifest.policy_version_id == request.policy_version_id,
            PolicyRetrievalManifest.digest == checksum,
        )
    )
    if row is not None:
        existing = read_manifest(session, row.id)
        if existing.entries != entries:
            raise conflict("The existing manifest does not reconstruct its selection.")
        return existing
    row = insert(
        session,
        PolicyRetrievalManifest(
            policy_version_id=request.policy_version_id,
            contract_version=1,
            digest=checksum,
        ),
    )
    session.add_all(
        PolicyRetrievalManifestEntry(
            manifest_id=row.id,
            policy_version_id=row.policy_version_id,
            **entry.model_dump(),
        )
        for entry in entries
    )
    return RetrievalManifest.model_validate(row).model_copy(update={"entries": entries})


def _read_manifest_and_pins(
    session: Session, manifest_id: UUID
) -> tuple[RetrievalManifest, tuple[tuple[Document, DocumentRevision], ...]]:
    row = require(session, PolicyRetrievalManifest, manifest_id)
    items = list(
        session.scalars(
            select(PolicyRetrievalManifestEntry)
            .where(
                PolicyRetrievalManifestEntry.manifest_id == row.id,
            )
            .order_by(PolicyRetrievalManifestEntry.document_id)
            .limit(MAX_PINS + 1)
        )
    )
    entries = tuple(ManifestEntry.model_validate(entry) for entry in items)
    if (
        row.contract_version != 1
        or len(entries) > MAX_PINS
        or _manifest_digest(row.policy_version_id, entries) != row.digest
    ):
        raise conflict("The persisted manifest fails integrity validation.")
    pins = _pins(session, row.policy_version_id, PolicyVersionStatus.PUBLISHED)
    if tuple(
        (e.document_id, e.document_revision_id, e.revision_sha256) for e in entries
    ) != tuple((doc.id, rev.id, rev.sha256) for doc, rev in pins):
        raise conflict("The published inventory differs from its sealed manifest.")
    manifest = RetrievalManifest.model_validate(row).model_copy(
        update={"entries": entries}
    )
    return manifest, pins


def read_manifest(session: Session, manifest_id: UUID) -> RetrievalManifest:
    return _read_manifest_and_pins(session, manifest_id)[0]


@dataclass(frozen=True, slots=True)
class ResolvedScope:
    identity: ScopeIdentity
    pins: tuple[PinStatus, ...]
    authorized: dict[UUID, PinStatus]
    manifest_digest: str | None = None

    def status(self) -> ScopeStatus:
        gaps = tuple(
            pin for pin in self.pins if pin.index_state is not IndexState.READY
        )
        searchable = len(self.pins) - len(gaps)
        if not self.pins:
            coverage = "EMPTY"
        elif not searchable:
            coverage = "UNAVAILABLE"
        elif gaps:
            coverage = "PARTIAL"
        else:
            coverage = "COMPLETE"
        return ScopeStatus(
            pinned=len(self.pins),
            selected=sum(pin.generation_id is not None for pin in self.pins),
            searchable=searchable,
            index_coverage=coverage,
            gap_count=len(gaps),
            gaps=gaps[:8],
            omitted_gap_details=max(0, len(gaps) - 8),
            inventory_basis="EXACT_DOCUMENT"
            if self.identity.kind == "document"
            else "PERSISTED_PINS",
        )


def resolve(
    session: Session, scope: RetrievalScope, active: PolicyIndexCatalog
) -> ResolvedScope:
    manifest_digest = None
    if isinstance(scope, DocumentScope):
        revision = require(session, DocumentRevision, scope.revision_id)
        if revision.document_category is not DocumentCategory.POLICY:
            raise invalid("Only a policy revision is eligible for policy retrieval.")
        pins = ((require(session, Document, revision.document_id), revision),)
        entries = (_entry(*pins[0], scope.generation_id, None),)
    elif isinstance(scope, DraftScope):
        pins = _pins(session, scope.policy_version_id, PolicyVersionStatus.DRAFT)
        choices = {item.revision_id: item.generation_id for item in scope.selections}
        if len(choices) != len(scope.selections) or choices.keys() - {
            rev.id for _, rev in pins
        }:
            raise conflict("Draft selections no longer match the exact pin inventory.")
        entries = tuple(
            _entry(
                doc,
                rev,
                choices.get(rev.id),
                None if rev.id in choices else GapReason.GENERATION_UNSELECTED,
            )
            for doc, rev in pins
        )
    else:
        manifest, pins = _read_manifest_and_pins(session, scope.manifest_id)
        if manifest.policy_version_id != scope.policy_version_id:
            raise invalid("The manifest belongs to another policy version.")
        entries = manifest.entries
        manifest_digest = manifest.digest
    generations = _generations(session, entries)
    indexed = (
        {
            item.generation_id: item
            for item in session.scalars(
                select(PolicyChunkIndexState).where(
                    PolicyChunkIndexState.generation_id.in_(generations)
                )
            )
        }
        if generations
        else {}
    )
    result = []
    authorized = {}
    for (doc, _), entry in zip(pins, entries, strict=True):
        archived = isinstance(scope, DraftScope) and doc.archived_at is not None
        generation = generations.get(entry.generation_id)
        state = IndexState.UNINDEXED
        issue = entry.gap.value if entry.gap else None
        if archived:
            state, issue = IndexState.UNAVAILABLE, "ARCHIVED_DRAFT_DOCUMENT"
        elif generation is not None:
            physical = index_status(indexed.get(generation.id), generation, active)
            state = physical.state
            issue = (
                physical.issue.value
                if physical.issue
                else ("INDEX_UNINDEXED" if state is IndexState.UNINDEXED else None)
            )
        pin = PinStatus(
            **entry.model_dump(), role=doc.document_type, index_state=state, issue=issue
        )
        result.append(pin)
        if generation is not None and not archived:
            authorized[generation.id] = pin
    identity = ScopeIdentity(
        **scope.model_dump(exclude={"selections"}),
        digest=digest(
            [
                scope.model_dump(mode="json", exclude={"selections"}),
                [entry.model_dump(mode="json") for entry in entries],
                [doc.archived_at is not None for doc, _ in pins]
                if isinstance(scope, DraftScope)
                else [],
            ]
        ),
    )
    return ResolvedScope(identity, tuple(result), authorized, manifest_digest)

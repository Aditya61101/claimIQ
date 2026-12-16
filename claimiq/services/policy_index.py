"""Materialize and verify the rebuildable policy FTS projection."""

import sqlite3
from unicodedata import normalize
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.extraction.types import ExtractionState
from claimiq.models import DocumentExtraction
from claimiq.models.policy_intelligence import PolicyChunkGeneration
from claimiq.models.policy_retrieval import PolicyChunkIndexState, PolicyIndexCatalog
from claimiq.policy_intelligence.retrieval_contracts import IndexStatus
from claimiq.policy_intelligence.retrieval_types import (
    ENRICHED_PROJECTION_VERSION,
    PROJECTION_VERSION,
    IndexIssue,
    IndexState,
)
from claimiq.policy_intelligence.source import SourceCatalog, digest
from claimiq.policy_intelligence.types import ChunkState
from claimiq.repositories.policy_intelligence import PolicyChunkRepository
from claimiq.services.common import (
    DomainError,
    ServiceContext,
    conflict,
    invalid,
    require,
)
from claimiq.services.policy_intelligence import (
    load_chunk_source,
    verify_finalized_partition,
)
from claimiq.services.policy_scopes import catalog, index_status

ProjectionRow = tuple[int, str, str, str]
MAX_PROJECTION_BYTES = 16 * 1024 * 1024

_ROWS = """
SELECT f.rowid, f.body, f.source_labels, f.host_terms
FROM policy_chunks AS c JOIN policy_fts AS f ON f.rowid = c.row_key
WHERE c.generation_id = ? ORDER BY c.ordinal
"""


def _text(value: str) -> str:
    return " ".join(normalize("NFC", value).replace("\0", " ").split())


def projection_fields(pieces, metadata, enriched: bool) -> tuple[str, str, str]:
    body = _text("\n".join(piece.text for piece in pieces))
    labels = metadata.source_labels()
    headings = _text(" ".join(dict.fromkeys(label.label for label in labels if label)))
    annotations = metadata.annotations
    host = (
        _text(
            " ".join(
                dict.fromkeys(
                    (
                        *annotations.search_terms,
                        *annotations.topics,
                        annotations.inferred_section or "",
                        annotations.inferred_clause or "",
                    )
                )
            )
        )
        if enriched
        else ""
    )
    return body, headings, host


def verify_ranked_projection(session: Session, batch, chunks) -> None:
    """Check returned FTS candidates against their exact canonical projection."""
    if not chunks:
        return
    placeholders = ", ".join("?" for _ in chunks)
    statement = f"""
        SELECT f.rowid, f.body, f.source_labels, f.host_terms, i.projection_version
        FROM policy_fts AS f
        JOIN policy_chunks AS c ON c.row_key=f.rowid
        JOIN policy_chunk_index_state AS i ON i.generation_id=c.generation_id
        WHERE f.rowid IN ({placeholders})
    """
    actual = {
        row[0]: tuple(row[1:])
        for row in session.connection().exec_driver_sql(statement, tuple(chunks))
    }
    for key, chunk in chunks.items():
        stored = actual.get(key)
        if stored is None:
            raise conflict("A ranked policy index row is missing.")
        expected = projection_fields(
            batch.canonical(chunk),
            batch.metadata[key],
            stored[3] == ENRICHED_PROJECTION_VERSION,
        )
        if stored[:3] != expected:
            raise conflict("A ranked policy index row differs from its source.")


def project(
    session: Session, generation: PolicyChunkGeneration, enriched: bool = False
) -> tuple[ProjectionRow, ...]:
    source = load_chunk_source(session, generation.extraction_id)
    items = PolicyChunkRepository(session).generation_chunks(generation.id)
    chunks = tuple(chunk for _, chunk in items)
    source_catalog = SourceCatalog(
        generation.extraction_id, generation.document_revision_id, source
    )
    verify_finalized_partition(generation, source_catalog, chunks)
    rows = []
    size = 0
    for row, chunk in items:
        body, headings, host = projection_fields(
            (source.piece(span) for span in chunk.spans), chunk.metadata, enriched
        )
        size += sum(len(field.encode("utf-8")) for field in (body, headings, host))
        if size > MAX_PROJECTION_BYTES:
            raise DomainError(ErrorCode.POLICY_QUERY_LIMIT, "Projection byte budget.")
        rows.append((row.row_key, body, headings, host))
    return tuple(rows)


def _matches(db: Connection, index: PolicyChunkIndexState) -> bool:
    rows = [tuple(row) for row in db.exec_driver_sql(_ROWS, (index.generation_id.hex,))]
    return len(rows) == index.row_count and digest(rows) == index.projection_digest


def _epoch(index: PolicyChunkIndexState | None) -> int | None:
    return None if index is None else index.epoch


def _corruption(exc: DBAPIError) -> bool:
    return getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    }


def _integrity(db: Connection) -> None:
    db.exec_driver_sql(
        "INSERT INTO policy_fts(policy_fts, rank) VALUES ('integrity-check', 1)"
    )


def _quarantine(session: Session, active: PolicyIndexCatalog) -> None:
    if active.healthy:
        active.healthy = False
        active.epoch += 1
        session.execute(
            update(PolicyChunkIndexState)
            .where(PolicyChunkIndexState.state == IndexState.READY)
            .values(
                state=IndexState.UNAVAILABLE,
                epoch=active.epoch,
                issue=IndexIssue.SHARED_INDEX_CORRUPT,
            )
        )


def _store(
    session: Session,
    generation: PolicyChunkGeneration,
    active: PolicyIndexCatalog,
    index: PolicyChunkIndexState | None,
    *,
    state: IndexState,
    count: int,
    checksum: str | None,
    issue: IndexIssue | None,
    projection_version: int = PROJECTION_VERSION,
) -> PolicyChunkIndexState:
    active.epoch += 1
    if index is None:
        index = PolicyChunkIndexState(generation_id=generation.id)
        session.add(index)
    index.epoch = active.epoch
    index.state = state
    index.row_count = count
    index.projection_digest = checksum
    index.issue = issue
    index.projection_version = projection_version
    index.generation_digest = generation.generation_digest
    return index


def _finalized(session: Session, generation_id: UUID) -> PolicyChunkGeneration:
    generation = require(session, PolicyChunkGeneration, generation_id)
    source = require(session, DocumentExtraction, generation.extraction_id)
    if (
        generation.state is not ChunkState.FINALIZED
        or generation.generation_digest is None
        or source.state is not ExtractionState.FINALIZED
    ):
        raise invalid("Index preparation requires finalized source and chunks.")
    return generation


def _recover_shared(db: Connection) -> None:
    db.exec_driver_sql("INSERT INTO policy_fts(policy_fts) VALUES ('rebuild')")
    db.exec_driver_sql("""
        DELETE FROM policy_fts WHERE rowid IN (
            SELECT f.rowid FROM policy_fts f
            LEFT JOIN policy_chunks c ON c.row_key=f.rowid
            LEFT JOIN policy_chunk_index_state i ON i.generation_id=c.generation_id
            WHERE i.generation_id IS NULL
        )
    """)
    _integrity(db)


class PolicyIndex:
    def __init__(self, context: ServiceContext) -> None:
        self._context = context

    def readiness(self, generation_id: UUID) -> IndexStatus:
        with self._context.operation() as session:
            generation = require(session, PolicyChunkGeneration, generation_id)
            index = session.get(PolicyChunkIndexState, generation_id)
            return index_status(index, generation, catalog(session))

    def verify(self, generation_id: UUID) -> IndexStatus:
        with self._context.operation(write=True) as session:
            generation = _finalized(session, generation_id)
            active = catalog(session)
            index = session.get(PolicyChunkIndexState, generation.id)
            db = session.connection()
            try:
                with db.begin_nested():
                    _integrity(db)
                    orphan = db.exec_driver_sql("""
                        SELECT 1 FROM policy_fts f
                        LEFT JOIN policy_chunks c ON c.row_key=f.rowid
                        LEFT JOIN policy_chunk_index_state i
                            ON i.generation_id=c.generation_id
                        WHERE i.generation_id IS NULL LIMIT 1
                    """).first()
                    if orphan:
                        _quarantine(session, active)
                    elif (
                        index is not None
                        and index.state is IndexState.READY
                        and (
                            index_status(index, generation, active).state
                            is not IndexState.READY
                            or not _matches(db, index)
                        )
                    ):
                        _store(
                            session,
                            generation,
                            active,
                            index,
                            state=IndexState.UNAVAILABLE,
                            count=index.row_count,
                            checksum=index.projection_digest,
                            issue=IndexIssue.PROJECTION_MISMATCH,
                            projection_version=index.projection_version,
                        )
            except DBAPIError as exc:
                if not _corruption(exc):
                    raise
                _quarantine(session, active)
            return index_status(index, generation, active)

    def build(
        self,
        generation_id: UUID,
        *,
        replace: bool = False,
        enriched: bool | None = None,
    ) -> IndexStatus:
        with self._context.operation() as session:
            generation = _finalized(session, generation_id)
            index = session.get(PolicyChunkIndexState, generation.id)
            active = catalog(session)
            witness = _epoch(index)
            if enriched is None:
                enriched = (
                    index is not None
                    and index.projection_version == ENRICHED_PROJECTION_VERSION
                )
            profile = ENRICHED_PROJECTION_VERSION if enriched else PROJECTION_VERSION
            if (
                not replace
                and index_status(index, generation, active).state is IndexState.READY
                and index.projection_version == profile
            ):
                return index_status(index, generation, active)
        try:
            with self._context.operation() as session:
                # Read source and chunks in one snapshot without holding a writer lock.
                rows = project(session, generation, enriched)
            checksum = digest(rows)
            return self._publish(generation, witness, rows, checksum, profile)
        except DomainError as exc:
            try:
                self._failed(generation_id, witness)
            except DomainError:
                exc.add_note("Index failure status could not be persisted.")
            if exc.code == ErrorCode.PERSISTENCE_ERROR:
                raise DomainError(
                    ErrorCode.POLICY_INDEX_UNAVAILABLE, "Index publication failed."
                ) from exc
            raise

    def _publish(self, observed, witness, rows, checksum, profile) -> IndexStatus:
        with self._context.operation(write=True) as session:
            generation = _finalized(session, observed.id)
            active = catalog(session)
            index = session.get(PolicyChunkIndexState, generation.id)
            if generation.generation_digest != observed.generation_digest:
                raise conflict(
                    "The finalized generation identity changed during projection."
                )
            if _epoch(index) != witness:
                current = index_status(index, generation, active)
                if (
                    current.state is IndexState.READY
                    and current.projection_digest == checksum
                    and current.projection_version == profile
                ):
                    return current
                raise conflict("Index readiness changed during projection.")
            db = session.connection()
            if not active.healthy:
                _recover_shared(db)
                active.healthy = True
            db.exec_driver_sql(
                "DELETE FROM policy_fts WHERE rowid IN"
                " (SELECT row_key FROM policy_chunks WHERE generation_id=?)",
                (generation.id.hex,),
            )
            db.exec_driver_sql(
                "INSERT INTO policy_fts(rowid,body,source_labels,host_terms)"
                " VALUES (?,?,?,?)",
                list(rows),
            )
            index = _store(
                session,
                generation,
                active,
                index,
                state=IndexState.READY,
                count=len(rows),
                checksum=checksum,
                issue=None,
                projection_version=profile,
            )
            if not _matches(db, index):
                raise DomainError(
                    ErrorCode.POLICY_INDEX_UNAVAILABLE,
                    "Projection verification failed.",
                )
            return index_status(index, generation, active)

    def _failed(self, generation_id: UUID, witness: int | None) -> None:
        with self._context.operation(write=True) as session:
            generation = _finalized(session, generation_id)
            active = catalog(session)
            index = session.get(PolicyChunkIndexState, generation.id)
            if _epoch(index) != witness:
                return
            if (
                index is not None
                and index_status(index, generation, active).state is IndexState.READY
            ):
                try:
                    with session.connection().begin_nested():
                        _integrity(session.connection())
                        if _matches(session.connection(), index):
                            return
                except DBAPIError as exc:
                    if not _corruption(exc):
                        raise
                    _quarantine(session, active)
                    return
            _store(
                session,
                generation,
                active,
                index,
                state=IndexState.UNAVAILABLE,
                count=0,
                checksum=None,
                issue=IndexIssue.BUILD_FAILED,
                projection_version=(
                    PROJECTION_VERSION if index is None else index.projection_version
                ),
            )

from collections import Counter
from hashlib import sha256
from uuid import UUID

from sqlalchemy.orm import Session

from claimiq.extraction.ingestion import (
    Coverage,
    Issue,
    SourceUnit,
    StoredSegment,
    StoredUnit,
)
from claimiq.extraction.local import unit_bytes
from claimiq.extraction.types import (
    MAX_BATCH_BYTES,
    MAX_CONTENT_BYTES,
    MAX_SEGMENTS,
    MAX_UNIT_BYTES,
    ContentMode,
    ExtractionState,
    Origin,
    SourceLayout,
    UnitState,
)
from claimiq.models import DocumentExtraction, ExtractedPage, ExtractedSegment
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.services.common import conflict, insert, invalid
from claimiq.storage.local import DocumentCategory


def _validate_slots(
    layout: SourceLayout, unit: SourceUnit, expected: int | None
) -> None:
    if expected is not None and unit.position > expected:
        raise invalid("The source unit lies outside the document's established extent.")
    if layout is SourceLayout.PAGINATED:
        if unit.position != unit.page_number or unit.key != f"page:{unit.position}":
            raise invalid("PDF units require a matching page number and canonical key.")
    elif unit.page_number is not None:
        raise invalid("This source layout does not support physical page numbers.")
    elif layout in {SourceLayout.DOCUMENT, SourceLayout.IMAGE} and (
        unit.position != 1
        or unit.key
        != {SourceLayout.DOCUMENT: "document", SourceLayout.IMAGE: "image"}[layout]
    ):
        raise invalid("The source layout has a single canonical logical unit.")


def accept_units(
    session: Session,
    row: DocumentExtraction,
    units: tuple[SourceUnit, ...],
    *,
    origin: Origin,
    provider: str | None,
    claimed: int | None = None,
    known: int | None = None,
) -> tuple[bool, list[ExtractedPage]]:
    repo = ExtractionRepository(session)
    accepted = repo.units(row.id)
    if (claimed is not None and row.claimed_units not in {None, claimed}) or (
        known is not None and row.known_units not in {None, known}
    ):
        raise conflict("The source unit count conflicts with the accepted count.")
    known_count, claimed_count = known or row.known_units, claimed or row.claimed_units
    if known_count is not None and claimed_count not in {None, known_count}:
        raise conflict("The claimed source extent conflicts with independent coverage.")
    expected = known_count or claimed_count
    if accepted and expected is not None and accepted[-1].position > expected:
        raise conflict("The count excludes previously submitted content.")

    by_position = {unit.position: unit for unit in accepted}
    positions = set()
    keys = {unit.source_key: unit.position for unit in accepted}
    size = 0
    pending = []
    for unit in units:
        _validate_slots(row.layout, unit, expected)
        if (
            unit.position in positions
            or keys.get(unit.key, unit.position) != unit.position
        ):
            raise invalid("Source unit positions and keys must be unique.")
        positions.add(unit.position)
        keys[unit.key] = unit.position
        payload = unit_bytes(unit, origin, provider)
        digest = sha256(payload).hexdigest()
        size += len(payload)
        if len(payload) > MAX_UNIT_BYTES or (
            origin is not Origin.LOCAL and size > MAX_BATCH_BYTES
        ):
            raise invalid("Raw content exceeds the batch or source unit limit.")
        existing = by_position.get(unit.position)
        if existing is None:
            pending.append((unit, len(payload), digest))
        elif existing.payload_sha256 != digest:
            raise conflict("This position already has different accepted content.")

    verify_units(
        repo,
        row.id,
        [by_position[unit.position] for unit in units if unit.position in by_position],
    )
    changed = bool(pending) or (known_count, claimed_count) != (
        row.known_units,
        row.claimed_units,
    )
    if not changed:
        return False, [by_position[unit.position] for unit in units]
    if row.state is ExtractionState.FINALIZED:
        raise conflict("Finalized content can only be changed in a new version.")

    all_bytes = sum(unit.payload_bytes for unit in accepted) + sum(
        item[1] for item in pending
    )
    new_segments = sum(len(unit.segments) for unit, _, _ in pending)
    if (
        all_bytes > MAX_CONTENT_BYTES
        or repo.segment_count(row.id) + new_segments > MAX_SEGMENTS
    ):
        raise invalid("Raw content exceeds the extraction's cumulative limit.")
    row.known_units, row.claimed_units = known_count, claimed_count
    for unit, payload_bytes, digest in pending:
        by_position[unit.position] = _insert_unit(
            session, row.id, unit, origin, provider, payload_bytes, digest
        )
    session.flush()
    return True, [by_position[unit.position] for unit in units]


def _insert_unit(
    session: Session,
    extraction_id: UUID,
    unit: SourceUnit,
    origin: Origin,
    provider: str | None,
    size: int,
    digest: str,
) -> ExtractedPage:
    page = insert(
        session,
        ExtractedPage(
            extraction_id=extraction_id,
            position=unit.position,
            source_key=unit.key,
            page_number=unit.page_number,
            state=unit.state,
            classification=unit.classification,
            content_limited=unit.content_limited,
            warnings=list(unit.warnings),
            origin=origin,
            provider=provider,
            payload_bytes=size,
            payload_sha256=digest,
        ),
    )
    session.add_all(
        [
            ExtractedSegment(
                extraction_id=extraction_id,
                unit_id=page.id,
                position=position,
                method=segment.method,
                text=segment.text,
                cells=segment.table,
                coordinates=segment.coordinates.model_dump()
                if segment.coordinates
                else None,
            )
            for position, segment in enumerate(unit.segments, 1)
        ]
    )
    return page


def _to_unit(row: ExtractedPage, segments: list[ExtractedSegment]) -> StoredUnit:
    return StoredUnit(
        id=row.id,
        position=row.position,
        key=row.source_key,
        page_number=row.page_number,
        state=row.state,
        classification=row.classification,
        content_limited=row.content_limited,
        warnings=row.warnings,
        origin=row.origin,
        provider=row.provider,
        segments=tuple(
            StoredSegment(
                id=segment.id,
                position=segment.position,
                method=segment.method,
                text=segment.text,
                table=segment.cells,
                coordinates=segment.coordinates,
            )
            for segment in segments
        ),
    )


def verify_units(
    repo: ExtractionRepository, extraction_id: UUID, pages: list[ExtractedPage]
) -> tuple[StoredUnit, ...]:
    """Reconstruct full units before trusting their accepted payload receipts."""
    groups = repo.segments(extraction_id, [page.id for page in pages])
    result = []
    for page in pages:
        segments = groups[page.id]
        if page.extraction_id != extraction_id or any(
            segment.position != position
            for position, segment in enumerate(segments, 1)
        ):
            raise conflict("The persisted source unit ownership or order differs.")
        try:
            view = _to_unit(page, segments)
            source = SourceUnit.model_validate(
                view.model_dump(exclude={"id", "origin", "provider", "segments"})
                | {
                    "segments": [
                        segment.model_dump(exclude={"id", "position"})
                        for segment in view.segments
                    ]
                }
            )
            payload = unit_bytes(source, view.origin, view.provider)
        except (ValueError, TypeError) as exc:
            raise conflict("The persisted source unit is invalid.") from exc
        if (
            len(payload) > MAX_UNIT_BYTES
            or len(payload) != page.payload_bytes
            or sha256(payload).hexdigest() != page.payload_sha256
        ):
            raise conflict("The persisted source unit failed its digest check.")
        result.append(view)
    return tuple(result)


def load_units(
    repo: ExtractionRepository,
    extraction_id: UUID,
    *,
    offset: int,
    limit: int,
    position: int | None,
    segment_position: int | None,
) -> tuple[tuple[StoredUnit, ...], int | None]:
    units = repo.units(extraction_id, offset=offset, limit=limit + 1, position=position)
    next_offset = offset + limit if len(units) > limit else None
    units = units[:limit]
    views = verify_units(repo, extraction_id, units)
    if segment_position is not None:
        selected = []
        for unit in views:
            matches = tuple(
                segment
                for segment in unit.segments
                if segment.position == segment_position
            )
            if matches:
                selected.append(unit.model_copy(update={"segments": matches}))
        views = tuple(selected)
    return views, next_offset


def copy_units(
    session: Session,
    parent: DocumentExtraction,
    child: DocumentExtraction,
    excluded: frozenset[int],
) -> bool:
    repo = ExtractionRepository(session)
    pages = [unit for unit in repo.units(parent.id) if unit.position not in excluded]
    views = verify_units(repo, parent.id, pages)
    for page, view in zip(pages, views, strict=True):
        _insert_unit(
            session,
            child.id,
            view,
            page.origin,
            page.provider,
            page.payload_bytes,
            page.payload_sha256,
        )
    session.flush()
    return bool(pages)


def describe_coverage(
    row: DocumentExtraction,
    units: list[tuple[int, UnitState, bool]],
    category: DocumentCategory,
) -> tuple[Coverage, list[Issue]]:
    counts = Counter(state for _, state, _ in units)
    known = row.known_units or row.claimed_units
    missing = tuple(
        sorted(set(range(1, (known or 0) + 1)) - {position for position, _, _ in units})
    )
    accounted = bool(
        known and not missing and "LOCAL_PAGE_LIMIT" not in row.local_warnings
    )
    limited = sum(limited for _, _, limited in units)
    available = bool(
        row.mode is ContentMode.FULL
        and accounted
        and not limited
        and len(units) == counts[UnitState.EXTRACTED] + counts[UnitState.BLANK]
    )
    issues = []
    if row.mode is ContentMode.FULL and not accounted:
        issues.append(Issue(code="RAW_COVERAGE_INCOMPLETE", blocking=True))
    if (
        counts[UnitState.UNREADABLE]
        or counts[UnitState.MISSING]
        or (limited and row.mode is ContentMode.FULL)
    ):
        issues.append(Issue(code="RAW_CONTENT_UNAVAILABLE"))
    if accounted and row.known_units is None:
        issues.append(Issue(code="SOURCE_EXTENT_HOST_REPORTED"))
    return Coverage(
        independently_known_units=row.known_units,
        host_claimed_units=row.claimed_units,
        submitted_units=len(units),
        extracted_units=counts[UnitState.EXTRACTED],
        blank_units=counts[UnitState.BLANK],
        unreadable_units=counts[UnitState.UNREADABLE],
        explicitly_missing_units=counts[UnitState.MISSING],
        limited_units=limited,
        unsubmitted_positions=missing,
        all_units_accounted_for=accounted,
        all_units_available=available,
        indexing_ready=bool(
            category is DocumentCategory.POLICY
            and available
            and row.known_units
            and counts[UnitState.EXTRACTED]
            and row.state is ExtractionState.FINALIZED
        ),
    ), issues

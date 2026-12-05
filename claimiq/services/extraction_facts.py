from decimal import Decimal
from hashlib import sha256
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.domain.money import Money
from claimiq.extraction.ingestion import Issue
from claimiq.extraction.local import canonical_bytes
from claimiq.extraction.structured import (
    CONTRACTS,
    MAX_STRUCTURED_BYTES,
    EvidenceAnchor,
    EvidenceInput,
    EvidenceRecord,
    StructuredResult,
    StructuredSubmission,
    TableCell,
)
from claimiq.extraction.types import ExtractionState, Origin, Verification
from claimiq.extraction.validation import at_path, check_facts, matching_number
from claimiq.models import (
    Currency,
    DocumentExtraction,
    ExtractedPage,
    ExtractedSegment,
    ExtractionEvidence,
    StructuredExtraction,
)
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.services.common import DomainError, conflict, currency, insert, invalid

_VERIFIED = {
    Origin.HOST: Verification.MATCHED_HOST_CONTENT,
    Origin.LOCAL: Verification.MATCHED_LOCAL_TEXT,
    Origin.MANUAL: Verification.MATCHED_MANUAL_CONTENT,
}
UNANCHORED_REVIEW = Issue(code="UNANCHORED_EVIDENCE_WITH_RAW")


class InvalidEvidence(DomainError):
    def __init__(
        self,
        index: int,
        reason: Literal[
            "field_path", "anchor", "quote", "cell", "money_token", "quantity_token"
        ],
    ) -> None:
        self.index = index
        self.reason = reason
        super().__init__(ErrorCode.DOMAIN_INVALID)


def _evidence_text(
    cite: EvidenceInput, segment: ExtractedSegment, index: int
) -> tuple[str, str]:
    if cite.cell is not None:
        try:
            text = (segment.cells or [])[cite.cell.row - 1][cite.cell.column - 1]
        except IndexError:
            raise InvalidEvidence(index, "cell") from None
        if not text.strip():
            raise InvalidEvidence(index, "cell")
        return text, text
    text = segment.text or ""
    assert cite.quote is not None
    if cite.quote not in text:
        raise InvalidEvidence(index, "quote")
    return text, cite.quote


def _verify_evidence(
    cite: EvidenceInput,
    value: object,
    units: dict[UUID, ExtractedPage],
    segments: dict[UUID, ExtractedSegment],
    spec: Currency | None,
    codes: set[str],
    index: int,
) -> Verification:
    anchor = cite.anchor
    if anchor is None:
        return Verification.HOST_REPORTED
    unit, segment = units.get(anchor.unit_id), segments.get(anchor.segment_id)
    if unit is None or segment is None or segment.unit_id != unit.id:
        raise InvalidEvidence(index, "anchor")
    text, quote = _evidence_text(cite, segment, index)
    if cite.field_path.endswith("_minor"):
        assert spec is not None and isinstance(value, int)
        if not matching_number(
            text, quote, Money(value, spec.code), spec.minor_unit, codes
        ):
            raise InvalidEvidence(index, "money_token")
    elif cite.field_path.endswith("/quantity"):
        if not matching_number(text, quote, Decimal(value), 0, set()):
            raise InvalidEvidence(index, "quantity_token")
    return _VERIFIED[unit.origin]


def accept_facts(
    session: Session, extraction: DocumentExtraction, data: StructuredSubmission
) -> tuple[StructuredExtraction, bool]:
    facts = data.facts
    if extraction.classification != facts.document_type:
        raise invalid(
            "The structured contract must match the extraction classification."
        )
    serialized = canonical_bytes(data.model_dump(mode="json"))
    if len(serialized) > MAX_STRUCTURED_BYTES:
        raise invalid("The structured submission exceeds its size limit.")
    digest = sha256(serialized).hexdigest()
    repo = ExtractionRepository(session)
    existing = repo.structured(extraction.id)
    if existing is not None:
        if existing.payload_sha256 == digest:
            return existing, False
        raise conflict(
            "Corrections to accepted facts require a new extraction version."
        )
    if extraction.state is ExtractionState.FINALIZED:
        raise conflict("Finalized facts can only be changed in a new version.")

    payload = facts.model_dump(mode="json")
    spec = (
        currency(session, code, active=False)
        if (code := payload.get("currency_code"))
        else None
    )
    codes = set(session.scalars(select(Currency.code))) if spec is not None else set()
    try:
        issues, derived = check_facts(
            facts, payload, {item.field_path for item in data.evidence}
        )
    except ValueError as exc:
        raise invalid(str(exc)) from None

    anchored_units = {item.anchor.unit_id for item in data.evidence if item.anchor}
    units = {
        unit.id: unit for unit in repo.units(extraction.id) if unit.id in anchored_units
    }
    segments = {
        segment.id: segment
        for group in repo.segments(extraction.id, list(units)).values()
        for segment in group
    }
    verified = []
    for index, cite in enumerate(data.evidence):
        try:
            value = at_path(payload, cite.field_path)
        except ValueError:
            raise InvalidEvidence(index, "field_path") from None
        if (
            value is None
            or isinstance(value, (dict, list))
            or cite.field_path.split("/")[1]
            in {"unresolved", "document_type", "schema_version"}
        ):
            raise InvalidEvidence(index, "field_path")
        verified.append(
            _verify_evidence(cite, value, units, segments, spec, codes, index)
        )

    row = insert(
        session,
        StructuredExtraction(
            extraction_id=extraction.id,
            document_type=facts.document_type,
            schema_version=facts.schema_version,
            payload=payload,
            payload_sha256=digest,
            issues=[issue.model_dump(mode="json") for issue in issues],
            derived_line_sum_minor=derived,
        ),
    )
    session.add_all(
        [
            ExtractionEvidence(
                extraction_id=extraction.id,
                structured_id=row.id,
                position=position,
                unit_id=cite.anchor.unit_id if cite.anchor else None,
                segment_id=cite.anchor.segment_id if cite.anchor else None,
                field_path=cite.field_path,
                quote=cite.quote,
                cell_row=cite.cell.row if cite.cell else None,
                cell_column=cite.cell.column if cite.cell else None,
                verification=verification,
                user_confirmed=cite.user_confirmed,
            )
            for position, (cite, verification) in enumerate(
                zip(data.evidence, verified, strict=True), 1
            )
        ]
    )
    session.flush()
    return row, True


def facts_result(
    repo: ExtractionRepository,
    extraction: DocumentExtraction,
    row: StructuredExtraction,
) -> StructuredResult:
    facts = CONTRACTS[row.document_type, row.schema_version].model_validate(row.payload)
    evidence = tuple(
        EvidenceRecord(
            id=item.id,
            field_path=item.field_path,
            quote=item.quote,
            anchor=EvidenceAnchor(unit_id=item.unit_id, segment_id=item.segment_id)
            if item.segment_id
            else None,
            cell=TableCell(row=item.cell_row, column=item.cell_column)
            if item.cell_row
            else None,
            verification=item.verification,
            user_confirmed=item.user_confirmed,
        )
        for item in repo.evidence(extraction.id)
    )
    issues = [Issue.model_validate(issue) for issue in row.issues]
    if (
        evidence
        and all(item.verification is Verification.HOST_REPORTED for item in evidence)
        and repo.has_readable(extraction.id)
    ):
        issues.append(UNANCHORED_REVIEW)
    return StructuredResult(
        id=row.id,
        extraction_id=extraction.id,
        document_revision_id=extraction.document_revision_id,
        extraction_version=extraction.version,
        created_at=row.created_at,
        facts=facts,
        evidence=evidence,
        issues=tuple(issues),
        derived_line_sum_minor=row.derived_line_sum_minor,
    )

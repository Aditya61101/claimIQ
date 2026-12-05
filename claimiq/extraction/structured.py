"""P0 reported facts and field-level evidence contracts."""

import re
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    StringConstraints,
    model_validator,
)

from claimiq.domain.enums import CoveragePoolType, DocumentType, RelationshipToHolder
from claimiq.extraction.ingestion import (
    ExtractionInput,
    ExtractionStatus,
    Issue,
    Key,
    SchemaVersionOne,
)
from claimiq.extraction.types import Verification
from claimiq.services.contracts import Code, Minor, Record

MAX_STRUCTURED_BYTES = 512 * 1024
MAX_EVIDENCE = 256


def _nonblank(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("Use nonblank text without null characters.")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("Text must contain valid Unicode.") from exc
    return value


FactText = Annotated[
    str, StringConstraints(min_length=1, max_length=2000), AfterValidator(_nonblank)
]
Pointer = Annotated[
    str,
    StringConstraints(
        pattern=r"^(/[a-z][a-z0-9_]*|/(0|[1-9][0-9]*))+$", max_length=160
    ),
]
Quote = Annotated[
    str, StringConstraints(min_length=1, max_length=2048), AfterValidator(_nonblank)
]


def _calendar_date(value: object) -> object:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    raise ValueError("Use an ISO calendar date (YYYY-MM-DD).")


def _quantity(value: object) -> object:
    if type(value) in {int, Decimal} or (
        isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,6})?", value)
    ):
        return Decimal(value)
    raise ValueError("Use a decimal string or integer for quantities.")


CalendarDate = Annotated[date, BeforeValidator(_calendar_date)]
QuantityString = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{1,12}(\.[0-9]{1,6})?$")
]
Quantity = Annotated[
    Decimal,
    BeforeValidator(
        _quantity,
        json_schema_input_type=Annotated[int, Field(ge=0, le=999_999_999_999)]
        | QuantityString,
    ),
    Field(ge=0, max_digits=12, decimal_places=6),
]


class UnresolvedFact(ExtractionInput):
    field_path: Pointer
    reason: Literal["UNKNOWN", "AMBIGUOUS", "UNREADABLE", "NOT_REPORTED"]
    detail: FactText | None = None


class Facts(ExtractionInput):
    schema_version: SchemaVersionOne = 1
    unresolved: tuple[UnresolvedFact, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def unique_unresolved_fields(self) -> Self:
        paths = {item.field_path for item in self.unresolved}
        if len(paths) != len(self.unresolved):
            raise ValueError("An unresolved field may only be recorded once.")
        return self


class LineCoverage(StrEnum):
    UNKNOWN = "UNKNOWN"
    PARTIAL = "PARTIAL"
    COMPLETE = "COMPLETE"


class ExpenseCategory(StrEnum):
    ROOM_AND_BOARD = "ROOM_AND_BOARD"
    CLINICIAN = "CLINICIAN"
    PROCEDURE = "PROCEDURE"
    DIAGNOSTICS = "DIAGNOSTICS"
    MEDICATION = "MEDICATION"
    SUPPLIES = "SUPPLIES"
    ADMINISTRATION = "ADMINISTRATION"
    OTHER = "OTHER"
    UNKNOWN = "UNKNOWN"


class BillLine(ExtractionInput):
    line_id: Key
    original_description: FactText
    category: ExpenseCategory = ExpenseCategory.UNKNOWN
    quantity: Quantity | None = None
    unit_price_minor: Minor | None = None
    reported_amount_minor: Minor | None = None


class BillAdjustment(ExtractionInput):
    kind: Literal["DISCOUNT", "TAX", "DEPOSIT", "ADJUSTMENT"]
    original_description: FactText | None = None
    reported_amount_minor: Minor


class HospitalBill(Facts):
    document_type: Literal[DocumentType.HOSPITAL_BILL] = DocumentType.HOSPITAL_BILL
    patient_name: FactText | None = None
    patient_identifier: FactText | None = None
    hospital_name: FactText | None = None
    hospital_identifier: FactText | None = None
    invoice_number: FactText | None = None
    invoice_date: CalendarDate | None = None
    admission_date: CalendarDate | None = None
    discharge_date: CalendarDate | None = None
    currency_code: Code | None = Field(
        default=None,
        description="ISO code for every *_minor field. Use get_currency for precision.",
    )
    line_items: tuple[BillLine, ...] = Field(default=(), max_length=1000)
    line_item_coverage: LineCoverage = LineCoverage.UNKNOWN
    line_sum_basis: Literal["REPORTED_GROSS", "UNSPECIFIED"] = Field(
        default="UNSPECIFIED",
        description="Set REPORTED_GROSS only if the bill establishes this basis.",
    )
    reported_gross_minor: Minor | None = None
    reported_net_minor: Minor | None = None
    reported_billed_minor: Minor | None = None
    reported_payable_minor: Minor | None = None
    reported_paid_minor: Minor | None = None
    adjustments: tuple[BillAdjustment, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def unique_lines(self) -> Self:
        if len({line.line_id for line in self.line_items}) != len(self.line_items):
            raise ValueError("Bill line identifiers must be unique.")
        return self


class DischargeSummary(Facts):
    document_type: Literal[DocumentType.DISCHARGE_SUMMARY] = (
        DocumentType.DISCHARGE_SUMMARY
    )
    patient_name: FactText | None = None
    patient_identifier: FactText | None = None
    hospital_name: FactText | None = None
    admission_date: CalendarDate | None = None
    discharge_date: CalendarDate | None = None
    reported_diagnosis: FactText | None = None
    reported_procedures: tuple[FactText, ...] = Field(default=(), max_length=100)
    hospitalization_context: FactText | None = None
    treating_clinician: FactText | None = None


class ScheduledMember(ExtractionInput):
    name: FactText
    member_identifier: FactText | None = None
    relationship: RelationshipToHolder | None = None
    reported_entitlement_minor: Minor | None = None


class PolicySchedule(Facts):
    document_type: Literal[DocumentType.POLICY_SCHEDULE] = DocumentType.POLICY_SCHEDULE
    insurer_name: FactText | None = None
    policy_number: FactText | None = None
    policyholder_name: FactText | None = None
    insured_members: tuple[ScheduledMember, ...] = Field(default=(), max_length=100)
    coverage_start_date: CalendarDate | None = None
    coverage_end_date_exclusive: CalendarDate | None = Field(
        default=None, description="First calendar day outside coverage."
    )
    reported_coverage_end_date: CalendarDate | None = None
    reported_end_date_basis: Literal["INCLUSIVE", "EXCLUSIVE", "UNKNOWN"] = "UNKNOWN"
    currency_code: Code | None = None
    coverage_type: FactText | None = None
    entitlement_type: CoveragePoolType | None = None
    reported_sum_insured_minor: Minor | None = None
    reported_shared_entitlement_minor: Minor | None = None


StructuredFacts = Annotated[
    HospitalBill | DischargeSummary | PolicySchedule,
    Field(discriminator="document_type"),
]
CONTRACTS = {
    (DocumentType.HOSPITAL_BILL, 1): HospitalBill,
    (DocumentType.DISCHARGE_SUMMARY, 1): DischargeSummary,
    (DocumentType.POLICY_SCHEDULE, 1): PolicySchedule,
}


class EvidenceAnchor(ExtractionInput):
    unit_id: UUID
    segment_id: UUID


class TableCell(ExtractionInput):
    row: int = Field(strict=True, ge=1, le=128)
    column: int = Field(strict=True, ge=1, le=32)


class EvidenceInput(ExtractionInput):
    model_config = {
        "json_schema_extra": {
            "oneOf": [
                {
                    "required": ["quote"],
                    "properties": {
                        "quote": {"type": "string"},
                        "cell": {"type": "null"},
                    },
                },
                {
                    "required": ["cell", "anchor"],
                    "properties": {
                        "quote": {"type": "null"},
                        "cell": {"type": "object"},
                        "anchor": {"type": "object"},
                    },
                },
            ]
        }
    }
    field_path: Pointer = Field(
        description="JSON pointer to a supplied scalar fact. Array indexes start at 0."
    )
    anchor: EvidenceAnchor | None = None
    quote: Quote | None = None
    cell: TableCell | None = None
    user_confirmed: bool = Field(
        default=False,
        strict=True,
        description="Explicit caller assertion, with no authenticated approval.",
    )

    @model_validator(mode="after")
    def check_reference(self) -> Self:
        if (self.quote is None) == (self.cell is None):
            raise ValueError("Provide one exact quote or one table cell.")
        if self.cell is not None and self.anchor is None:
            raise ValueError("A table cell must reference a persisted segment.")
        return self


class StructuredSubmission(ExtractionInput):
    facts: StructuredFacts
    evidence: tuple[EvidenceInput, ...] = Field(default=(), max_length=MAX_EVIDENCE)


class EvidenceRecord(EvidenceInput):
    id: UUID
    verification: Verification


class StructuredContract(Record):
    document_type: DocumentType
    schema_version: int
    json_schema: dict


class StructuredResult(Record):
    id: UUID
    extraction_id: UUID
    document_revision_id: UUID
    extraction_version: int
    created_at: datetime
    facts: StructuredFacts
    evidence: tuple[EvidenceRecord, ...]
    issues: tuple[Issue, ...]
    derived_line_sum_minor: int | None


class StructuredReceipt(Record):
    id: UUID
    status: ExtractionStatus
    derived_line_sum_minor: int | None

"""Frozen, versioned facts and source selections for hospitalization assessment."""

from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from claimiq.domain.enums import (
    CoverageHistoryStatus,
    CoveragePoolType,
    CoverageTransactionType,
)
from claimiq.evaluation.contracts import (
    Code,
    Contract,
    Digest,
    HistoryProvenance,
    Minor,
    MoneyValue,
    Precision,
)
from claimiq.extraction.ingestion import SchemaVersionOne
from claimiq.extraction.local import canonical_bytes
from claimiq.extraction.structured import (
    CalendarDate,
    EvidenceRecord,
    ExpenseCategory,
    LineCoverage,
    Pointer,
    Quantity,
    StructuredResult,
    TableCell,
)
from claimiq.extraction.types import Method, Origin
from claimiq.policy_intelligence.retrieval_contracts import (
    PolicyEvidence,
    PublishedScope,
    ScopeInspection,
)

from .values import (
    EvidenceRefs as EvidenceRefs,
)
from .values import (
    Expense as Expense,
)
from .values import (
    Issue as Issue,
)
from .values import (
    Key as Key,
)
from .values import (
    Refs as Refs,
)
from .values import (
    ScenarioAssumption as ScenarioAssumption,
)
from .values import (
    Text as Text,
)
from .values import (
    checksum as checksum,
)
from .values import (
    stable_id as stable_id,
)

NonnegativeMinor = Annotated[Minor, Field(ge=0)]
FactField = Literal[
    "ADMISSION",
    "DISCHARGE",
    "INVOICE_DATE",
    "SERVICE_DATE",
    "PAYMENT_DATE",
    "PATIENT_NAME",
    "PATIENT_ID",
    "HOSPITAL_NAME",
    "HOSPITAL_ID",
    "DIAGNOSIS",
]
DATE_FIELDS = {"ADMISSION", "DISCHARGE", "INVOICE_DATE", "SERVICE_DATE", "PAYMENT_DATE"}
FactValue = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
Resolution = Literal[
    "RESOLVED", "PROVISIONAL", "CONFLICTED", "MISSING", "NOT_APPLICABLE"
]
EPISODE = "episode"
CLAIM = "claim"
SNAPSHOT_BYTES = 2 * 1024 * 1024


def unique[T, K](items: tuple[T, ...], key) -> dict[K, T]:
    index = {key(item): item for item in items}
    if len(index) != len(items):
        raise ValueError("Identities must be unique.")
    return index


class UserEvidence(Contract):
    kind: Literal["USER"] = "USER"
    id: Key
    source_id: Key
    role: Literal["FACT", "EXPENSE", "POLICY", "COVERAGE", "RELATIONSHIP"]
    text: Text


class RegisteredEvidence(Contract):
    kind: Literal["REGISTERED"] = "REGISTERED"
    id: Key
    claim_id: UUID
    field: Key
    value: FactValue | Minor
    currency_code: Code | None = None


class RawLocation(Contract):
    revision_id: UUID
    extraction_id: UUID
    unit_id: UUID
    segment_id: UUID


class TextLocation(RawLocation):
    kind: Literal["TEXT"] = "TEXT"
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, gt=0)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start >= self.end or self.end - self.start > 4000:
            raise ValueError("Invalid raw slice extent.")
        return self


class CellLocation(RawLocation):
    kind: Literal["CELL"] = "CELL"
    cell: TableCell


Location = Annotated[TextLocation | CellLocation, Field(discriminator="kind")]


class RawEvidence(Contract):
    kind: Literal["RAW"] = "RAW"
    id: Key
    location: Location
    origin: Origin
    method: Method
    text: Text


class StructuredEvidence(Contract):
    kind: Literal["STRUCTURED"] = "STRUCTURED"
    id: Key
    revision_id: UUID
    extraction_id: UUID
    structured_id: UUID
    path: Pointer
    value: FactValue | Minor
    anchor: EvidenceRecord | None = None
    raw_evidence_id: Key | None = None


class DerivedEvidence(Contract):
    kind: Literal["DERIVED"] = "DERIVED"
    id: Key
    rule: Key
    inputs: EvidenceRefs


class PublishedEvidence(Contract):
    kind: Literal["POLICY"] = "POLICY"
    id: Key
    record: PolicyEvidence


Evidence = Annotated[
    UserEvidence
    | RegisteredEvidence
    | RawEvidence
    | StructuredEvidence
    | DerivedEvidence
    | PublishedEvidence,
    Field(discriminator="kind"),
]


class FactObservation(Contract):
    id: Key
    subject: Key = EPISODE
    field: FactField
    value: FactValue
    evidence: EvidenceRefs
    issuer: Key | None = None
    authority: Literal["REGISTERED", "EXTRACTED", "USER", "HOST", "DERIVED"]
    confirmation: Literal["NONE", "EXTRACTION_ASSERTED", "CLARIFIED"] = "NONE"

    @model_validator(mode="after")
    def typed(self) -> Self:
        if not self.value.strip():
            raise ValueError("A fact cannot be blank.")
        if self.field in DATE_FIELDS:
            if date.fromisoformat(self.value).isoformat() != self.value:
                raise ValueError("Use an ISO calendar date.")
        elif self.issuer is not None and self.field not in {
            "PATIENT_ID",
            "HOSPITAL_ID",
        }:
            raise ValueError("Only identifiers have an issuer.")
        return self


class NormalizedObservation(Contract):
    reported: FactObservation
    normalized: FactValue


class ResolvedFact(Contract):
    id: Key
    subject: Key
    field: FactField
    state: Resolution
    candidates: Refs
    selected: Key | None = None
    value: FactValue | None = None
    rule: Key
    affects: EvidenceRefs
    rejected: Refs = ()
    clarification_id: Key | None = None
    resolution_evidence: Refs = ()


class Episode(Contract):
    id: Literal["episode"] = EPISODE
    admission: CalendarDate | None = None
    discharge: CalendarDate | None = None
    patient_identity: Resolution
    hospital_identity: Resolution


class InvoiceTotals(Contract):
    gross: NonnegativeMinor | None = None
    net: NonnegativeMinor | None = None
    billed: NonnegativeMinor | None = None
    payable: NonnegativeMinor | None = None
    paid: NonnegativeMinor | None = None
    submitted: NonnegativeMinor | None = None


class InvoiceObservation(Contract):
    id: Key
    source_id: Key
    episode_id: Literal["episode"] = EPISODE
    currency_code: Code
    evidence: EvidenceRefs
    issuer: Key | None = None
    invoice_number: FactValue | None = None
    patient_key: Key | None = None
    content_digest: Digest | None = None
    revision_id: UUID | None = None
    extraction_id: UUID | None = None
    totals: InvoiceTotals = InvoiceTotals()
    line_coverage: LineCoverage = LineCoverage.UNKNOWN
    line_basis: Literal["GROSS", "NET", "UNKNOWN"] = "UNKNOWN"
    aggregate_basis: Literal["GROSS", "NET", "UNKNOWN"] = "UNKNOWN"
    kind: Literal["INVOICE", "ITEMIZATION", "RECEIPT", "CREDIT_NOTE"] = "INVOICE"


class ChargeObservation(Contract):
    id: Key
    invoice_id: Key
    line_id: Key
    description: Text
    amount: MoneyValue | None = None
    category: ExpenseCategory = ExpenseCategory.UNKNOWN
    service_date: CalendarDate | None = None
    quantity: Quantity | None = None
    unit: Literal["DAY", "NIGHT", "SERVICE"] | None = None
    evidence: EvidenceRefs

    @model_validator(mode="after")
    def charge(self) -> Self:
        if self.amount and self.amount.amount_minor < 0:
            raise ValueError("Credits must be modeled as adjustments.")
        if self.unit and self.quantity is None:
            raise ValueError("A unit requires a quantity.")
        return self


class Adjustment(Contract):
    id: Key
    invoice_id: Key
    event_key: Key
    amount: MoneyValue
    kind: Literal["DISCOUNT", "TAX", "CREDIT", "ADJUSTMENT", "DEPOSIT", "PAYMENT"]
    basis: Literal["GROSS_TO_NET", "INCLUDED_IN_LINE_NET", "PAYMENT", "UNKNOWN"]
    target_line: Key | None = None
    evidence: EvidenceRefs

    @model_validator(mode="after")
    def direction(self) -> Self:
        if (
            self.kind in {"DISCOUNT", "CREDIT"}
            and self.amount.amount_minor > 0
            or self.kind == "TAX"
            and self.amount.amount_minor < 0
        ):
            raise ValueError("Incompatible adjustment sign.")
        if (self.kind in {"DEPOSIT", "PAYMENT"}) != (self.basis == "PAYMENT"):
            raise ValueError("Price adjustments and payments have separate bases.")
        return self


class Relationship(Contract):
    kind: Literal[
        "DUPLICATE_OF",
        "POSSIBLE_DUPLICATE",
        "ITEMIZES",
        "INCLUDED_IN",
        "SUPERSEDES",
        "ADJUSTS",
        "PAYS",
        "DISTINCT",
    ]
    source: Key
    target: Key
    evidence: EvidenceRefs


class InvoiceBasisDecision(Contract):
    kind: Literal["INVOICE_BASIS"] = "INVOICE_BASIS"
    target: Key
    evidence: EvidenceRefs
    line_basis: Literal["GROSS", "NET", "UNKNOWN"]
    line_coverage: LineCoverage
    aggregate_basis: Literal["GROSS", "NET", "UNKNOWN"]


class ServiceAttribution(Contract):
    kind: Literal["SERVICE_ATTRIBUTION"] = "SERVICE_ATTRIBUTION"
    target: Key
    evidence: EvidenceRefs
    service_date: CalendarDate
    quantity: Quantity
    unit: Literal["DAY", "NIGHT", "SERVICE"]


class AdjustmentBasisDecision(Contract):
    kind: Literal["ADJUSTMENT_BASIS"] = "ADJUSTMENT_BASIS"
    target: Key
    evidence: EvidenceRefs
    event_key: Key
    effect: Literal["DISCOUNT", "TAX", "CREDIT", "ADJUSTMENT"]
    basis: Literal["GROSS_TO_NET", "INCLUDED_IN_LINE_NET"]
    signed_minor: Minor
    target_line: Key | None = None


class InapplicableFact(Contract):
    kind: Literal["INAPPLICABLE_FACT"] = "INAPPLICABLE_FACT"
    target: Key
    evidence: EvidenceRefs


ReconciliationDecision = Annotated[
    InvoiceBasisDecision
    | ServiceAttribution
    | AdjustmentBasisDecision
    | InapplicableFact,
    Field(discriminator="kind"),
]


class InvoiceCluster(Contract):
    id: Key
    invoice_ids: Annotated[tuple[Key, ...], Field(min_length=1, max_length=128)]
    expense_ids: Annotated[tuple[Key, ...], Field(max_length=1000)]
    state: Literal["RECONCILED", "WITHHELD", "NON_EXPENSE"]
    gross: MoneyValue | None = None
    net: MoneyValue | None = None
    unapportioned_adjustments: Refs = ()


class ReconciledClaimV1(Contract):
    schema_version: SchemaVersionOne = 1
    input_digest: Digest
    currency_code: Code | None
    episode: Episode
    observations: tuple[NormalizedObservation, ...]
    facts: tuple[ResolvedFact, ...]
    invoices: tuple[InvoiceObservation, ...]
    clusters: tuple[InvoiceCluster, ...]
    charges: tuple[ChargeObservation, ...]
    relationships: tuple[Relationship, ...]
    adjustments: tuple[Adjustment, ...]
    decisions: tuple[ReconciliationDecision, ...] = ()
    expenses: tuple[Expense, ...]
    evidence: tuple[Evidence, ...]
    submitted: MoneyValue | None
    reconciled_total: MoneyValue | None
    reconciled_subtotal: MoneyValue | None
    issues: tuple[Issue, ...]


class ExtractionPin(Contract):
    revision_id: UUID
    extraction_id: UUID


class DocumentInput(Contract):
    document_id: UUID
    revision_id: UUID
    digest: Digest
    extraction_id: UUID | None = None
    eligible_extractions: Annotated[tuple[UUID, ...], Field(max_length=64)] = ()
    structured: StructuredResult | None = None


class ManifestCandidate(Contract):
    manifest_digest: Digest
    inspection: ScopeInspection

    @property
    def id(self) -> UUID:
        manifest_id = self.inspection.scope.manifest_id
        assert manifest_id is not None
        return manifest_id


class PolicyVersionInput(Contract):
    id: UUID
    number: int
    effective_from: CalendarDate
    supersedes_version_id: UUID | None = None
    version_type: Literal["INITIAL", "ENDORSEMENT", "CORRECTION"]
    published_at: datetime
    member_id: UUID | None = None
    verified_person_id: UUID | None = None
    coverage_start: CalendarDate | None = None
    pool_version_id: UUID | None = None
    manifests: Annotated[tuple[ManifestCandidate, ...], Field(max_length=64)] = ()
    selected_manifest_id: UUID | None = None


class PeriodInput(Contract):
    id: UUID
    policy_id: UUID
    start: CalendarDate
    end_exclusive: CalendarDate
    currency_code: Code
    versions: Annotated[tuple[PolicyVersionInput, ...], Field(max_length=64)]


class Movement(Contract):
    id: UUID
    effective_on: CalendarDate
    amount_minor: Minor
    kind: CoverageTransactionType
    same_claim: bool
    reverses: UUID | None = None


class FrozenPool(Contract):
    id: UUID
    period_id: UUID
    currency_code: Code
    kind: CoveragePoolType
    owner_id: UUID | None
    history: CoverageHistoryStatus
    history_as_of: CalendarDate | None
    movements: Annotated[tuple[Movement, ...], Field(max_length=4096)]
    omitted: bool = False
    history_provenance: HistoryProvenance | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def history_binding(self) -> Self:
        provenance = self.history_provenance
        if provenance is None:
            return self
        receipt = provenance.receipt
        if receipt is not None and (
            receipt.coverage_pool_id != self.id
            or receipt.currency_code != self.currency_code
            or receipt.cutoff != self.history_as_of
            or self.history is not CoverageHistoryStatus.COMPLETE
        ):
            raise ValueError("Frozen history receipt does not match its pool.")
        if (provenance.kind == "UNATTESTED") == (
            self.history is CoverageHistoryStatus.COMPLETE
        ):
            raise ValueError("Frozen history status conflicts with its provenance.")
        return self


class Entitlement(Contract):
    id: UUID
    version_id: UUID
    pool_id: UUID
    base_minor: NonnegativeMinor | None


class SuppliedCoverage(Contract):
    asserted_available: MoneyValue
    cutoff: CalendarDate | None = None
    evidence: EvidenceRefs

    @model_validator(mode="after")
    def nonnegative(self) -> Self:
        if self.asserted_available.amount_minor < 0:
            raise ValueError("An asserted availability must be nonnegative.")
        return self


class QuickInput(Contract):
    schema_version: SchemaVersionOne = 1
    mode: Literal["QUICK"] = "QUICK"
    currency_code: Code
    declared: MoneyValue | None = None
    evidence: Annotated[tuple[UserEvidence, ...], Field(max_length=2048)] = ()
    facts: Annotated[tuple[FactObservation, ...], Field(max_length=2048)] = ()
    invoices: Annotated[tuple[InvoiceObservation, ...], Field(max_length=128)] = ()
    charges: Annotated[tuple[ChargeObservation, ...], Field(max_length=1000)] = ()
    adjustments: Annotated[tuple[Adjustment, ...], Field(max_length=128)] = ()
    relationships: Annotated[tuple[Relationship, ...], Field(max_length=512)] = ()
    coverage: SuppliedCoverage | None = None
    assumptions: Annotated[tuple[ScenarioAssumption, ...], Field(max_length=32)] = ()

    @model_validator(mode="after")
    def minimum(self) -> Self:
        if self.declared is None and not self.charges and not self.invoices:
            raise ValueError(
                "Provide a declared amount or a typed expense observation."
            )
        return self


class ManagedInput(Contract):
    schema_version: SchemaVersionOne = 1
    mode: Literal["MANAGED"] = "MANAGED"
    claim_id: UUID
    currency_code: Code | None = None
    policy_id: UUID | None = None
    period_ids: Annotated[tuple[UUID, ...], Field(max_length=16)] = ()
    revision_ids: Annotated[tuple[UUID, ...], Field(max_length=128)] | None = None
    extractions: Annotated[tuple[ExtractionPin, ...], Field(max_length=128)] = ()
    manifests: Annotated[tuple[PublishedScope, ...], Field(max_length=64)] = ()
    raw_locations: Annotated[tuple[Location, ...], Field(max_length=128)] = ()
    user_evidence: Annotated[tuple[UserEvidence, ...], Field(max_length=128)] = ()
    user_facts: Annotated[tuple[FactObservation, ...], Field(max_length=128)] = ()


class ReimbursementInputsV1(Contract):
    schema_version: SchemaVersionOne = 1
    mode: Literal["QUICK", "MANAGED"]
    currency_code: Code | None
    precision: Precision | None
    claim_id: UUID | None = None
    person_id: UUID | None = None
    claim_status: Key | None = None
    associated_period_id: UUID | None = None
    observed_at: datetime | None = None
    declared: MoneyValue | None = None
    documents: Annotated[tuple[DocumentInput, ...], Field(max_length=128)] = ()
    periods: Annotated[tuple[PeriodInput, ...], Field(max_length=16)] = ()
    pools: Annotated[tuple[FrozenPool, ...], Field(max_length=64)] = ()
    entitlements: Annotated[tuple[Entitlement, ...], Field(max_length=64)] = ()
    evidence: Annotated[tuple[Evidence, ...], Field(max_length=16384)] = ()
    facts: Annotated[tuple[FactObservation, ...], Field(max_length=4096)] = ()
    invoices: Annotated[tuple[InvoiceObservation, ...], Field(max_length=128)] = ()
    charges: Annotated[tuple[ChargeObservation, ...], Field(max_length=1000)] = ()
    adjustments: Annotated[tuple[Adjustment, ...], Field(max_length=128)] = ()
    relationships: Annotated[tuple[Relationship, ...], Field(max_length=512)] = ()
    supplied_coverage: SuppliedCoverage | None = None
    assumptions: Annotated[tuple[ScenarioAssumption, ...], Field(max_length=32)] = ()
    issues: tuple[Issue, ...] = ()

    @property
    def digest(self) -> str:
        return checksum(self)

    @model_validator(mode="after")
    def envelope(self) -> Self:
        if (self.mode == "MANAGED") != (self.claim_id is not None):
            raise ValueError("Claim identity must match the assembly mode.")
        if (self.currency_code is None) != (self.precision is None):
            raise ValueError("Currency and precision must be frozen together.")
        if self.mode == "QUICK" and (
            self.currency_code is None
            or self.documents
            or self.periods
            or self.pools
            or self.entitlements
            or self.person_id
            or any(not isinstance(item, UserEvidence) for item in self.evidence)
        ):
            raise ValueError("QUICK accepts only supplied sources and coverage.")
        if len(canonical_bytes(self.model_dump(mode="json"))) > SNAPSHOT_BYTES:
            raise PydanticCustomError(
                "evaluation_snapshot_budget", "Frozen assessment inputs exceed 2 MiB."
            )
        evidence = unique(self.evidence, lambda item: item.id)
        invoices = unique(self.invoices, lambda item: item.id)
        unique(self.documents, lambda item: item.revision_id)
        for group in (self.facts, self.charges, self.adjustments, self.assumptions):
            unique(group, lambda item: item.id)
        for item in (
            *self.facts,
            *self.invoices,
            *self.charges,
            *self.adjustments,
            *self.relationships,
            *self.assumptions,
            *self.issues,
        ):
            if set(item.evidence) - evidence.keys():
                raise ValueError("An evidence reference is outside the frozen inputs.")
        for item in (*self.charges, *self.adjustments):
            if item.invoice_id not in invoices:
                raise ValueError("A charge or adjustment has no owned invoice.")
        for item in (*self.invoices, *self.charges, *self.adjustments):
            money = item.amount if not isinstance(item, InvoiceObservation) else None
            code = (
                item.currency_code
                if isinstance(item, InvoiceObservation)
                else (money.currency_code if money else self.currency_code)
            )
            if code != self.currency_code:
                raise ValueError("Incompatible currency in assessment inputs.")
        if self.declared and (
            self.declared.currency_code != self.currency_code
            or self.declared.amount_minor < 0
        ):
            raise ValueError("Invalid declared claim amount.")
        if self.supplied_coverage and (
            self.supplied_coverage.asserted_available.currency_code
            != self.currency_code
            or any(
                not isinstance(evidence.get(ref), UserEvidence)
                or evidence[ref].role != "COVERAGE"
                for ref in self.supplied_coverage.evidence
            )
        ):
            raise ValueError("Invalid asserted coverage source or currency.")
        return self

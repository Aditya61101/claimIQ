from datetime import date, datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from claimiq.domain.enums import (
    ClaimStatus,
    ClaimType,
    CoverageHistoryStatus,
    CoveragePoolType,
    CoverageTransactionType,
    DocumentType,
    PolicyVersionStatus,
    PolicyVersionType,
    RelationshipToHolder,
    SettlementOutcome,
    SourceType,
)
from claimiq.domain.money import MAX_MINOR_AMOUNT, MIN_MINOR_AMOUNT, Money
from claimiq.storage.local import DocumentCategory

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)
]
Code = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Minor = Annotated[int, Field(strict=True, ge=MIN_MINOR_AMOUNT, le=MAX_MINOR_AMOUNT)]
NonnegativeMinor = Annotated[int, Field(strict=True, ge=0, le=MAX_MINOR_AMOUNT)]
Medium = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Record(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)


class Page(Input):
    limit: int = Field(
        default=50, ge=1, le=100, strict=True, description="Maximum records to return."
    )
    offset: int = Field(
        default=0, ge=0, le=1_000_000, strict=True, description="Records to skip."
    )


DEFAULT_PAGE = Page()


class PersonInput(Input):
    full_name: Name
    date_of_birth: date | None = None


class PeriodInput(Input):
    start_date: date
    end_date_exclusive: date = Field(
        description="First day outside coverage. Must follow start_date."
    )
    currency_code: Code = Field(description="Active ISO code. Use get_currency.")
    policy_number: Label | None = None
    jurisdiction_country_code: (
        Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None
    ) = None
    jurisdiction_subdivision: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_period(self) -> Self:
        if self.end_date_exclusive <= self.start_date:
            raise ValueError("The end date must follow the start date")
        if self.jurisdiction_subdivision and not self.jurisdiction_country_code:
            raise ValueError("A subdivision requires a country")
        return self


class PolicyInput(Input):
    display_name: Name
    insurer_name: Name
    policyholder_id: UUID | None = None
    policy_number: Label | None = None
    product_name: Name | None = None
    period: PeriodInput


class MemberInput(Input):
    person_id: UUID
    coverage_pool_id: UUID
    membership_number: Label | None = None
    relationship_to_holder: RelationshipToHolder | None = None
    coverage_start_date: date | None = None


class ClaimFacts(Input):
    hospital_name: Name | None = None
    diagnosis: str | None = None
    admission_date: date | None = None
    discharge_date: date | None = None
    claimed_amount_minor: NonnegativeMinor | None = Field(
        default=None,
        description="Integer minor units, e.g. 10000 for INR 100. Pair with currency.",
    )
    claimed_currency_code: Code | None = None
    insurer_claim_reference: Label | None = None


class ClaimInput(ClaimFacts):
    person_id: UUID
    claim_reference: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)
        ]
        | None
    ) = Field(default=None, description="Unique user reference. Omit to generate.")


class SettlementInput(Input):
    settlement_reference: Label | None = None
    outcome: SettlementOutcome
    settled_amount_minor: NonnegativeMinor | None = None
    settlement_currency_code: Code | None = None
    settlement_date: date | None = None
    source_type: SourceType
    source_revision_id: UUID | None = None
    notes: str | None = None


class MovementInput(Input):
    transaction_type: CoverageTransactionType
    amount_minor: Minor
    effective_date: date
    source_type: SourceType
    source_revision_id: UUID | None = None
    claim_settlement_id: UUID | None = None
    external_reference: Label | None = None
    notes: str | None = None


class DocumentInput(Input):
    display_name: Name
    document_type: DocumentType
    media_type: Medium | None = None


class CurrencyRecord(Record):
    code: str
    name: str
    minor_unit: int
    is_active: bool


class PersonRecord(Record):
    id: UUID
    full_name: str
    date_of_birth: date | None
    created_at: datetime
    updated_at: datetime


class PolicyRecord(Record):
    id: UUID
    policyholder_id: UUID | None
    insurer_name: str
    policy_number: str | None
    product_name: str | None
    display_name: str
    archived_at: datetime | None


class PeriodRecord(Record):
    id: UUID
    policy_id: UUID
    period_number: int
    policy_number: str | None
    start_date: date
    end_date_exclusive: date
    currency_code: str
    jurisdiction_country_code: str | None
    jurisdiction_subdivision: str | None


class VersionRecord(Record):
    id: UUID
    policy_period_id: UUID
    version_number: int
    effective_from: date
    version_type: PolicyVersionType
    status: PolicyVersionStatus
    supersedes_version_id: UUID | None
    endorsement_reference: str | None
    published_at: datetime | None


class MemberRecord(Record):
    person_id: UUID
    coverage_pool_version_id: UUID | None
    membership_number: str | None
    relationship_to_holder: RelationshipToHolder | None
    coverage_start_date: date | None


class EntitlementRecord(Record):
    id: UUID
    coverage_pool_id: UUID
    base_sum_insured_minor: int | None


class PoolRecord(Record):
    id: UUID
    policy_period_id: UUID
    pool_type: CoveragePoolType
    person_id: UUID | None
    display_name: str
    history_status: CoverageHistoryStatus
    history_as_of_date: date | None


class MovementRecord(Record):
    id: UUID
    coverage_pool_id: UUID
    claim_settlement_id: UUID | None
    transaction_type: CoverageTransactionType
    amount_minor: int
    effective_date: date
    source_type: SourceType
    source_revision_id: UUID | None
    reverses_transaction_id: UUID | None
    external_reference: str | None
    notes: str | None
    created_at: datetime


class ClaimRecord(Record):
    id: UUID
    claim_reference: str
    person_id: UUID
    policy_period_id: UUID | None
    claim_type: ClaimType
    status: ClaimStatus
    hospital_name: str | None
    diagnosis: str | None
    admission_date: date | None
    discharge_date: date | None
    claimed_amount_minor: int | None
    claimed_currency_code: str | None
    insurer_claim_reference: str | None
    created_at: datetime
    updated_at: datetime
    requires_period_review: bool = False


class SettlementRecord(Record):
    id: UUID
    claim_id: UUID
    settlement_reference: str | None
    outcome: SettlementOutcome
    settled_amount_minor: int | None
    settlement_currency_code: str | None
    settlement_date: date | None
    source_type: SourceType
    source_revision_id: UUID | None
    supersedes_settlement_id: UUID | None
    notes: str | None
    created_at: datetime


class DocumentRecord(Record):
    id: UUID
    document_category: DocumentCategory
    document_type: DocumentType
    display_name: str
    archived_at: datetime | None


class RevisionRecord(Record):
    id: UUID
    document_id: UUID
    document_category: DocumentCategory
    revision_number: int
    storage_id: str
    relative_path: str
    original_filename: str
    file_size_bytes: int
    sha256: str
    media_type: str | None
    supersedes_revision_id: UUID | None
    created_at: datetime


class DocumentPin(Record):
    document_id: UUID
    document_revision_id: UUID


class VersionSnapshot(Record):
    version: VersionRecord
    members: tuple[MemberRecord, ...]
    entitlements: tuple[EntitlementRecord, ...]
    documents: tuple[DocumentPin, ...]


class PolicyRegistration(Record):
    policy: PolicyRecord
    period: PeriodRecord
    version: VersionRecord


class PolicyAssociation(Record):
    policy: PolicyRecord
    is_policyholder: bool
    is_insured_member: bool


class HistoryAttestationInput(Input):
    operation_id: UUID
    currency_code: Code
    cutoff: date
    review_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    basis: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]
    confirmed: bool = Field(strict=True)


class HistoryAttestationRecord(Record):
    id: UUID
    coverage_pool_id: UUID
    currency_code: str
    cutoff: date
    review_digest: str
    basis: str
    created_at: datetime


class CoverageHistoryReview(Record):
    pool: PoolRecord
    currency_code: str
    cutoff: date
    movement_count: int
    movements_total: Money
    review_digest: str
    active_attestation_id: UUID | None


class CoverageBalance(Record):
    pool: PoolRecord
    policy_version_id: UUID
    as_of: date
    currency_code: str
    entitlement: Money | None
    movements_total: Money
    recorded_available: Money | None
    history_complete_as_of: bool

import json
from datetime import date, datetime
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from claimiq.domain.money import MAX_MINOR_AMOUNT, MIN_MINOR_AMOUNT, Money
from claimiq.evaluation.types import EvaluationMode, EvaluationStatus, TaskKind

WORKFLOW_TYPE = "clause_demo"
WORKFLOW_VERSION = 1
MAX_EVIDENCE = 12

Code = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
EvidenceId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,48}$")]
Excerpt = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
Minor = Annotated[int, Field(strict=True, ge=MIN_MINOR_AMOUNT, le=MAX_MINOR_AMOUNT)]
Precision = Annotated[int, Field(strict=True, ge=0, le=4)]
Text = Annotated[str, StringConstraints(max_length=2000)]
TaskType = Literal["coverage_limit", "cost_sharing"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MoneyValue(Contract):
    amount_minor: Minor = Field(
        description="Integer minor units at the currency's precision.",
        examples=[10000],
    )
    currency_code: Code

    def money(self) -> Money:
        return Money(self.amount_minor, self.currency_code)


class Evidence(Contract):
    id: EvidenceId
    text: Excerpt


class StartQuick(Contract):
    mode: Literal[EvaluationMode.QUICK] = EvaluationMode.QUICK
    schema_version: Literal[1] = 1
    currency_code: Code
    claimed_amount: MoneyValue | None = None
    evidence: Annotated[tuple[Evidence, ...], Field(max_length=MAX_EVIDENCE)] = Field(
        description="Synthetic excerpts with unique IDs. An empty list is allowed."
    )

    @model_validator(mode="after")
    def validate_facts(self) -> Self:
        if len({item.id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Evidence identifiers must be unique")
        if self.claimed_amount and (
            self.claimed_amount.currency_code != self.currency_code
            or self.claimed_amount.amount_minor < 0
        ):
            raise ValueError(
                "Claimed amount must use the selected currency and be nonnegative"
            )
        return self


class StartManaged(Contract):
    mode: Literal[EvaluationMode.MANAGED] = EvaluationMode.MANAGED
    schema_version: Literal[1] = 1
    claim_id: UUID


START_REQUEST = TypeAdapter(
    Annotated[StartQuick | StartManaged, Field(discriminator="mode")]
)


class QuickSnapshot(StartQuick):
    currency_precision: Precision


class ClaimFacts(Contract):
    claim_id: UUID
    person_id: UUID
    claim_reference: Annotated[str, StringConstraints(max_length=40)]
    claim_type: Literal["HOSPITALIZATION"]
    status: str
    admission_date: date | None
    discharge_date: date | None
    hospital_name: Text | None
    diagnosis: Text | None
    claimed_amount: MoneyValue | None
    claimed_currency_precision: Precision | None


class PeriodFacts(Contract):
    id: UUID
    policy_id: UUID
    start_date: date
    end_date_exclusive: date
    currency_code: Code
    currency_precision: Precision


class FrozenHistoryReceipt(Contract):
    id: UUID
    coverage_pool_id: UUID
    currency_code: Code
    cutoff: date
    review_digest: Digest
    basis: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    created_at: datetime


class HistoryProvenance(Contract):
    kind: Literal["USER_ATTESTED", "LEGACY_UNVERIFIED", "UNATTESTED"]
    receipt: FrozenHistoryReceipt | None = None

    @model_validator(mode="after")
    def receipt_matches_kind(self) -> Self:
        if (self.kind == "USER_ATTESTED") != (self.receipt is not None):
            raise ValueError("Reviewed history requires its frozen receipt.")
        return self


class CoverageFacts(Contract):
    pool_id: UUID
    base_minor: Minor | None
    movements_minor: Minor
    history_status: Literal["UNKNOWN", "PARTIAL", "COMPLETE"]
    history_as_of: date | None
    complete_through_business_date: bool
    history_provenance: HistoryProvenance | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ApplicableFacts(Contract):
    business_date: date
    policy_version_id: UUID
    member_id: UUID | None
    coverage_start_date: date | None
    pool_version_id: UUID | None
    coverage: CoverageFacts | None


class DocumentFacts(Contract):
    document_id: UUID
    revision_id: UUID
    sha256: Digest
    policy_version_id: UUID | None = None


class ManagedSnapshot(StartManaged):
    claim: ClaimFacts
    period: PeriodFacts | None
    applicability: Annotated[tuple[ApplicableFacts, ...], Field(max_length=64)]
    policy_documents: Annotated[tuple[DocumentFacts, ...], Field(max_length=128)]
    claim_documents: Annotated[tuple[DocumentFacts, ...], Field(max_length=128)]
    unresolved: Annotated[
        tuple[Annotated[str, StringConstraints(max_length=80)], ...],
        Field(max_length=16),
    ]


SNAPSHOT = TypeAdapter(
    Annotated[QuickSnapshot | ManagedSnapshot, Field(discriminator="mode")]
)


class Citation(Contract):
    evidence_id: EvidenceId
    quote: Annotated[str, StringConstraints(min_length=1, max_length=500)] = Field(
        description="Exact excerpt substring including the full numeric value."
    )


class Interpretation(Contract):
    task_version: Literal[1]
    outcome: Literal["ESTABLISHED", "UNKNOWN"] = Field(
        description="ESTABLISHED needs a value and citations. UNKNOWN omits the value."
    )
    citations: Annotated[tuple[Citation, ...], Field(max_length=8)] = ()


class LimitResponse(Interpretation):
    task_type: Literal["coverage_limit"]
    limit: MoneyValue | None = None


class SharingResponse(Interpretation):
    task_type: Literal["cost_sharing"]
    basis_points: Annotated[int, Field(strict=True, ge=0, le=10_000)] | None = Field(
        default=None, description="Percent × 100. For 12.5%, use 1250."
    )


class RequestData(Contract):
    evaluation_id: UUID
    task_id: UUID
    task_type: TaskType
    task_version: Literal[1]
    kind: TaskKind
    sequence_number: Literal[1, 2]
    instructions: Annotated[str, StringConstraints(max_length=500)]
    evidence: Annotated[tuple[Evidence, ...], Field(max_length=MAX_EVIDENCE)]
    currency_code: Code | None
    currency_precision: Precision | None


class PendingTask(RequestData):
    response_schema: dict


class ResultItem(Contract):
    outcome: Literal["ESTABLISHED", "UNKNOWN"]
    evidence_ids: Annotated[tuple[EvidenceId, ...], Field(max_length=8)] = ()


class LimitResult(ResultItem):
    limit: MoneyValue | None = None


class SharingResult(ResultItem):
    basis_points: Annotated[int, Field(strict=True, ge=0, le=10_000)] | None = None


class DemoResult(Contract):
    schema_version: Literal[1] = 1
    purpose: Literal["workflow_demonstration"] = "workflow_demonstration"
    coverage_limit: LimitResult
    cost_sharing: SharingResult


class EvaluationRecord(Contract):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: UUID
    claim_id: UUID | None
    mode: EvaluationMode
    status: EvaluationStatus
    workflow_type: str
    workflow_version: int
    engine_version: str
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime


def artifact_bytes(value: object) -> bytes:
    """Preserve the persisted UTF-8 canonical representation."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value: dict) -> str:
    return sha256(artifact_bytes(value)).hexdigest()

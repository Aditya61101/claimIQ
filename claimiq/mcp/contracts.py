from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from claimiq.core.migrations import SchemaStatus
from claimiq.domain.enums import ClaimStatus
from claimiq.evaluation.contracts import (
    DemoResult,
    EvaluationRecord,
    LimitResponse,
    PendingTask,
    SharingResponse,
    StartManaged,
    StartQuick,
)
from claimiq.evaluation.reimbursement.durable_contracts import AccountingPreview
from claimiq.evaluation.reimbursement.host import CompactResponse
from claimiq.evaluation.types import EvaluationStatus
from claimiq.services.contracts import (
    DEFAULT_PAGE,
    ClaimFacts,
    Code,
    DocumentInput,
    EntitlementRecord,
    Input,
    MemberInput,
    MemberRecord,
    Name,
    NonnegativeMinor,
    Page,
    Record,
)


class Empty(Input):
    pass


class WorkspaceStatus(Record):
    sharing_enabled: bool
    schema_status: SchemaStatus | None
    current_revision: str | None
    target_revision: str | None


class Items[T](Record):
    items: list[T]


class Search(Input):
    query: Name | None = None
    page: Page = DEFAULT_PAGE


class ClaimSearch(Search):
    person_id: UUID | None = None
    policy_id: UUID | None = None


class CurrencyList(Input):
    active_only: bool = True
    page: Page = DEFAULT_PAGE


class CurrencyLookup(Input):
    code: Code = Field(description="Uppercase ISO currency code.", examples=["INR"])


class PersonSummary(Record):
    id: UUID
    full_name: str


class PolicySummary(Record):
    id: UUID
    display_name: str
    insurer_name: str


class ClaimSummary(Record):
    id: UUID
    claim_reference: str
    status: ClaimStatus


class PolicyId(Input):
    policy_id: UUID


class VersionId(Input):
    version_id: UUID


class SuccessorDraft(Input):
    period_id: UUID
    predecessor_id: UUID = Field(description="Applicable published version UUID.")
    kind: Literal["ENDORSEMENT", "CORRECTION"]
    effective_from: date
    endorsement_reference: Name | None = None


class PoolCreate(Input):
    period_id: UUID
    name: Name
    person_id: UUID | None = None


class MemberChange(VersionId):
    kind: Literal["member"]
    member: MemberInput


class EntitlementChange(VersionId):
    kind: Literal["entitlement"]
    pool_id: UUID
    amount_minor: NonnegativeMinor = Field(
        description="Base sum insured in integer minor units of the period currency."
    )
    currency_code: Code


class ConfigureDraft(Input):
    change: Annotated[MemberChange | EntitlementChange, Field(discriminator="kind")]


class DraftChangeResult(Record):
    updated: MemberRecord | EntitlementRecord


class ClaimId(Input):
    claim_id: UUID


class ClaimUpdate(ClaimId):
    facts: ClaimFacts


class AssociateClaim(ClaimId):
    period_id: UUID | None


InboxFilename = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=255,
        pattern=r"^[^/\\:\x00-\x1f\x7f]*[^/\\:\x00-\x1f\x7f. ]$",
    ),
    Field(description="Bare inbox filename. No trailing dot or space."),
]
FileDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class DocumentImport(Input):
    target: Literal["policy_version", "claim"]
    target_id: UUID
    filename: InboxFilename
    document: DocumentInput


class DocumentReceipt(Record):
    document_id: UUID
    revision_id: UUID
    revision_number: int
    file_size_bytes: int
    sha256: str


class StartEvaluation(Input):
    request: (
        Annotated[StartQuick | StartManaged, Field(discriminator="mode")] | None
    ) = None
    workflow: Literal["hospitalization_reimbursement@1"] | None = None
    reimbursement: dict | None = None
    operation_key: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,100}$")] | None
    ) = None
    budgets: dict | None = None

    @model_validator(mode="after")
    def select_workflow(self) -> Self:
        if self.workflow:
            if self.request is not None or self.reimbursement is None:
                raise ValueError(
                    "Supply reimbursement inputs with the workflow discriminator."
                )
        elif self.request is None or any(
            item is not None
            for item in (self.reimbursement, self.operation_key, self.budgets)
        ):
            raise ValueError(
                "Supply a legacy request or select the reimbursement workflow."
            )
        return self


class EvaluationId(Input):
    evaluation_id: UUID


class EvaluationList(Input):
    claim_id: UUID | None = None
    status: EvaluationStatus | None = None
    page: Page = DEFAULT_PAGE


class SubmitResponse(EvaluationId):
    task_id: UUID
    response: (
        Annotated[LimitResponse | SharingResponse, Field(discriminator="task_type")]
        | None
    ) = Field(default=None, description="Legacy demonstration response only.")
    reimbursement_response: dict | None = Field(
        default=None, description="Original fully bound reimbursement envelope."
    )
    compact_response: CompactResponse | None = Field(
        default=None, description="Preferred reimbursement semantic answer."
    )
    validate_only: bool = Field(
        default=False,
        description="Optional preflight: validate without accepting or advancing.",
    )

    @model_validator(mode="after")
    def response_kind(self) -> Self:
        if (
            sum(
                item is not None
                for item in (
                    self.response,
                    self.reimbursement_response,
                    self.compact_response,
                )
            )
            != 1
        ):
            raise ValueError("Supply exactly one response envelope.")
        if self.validate_only and self.response is not None:
            raise ValueError("Preflight is available for reimbursement responses.")
        return self


type NextStep = Literal[
    "get_pending_task",
    "resume_evaluation",
    "get_evaluation_result",
    "recover_or_cancel",
    "none",
]


class EvaluationView(Record):
    evaluation: EvaluationRecord
    next_step: NextStep
    purpose: Literal["workflow_demonstration", "reimbursement_assessment"] = (
        "workflow_demonstration"
    )
    budget_diagnostic: dict | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SubmitView(EvaluationView):
    validation: Literal["validated_no_changes"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PendingView(EvaluationView):
    task: PendingTask | dict | None


class ResultView(EvaluationView):
    result: DemoResult | dict | None


class PendingRead(Input):
    evaluation_id: UUID | None = None
    section: Literal[
        "task",
        "expenses",
        "facts",
        "retrieval",
        "accounting",
        "reconciliation",
        "start_schema",
        "response_schema",
        "reimbursement_start_schema",
        "decision_schema",
        "decision_task",
        "follow_up_schema",
    ] = "task"
    offset: Annotated[int, Field(strict=True, ge=0, le=32768)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 20
    accounting_preview: AccountingPreview | None = None
    task_id: UUID | None = Field(
        default=None, description="Require this exact active task when paging."
    )

    @model_validator(mode="after")
    def preview_section(self) -> Self:
        if self.task_id is not None and self.evaluation_id is None:
            raise ValueError("Supply an evaluation ID when guarding the active task.")
        if self.accounting_preview is not None and (
            self.section != "accounting" or self.evaluation_id is None or self.offset
        ):
            raise ValueError(
                "Use the accounting section and evaluation ID for a preview."
            )
        return self


class ResultRead(EvaluationId):
    section: Literal[
        "summary",
        "expenses",
        "operations",
        "allocations",
        "rounding",
        "checkpoints",
        "evidence",
        "assumptions",
        "issues",
        "audit",
    ] = "summary"
    cursor: Annotated[str, StringConstraints(max_length=2048)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 20

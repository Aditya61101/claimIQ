from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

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
    request: Annotated[StartQuick | StartManaged, Field(discriminator="mode")]


class EvaluationId(Input):
    evaluation_id: UUID


class EvaluationList(Input):
    claim_id: UUID | None = None
    status: EvaluationStatus | None = None
    page: Page = DEFAULT_PAGE


class SubmitResponse(EvaluationId):
    task_id: UUID
    response: Annotated[
        LimitResponse | SharingResponse, Field(discriminator="task_type")
    ]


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
    purpose: Literal["workflow_demonstration"] = "workflow_demonstration"


class PendingView(EvaluationView):
    task: PendingTask | None


class ResultView(EvaluationView):
    result: DemoResult | None

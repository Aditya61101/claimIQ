"""Versioned reimbursement orchestration and stored artifact contracts."""

import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from claimiq.domain.scalars import SchemaVersionOne
from claimiq.evaluation.contracts import Contract, Digest
from claimiq.evaluation.types import TaskKind
from claimiq.policy_intelligence.context_contracts import (
    ChunkRead,
    ClauseLookup,
    ContextExpansion,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    PublishedScope,
    SearchQueries,
)

from .applicability import AccountingSelection
from .assessment import PolicyAssessmentV1, TaskRequest
from .contracts import (
    ManagedInput,
    PublishedEvidence,
    QuickInput,
    RawEvidence,
    ReconciledClaimV1,
    ReimbursementInputsV1,
)
from .financial import CalculationTraceV1, FinancialPlanV1
from .result import AssessmentResultV1
from .values import Key

WORKFLOW = "hospitalization_reimbursement"
WORKFLOW_NAME = f"{WORKFLOW}@1"
CURRENT_CALCULATOR_VERSION = 2
SNAPSHOT_LIMIT = 2 * 1024 * 1024
RECEIPT_LIMIT = 128 * 1024
RUN_RECEIPT_LIMIT = 2 * 1024 * 1024
MAX_RECEIPTS = 32
AUDIT_LIMIT = 4 * 1024 * 1024
PAGE_LIMIT = 32 * 1024
MAX_TASKS = 5


def size(value) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )


class Budgets(Contract):
    reasoning: Annotated[int, Field(strict=True, ge=0, le=3)] = 3
    user_input: Annotated[int, Field(strict=True, ge=0, le=2)] = 2


class ReimbursementStart(Contract):
    workflow: Literal["hospitalization_reimbursement@1"]
    request: Annotated[QuickInput | ManagedInput, Field(discriminator="mode")]
    operation_key: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,100}$")] | None
    ) = None
    budgets: Budgets = Budgets()

    @model_validator(mode="after")
    def require_run_local_authority(self):
        if isinstance(self.request, QuickInput) and any(
            row.authority == "AUTHORIZED_SCENARIO" for row in self.request.assumptions
        ):
            raise ValueError("Scenario authorization is collected through a user task.")
        return self


class Snapshot(Contract):
    schema_version: SchemaVersionOne = 1
    workflow: Literal["hospitalization_reimbursement@1"] = WORKFLOW_NAME
    # Preserve the v1 default for existing callers and serialized snapshots.
    calculator_version: Annotated[int, Field(strict=True, ge=1, le=2)] = 1
    result_version: SchemaVersionOne = 1
    inputs: ReimbursementInputsV1
    operation_key: str | None = None
    start_sha256: Digest
    budgets: Budgets


class Identity(Contract):
    evaluation_id: UUID
    snapshot_sha256: Digest
    workflow_type: Literal["hospitalization_reimbursement"] = WORKFLOW
    workflow_version: SchemaVersionOne = 1


class Consumption(Contract):
    step: Annotated[int, Field(strict=True, ge=1, le=MAX_TASKS)]
    task_id: UUID
    interrupt_id: str
    response_sha256: Digest


class RequestEnvelope(Contract):
    request: TaskRequest
    kind: TaskKind
    step: Annotated[int, Field(strict=True, ge=1, le=MAX_TASKS)]
    workflow: Literal["hospitalization_reimbursement@1"] = WORKFLOW_NAME
    interrupt_id: str


class Submission(Contract):
    workflow: Literal["hospitalization_reimbursement@1"]
    sequence: Annotated[int, Field(strict=True, ge=1, le=MAX_TASKS)]
    interrupt_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    kind: TaskKind
    user_confirmed: Annotated[bool, Field(strict=True)] = False
    response: dict


class AccountingPreview(Contract):
    task_id: UUID
    scope: PublishedScope
    selection: AccountingSelection


class SearchAction(Contract):
    action: Literal["search"]
    request: SearchQueries


class LookupAction(Contract):
    action: Literal["lookup_clause"]
    request: ClauseLookup


class ReadAction(Contract):
    action: Literal["read_chunk"]
    request: ChunkRead


class ExpandAction(Contract):
    action: Literal["expand"]
    request: ContextExpansion


class ReplayAction(Contract):
    action: Literal["replay"]
    request: EvidenceRequest


Retrieval = Annotated[
    SearchAction | LookupAction | ReadAction | ExpandAction | ReplayAction,
    Field(discriminator="action"),
]


class HostSubmission(Contract):
    """An accepted answer can schedule bounded retrieval for the next policy task."""

    data: dict
    follow_up: Annotated[tuple[Retrieval, ...], Field(max_length=4)] = ()


class ReceiptPayload(Contract):
    schema_version: SchemaVersionOne = 1
    request: dict
    output: dict
    policy: Annotated[tuple[PublishedEvidence, ...], Field(max_length=64)] = ()
    raw: Annotated[tuple[RawEvidence, ...], Field(max_length=64)] = ()
    issue: Key | None = None


class ReceiptRef(Contract):
    id: UUID
    key: Key
    digest: Digest
    relied_upon: bool


class TaskRef(Contract):
    id: UUID
    sequence: int
    response_digest: Digest
    accepted: bool
    applied: bool
    relied_upon: bool


class FinancialAudit(Contract):
    plan: FinancialPlanV1
    trace: CalculationTraceV1


class Audit(Contract):
    schema_version: SchemaVersionOne = 1
    snapshot_sha256: Digest
    receipt_refs: Annotated[tuple[ReceiptRef, ...], Field(max_length=MAX_RECEIPTS)]
    tasks: Annotated[tuple[TaskRef, ...], Field(max_length=MAX_TASKS)]
    effective_inputs: ReimbursementInputsV1
    claim: ReconciledClaimV1
    policy: PolicyAssessmentV1
    assessment: AssessmentResultV1
    calculations: Annotated[
        tuple[FinancialAudit, ...], Field(min_length=1, max_length=5)
    ]

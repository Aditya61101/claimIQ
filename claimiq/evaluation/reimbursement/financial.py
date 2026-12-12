"""Versioned, transport-independent financial plan and audit contracts."""

from typing import Annotated, Literal

from pydantic import Field

from claimiq.domain.scalars import CalendarDate, SchemaVersionOne
from claimiq.evaluation.contracts import Code, Contract, Digest, MoneyValue, Precision

from .rules import AvailableCoverageCap, RuleProposal
from .values import Expense, Issue, Key, ScenarioAssumption, checksum, stable_id

MAX_EXPENSES = 1000
MAX_OPERATIONS = 256
PlanIds = Annotated[tuple[Key, ...], Field(max_length=MAX_EXPENSES)]
OperationIds = Annotated[tuple[Key, ...], Field(max_length=MAX_OPERATIONS)]


class InvalidFinancialPlan(ValueError):
    """A malformed, inconsistent or unauthorized financial input."""

    def __init__(self, message: str, *, code: str = "INVALID_FINANCIAL_PLAN"):
        self.code = code
        super().__init__(message)


class FinancialExecutionError(ValueError):
    """A validated plan failed a numeric invariant during execution."""

    def __init__(self, message: str, *, code: str = "FINANCIAL_INVARIANT"):
        self.code = code
        super().__init__(message)


class ScenarioSelection(Contract):
    """Select authorizations already present in the frozen assessment inputs."""

    id: Key
    policy_assumption: Key | None = None
    coverage_assumption: Key | None = None


class CoverageBinding(Contract):
    accounting_id: Key
    pool_use: Key
    cutoff: CalendarDate
    amount: MoneyValue
    authority: Literal["ESTABLISHED", "AUTHORIZED_SCENARIO"]
    evidence: PlanIds


class OperationInstance(Contract):
    """Resolve a Phase 6B proposal to one operation and an exact amount basis."""

    occurrence: Key
    rule: RuleProposal
    depends_on: OperationIds = ()
    contractual_predecessors: OperationIds = ()
    coverage: CoverageBinding | None = None
    provenance: PlanIds

    @property
    def id(self) -> str:
        return self.rule.id

    @property
    def group(self) -> str:
        return stable_id("group", *sorted(self.rule.targets))

    @property
    def occurrence_key(self) -> str:
        if isinstance(self.rule, AvailableCoverageCap) and self.coverage:
            return stable_id("pool-cap", self.coverage.pool_use)
        return self.rule.occurrence_key("episode")


class PlanBlocker(Contract):
    id: Key
    issue: Issue
    expenses: PlanIds
    safe_before: OperationIds = ()
    pending_operation: Key | None = None


class FinancialPlanV1(Contract):
    schema_version: SchemaVersionOne = 1
    rounding_profile_version: SchemaVersionOne = 1
    input_digest: Digest
    claim_digest: Digest
    policy_digest: Digest
    currency_code: Code | None
    precision: Precision | None
    expenses: Annotated[tuple[Expense, ...], Field(max_length=MAX_EXPENSES)]
    reconciled_total: MoneyValue | None
    operations: Annotated[
        tuple[OperationInstance, ...], Field(max_length=MAX_OPERATIONS)
    ]
    independent_expenses: PlanIds = ()
    omitted_expenses: PlanIds = ()
    blockers: Annotated[tuple[PlanBlocker, ...], Field(max_length=2048)] = ()
    evidence_ids: Annotated[tuple[Key, ...], Field(max_length=32768)]
    scenario_id: Key | None = None
    assumptions: Annotated[tuple[ScenarioAssumption, ...], Field(max_length=2)] = ()

    @property
    def digest(self) -> str:
        return checksum(self)


class ExactMinor(Contract):
    numerator: Annotated[int, Field(strict=True, ge=0, le=2**160)]
    denominator: Annotated[int, Field(strict=True, gt=0, le=2**96)]


class RoundedAmount(Contract):
    scope: Key
    purpose: Literal["DEDUCTION", "UNIT_ALLOWANCE"]
    profile: Literal["FALLBACK_HALF_UP_V1", "CONTRACT_HALF_UP", "CONTRACT_DOWN"]
    exact: ExactMinor
    result: MoneyValue


class Allocation(Contract):
    expense_id: Key
    basis: MoneyValue
    before: MoneyValue
    deduction: MoneyValue
    after: MoneyValue
    exact_quota: ExactMinor


class CalculationStep(Contract):
    operation_id: Key
    occurrence: Key
    group_id: Key
    kind: Literal[
        "EXCLUDE",
        "MONEY_LIMIT",
        "UNIT_LIMIT",
        "DEDUCTIBLE",
        "COPAY",
        "PROPORTIONATE_REDUCTION",
        "AVAILABLE_COVERAGE_CAP",
    ]
    basis_kind: Literal["CURRENT_ELIGIBLE", "RECONCILED_NET", "NAMED_OUTPUT"]
    basis_operation: Key | None = None
    basis: MoneyValue
    before: MoneyValue
    deduction: MoneyValue
    after: MoneyValue
    cap: MoneyValue | None = None
    rounded: Annotated[tuple[RoundedAmount, ...], Field(max_length=MAX_EXPENSES)] = ()
    allocations: Annotated[tuple[Allocation, ...], Field(max_length=MAX_EXPENSES)]
    allocation_kind: Literal[
        "REPORTING_LARGEST_REMAINDER",
        "CONTRACT_PROPORTIONAL",
        "CONTRACT_LINE",
        "DIRECT_EXCLUSION",
    ]
    rate: ExactMinor | None = None
    derivation: Literal["INSURER_TO_PATIENT_SHARE_V1", "ROOM_SHORTFALL_V1"] | None = (
        None
    )
    limited_to_headroom: bool = Field(default=False, strict=True)
    evidence: PlanIds


class Checkpoint(Contract):
    id: Key
    kind: Literal["AFTER_OPERATION", "INDEPENDENT_COMPONENT"]
    operation_id: Key | None = None
    expenses: PlanIds
    basis: MoneyValue
    blocker_ids: Annotated[tuple[Key, ...], Field(max_length=2048)] = ()


class ExpenseState(Contract):
    expense_id: Key
    original: MoneyValue
    deductions: MoneyValue
    remaining: MoneyValue
    state: Literal["COMPLETE", "INTERMEDIATE", "UNRESOLVED"]
    allocation_basis: Literal["ESTABLISHED", "REPORTING_ONLY"] = "ESTABLISHED"


class CalculationTraceV1(Contract):
    schema_version: SchemaVersionOne = 1
    calculator_version: SchemaVersionOne = 1
    rounding_profile_version: SchemaVersionOne = 1
    plan_digest: Digest
    currency_code: Code | None
    precision: Precision | None
    steps: Annotated[tuple[CalculationStep, ...], Field(max_length=MAX_OPERATIONS)]
    expenses: Annotated[tuple[ExpenseState, ...], Field(max_length=MAX_EXPENSES)]
    checkpoints: Annotated[tuple[Checkpoint, ...], Field(max_length=1256)]
    mathematical_total: MoneyValue | None = None
    financial_deductions: MoneyValue | None = None

    @property
    def digest(self) -> str:
        return checksum(self)

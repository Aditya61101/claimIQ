"""Construct and replay policyholder assessments from approved calculation inputs."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter

from claimiq.evaluation.contracts import Code, Contract, Digest, MoneyValue, Precision
from claimiq.extraction.ingestion import SchemaVersionOne
from claimiq.policy_intelligence.retrieval_contracts import PublishedScope

from .assessment import Applicability, Finding, MaterialCoverage, PolicyAssessmentV1
from .calculator import calculate
from .contracts import (
    Expense,
    Key,
    ReconciledClaimV1,
    ReimbursementInputsV1,
    ScenarioAssumption,
    checksum,
)
from .financial import (
    CalculationStep,
    Checkpoint,
    FinancialExecutionError,
    InvalidFinancialPlan,
    PlanBlocker,
    PlanIds,
    ScenarioSelection,
)
from .plan import compile_plan


class IncompleteScenario(Contract):
    selection: ScenarioSelection
    assumptions: Annotated[
        tuple[ScenarioAssumption, ...], Field(min_length=1, max_length=2)
    ]
    plan_digest: Digest
    trace_digest: Digest
    blockers: Annotated[tuple[PlanBlocker, ...], Field(min_length=1, max_length=2048)]


class ResultBase(Contract):
    schema_version: SchemaVersionOne = 1
    calculator_version: SchemaVersionOne = 1
    rounding_profile_version: SchemaVersionOne = 1
    evaluation_id: UUID | None = None
    claim_id: UUID | None = None
    mode: Literal["QUICK", "MANAGED"]
    currency_code: Code | None
    precision: Precision | None
    input_digest: Digest
    policy_digest: Digest
    claim_digest: Digest
    plan_digest: Digest
    trace_digest: Digest
    policy_scopes: Annotated[tuple[PublishedScope, ...], Field(max_length=64)]
    submitted: MoneyValue | None
    reconciled: MoneyValue | None
    applicability: Annotated[tuple[Applicability, ...], Field(max_length=64)]
    material: Annotated[tuple[MaterialCoverage, ...], Field(max_length=64)]
    findings: Annotated[tuple[Finding, ...], Field(max_length=128)]
    expenses: Annotated[tuple[Expense, ...], Field(max_length=1000)]
    evidence: Annotated[tuple[Key, ...], Field(max_length=32768)]
    omitted_expenses: PlanIds
    blockers: Annotated[tuple[PlanBlocker, ...], Field(max_length=2048)]
    incomplete_scenarios: Annotated[
        tuple[IncompleteScenario, ...], Field(max_length=4)
    ] = ()

    @property
    def digest(self) -> str:
        return checksum(self)


class DeterminateResult(ResultBase):
    outcome: Literal["DETERMINATE"] = "DETERMINATE"
    mode: Literal["MANAGED"] = "MANAGED"
    established_amount: MoneyValue
    deductions: MoneyValue
    steps: Annotated[tuple[CalculationStep, ...], Field(max_length=256)]


class ScenarioResult(Contract):
    selection: ScenarioSelection
    assumptions: Annotated[
        tuple[ScenarioAssumption, ...], Field(min_length=1, max_length=2)
    ]
    plan_digest: Digest
    trace_digest: Digest
    amount: MoneyValue
    deductions: MoneyValue
    steps: Annotated[tuple[CalculationStep, ...], Field(max_length=256)]


class ConditionalResult(ResultBase):
    outcome: Literal["CONDITIONAL"] = "CONDITIONAL"
    scenarios: Annotated[tuple[ScenarioResult, ...], Field(min_length=1, max_length=4)]
    checkpoints: Annotated[tuple[Checkpoint, ...], Field(max_length=1256)] = ()
    partial_steps: Annotated[tuple[CalculationStep, ...], Field(max_length=256)] = ()


class PartialResult(ResultBase):
    outcome: Literal["PARTIAL"] = "PARTIAL"
    checkpoints: Annotated[tuple[Checkpoint, ...], Field(min_length=1, max_length=1256)]
    steps: Annotated[tuple[CalculationStep, ...], Field(max_length=256)]


class UndeterminedResult(ResultBase):
    outcome: Literal["UNDETERMINED"] = "UNDETERMINED"
    reason: Literal["MATERIAL_BLOCKERS", "QUICK_ASSURANCE_LIMIT"]


AssessmentResultV1 = Annotated[
    DeterminateResult | ConditionalResult | PartialResult | UndeterminedResult,
    Field(discriminator="outcome"),
]
ASSESSMENT_RESULT = TypeAdapter(AssessmentResultV1)


def build_result(
    inputs: ReimbursementInputsV1,
    claim: ReconciledClaimV1,
    policy: PolicyAssessmentV1,
    *,
    evaluation_id: UUID | None = None,
    scenarios: tuple[ScenarioSelection, ...] = (),
) -> AssessmentResultV1:
    """Build the strongest supported result without upgrading scenario authority."""
    if len(scenarios) > 4 or len({item.id for item in scenarios}) != len(scenarios):
        raise InvalidFinancialPlan(
            "At most four unique authorized scenarios are allowed."
        )
    plan = compile_plan(inputs, claim, policy)
    trace = calculate(plan)
    alternatives = []
    for selection in sorted(scenarios, key=lambda item: item.id):
        alternative = compile_plan(inputs, claim, policy, scenario=selection)
        alternatives.append((selection, alternative, calculate(alternative)))
    return _project_result(
        inputs, claim, policy, plan, trace, alternatives, evaluation_id=evaluation_id
    )


def _project_result(inputs, claim, policy, plan, trace, alternatives, *, evaluation_id):
    """Project from calculations owned and verified by the internal caller.

    The durable workflow builds and independently verifies each trace before
    this projection, so its summary and audit refer to the *same* artifacts.
    The public build_result/verify_result APIs still compile and replay.
    """
    common = dict(
        evaluation_id=evaluation_id,
        claim_id=inputs.claim_id,
        mode=inputs.mode,
        currency_code=inputs.currency_code,
        precision=inputs.precision,
        input_digest=plan.input_digest,
        policy_digest=plan.policy_digest,
        claim_digest=plan.claim_digest,
        plan_digest=plan.digest,
        trace_digest=trace.digest,
        policy_scopes=policy.elected_scopes,
        submitted=claim.submitted,
        reconciled=claim.reconciled_total,
        applicability=policy.applicability,
        material=policy.material,
        findings=policy.interpretations,
        expenses=plan.expenses,
        evidence=plan.evidence_ids,
        omitted_expenses=plan.omitted_expenses,
        blockers=plan.blockers,
    )
    authorized_scenarios = []
    incomplete_scenarios = []
    for selection, alternative, computed in alternatives:
        if computed.mathematical_total is not None:
            authorized_scenarios.append(
                ScenarioResult(
                    selection=selection,
                    assumptions=alternative.assumptions,
                    plan_digest=alternative.digest,
                    trace_digest=computed.digest,
                    amount=computed.mathematical_total,
                    deductions=computed.financial_deductions,
                    steps=computed.steps,
                )
            )
        else:
            incomplete_scenarios.append(
                IncompleteScenario(
                    selection=selection,
                    assumptions=alternative.assumptions,
                    plan_digest=alternative.digest,
                    trace_digest=computed.digest,
                    blockers=alternative.blockers,
                )
            )
    common["incomplete_scenarios"] = tuple(incomplete_scenarios)
    if trace.mathematical_total is not None and inputs.mode == "MANAGED":
        return DeterminateResult(
            **common,
            established_amount=trace.mathematical_total,
            deductions=trace.financial_deductions,
            steps=trace.steps,
        )
    if authorized_scenarios:
        return ConditionalResult(
            **common,
            scenarios=tuple(authorized_scenarios),
            checkpoints=trace.checkpoints,
            partial_steps=trace.steps,
        )
    if trace.checkpoints:
        return PartialResult(**common, checkpoints=trace.checkpoints, steps=trace.steps)
    return UndeterminedResult(
        **common,
        reason="QUICK_ASSURANCE_LIMIT"
        if trace.mathematical_total is not None
        else "MATERIAL_BLOCKERS",
    )


def verify_result(
    inputs: ReimbursementInputsV1,
    claim: ReconciledClaimV1,
    policy: PolicyAssessmentV1,
    result: AssessmentResultV1,
    *,
    scenarios: tuple[ScenarioSelection, ...] = (),
    expected_digest: str | None = None,
) -> AssessmentResultV1:
    rebuilt = build_result(
        inputs, claim, policy, evaluation_id=result.evaluation_id, scenarios=scenarios
    )
    if (
        rebuilt != result
        or rebuilt.digest != result.digest
        or expected_digest is not None
        and rebuilt.digest != expected_digest
    ):
        raise FinancialExecutionError(
            "Assessment differs from deterministic replay.", code="RESULT_MISMATCH"
        )
    return rebuilt

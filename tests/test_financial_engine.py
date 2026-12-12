"""Hand-calculated fixtures and seeded invariant tests for Phase 6C."""

import random
import subprocess
import sys
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from claimiq.domain.money import MAX_MINOR_AMOUNT
from claimiq.evaluation.contracts import MoneyValue
from claimiq.evaluation.reimbursement.applicability import CoverageAccounting
from claimiq.evaluation.reimbursement.assessment import (
    Applicability,
    Finding,
    MaterialCoverage,
    PolicyAssessmentV1,
    Precedence,
    TaskRequest,
    assess_policy,
)
from claimiq.evaluation.reimbursement.calculator import (
    allocate_proportionally,
    calculate,
    verify_trace,
)
from claimiq.evaluation.reimbursement.contracts import (
    ChargeObservation,
    Expense,
    InvoiceObservation,
    InvoiceTotals,
    Issue,
    PublishedEvidence,
    ReimbursementInputsV1,
    ScenarioAssumption,
    SuppliedCoverage,
    UserEvidence,
    checksum,
    stable_id,
)
from claimiq.evaluation.reimbursement.facts import reconcile_claim
from claimiq.evaluation.reimbursement.financial import (
    CoverageBinding,
    FinancialExecutionError,
    FinancialPlanV1,
    InvalidFinancialPlan,
    OperationInstance,
    ScenarioSelection,
)
from claimiq.evaluation.reimbursement.plan import compile_plan
from claimiq.evaluation.reimbursement.plan_validation import verify_plan
from claimiq.evaluation.reimbursement.result import (
    ASSESSMENT_RESULT,
    build_result,
    verify_result,
)
from claimiq.evaluation.reimbursement.rules import (
    AvailableCoverageCap,
    Copay,
    Deductible,
    Exclude,
    MoneyLimit,
    ProportionateReduction,
    Rate,
    UnitLimit,
)
from claimiq.policy_intelligence.retrieval_contracts import (
    PolicyEvidence,
    PublishedScope,
    ScopeIdentity,
)

A = UUID(int=1)
B = UUID(int=2)
C = UUID(int=3)
DAY_1 = date(2026, 6, 1)
DAY_2 = date(2026, 6, 2)
DIGEST = "a" * 64
SCOPE = PublishedScope(policy_version_id=A, manifest_id=B)
CLAIM_EVIDENCE = ("invoice-text",)
POLICY_EVIDENCE = ("terms",)


def test_arithmetic_import_is_independent_of_application_services():
    check = (
        "import sys; import claimiq.evaluation.reimbursement.calculator; "
        "assert not {'sqlalchemy', 'claimiq.core.database', 'claimiq.services', "
        "'langgraph', 'mcp'} & sys.modules.keys()"
    )
    subprocess.run([sys.executable, "-c", check], check=True, timeout=30)


def money(amount, code="INR"):
    return MoneyValue(amount_minor=amount, currency_code=code)


def rule(cls, key, targets, **parameters):
    return cls(
        id=key,
        obligation=parameters.pop("obligation", key),
        event="stay",
        targets=tuple(targets),
        basis=parameters.pop("basis", "CURRENT_ELIGIBLE"),
        claim_evidence=CLAIM_EVIDENCE,
        policy_evidence=POLICY_EVIDENCE,
        **parameters,
    )


def cap(targets, key="cap"):
    return rule(AvailableCoverageCap, key, targets, accounting_id="accounting")


def order(*pairs):
    return tuple(
        Precedence(before=before, after=after, evidence=POLICY_EVIDENCE)
        for before, after in pairs
    )


def fixture(*amounts, code="INR", precision=2, dates=(), categories=()):
    total = sum(amounts)
    document = InvoiceObservation(
        id="bill",
        source_id="bill",
        currency_code=code,
        evidence=CLAIM_EVIDENCE,
        totals=InvoiceTotals(gross=total),
        line_basis="GROSS",
        line_coverage="COMPLETE",
    )
    charges = tuple(
        ChargeObservation(
            id=f"line{index}",
            invoice_id="bill",
            line_id=f"line{index}",
            description="Synthetic service",
            amount=money(amount, code),
            evidence=CLAIM_EVIDENCE,
            category=categories[index] if index < len(categories) else "PROCEDURE",
            service_date=dates[index] if index < len(dates) else None,
            quantity=1 if index < len(dates) else None,
            unit="NIGHT" if index < len(dates) else None,
        )
        for index, amount in enumerate(amounts)
    )
    frozen = ReimbursementInputsV1(
        mode="MANAGED",
        claim_id=C,
        currency_code=code,
        precision=precision,
        declared=money(total, code),
        invoices=(document,),
        charges=charges,
        evidence=(
            UserEvidence(
                id=CLAIM_EVIDENCE[0], source_id="bill", role="EXPENSE", text="Invoice"
            ),
        ),
    )
    claim = reconcile_claim(frozen)
    ids = {row.charge_ids[0]: row.id for row in claim.expenses}
    return frozen, claim, tuple(ids[line.id] for line in charges)


def scope_evidence():
    return PublishedEvidence(
        id=POLICY_EVIDENCE[0],
        record=PolicyEvidence(
            scope=ScopeIdentity(
                kind="published_policy",
                digest=DIGEST,
                policy_version_id=A,
                manifest_id=B,
            ),
            evidence_ref="synthetic-fixture",
            document_id=A,
            document_revision_id=B,
            revision_sha256=DIGEST,
            role="POLICY_WORDING",
            extraction_id=A,
            generation_id=B,
            chunk_id=C,
            heading_path=(),
            printed_clause=None,
            excerpt=(),
            excerpt_truncated=False,
            method="EXACT_REPLAY",
            rank=None,
        ),
    )


def finding(subject, targets, *, applies=True, id_=None):
    return Finding(
        id=id_ or subject.lower(),
        subject=subject,
        status="ESTABLISHED",
        targets=tuple(targets),
        evidence=POLICY_EVIDENCE,
        conclusion="Independently specified fixture term applies.",
        applies=applies,
    )


def policy_for(
    frozen,
    claim,
    ids,
    *,
    operations=(),
    precedence=(),
    balance=30_000_000,
    findings=(),
    issues=(),
    account_issues=(),
    recorded=None,
):
    return PolicyAssessmentV1(
        input_digest=frozen.digest,
        claim_digest=checksum(claim),
        calendar=(),
        elected_scopes=(SCOPE,),
        applicability=(
            Applicability(
                id="trigger",
                status="ESTABLISHED",
                targets=tuple(ids),
                trigger="ADMISSION",
                day=DAY_1,
                scope=SCOPE,
                evidence=POLICY_EVIDENCE,
            ),
        ),
        material=(
            MaterialCoverage(
                id="operative-terms",
                targets=tuple(ids),
                state="SATISFIED",
                required=("GRANT", "EXCLUSION", "EXCEPTION"),
                evidence=POLICY_EVIDENCE,
            ),
        ),
        interpretations=(
            finding("HOSPITALIZATION", ids),
            finding("FINANCIAL_COMPLETENESS", ids),
            *findings,
        ),
        proposals=tuple(operations),
        precedence=precedence,
        issues=tuple(issues),
        accounting=CoverageAccounting(
            id="accounting",
            cutoff=DAY_2,
            pool_id=B,
            version_id=A,
            entitlement_id=C,
            history="COMPLETE" if balance is not None else "PARTIAL",
            history_as_of=DAY_2,
            entitlement=money(balance, frozen.currency_code)
            if balance is not None
            else None,
            movement_total=money(0, frozen.currency_code),
            recorded_balance=money(
                recorded if recorded is not None else balance, frozen.currency_code
            )
            if balance is not None or recorded is not None
            else None,
            available=money(balance, frozen.currency_code)
            if balance is not None
            else None,
            evidence=POLICY_EVIDENCE,
            issues=account_issues,
        ),
        evidence=(scope_evidence(),),
    )


def test_fully_eligible_inr_10000_with_independent_expenses():
    frozen, claim, ids = fixture(400_000, 600_000)
    policy = policy_for(frozen, claim, ids, operations=(cap(ids),))
    result = build_result(frozen, claim, policy)
    assert result.outcome == "DETERMINATE"
    assert result.established_amount == money(1_000_000)
    assert result.deductions == money(0)
    assert len(result.expenses) == 2


def test_exclusion_requires_affirmative_evidence_and_resolved_exceptions():
    frozen, claim, ids = fixture(600, 400)
    exclusion = rule(
        Exclude, "excluded-charge", ids[:1], exception_evidence=POLICY_EVIDENCE
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(exclusion, cap(ids)),
        precedence=order(("excluded-charge", "cap")),
        findings=(
            finding("EXCLUSION", ids[:1]),
            finding("EXCEPTION", ids[:1], applies=False),
        ),
    )
    assert build_result(frozen, claim, policy).established_amount == money(400)
    uncertain = policy.model_copy(
        update={"interpretations": policy.interpretations[:-1]}
    )
    result = build_result(frozen, claim, uncertain)
    assert result.outcome == "UNDETERMINED"
    assert any(
        item.issue.code == "EXCLUSION_OR_EXCEPTION_UNRESOLVED"
        for item in result.blockers
    )


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("ded", "share", 1_440_000),
        ("share", "ded", 1_420_000),
    ],
)
def test_daily_limits_deductible_and_share_sequences(first, second, expected):
    frozen, claim, ids = fixture(
        400_000,
        400_000,
        1_200_000,
        dates=(DAY_1, DAY_2),
        categories=("ROOM_AND_BOARD", "ROOM_AND_BOARD", "PROCEDURE"),
    )
    operations = (
        rule(
            UnitLimit,
            "night-one",
            ids[:1],
            amount=money(300_000),
            quantity=1,
            unit="NIGHT",
            bucket_date=DAY_1,
        ),
        rule(
            UnitLimit,
            "night-two",
            ids[1:2],
            amount=money(300_000),
            quantity=1,
            unit="NIGHT",
            bucket_date=DAY_2,
        ),
        rule(Deductible, "ded", ids, amount=money(200_000), occurrence="CLAIM"),
        rule(Copay, "share", ids, patient_share=Rate(numerator=1, denominator=10)),
        cap(ids),
    )
    precedence = order(
        ("night-one", first), ("night-two", first), (first, second), (second, "cap")
    )
    policy = policy_for(
        frozen, claim, ids, operations=operations, precedence=precedence
    )
    plan = compile_plan(frozen, claim, policy)
    assert [item.id for item in plan.operations][-3:] == [first, second, "cap"]
    trace = calculate(plan)
    assert trace.mathematical_total == money(expected)
    assert trace.steps[2].before == money(1_800_000)
    assert build_result(frozen, claim, policy).established_amount == money(expected)


def test_daily_nights_never_share_unused_allowance_and_aggregate_is_withheld():
    frozen, claim, ids = fixture(
        200_000,
        400_000,
        dates=(DAY_1, DAY_2),
        categories=("ROOM_AND_BOARD", "ROOM_AND_BOARD"),
    )
    one = rule(
        UnitLimit,
        "night-one",
        ids[:1],
        amount=money(300_000),
        quantity=1,
        unit="NIGHT",
        bucket_date=DAY_1,
    )
    two = rule(
        UnitLimit,
        "night-two",
        ids[1:],
        amount=money(300_000),
        quantity=1,
        unit="NIGHT",
        bucket_date=DAY_2,
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(one, two, cap(ids)),
        precedence=order(("night-one", "cap"), ("night-two", "cap")),
    )
    assert calculate(compile_plan(frozen, claim, policy)).mathematical_total == money(
        500_000
    )
    no_date = next(row for row in claim.expenses if row.id == ids[0]).model_copy(
        update={
            "kind": "AGGREGATE",
            "service_date": None,
            "quantity": None,
            "unit": None,
        },
    )
    changed = claim.model_copy(
        update={
            "expenses": tuple(
                no_date if row.id == no_date.id else row for row in claim.expenses
            )
        }
    )
    result = build_result(
        frozen, changed, policy.model_copy(update={"claim_digest": checksum(changed)})
    )
    assert result.outcome == "PARTIAL"
    assert any(
        item.issue.code == "DAILY_ATTRIBUTION_UNRESOLVED" for item in result.blockers
    )
    assert [step.operation_id for step in result.steps] == ["night-two"]


def test_room_shortfall_scopes_related_charges():
    frozen, claim, ids = fixture(
        400_000,
        800_000,
        200_000,
        dates=(DAY_1, DAY_1, DAY_1),
        categories=("ROOM_AND_BOARD", "CLINICIAN", "DIAGNOSTICS"),
    )
    operations = (
        rule(
            UnitLimit,
            "room",
            ids[:1],
            amount=money(300_000),
            quantity=1,
            unit="NIGHT",
            bucket_date=DAY_1,
        ),
        rule(
            ProportionateReduction,
            "related",
            ids[1:2],
            room_expense=ids[0],
            allowed_room_rate=money(300_000),
            billed_room_rate=money(400_000),
            unit="NIGHT",
            bucket_date=DAY_1,
            depends_on=("room",),
        ),
        cap(ids),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=operations,
        precedence=order(("room", "related"), ("related", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(1_100_000)
    assert [(item.after.amount_minor, item.derivation) for item in trace.steps[:2]] == [
        (300_000, None),
        (600_000, "ROOM_SHORTFALL_V1"),
    ]
    assert next(
        item for item in trace.expenses if item.expense_id == ids[2]
    ).remaining == money(200_000)


@pytest.mark.parametrize(("balance", "expected"), [(100, 100), (0, 0)])
def test_shared_coverage_once_and_exhausted_coverage(balance, expected):
    frozen, claim, ids = fixture(101, 100)
    policy = policy_for(
        frozen, claim, ids, operations=(cap(ids), cap(ids, "cap-copy")), balance=balance
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert len(trace.steps) == 1
    assert trace.mathematical_total == money(expected)
    if balance:
        allocations = {
            row.expense_id: row.deduction.amount_minor
            for row in trace.steps[0].allocations
        }
        assert allocations == {ids[0]: 51, ids[1]: 50}
        assert trace.steps[0].deduction == money(101)


def test_individual_and_shared_sublimits_and_distinct_overlapping_limits():
    frozen, claim, ids = fixture(1000, 500, 500)
    operations = (
        rule(MoneyLimit, "individual", ids[:1], amount=money(800)),
        rule(
            MoneyLimit,
            "shared",
            ids[:2],
            amount=money(900),
            allowance_basis="REMAINING",
        ),
        cap(ids),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=operations,
        precedence=order(("individual", "shared"), ("shared", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(1400)
    assert [item.deduction.amount_minor for item in trace.steps] == [200, 400, 0]


@pytest.mark.parametrize("negative", [False, True])
def test_unknown_or_negative_available_coverage_yields_named_prefix(negative):
    frozen, claim, ids = fixture(5000, 4000)
    operations = (
        rule(MoneyLimit, "benefit", ids, amount=money(8000)),
        cap(ids),
    )
    issue = Issue(
        code="NEGATIVE_RECORDED_BALANCE" if negative else "COVERAGE_HISTORY_INCOMPLETE",
        affects=("coverage",),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=operations,
        precedence=order(("benefit", "cap")),
        balance=None,
        recorded=-100 if negative else None,
        account_issues=(issue,),
    )
    result = build_result(frozen, claim, policy)
    assert result.outcome == "PARTIAL"
    assert result.checkpoints[0].basis == money(8000)
    assert result.checkpoints[0].operation_id == "benefit"
    assert "established_amount" not in result.model_dump()
    assert any(item.issue.code == issue.code for item in result.blockers)


def test_conflicting_overlap_and_order_cycle():
    frozen, claim, ids = fixture(5000, 4000)
    operations = (
        rule(Deductible, "ded", ids, amount=money(1000), occurrence="CLAIM"),
        rule(Copay, "share", ids, patient_share=Rate(numerator=1, denominator=10)),
        cap(ids),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=operations,
        precedence=order(("ded", "cap"), ("share", "cap")),
    )
    result = build_result(frozen, claim, policy)
    assert result.outcome == "UNDETERMINED"
    assert any(
        item.issue.code == "UNRESOLVED_FINANCIAL_ORDER" for item in result.blockers
    )
    cyclic = policy.model_copy(
        update={"precedence": (*policy.precedence, *order(("cap", "ded")))}
    )
    with pytest.raises(InvalidFinancialPlan, match="Cyclic"):
        compile_plan(frozen, claim, cyclic)


def test_deductible_occurrence_dedup_and_conflicting_parameters():
    frozen, claim, ids = fixture(5000, 4000)
    original = rule(Deductible, "ded", ids, amount=money(1000), occurrence="CLAIM")
    repeated = original.model_copy(update={"id": "ded-copy"})
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(original, repeated, cap(ids)),
        precedence=order(("ded-copy", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(8000)
    assert len(trace.steps) == 2
    conflict = repeated.model_copy(update={"amount": money(2000)})
    result = build_result(
        frozen,
        claim,
        policy.model_copy(update={"proposals": (original, conflict, cap(ids))}),
    )
    assert any(
        item.issue.code == "CONFLICTING_CONSTRAINT_OCCURRENCE"
        for item in result.blockers
    )
    assert result.outcome == "UNDETERMINED"


def test_reporting_allocation_blocks_later_expense_specific_benefit():
    frozen, claim, ids = fixture(500, 500)
    group = rule(MoneyLimit, "shared", ids, amount=money(800))
    later = rule(MoneyLimit, "single", ids[:1], amount=money(300))
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(group, later, cap(ids)),
        precedence=order(("shared", "single"), ("single", "cap")),
    )
    result = build_result(frozen, claim, policy)
    assert result.outcome == "PARTIAL"
    assert [item.operation_id for item in result.steps] == ["shared"]
    assert result.steps[0].allocation_kind == "REPORTING_LARGEST_REMAINDER"
    assert any(
        item.issue.code == "DEPENDENT_ALLOCATION_UNRESOLVED" for item in result.blockers
    )
    established = group.model_copy(
        update={
            "allocation": "CONTRACT_PROPORTIONAL",
            "allocation_evidence": POLICY_EVIDENCE,
        }
    )
    trace = calculate(
        compile_plan(
            frozen,
            claim,
            policy.model_copy(update={"proposals": (established, later, cap(ids))}),
        )
    )
    assert trace.mathematical_total == money(700)


def test_named_output_and_insurer_share_derivation():
    frozen, claim, ids = fixture(1000)
    limit = rule(MoneyLimit, "a-limit", ids, amount=money(900))
    ded = rule(Deductible, "ded", ids, amount=money(200), occurrence="EPISODE")
    share = rule(
        Copay,
        "share",
        ids,
        basis="NAMED_OUTPUT",
        basis_operation="a-limit",
        depends_on=("a-limit",),
        insurer_share=Rate(numerator=4, denominator=5),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(limit, ded, share, cap(ids)),
        precedence=order(("a-limit", "ded"), ("ded", "share"), ("share", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(520)
    assert trace.steps[2].basis == money(900) and trace.steps[2].before == money(700)
    assert trace.steps[2].derivation == "INSURER_TO_PATIENT_SHARE_V1"


def test_bounding_a_named_earlier_deduction_requires_explicit_authority():
    frozen, claim, ids = fixture(100)
    limit = rule(MoneyLimit, "limit", ids, amount=money(30))
    ded = rule(
        Deductible,
        "ded",
        ids,
        amount=money(80),
        occurrence="STATIC_REMAINING",
        basis="RECONCILED_NET",
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(limit, ded, cap(ids)),
        precedence=order(("limit", "ded"), ("ded", "cap")),
    )
    with pytest.raises(FinancialExecutionError, match="exceeds the current"):
        calculate(compile_plan(frozen, claim, policy))
    authorized = ded.model_copy(
        update={"limit_to_current": True, "headroom_evidence": POLICY_EVIDENCE}
    )
    trace = calculate(
        compile_plan(
            frozen,
            claim,
            policy.model_copy(update={"proposals": (limit, authorized, cap(ids))}),
        )
    )
    assert trace.mathematical_total == money(0) and trace.steps[1].limited_to_headroom


def test_unknown_deductible_has_evidenced_after_room_limit_order():
    frozen, claim, ids = fixture(
        5000,
        4000,
        dates=(DAY_1, DAY_2),
        categories=("ROOM_AND_BOARD", "ROOM_AND_BOARD"),
    )
    room = rule(
        UnitLimit,
        "room",
        ids[:1],
        amount=money(3000),
        quantity=1,
        unit="NIGHT",
        bucket_date=DAY_1,
    )
    unresolved = Issue(
        code="SEMANTIC_UNKNOWN",
        affects=("expenses",),
        evidence=POLICY_EVIDENCE,
        financial_after=("room",),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(room, cap(ids)),
        precedence=order(("room", "cap")),
        issues=(unresolved,),
    )
    result = build_result(frozen, claim, policy)
    assert result.outcome == "PARTIAL"
    assert [step.operation_id for step in result.steps] == ["room"]
    assert result.checkpoints[0].basis == money(3000)
    unsupported = unresolved.model_copy(
        update={"code": "SEMANTIC_UNSUPPORTED", "financial_after": ()}
    )
    rejected = build_result(
        frozen, claim, policy.model_copy(update={"issues": (unsupported,)})
    )
    assert rejected.outcome == "UNDETERMINED"


def test_unresolved_eligibility_preserves_an_independent_expense():
    frozen, claim, ids = fixture(500, 400)
    policy = policy_for(frozen, claim, ids, operations=(cap(ids[:1]),), balance=200)
    policy = policy.model_copy(
        update={
            "interpretations": (
                finding("TREATMENT", ids[:1]),
                finding("FINANCIAL_COMPLETENESS", ids[:1]),
            )
        }
    )
    unsafe = build_result(frozen, claim, policy)
    assert unsafe.outcome == "UNDETERMINED"
    assert any(
        item.issue.code == "COVERAGE_COHORT_UNRESOLVED" for item in unsafe.blockers
    )
    scoped_cap = cap(ids[:1]).model_copy(
        update={
            "cohort_complete": True,
            "cohort_evidence": POLICY_EVIDENCE,
        }
    )
    policy = policy.model_copy(update={"proposals": (scoped_cap,)})
    result = build_result(frozen, claim, policy)
    assert result.outcome == "PARTIAL"
    (checkpoint,) = result.checkpoints
    assert checkpoint.kind == "INDEPENDENT_COMPONENT" and checkpoint.basis == money(200)
    assert result.omitted_expenses == ids[1:]


@pytest.mark.parametrize(
    ("rounding", "scope", "allocation", "expected"),
    [
        ("FALLBACK_HALF_UP_V1", "GROUP", "REPORTING_LARGEST_REMAINDER", 1),
        ("CONTRACT_DOWN", "LINE", "CONTRACT_LINE", 2),
        ("CONTRACT_HALF_UP", "LINE", "CONTRACT_LINE", 0),
    ],
)
def test_exact_group_and_line_rounding(rounding, scope, allocation, expected):
    frozen, claim, ids = fixture(1, 1)
    share = rule(
        Copay,
        "sharing",
        ids,
        patient_share=Rate(numerator=1, denominator=2),
        rounding=rounding,
        rounding_scope=scope,
        rounding_evidence=POLICY_EVIDENCE,
        allocation=allocation,
        allocation_evidence=POLICY_EVIDENCE,
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(share, cap(ids)),
        precedence=order(("sharing", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(expected)
    assert len(trace.steps[0].rounded) == (2 if scope == "LINE" else 1)


@pytest.mark.parametrize(
    ("code", "precision"),
    [
        ("JPY", 0),
        ("XTS", 1),
        ("INR", 2),
        ("KWD", 3),
        ("CLF", 4),
    ],
)
def test_precision_and_half_up_tie(code, precision):
    frozen, claim, ids = fixture(3, code=code, precision=precision)
    share = rule(Copay, "share", ids, patient_share=Rate(numerator=1, denominator=2))
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(share, cap(ids)),
        precedence=order(("share", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.precision == precision and trace.mathematical_total == money(1, code)
    assert trace.steps[0].rounded[0].exact.model_dump() == {
        "numerator": 3,
        "denominator": 2,
    }


def test_invalid_money_mixed_currency_and_precision():
    for value in (True, 1.0, MAX_MINOR_AMOUNT + 1):
        with pytest.raises(ValueError):
            money(value)
    frozen, claim, ids = fixture(100)
    alien = rule(MoneyLimit, "USD", ids, amount=money(50, "USD"))
    policy = policy_for(frozen, claim, ids, operations=(alien, cap(ids)))
    with pytest.raises(InvalidFinancialPlan, match="one currency"):
        compile_plan(frozen, claim, policy)
    with pytest.raises(ValueError):
        ReimbursementInputsV1.model_validate({**frozen.model_dump(), "precision": 5})


def test_zero_maximum_large_exact_intermediate_and_exposed_overflow():
    frozen, claim, ids = fixture(0, MAX_MINOR_AMOUNT, dates=(DAY_1, DAY_1))
    share = rule(
        Copay,
        "share",
        ids,
        patient_share=Rate(numerator=999_999, denominator=1_000_000),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(share, cap(ids)),
        balance=MAX_MINOR_AMOUNT,
        precedence=order(("share", "cap")),
    )
    trace = calculate(compile_plan(frozen, claim, policy))
    assert trace.mathematical_total == money(9_223_372_036_855)
    assert trace.steps[0].allocations[0].deduction.amount_minor >= 0
    assert trace.steps[0].rounded[0].exact.numerator > MAX_MINOR_AMOUNT
    # Unit allowance itself is exposed money, so a large service factor must fail.
    valid = next(item for item in claim.expenses if item.id == ids[1])
    expenses = (
        valid.model_copy(
            update={
                "unit": "SERVICE",
                "quantity": Decimal(2),
                "evidence": CLAIM_EVIDENCE,
            }
        ),
    )
    standalone = direct_plan(
        expenses,
        (
            rule(
                UnitLimit,
                "units",
                ids[1:],
                amount=money(MAX_MINOR_AMOUNT),
                unit="SERVICE",
                quantity=2,
            ),
        ),
    )
    with pytest.raises(FinancialExecutionError, match="64-bit"):
        calculate(standalone)


def test_tampered_plan_step_total_or_result_fail_replay():
    frozen, claim, ids = fixture(12, 15)
    policy = policy_for(frozen, claim, ids, operations=(cap(ids),), balance=17)
    plan = compile_plan(frozen, claim, policy)
    trace = calculate(plan)
    result = build_result(frozen, claim, policy, evaluation_id=A)
    roundtrip = FinancialPlanV1.model_validate_json(plan.model_dump_json())
    assert verify_plan(roundtrip, plan.digest) == plan
    assert verify_trace(roundtrip, trace).digest == trace.digest
    assert (
        verify_result(
            frozen,
            claim,
            policy,
            ASSESSMENT_RESULT.validate_json(result.model_dump_json()),
            expected_digest=result.digest,
        )
        == result
    )
    for edited in (
        trace.model_copy(update={"steps": ()}),
        trace.model_copy(update={"steps": trace.steps * 2}),
        trace.model_copy(update={"mathematical_total": money(18)}),
        trace.model_copy(
            update={
                "steps": (
                    trace.steps[0].model_copy(
                        update={
                            "after": money(18),
                        }
                    ),
                )
            }
        ),
        trace.model_copy(
            update={
                "steps": (
                    trace.steps[0].model_copy(
                        update={
                            "allocations": (
                                trace.steps[0]
                                .allocations[0]
                                .model_copy(update={"after": money(0)}),
                            ),
                        }
                    ),
                )
            }
        ),
    ):
        with pytest.raises(FinancialExecutionError, match="differs"):
            verify_trace(plan, edited)
    (operation,) = plan.operations
    altered = operation.model_copy(
        update={"coverage": operation.coverage.model_copy(update={"amount": money(18)})}
    )
    with pytest.raises(InvalidFinancialPlan, match="digest"):
        verify_plan(plan.model_copy(update={"operations": (altered,)}), plan.digest)
    with pytest.raises(FinancialExecutionError, match="differs"):
        verify_result(
            frozen,
            claim,
            policy,
            result.model_copy(update={"established_amount": money(18)}),
        )


def direct_plan(expenses, operations):
    """Build an arithmetic fixture from established inputs."""
    currency = expenses[0].net.currency_code
    instances = []
    for index_, item in enumerate(operations):
        binding = None
        if isinstance(item, AvailableCoverageCap):
            binding = CoverageBinding(
                accounting_id=item.accounting_id,
                pool_use="pool-1",
                cutoff=DAY_2,
                amount=money(100, currency),
                authority="ESTABLISHED",
                evidence=POLICY_EVIDENCE,
            )
        occurrence = (
            stable_id("pool-cap", binding.pool_use)
            if binding
            else item.occurrence_key("episode")
        )
        instances.append(
            OperationInstance(
                occurrence=occurrence,
                rule=item,
                depends_on=item.depends_on,
                contractual_predecessors=tuple(
                    prior.id for prior in operations[:index_]
                ),
                coverage=binding,
                provenance=tuple(
                    sorted(
                        set(
                            (
                                *CLAIM_EVIDENCE,
                                *POLICY_EVIDENCE,
                                *item.rounding_evidence,
                                *item.allocation_evidence,
                                *getattr(item, "exception_evidence", ()),
                            )
                        )
                    )
                ),
            )
        )
    return FinancialPlanV1(
        input_digest=DIGEST,
        claim_digest=DIGEST,
        policy_digest=DIGEST,
        currency_code=currency,
        precision=2,
        expenses=expenses,
        reconciled_total=money(sum(row.net.amount_minor for row in expenses), currency),
        operations=tuple(instances),
        independent_expenses=tuple(item.id for item in expenses),
        evidence_ids=(*CLAIM_EVIDENCE, *POLICY_EVIDENCE),
    )


def direct_expense(key, amount, *, category="PROCEDURE"):
    return Expense(
        id=key,
        invoice_id="bill",
        kind="LINE",
        category=category,
        gross=money(amount),
        net=money(amount),
        evidence=CLAIM_EVIDENCE,
        service_date=DAY_1,
        quantity=1,
        unit="NIGHT",
    )


def test_seeded_1120_operation_and_composition_cases():
    rng = random.Random(20261210)
    seen = set()
    for index_ in range(1120):
        a, b, c = (rng.randrange(1, 1_000_000) for _ in range(3))
        expense_rows = (
            direct_expense("a", a, category="ROOM_AND_BOARD"),
            direct_expense("b", b),
            direct_expense("c", c),
        )
        kind = index_ % 7
        unit = rule(
            UnitLimit,
            "room",
            ("a",),
            amount=money(a // 2),
            quantity=1,
            unit="NIGHT",
            bucket_date=DAY_1,
        )
        alternative = (
            rule(Exclude, "exclude", ("c",), exception_evidence=POLICY_EVIDENCE),
            rule(MoneyLimit, "limit", ("b", "c"), amount=money(c)),
            unit,
            rule(
                Deductible, "ded", ("a", "b", "c"), amount=money(a), occurrence="CLAIM"
            ),
            rule(
                Copay,
                "share",
                ("a", "b", "c"),
                patient_share=Rate(numerator=rng.randrange(101), denominator=100),
            ),
            rule(
                ProportionateReduction,
                "related",
                ("b",),
                room_expense="a",
                allowed_room_rate=money(a // 2),
                billed_room_rate=money(a),
                unit="NIGHT",
                bucket_date=DAY_1,
                depends_on=("room",),
            ),
            cap(("a", "b", "c")),
        )[kind]
        operations = (
            (unit, alternative, cap(("a", "b", "c")))
            if kind == 5
            else (
                (alternative, cap(("a", "b", "c")))
                if kind != 6 and index_ % 2
                else (alternative,)
            )
        )
        plan = direct_plan(expense_rows, operations)
        trace = calculate(plan)
        seen.add(alternative.kind)
        assert (
            trace.mathematical_total.amount_minor
            + trace.financial_deductions.amount_minor
            == a + b + c
        )
        for step in trace.steps:
            assert step.before.money() == step.after.money() + step.deduction.money()
            assert (
                sum(row.deduction.amount_minor for row in step.allocations)
                == step.deduction.amount_minor
            )
            for row in step.allocations:
                assert 0 <= row.after.amount_minor <= row.before.amount_minor
                assert row.after.money() + row.deduction.money() == row.before.money()
            if step.cap:
                assert step.after.money() <= step.cap.money()
        if index_ % 16 == 0:
            assert (
                verify_trace(
                    FinancialPlanV1.model_validate_json(plan.model_dump_json()), trace
                ).digest
                == trace.digest
            )
            tighter = rule(MoneyLimit, "limit", ("a",), amount=money(a // 4))
            wider = tighter.model_copy(update={"amount": money(a // 2)})
            assert calculate(
                direct_plan(expense_rows, (tighter,))
            ).mathematical_total.money() <= (
                calculate(
                    direct_plan(expense_rows, (wider,))
                ).mathematical_total.money()
            )
        if index_ % 97 == 0:
            instance = plan.operations[0]
            with pytest.raises(InvalidFinancialPlan):
                verify_plan(
                    plan.model_copy(update={"operations": (*plan.operations, instance)})
                )
            with pytest.raises(InvalidFinancialPlan):
                verify_plan(plan.model_copy(update={"currency_code": "USD"}))
    assert len(seen) == 7


def test_largest_remainder_tie_has_stable_expense_order_and_zero_headroom():
    allocation = allocate_proportionally(1, {"zero": 0, "b": 1, "a": 1})
    assert {key: value for key, (value, _) in allocation.items()} == {
        "a": 1,
        "b": 0,
        "zero": 0,
    }
    with pytest.raises(FinancialExecutionError, match="headroom"):
        allocate_proportionally(2, {"a": 1})


def test_real_phase_6b_quick_conditional_path_and_unauthorized_cases():
    from claimiq.evaluation.reimbursement.applicability import accounting

    invoice = InvoiceObservation(
        id="bill",
        source_id="bill",
        currency_code="INR",
        evidence=CLAIM_EVIDENCE,
        totals=InvoiceTotals(net=10000),
        aggregate_basis="NET",
    )
    evidence = (
        UserEvidence(
            id=CLAIM_EVIDENCE[0],
            source_id="bill",
            role="EXPENSE",
            text="Bill INR 100.00.",
        ),
        UserEvidence(
            id="terms",
            source_id="policy",
            role="POLICY",
            text="Hospitalization eligible. No other terms. Apply remaining coverage.",
        ),
        UserEvidence(
            id="balance",
            source_id="user",
            role="COVERAGE",
            text="Use INR 35.00 at June 2.",
        ),
    )
    authorizations = (
        ScenarioAssumption(
            id="terms-ok",
            affects=("benefit-trigger",),
            condition="Use the supplied terms.",
            authority="AUTHORIZED_SCENARIO",
            evidence=POLICY_EVIDENCE,
        ),
        ScenarioAssumption(
            id="balance-ok",
            affects=("coverage",),
            condition="Use this supplied balance.",
            authority="AUTHORIZED_SCENARIO",
            evidence=("balance",),
        ),
    )
    frozen = ReimbursementInputsV1(
        mode="QUICK",
        currency_code="INR",
        precision=2,
        invoices=(invoice,),
        evidence=evidence,
        assumptions=authorizations,
        supplied_coverage=SuppliedCoverage(
            asserted_available=money(3500), cutoff=DAY_2, evidence=("balance",)
        ),
    )
    claim = reconcile_claim(frozen)
    (expense,) = claim.expenses
    ids = (expense.id,)
    task = TaskRequest(
        task_id=A,
        assessment_id=B,
        task_type="assess_policy",
        inputs_digest=frozen.digest,
        claim_digest=checksum(claim),
        permitted_targets=ids,
        evidence_ids=(*CLAIM_EVIDENCE, *POLICY_EVIDENCE),
    )
    coverage_rule = rule(
        AvailableCoverageCap, "cap", ids, accounting_id=accounting(frozen).id
    )
    policy = assess_policy(
        frozen,
        claim,
        request=task,
        submitted={
            **task.model_dump(
                include={
                    "task_id",
                    "assessment_id",
                    "task_type",
                    "task_version",
                    "inputs_digest",
                }
            ),
            "request_digest": checksum(task),
            "proposals": (coverage_rule,),
            "findings": (
                finding("HOSPITALIZATION", ids),
                finding("FINANCIAL_COMPLETENESS", ids),
            ),
            "material": (
                MaterialCoverage(
                    id="terms-review",
                    targets=ids,
                    state="SATISFIED",
                    required=("GRANT",),
                    evidence=POLICY_EVIDENCE,
                ),
            ),
        },
    )
    selection = ScenarioSelection(
        id="as-supplied", policy_assumption="terms-ok", coverage_assumption="balance-ok"
    )
    assert build_result(frozen, claim, policy).outcome == "UNDETERMINED"
    result = build_result(frozen, claim, policy, scenarios=(selection,))
    assert result.outcome == "CONDITIONAL"
    assert result.scenarios[0].amount == money(3500)
    assert "established_amount" not in result.model_dump()
    assert (
        verify_result(frozen, claim, policy, result, scenarios=(selection,)) == result
    )
    with pytest.raises(InvalidFinancialPlan, match="authorization"):
        build_result(
            frozen,
            claim,
            policy,
            scenarios=(
                selection.model_copy(
                    update={"coverage_assumption": "other"},
                ),
            ),
        )
    incomplete = build_result(
        frozen,
        claim,
        policy,
        scenarios=(
            selection.model_copy(
                update={"coverage_assumption": None},
            ),
        ),
    )
    assert incomplete.outcome == "UNDETERMINED"
    assert not getattr(incomplete, "scenarios", ())


def test_invoice_wide_net_with_unresolved_line_allocation():
    from claimiq.evaluation.reimbursement.contracts import Adjustment

    frozen, _, _ = fixture(500, 500)
    adjustment = Adjustment(
        id="adj",
        invoice_id="bill",
        event_key="discount",
        amount=money(-100),
        kind="DISCOUNT",
        basis="GROSS_TO_NET",
        evidence=CLAIM_EVIDENCE,
    )
    adjusted = ReimbursementInputsV1.model_validate(
        {
            **frozen.model_dump(),
            "adjustments": (adjustment,),
        }
    )
    claim = reconcile_claim(adjusted)
    assert claim.reconciled_total == money(900) and not claim.expenses
    policy = assess_policy(adjusted, claim)
    result = build_result(adjusted, claim, policy)
    assert result.outcome == "UNDETERMINED"
    assert result.reconciled == money(900)
    assert any(
        item.issue.code == "INVOICE_ALLOCATION_UNRESOLVED" for item in result.blockers
    )


def test_named_forward_reference_and_expense_identity_tampering():
    frozen, claim, ids = fixture(100)
    limit = rule(MoneyLimit, "limit", ids, amount=money(80))
    share = rule(
        Copay,
        "share",
        ids,
        basis="NAMED_OUTPUT",
        basis_operation="limit",
        depends_on=("limit",),
        patient_share=Rate(numerator=1, denominator=10),
    )
    policy = policy_for(
        frozen,
        claim,
        ids,
        operations=(limit, share, cap(ids)),
        precedence=order(("limit", "share"), ("share", "cap")),
    )
    plan = compile_plan(frozen, claim, policy)
    with pytest.raises(InvalidFinancialPlan, match="forward"):
        calculate(
            plan.model_copy(
                update={"operations": (plan.operations[1], *plan.operations[::2])}
            )
        )
    with pytest.raises(InvalidFinancialPlan):
        calculate(
            plan.model_copy(
                update={
                    "expenses": (plan.expenses[0].model_copy(update={"id": "foreign"}),)
                }
            )
        )
    modified = plan.operations[1].rule.model_copy(
        update={
            "basis": "RECONCILED_NET",
            "basis_operation": None,
        }
    )
    operations = (
        plan.operations[0],
        plan.operations[1].model_copy(update={"rule": modified}),
        plan.operations[2],
    )
    with pytest.raises(FinancialExecutionError, match="differs"):
        verify_trace(
            plan.model_copy(update={"operations": operations}), calculate(plan)
        )


def test_persisted_managed_claim_to_determinate_result(tmp_path):
    from claimiq.application import create_application
    from claimiq.core.config import Settings
    from claimiq.core.migrations import MigrationManager
    from claimiq.domain.money import Money
    from claimiq.evaluation.reimbursement.contracts import ManagedInput
    from claimiq.extraction.structured import (
        BillLine,
        EvidenceInput,
        HospitalBill,
        StructuredSubmission,
    )
    from claimiq.policy_intelligence.contracts import StartGeneration
    from claimiq.policy_intelligence.retrieval_contracts import (
        LexicalQuery,
        ManifestSelection,
        SealManifest,
        SearchQueries,
    )
    from claimiq.services.contracts import (
        ClaimInput,
        DocumentInput,
        MemberInput,
        PeriodInput,
        PersonInput,
        PolicyInput,
    )

    from test_reimbursement import _raw, _raw_anchor

    settings = Settings(data_dir=tmp_path / "synthetic-6c")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        svc = app.services
        member = svc.people.create(PersonInput(full_name="Synthetic member"))
        policy_record = svc.policies.register(
            PolicyInput(
                display_name="Synthetic complete policy",
                insurer_name="Synthetic insurer",
                policyholder_id=member.id,
                period=PeriodInput(
                    start_date="2026-01-01",
                    end_date_exclusive="2027-01-01",
                    currency_code="INR",
                ),
            )
        )
        version_id = policy_record.version.id
        pool = svc.coverage.create_pool(policy_record.period.id, "Synthetic pool")
        svc.policies.set_entitlement(version_id, pool.id, Money(20_000, "INR"))
        svc.policies.set_member(
            version_id, MemberInput(person_id=member.id, coverage_pool_id=pool.id)
        )
        svc.coverage.set_history(pool.id, "COMPLETE", as_of=DAY_2)
        claim_row = svc.claims.create(
            ClaimInput(person_id=member.id, admission_date=DAY_1, discharge_date=DAY_2)
        )
        svc.claims.associate(claim_row.id, policy_record.period.id)
        bill_file = tmp_path / "assessed-bill.txt"
        bill_text = "Synthetic member. Synthetic hospital. Treatment INR 100.00."
        bill_file.write_text(bill_text, encoding="utf-8")
        bill = svc.documents.import_claim(
            claim_row.id,
            bill_file,
            DocumentInput(
                display_name="Itemized bill",
                document_type="HOSPITAL_BILL",
            ),
        )
        bill_extraction = _raw(app, bill.revision.id, bill_text)
        anchor = _raw_anchor(app, bill_extraction)
        svc.extractions.submit_structured(
            bill_extraction,
            StructuredSubmission(
                facts=HospitalBill(
                    currency_code="INR",
                    patient_name="Synthetic member",
                    hospital_name="Synthetic hospital",
                    line_item_coverage="COMPLETE",
                    line_sum_basis="REPORTED_GROSS",
                    reported_gross_minor=10_000,
                    line_items=(
                        BillLine(
                            line_id="care",
                            original_description="Treatment",
                            reported_amount_minor=10_000,
                        ),
                    ),
                ),
                evidence=tuple(
                    EvidenceInput(field_path=path, quote=quote, anchor=anchor)
                    for path, quote in (
                        ("/patient_name", "Synthetic member"),
                        ("/hospital_name", "Synthetic hospital"),
                        ("/currency_code", "INR"),
                        ("/reported_gross_minor", "INR 100.00"),
                        ("/line_items/0/reported_amount_minor", "INR 100.00"),
                    )
                ),
            ),
        )
        svc.extractions.finalize(bill_extraction)
        source = tmp_path / "complete-terms.txt"
        wording = (
            "Hospitalization expenses qualify under the wording in force at admission. "
            "Apply available coverage at discharge. This is the only financial limit."
        )
        source.write_text(wording, encoding="utf-8")
        doc = svc.documents.import_policy(
            version_id,
            source,
            DocumentInput(
                display_name="Complete terms",
                document_type="POLICY_WORDING",
            ),
        )
        extraction_id = _raw(app, doc.revision.id, wording)
        svc.extractions.finalize(extraction_id)
        generation = svc.policy_intelligence.start(
            extraction_id,
            StartGeneration(
                operation_key="6c-engine",
                origin="LOCAL",
            ),
        )
        ready = svc.policy_intelligence.run_local(generation.id)
        svc.policy_retrieval.build_index(ready.id)
        svc.policies.publish(version_id)
        manifest = svc.policy_retrieval.seal_manifest(
            SealManifest(
                policy_version_id=version_id,
                selections=(
                    ManifestSelection(
                        revision_id=doc.revision.id,
                        generation_id=ready.id,
                    ),
                ),
            )
        )
        inputs = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim_row.id))
        claim = reconcile_claim(inputs)
        (expense,) = claim.expenses
        scope = PublishedScope(policy_version_id=version_id, manifest_id=manifest.id)
        search = svc.reimbursement.search(
            inputs,
            SearchQueries(
                scope=scope,
                queries=(LexicalQuery(text="available coverage"),),
            ),
        )
        (cite,) = svc.reimbursement.collect_evidence(inputs, (search.evidence[0],))
        claim_ref = expense.evidence[0]
        task = TaskRequest(
            task_id=A,
            assessment_id=B,
            task_type="assess_policy",
            inputs_digest=inputs.digest,
            claim_digest=checksum(claim),
            permitted_targets=(expense.id, "coverage"),
            evidence_ids=(cite.id, claim_ref),
        )
        response = {
            **task.model_dump(
                include={
                    "task_id",
                    "assessment_id",
                    "task_type",
                    "task_version",
                    "inputs_digest",
                }
            ),
            "request_digest": checksum(task),
            "accounting": {
                "cutoff": DAY_2,
                "version_id": version_id,
                "evidence": (cite.id,),
            },
            "findings": [
                finding(subject, (expense.id,)).model_copy(
                    update={"evidence": (cite.id,)}
                )
                for subject in ("HOSPITALIZATION", "FINANCIAL_COMPLETENESS")
            ],
            "applicability": (
                {
                    "id": "trigger",
                    "status": "ESTABLISHED",
                    "targets": (expense.id,),
                    "trigger": "ADMISSION",
                    "day": DAY_1,
                    "scope": scope,
                    "evidence": (cite.id,),
                },
            ),
            "material": (
                {
                    "id": "terms",
                    "targets": (expense.id,),
                    "state": "SATISFIED",
                    "required": ("GRANT",),
                    "evidence": (cite.id,),
                },
            ),
        }
        records = (search.evidence[0],)
        draft = svc.reimbursement.assess_policy(
            inputs, claim, request=task, submitted=response, records=records
        )
        response["proposals"] = (
            AvailableCoverageCap(
                id="cap",
                obligation="available-coverage",
                event="stay",
                targets=(expense.id,),
                basis="CURRENT_ELIGIBLE",
                policy_evidence=(cite.id,),
                claim_evidence=(claim_ref,),
                accounting_id=draft.accounting.id,
            ),
        )
        policy = svc.reimbursement.assess_policy(
            inputs, claim, request=task, submitted=response, records=records
        )
    result = build_result(inputs, claim, policy, evaluation_id=B)
    assert result.outcome == "DETERMINATE", [
        blocker.issue for blocker in result.blockers
    ]
    assert result.established_amount == money(10_000)
    assert result.steps[0].cap == money(20_000)
    assert cite.id in result.steps[0].evidence

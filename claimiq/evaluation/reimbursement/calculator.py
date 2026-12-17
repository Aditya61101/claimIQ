"""Pure exact arithmetic and audit replay for validated reimbursement plans."""

from fractions import Fraction

from claimiq.domain.money import Money
from claimiq.evaluation.contracts import MoneyValue

from .financial import (
    Allocation,
    CalculationStep,
    CalculationTraceV1,
    Checkpoint,
    ExactMinor,
    ExpenseState,
    FinancialExecutionError,
    FinancialPlanV1,
    RoundedAmount,
)
from .plan_validation import validate_plan
from .rules import (
    AvailableCoverageCap,
    Copay,
    Deductible,
    Exclude,
    MoneyLimit,
    ProportionateReduction,
    UnitLimit,
)
from .values import stable_id


def _money(value: int, currency: str) -> MoneyValue:
    amount = Money(value, currency)
    return MoneyValue(
        amount_minor=amount.amount_minor, currency_code=amount.currency_code
    )


def _exact(value: Fraction) -> ExactMinor:
    return ExactMinor(numerator=value.numerator, denominator=value.denominator)


def _round(amount: Fraction, profile: str) -> int:
    whole, remainder = divmod(amount.numerator, amount.denominator)
    if amount < 0:
        raise FinancialExecutionError("Negative rounding operand.")
    if profile == "CONTRACT_DOWN":
        return whole
    if profile in {"FALLBACK_HALF_UP_V1", "CONTRACT_HALF_UP"}:
        return whole + int(remainder * 2 >= amount.denominator)
    raise FinancialExecutionError("Unsupported rounding profile.")


def allocate_proportionally(
    amount: int, bases: dict[str, int]
) -> dict[str, tuple[int, Fraction]]:
    """Allocate a group deduction in integer units, with exact quotas for audit."""
    if type(amount) is not int or any(
        type(value) is not int or value < 0 for value in bases.values()
    ):
        raise FinancialExecutionError("Allocation requires nonnegative integer bases.")
    total = sum(bases.values())
    if not 0 <= amount <= total:
        raise FinancialExecutionError("Allocation exceeds available headroom.")
    exact = {
        key: Fraction(amount * value, total) if total else Fraction()
        for key, value in bases.items()
    }
    floors = {key: quota.numerator // quota.denominator for key, quota in exact.items()}
    residual = amount - sum(floors.values())
    candidates = sorted(bases, key=lambda key: (floors[key] - exact[key], key))
    for key in (key for key in candidates if floors[key] < bases[key]):
        if residual == 0:
            break
        floors[key] += 1
        residual -= 1
    if (
        residual
        or sum(floors.values()) != amount
        or any(not 0 <= floors[key] <= bases[key] for key in bases)
    ):
        raise FinancialExecutionError(
            "The group deduction did not reconcile to allocations."
        )
    return {key: (floors[key], exact[key]) for key in sorted(bases)}


def _basis(rule, current, original, outputs):
    if rule.basis == "CURRENT_ELIGIBLE":
        values = current
    elif rule.basis == "RECONCILED_NET":
        values = original
    else:
        values = outputs[rule.basis_operation]
    return {key: values[key] for key in sorted(rule.targets)}


def _rate(rule):
    if isinstance(rule, ProportionateReduction):
        billed = rule.billed_room_rate.amount_minor
        return Fraction(
            billed - rule.allowed_room_rate.amount_minor, billed
        ), "ROOM_SHORTFALL_V1"
    if isinstance(rule, Copay):
        if rule.patient_share:
            return Fraction(
                rule.patient_share.numerator, rule.patient_share.denominator
            ), None
        share = Fraction(rule.insurer_share.numerator, rule.insurer_share.denominator)
        return 1 - share, "INSURER_TO_PATIENT_SHARE_V1"
    return None, None


def _execute_operation(operation, original, current, outputs, currency):
    rule = operation.rule
    basis = _basis(rule, current, original, outputs)
    before = {key: current[key] for key in basis}
    basis_total, before_total = sum(basis.values()), sum(before.values())
    cap = None
    rounded = []
    bounded = False
    rate, derivation = _rate(rule)

    def rounding(value, purpose, scope):
        result = _round(value, rule.rounding)
        rounded.append(
            RoundedAmount(
                scope=scope,
                purpose=purpose,
                profile=rule.rounding,
                exact=_exact(value),
                result=_money(result, currency),
            )
        )
        return result

    def check_headroom(amount, limit):
        nonlocal bounded
        if amount > limit:
            if not rule.limit_to_current:
                raise FinancialExecutionError(
                    "An earlier-basis deduction exceeds the current balance.",
                    code="UNAUTHORIZED_HEADROOM_LIMIT",
                )
            bounded = True
            return limit
        return amount

    if isinstance(rule, Exclude):
        applied = {key: (value, Fraction(value)) for key, value in before.items()}
    elif rule.rounding_scope == "LINE":
        applied = {}
        for key, value in basis.items():
            quota = rate * value
            deduction = rounding(quota, "DEDUCTION", key)
            applied[key] = check_headroom(deduction, before[key]), quota
    else:
        if isinstance(rule, AvailableCoverageCap):
            cap = operation.coverage.amount.amount_minor
        elif isinstance(rule, MoneyLimit):
            cap = rule.amount.amount_minor
        elif isinstance(rule, UnitLimit):
            cap = rounding(
                Fraction(rule.amount.amount_minor) * Fraction(rule.quantity),
                "UNIT_ALLOWANCE",
                operation.group,
            )
        if cap is not None:
            amount = max(0, before_total - cap)
        elif isinstance(rule, Deductible):
            amount = min(basis_total, rule.amount.amount_minor)
        else:
            amount = rounding(rate * basis_total, "DEDUCTION", operation.group)
        applied = allocate_proportionally(check_headroom(amount, before_total), before)
    allocations, output = [], {}
    for key, (amount, quota) in applied.items():
        after = before[key] - amount
        if not 0 <= amount <= before[key] or after < 0:
            raise FinancialExecutionError("Expense deduction exceeds its balance.")
        output[key] = after
        allocations.append(
            Allocation(
                expense_id=key,
                basis=_money(basis[key], currency),
                before=_money(before[key], currency),
                deduction=_money(amount, currency),
                after=_money(after, currency),
                exact_quota=_exact(quota),
            )
        )
    after_total = sum(output.values())
    deduction_total = sum(item.deduction.amount_minor for item in allocations)
    if before_total != after_total + deduction_total or (
        cap is not None and after_total > cap
    ):
        raise FinancialExecutionError("Group conservation or cap invariant failed.")
    current.update(output)
    outputs[rule.id] = output
    return CalculationStep(
        operation_id=rule.id,
        occurrence=operation.occurrence,
        group_id=operation.group,
        kind=rule.kind,
        basis_kind=rule.basis,
        basis_operation=rule.basis_operation,
        basis=_money(basis_total, currency),
        before=_money(before_total, currency),
        deduction=_money(deduction_total, currency),
        after=_money(after_total, currency),
        cap=_money(cap, currency) if cap is not None else None,
        rounded=tuple(rounded),
        allocations=tuple(allocations),
        allocation_kind="DIRECT_EXCLUSION"
        if isinstance(rule, Exclude)
        else rule.allocation,
        rate=_exact(rate) if rate is not None else None,
        derivation=derivation,
        limited_to_headroom=bounded,
        evidence=operation.provenance,
    )


def _calculate(plan):
    currency = plan.currency_code
    original = {item.id: item.net.amount_minor for item in plan.expenses}
    current = dict(original)
    outputs = {}
    steps = tuple(
        _execute_operation(item, original, current, outputs, currency)
        for item in plan.operations
    )
    touched = {key for values in outputs.values() for key in values}
    reported_only = {
        row.expense_id
        for step in steps
        if step.allocation_kind == "REPORTING_LARGEST_REMAINDER"
        and len(step.allocations) > 1
        and step.deduction.amount_minor
        for row in step.allocations
    }
    omitted = set(plan.omitted_expenses)
    checkpoints = []
    latest_groups = {step.group_id: step for step in steps}
    for group_id, step in latest_groups.items():
        ids = tuple(item.expense_id for item in step.allocations)
        blockers = tuple(
            item.id for item in plan.blockers if set(item.expenses).intersection(ids)
        )
        if blockers:
            checkpoints.append(
                Checkpoint(
                    id=stable_id("checkpoint", group_id, step.operation_id),
                    kind="AFTER_OPERATION",
                    operation_id=step.operation_id,
                    expenses=ids,
                    basis=step.after,
                    blocker_ids=blockers,
                )
            )
    if plan.blockers and plan.independent_expenses:
        keys = plan.independent_expenses
        checkpoints.append(
            Checkpoint(
                id=stable_id("component", *keys),
                kind="INDEPENDENT_COMPONENT",
                expenses=keys,
                basis=_money(sum(current[key] for key in keys), currency),
            )
        )
    ledger = tuple(
        ExpenseState(
            expense_id=key,
            original=_money(original[key], currency),
            deductions=_money(original[key] - current[key], currency),
            remaining=_money(current[key], currency),
            allocation_basis="REPORTING_ONLY"
            if key in reported_only
            else "ESTABLISHED",
            state=("INTERMEDIATE" if key in touched else "UNRESOLVED")
            if key in omitted
            else "COMPLETE",
        )
        for key in sorted(current)
    )
    total = deductions = None
    if not plan.blockers:
        total = _money(sum(current.values()), currency)
        deductions = _money(
            sum(item.deductions.amount_minor for item in ledger), currency
        )
        if (
            plan.reconciled_total.money() != total.money() + deductions.money()
            or deductions.amount_minor
            != sum(step.deduction.amount_minor for step in steps)
        ):
            raise FinancialExecutionError(
                "The final calculation failed claim conservation."
            )
    return CalculationTraceV1(
        plan_digest=plan.digest,
        currency_code=currency,
        precision=plan.precision,
        steps=steps,
        expenses=ledger,
        checkpoints=tuple(checkpoints),
        mathematical_total=total,
        financial_deductions=deductions,
    )


def _execute_validated(plan: FinancialPlanV1) -> CalculationTraceV1:
    """Execute a plan just validated by the compiler or public entry point."""
    try:
        return _calculate(plan)
    except OverflowError as exc:
        raise FinancialExecutionError(
            "Financial amount exceeds signed 64-bit minor units.",
            code="FINANCIAL_OVERFLOW",
        ) from exc


def calculate(plan: FinancialPlanV1 | dict) -> CalculationTraceV1:
    """Execute a finite, mode-independent plan with exact integer/rational math."""
    return _execute_validated(validate_plan(plan))


def _verify_validated_trace(
    plan: FinancialPlanV1, trace: CalculationTraceV1
) -> CalculationTraceV1:
    expected = _execute_validated(plan)
    if expected != trace or expected.digest != trace.digest:
        raise FinancialExecutionError(
            "Calculation trace differs from deterministic replay.",
            code="TRACE_MISMATCH",
        )
    return expected


def verify_trace(
    plan: FinancialPlanV1 | dict, trace: CalculationTraceV1
) -> CalculationTraceV1:
    return _verify_validated_trace(validate_plan(plan), trace)

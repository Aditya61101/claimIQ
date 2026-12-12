"""Structural and numeric validation for independently replayable plans."""

from fractions import Fraction

from pydantic import ValidationError

from claimiq.domain.money import Money

from .financial import FinancialPlanV1, InvalidFinancialPlan, OperationInstance
from .rules import (
    AvailableCoverageCap,
    Copay,
    Deductible,
    Exclude,
    MoneyLimit,
    ProportionateReduction,
    UnitLimit,
)
from .values import checksum


def index(items, key):
    indexed = {key(item): item for item in items}
    if len(indexed) != len(items):
        raise InvalidFinancialPlan("Duplicate financial identities.")
    return indexed


def checked_minor(value, currency: str | None) -> int:
    money = value.money()
    if money.currency_code != currency or money.amount_minor < 0:
        raise InvalidFinancialPlan(
            "Financial amounts must be nonnegative and use one currency."
        )
    return money.amount_minor


def references(rule) -> set[str]:
    return set(
        (
            *rule.policy_evidence,
            *rule.claim_evidence,
            *rule.parameter_evidence,
            *rule.rounding_evidence,
            *rule.allocation_evidence,
            *rule.headroom_evidence,
            *getattr(rule, "exception_evidence", ()),
            *getattr(rule, "cohort_evidence", ()),
        )
    )


def rule_amounts(rule):
    if isinstance(rule, MoneyLimit | UnitLimit | Deductible):
        yield rule.amount
    if isinstance(rule, ProportionateReduction):
        yield rule.allowed_room_rate
        yield rule.billed_room_rate


def unsupported_basis(rule, expenses):
    """Return a material blocker for a recognized but unsupported parameterization."""
    members = [expenses[key] for key in rule.targets]
    if rule.unresolved or "UNRESOLVED" in {rule.rounding, rule.allocation}:
        return "RULE_REQUIREMENT_UNRESOLVED"
    if isinstance(rule, MoneyLimit) and rule.allowance_basis == "UNRESOLVED":
        return "SUBLIMIT_ALLOWANCE_UNRESOLVED"
    if (
        isinstance(rule, AvailableCoverageCap | MoneyLimit | UnitLimit | Exclude)
        and rule.basis != "CURRENT_ELIGIBLE"
    ):
        return "UNSUPPORTED_CAP_OR_EXCLUSION_BASIS"
    if rule.rounding_scope == "LINE" and (
        not isinstance(rule, Copay)
        or rule.rounding == "FALLBACK_HALF_UP_V1"
        or rule.allocation != "CONTRACT_LINE"
    ):
        return "UNSUPPORTED_LINE_ROUNDING"
    if rule.allocation == "CONTRACT_LINE" and (
        rule.rounding_scope != "LINE" and not isinstance(rule, Exclude)
    ):
        return "UNSUPPORTED_LINE_ALLOCATION"
    if isinstance(rule, UnitLimit):
        if rule.unit in {"DAY", "NIGHT"}:
            if (
                any(
                    item.kind != "LINE"
                    or item.service_date != rule.bucket_date
                    or item.unit != rule.unit
                    or item.quantity != 1
                    for item in members
                )
                or rule.start
                and not rule.start <= rule.bucket_date < rule.end_exclusive
            ):
                return "DAILY_ATTRIBUTION_UNRESOLVED"
        elif any(
            item.unit != "SERVICE" or item.quantity is None for item in members
        ) or sum((Fraction(item.quantity) for item in members), Fraction()) != Fraction(
            rule.quantity
        ):
            return "QUANTITY_ATTRIBUTION_UNRESOLVED"
    if isinstance(rule, ProportionateReduction):
        room = expenses.get(rule.room_expense)
        if (
            room is None
            or room.kind != "LINE"
            or room.category != "ROOM_AND_BOARD"
            or room.service_date != rule.bucket_date
            or room.unit != rule.unit
            or room.quantity != 1
            or rule.billed_room_rate not in (room.gross, room.net)
            or any(
                item.kind != "LINE"
                or item.category in {"ROOM_AND_BOARD", "UNKNOWN"}
                or item.service_date != rule.bucket_date
                for item in members
            )
        ):
            return "ROOM_SHORTFALL_BASIS_UNRESOLVED"
    return None


def can_commute(left, right) -> bool:
    """Single-expense, current-balance caps are exact min compositions."""
    cap = (AvailableCoverageCap, MoneyLimit, UnitLimit)
    return (
        left.targets == right.targets
        and len(left.targets) == 1
        and isinstance(left, cap)
        and isinstance(right, cap)
        and left.basis == right.basis == "CURRENT_ELIGIBLE"
    )


def has_line_dependency(previous, later) -> bool:
    """Does the later basis need within-group balances allocated by the earlier rule?"""
    earlier = set(previous.targets)
    scope = set(later.targets)
    if isinstance(previous, Exclude) or len(earlier) < 2 or not earlier & scope:
        return False
    if (
        later.basis == "RECONCILED_NET"
        and scope == earlier
        and later.rounding_scope == "GROUP"
        and later.allocation == "REPORTING_LARGEST_REMAINDER"
    ):
        return False
    return (
        not earlier <= scope
        or later.rounding_scope == "LINE"
        or later.allocation.startswith("CONTRACT_")
        and not isinstance(later, Exclude)
    )


def validate_plan(data: FinancialPlanV1 | dict) -> FinancialPlanV1:
    """Revalidate frozen data, including instances constructed without validation."""
    try:
        if isinstance(data, FinancialPlanV1):
            plan = FinancialPlanV1.model_validate_json(
                data.model_dump_json(warnings="error")
            )
        else:
            plan = FinancialPlanV1.model_validate(data)
        _validate(plan)
    except InvalidFinancialPlan:
        raise
    except (ValidationError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidFinancialPlan(
            "Invalid financial plan shape or monetary bounds."
        ) from exc
    return plan


def _validate(plan: FinancialPlanV1) -> None:
    expenses = index(plan.expenses, lambda item: item.id)
    operations = index(plan.operations, lambda item: item.id)
    evidence = set(plan.evidence_ids)
    if len(evidence) != len(plan.evidence_ids):
        raise InvalidFinancialPlan("Repeated evidence identities.")
    code = plan.currency_code
    if (code is None) != (plan.precision is None) or (code is None and expenses):
        raise InvalidFinancialPlan("Missing frozen plan currency or precision.")
    if (plan.scenario_id is None) != (not plan.assumptions):
        raise InvalidFinancialPlan("Scenario plans require explicit assumptions.")
    index(plan.assumptions, lambda item: item.id)
    for item in plan.assumptions:
        if item.authority != "AUTHORIZED_SCENARIO" or set(item.evidence) - evidence:
            raise InvalidFinancialPlan(
                "Scenario assumption has no authorized evidence."
            )
    original = 0
    charge_ids, adjustment_ids = set(), set()
    for expense in expenses.values():
        if set(expense.evidence) - evidence:
            raise InvalidFinancialPlan("Expense evidence is outside the plan.")
        if charge_ids.intersection(expense.charge_ids) or adjustment_ids.intersection(
            expense.adjustments
        ):
            raise InvalidFinancialPlan(
                "The plan repeats an economic charge or price adjustment."
            )
        if len(set(expense.charge_ids)) != len(expense.charge_ids) or len(
            set(expense.adjustments)
        ) != len(expense.adjustments):
            raise InvalidFinancialPlan(
                "The expense repeats a charge or price adjustment."
            )
        charge_ids.update(expense.charge_ids)
        adjustment_ids.update(expense.adjustments)
        original += checked_minor(expense.net, code)
        if expense.gross is not None:
            checked_minor(expense.gross, code)
    if code is not None:
        Money(original, code)
    if (
        plan.reconciled_total
        and checked_minor(plan.reconciled_total, code) != original
        and not plan.blockers
    ):
        raise InvalidFinancialPlan(
            "A complete ledger must reconcile to its established total."
        )
    if not plan.blockers and (not expenses or plan.reconciled_total is None):
        raise InvalidFinancialPlan(
            "A complete plan needs established reconciled expenses."
        )
    blockers = index(plan.blockers, lambda item: item.id)
    omitted = set(plan.omitted_expenses)
    independent = set(plan.independent_expenses)
    if (
        independent & omitted
        or independent | omitted != expenses.keys()
        or len(omitted) != len(plan.omitted_expenses)
        or len(independent) != len(plan.independent_expenses)
        or omitted != {key for item in blockers.values() for key in item.expenses}
    ):
        raise InvalidFinancialPlan("Invalid complete and omitted expense partition.")
    for item in blockers.values():
        if (
            set(item.expenses) - expenses.keys()
            or set(item.safe_before) - operations.keys()
            or set(item.issue.evidence) - evidence
            or item.pending_operation in operations
        ):
            raise InvalidFinancialPlan(
                "Blocker has foreign or inconsistent references."
            )

    seen: dict[str, OperationInstance] = {}
    contractual: dict[str, set[str]] = {}
    occurrences = set()
    accounting_ids = set()
    exclusions = {
        key
        for instance in plan.operations
        if isinstance(instance.rule, Exclude)
        for key in instance.rule.targets
    }
    for operation in plan.operations:
        rule = operation.rule
        predecessors = set(operation.contractual_predecessors)
        prerequisites = set(operation.depends_on)
        if (
            not set(rule.targets) <= expenses.keys()
            or (predecessors | prerequisites | set(rule.depends_on)) - seen.keys()
            or not set(rule.depends_on) <= prerequisites
            or references(rule) - set(operation.provenance)
            or set(operation.provenance) - evidence
        ):
            raise InvalidFinancialPlan(
                "Invalid target, forward dependency or evidence."
            )
        if rule.basis_operation and not set(rule.targets) <= set(
            seen[rule.basis_operation].rule.targets
        ):
            raise InvalidFinancialPlan(
                "Named amount basis does not cover the target group."
            )
        if unsupported_basis(rule, expenses):
            raise InvalidFinancialPlan("Unsupported basis in executable operation.")
        for value in rule_amounts(rule):
            checked_minor(value, code)
        _validate_coverage(operation, plan)
        if isinstance(rule, AvailableCoverageCap):
            if not rule.cohort_complete and (
                plan.reconciled_total is None
                or expenses.keys() - exclusions - set(rule.targets)
            ):
                raise InvalidFinancialPlan(
                    "Coverage cap has an incomplete pool cohort."
                )
            if rule.accounting_id in accounting_ids:
                raise InvalidFinancialPlan(
                    "An accounting balance can be applied only once."
                )
            accounting_ids.add(rule.accounting_id)
        if (
            operation.occurrence != operation.occurrence_key
            or operation.occurrence in occurrences
        ):
            raise InvalidFinancialPlan("Invalid or repeated economic occurrence.")
        occurrences.add(operation.occurrence)
        contractual[rule.id] = predecessors | {
            ancestor for parent in predecessors for ancestor in contractual[parent]
        }
        for prior in seen.values():
            if (
                set(prior.rule.targets) & set(rule.targets)
                and prior.id not in contractual[rule.id]
                and not can_commute(prior.rule, rule)
            ):
                raise InvalidFinancialPlan(
                    "Overlapping operations lack contractual order."
                )
            if (
                prior.rule.allocation == "REPORTING_LARGEST_REMAINDER"
                and has_line_dependency(prior.rule, rule)
            ):
                raise InvalidFinancialPlan(
                    "A later basis depends on reporting-only allocation."
                )
        for blocker in blockers.values():
            if (
                set(rule.targets).intersection(blocker.expenses)
                and rule.id not in blocker.safe_before
            ):
                raise InvalidFinancialPlan("Execution would bypass a material blocker.")
        seen[rule.id] = operation


def _validate_coverage(operation: OperationInstance, plan: FinancialPlanV1) -> None:
    rule = operation.rule
    binding = operation.coverage
    if isinstance(rule, AvailableCoverageCap):
        if (
            binding is None
            or binding.accounting_id != rule.accounting_id
            or not binding.evidence
            or set(binding.evidence) - set(operation.provenance)
            or binding.authority == "AUTHORIZED_SCENARIO"
            and plan.scenario_id is None
        ):
            raise InvalidFinancialPlan(
                "A cap requires an evidenced bound accounting amount."
            )
        checked_minor(binding.amount, plan.currency_code)
    elif binding is not None:
        raise InvalidFinancialPlan(
            "Coverage bindings belong to coverage cap operations."
        )


def verify_plan(
    plan: FinancialPlanV1 | dict, expected_digest: str | None = None
) -> FinancialPlanV1:
    validated = validate_plan(plan)
    if expected_digest is not None and checksum(validated) != expected_digest:
        raise InvalidFinancialPlan(
            "Financial plan digest differs.", code="PLAN_DIGEST_MISMATCH"
        )
    return validated

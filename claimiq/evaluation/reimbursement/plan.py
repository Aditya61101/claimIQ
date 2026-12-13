"""Compile accepted Phase 6B findings into a bounded, auditable execution plan."""

from collections import defaultdict
from itertools import combinations

from .assessment import PolicyAssessmentV1, PolicyResponse
from .contracts import (
    Issue,
    PublishedEvidence,
    ReconciledClaimV1,
    ReimbursementInputsV1,
    UserEvidence,
    checksum,
    stable_id,
)
from .diagnostics import RuleViolation
from .financial import (
    CoverageBinding,
    FinancialPlanV1,
    InvalidFinancialPlan,
    OperationInstance,
    PlanBlocker,
    ScenarioSelection,
)
from .plan_validation import (
    can_commute,
    checked_minor,
    has_line_dependency,
    index,
    references,
    rule_amounts,
    unsupported_basis,
    validate_plan,
)
from .rules import AvailableCoverageCap, Exclude
from .values import expense_targets

_IGNORED_ISSUES = {"RULE_ORDER_UNRESOLVED"}  # Recomputed after deduplication.
_SCENARIO_POLICY_GAPS = {
    "RULE_APPLICABILITY_UNRESOLVED",
    "CONTRACTUAL_TRIGGER_UNRESOLVED",
}


def _policy_evidence(item):
    return (
        isinstance(item, PublishedEvidence)
        or isinstance(item, UserEvidence)
        and item.role == "POLICY"
    )


def _ordered_keys(dependencies):
    """A deterministic topological projection and transitive predecessors."""
    pending = dict(dependencies)
    order, ancestors = [], {}
    while pending:
        ready = sorted(
            key for key, parents in pending.items() if parents <= ancestors.keys()
        )
        if not ready:
            raise InvalidFinancialPlan("Cyclic or missing financial dependency.")
        for key in ready:
            parents = pending.pop(key)
            ancestors[key] = parents | {
                ancestor for parent in parents for ancestor in ancestors[parent]
            }
        order.extend(ready)
    return order, ancestors


def _scenarios(inputs, selection, catalog):
    if selection is None:
        return (), False, None
    recorded = index(inputs.assumptions, lambda item: item.id)

    def select(identifier, targets):
        if identifier is None:
            return None
        item = recorded.get(identifier)
        if (
            item is None
            or item.authority != "AUTHORIZED_SCENARIO"
            or not set(item.affects).intersection(targets)
            or set(item.evidence) - catalog.keys()
            or not any(isinstance(catalog[ref], UserEvidence) for ref in item.evidence)
        ):
            raise InvalidFinancialPlan(
                "Scenario lacks explicit authorization for the affected basis."
            )
        return item

    policy = select(selection.policy_assumption, {"benefit-trigger", "policy-evidence"})
    coverage = select(selection.coverage_assumption, {"coverage"})
    if not (policy or coverage):
        raise InvalidFinancialPlan(
            "A conditional scenario requires an authorized assumption."
        )
    if policy and (
        inputs.mode != "QUICK"
        or not any(
            isinstance(catalog[ref], UserEvidence) and catalog[ref].role == "POLICY"
            for ref in policy.evidence
        )
    ):
        raise InvalidFinancialPlan(
            "Scenario policy authority requires explicitly supplied QUICK terms."
        )
    if coverage and (
        inputs.supplied_coverage is None
        or inputs.supplied_coverage.cutoff is None
        or not set(inputs.supplied_coverage.evidence).issubset(coverage.evidence)
    ):
        raise InvalidFinancialPlan(
            "Scenario coverage requires the authorized supplied amount and cutoff."
        )
    return tuple(item for item in (policy, coverage) if item), bool(policy), coverage


def _coverage_binding(inputs, policy, assumption):
    account = policy.accounting
    if assumption is not None:
        if account.available is not None:
            raise InvalidFinancialPlan(
                "A scenario cannot replace established available coverage."
            )
        supplied = inputs.supplied_coverage
        return CoverageBinding(
            accounting_id=account.id,
            pool_use=stable_id("scenario-pool", account.id),
            cutoff=supplied.cutoff,
            amount=supplied.asserted_available,
            authority="AUTHORIZED_SCENARIO",
            evidence=tuple(sorted(set(assumption.evidence))),
        )
    if account.available is None:
        return None
    if (
        account.issues
        or account.pool_id is None
        or account.cutoff is None
        or account.entitlement_id is None
        or account.version_id is None
        or account.history != "COMPLETE"
        or account.history_as_of is None
        or account.history_as_of < account.cutoff
        or account.entitlement is None
        or account.movement_total is None
        or account.recorded_balance != account.available
        or not account.evidence
    ):
        raise InvalidFinancialPlan(
            "Available coverage lacks a complete frozen accounting basis."
        )
    if (
        account.entitlement.money() + account.movement_total.money()
        != account.available.money()
    ):
        raise InvalidFinancialPlan(
            "Available coverage conflicts with the frozen ledger."
        )
    checked_minor(account.available, inputs.currency_code)
    return CoverageBinding(
        accounting_id=account.id,
        pool_use=stable_id("pool", str(account.pool_id), account.cutoff.isoformat()),
        cutoff=account.cutoff,
        amount=account.available,
        authority="ESTABLISHED",
        evidence=tuple(sorted(set(account.evidence))),
    )


def _signature(rule):
    # Ignore editorial identifiers and references. Keep the financial interpretation.
    ignored = {
        "id",
        "targets",
        "depends_on",
        "basis_operation",
        "policy_evidence",
        "claim_evidence",
        "rounding_evidence",
        "allocation_evidence",
        "headroom_evidence",
        "parameter_evidence",
        "exception_evidence",
        "cohort_evidence",
        "obligation",
    }
    if isinstance(rule, AvailableCoverageCap):
        ignored.update(("event", "start", "end_exclusive"))
    return rule.model_dump(mode="json", exclude=ignored), tuple(sorted(rule.targets))


def _canonical_rules(policy, *, reject_ambiguous_identity=False):
    proposals = index(policy.proposals, lambda item: item.id)
    for item in proposals.values():
        if set(item.depends_on) - proposals.keys():
            raise InvalidFinancialPlan("Rule depends on an unknown proposal.")
    for edge in policy.precedence:
        if {edge.before, edge.after} - proposals.keys():
            raise InvalidFinancialPlan("Precedence references an unknown proposal.")
    _ordered_keys(
        {
            key: set(rule.depends_on)
            | {edge.before for edge in policy.precedence if edge.after == key}
            for key, rule in proposals.items()
        }
    )
    by_occurrence = {}
    cited = {}
    aliases = {}
    for rule in sorted(proposals.values(), key=lambda item: item.id):
        key = (
            stable_id("accounting", rule.accounting_id)
            if isinstance(rule, AvailableCoverageCap)
            else rule.occurrence_key("episode")
        )
        effect, targets = _signature(rule)
        citation_key = (
            tuple(sorted(set(rule.policy_evidence))),
            stable_id("effect", effect, targets),
        )
        occurrence_match = by_occurrence.get(key)
        citation_match = cited.get(citation_key)
        if (
            reject_ambiguous_identity
            and occurrence_match
            and citation_match
            and occurrence_match != citation_match
        ):
            raise RuleViolation(
                "ambiguous_economic_occurrence",
                "proposals",
                "Reconcile overlapping occurrence and citation identities. "
                "Use one consistent proposal per economic obligation, or "
                "describe the ambiguity as unresolved.",
            )
        candidate = occurrence_match or citation_match
        representative = candidate or rule.id
        aliases[rule.id] = representative
        by_occurrence[key] = representative
        cited[citation_key] = representative
    rules = {key: rule for key, rule in proposals.items() if aliases[key] == key}
    provenance = defaultdict(set)
    conflicts = set()
    requirements = defaultdict(set)
    for rule in proposals.values():
        key = aliases[rule.id]
        base = rules[key]
        if _signature(base) != _signature(rule) or aliases.get(
            base.basis_operation
        ) != aliases.get(rule.basis_operation):
            conflicts.add(key)
        provenance[key].update(references(rule))
        requirements[key].update(aliases[parent] for parent in rule.depends_on)
    for key, rule in rules.items():
        if key in requirements[key]:
            raise InvalidFinancialPlan(
                "An economic occurrence depends on itself after deduplication."
            )
        rules[key] = rule.model_copy(
            update={
                "targets": tuple(sorted(rule.targets)),
                "basis_operation": aliases[rule.basis_operation]
                if rule.basis_operation
                else None,
                "depends_on": tuple(sorted(requirements[key])),
            }
        )
    edges = {key: set() for key in rules}
    for edge in policy.precedence:
        before, after = aliases[edge.before], aliases[edge.after]
        if before == after:
            raise InvalidFinancialPlan("An economic occurrence cannot precede itself.")
        edges[after].add(before)
        provenance[after].update(edge.evidence)
    return rules, aliases, edges, provenance, conflicts


def validate_financial_structure(
    response: PolicyResponse, claim: ReconciledClaimV1
) -> None:
    """Reject correctable compiler input defects before journaling a new response.

    Use the same occurrence resolution as compilation, without executing amounts
    or requiring that uncertain contractual findings become determinate.
    """
    expenses = {item.id for item in claim.expenses}
    completeness = {True: set(), False: set()}
    for i, finding in enumerate(response.findings):
        if (
            finding.subject == "FINANCIAL_COMPLETENESS"
            and finding.status == "ESTABLISHED"
            and finding.applies is not None
        ):
            scope = expense_targets(finding.targets, expenses)
            if scope & completeness[not finding.applies]:
                raise RuleViolation(
                    "conflicting_financial_completeness",
                    f"findings[{i}]",
                    "Do not assert both complete and incomplete financial terms "
                    "for the same expenses. Represent the conflict explicitly.",
                )
            completeness[finding.applies].update(scope)
        if (
            finding.subject == "CLASSIFICATION"
            and finding.status == "ESTABLISHED"
            and not set(finding.targets) <= expenses
        ):
            raise RuleViolation(
                "classification_expense_target_required",
                f"findings[{i}].targets",
                "Use exact reconciled expense IDs or the active expense group "
                "for a supported classification, not a claim or episode label.",
            )

    try:
        rules, _, edges, _, _ = _canonical_rules(
            response, reject_ambiguous_identity=True
        )
        _ordered_keys(
            {key: edges[key] | set(rule.depends_on) for key, rule in rules.items()}
        )
    except InvalidFinancialPlan as exc:
        raise RuleViolation(
            "economic_occurrence_dependency_conflict",
            "proposals",
            "Remove dependencies or precedence between copies of the same "
            "economic occurrence; the merged operation graph must be acyclic.",
        ) from exc

    positions = {rule.id: i for i, rule in enumerate(response.proposals)}
    for rule in rules.values():
        if rule.basis_operation is not None and not set(rule.targets) <= set(
            rules[rule.basis_operation].targets
        ):
            raise RuleViolation(
                "named_basis_target_mismatch",
                f"proposals[{positions[rule.id]}].basis_operation",
                "The named earlier operation must cover every target expense "
                "of this operation after occurrence deduplication.",
            )


def _compile(inputs, claim, policy, scenario):
    if (
        claim.input_digest != inputs.digest
        or policy.input_digest != inputs.digest
        or policy.claim_digest != checksum(claim)
    ):
        raise InvalidFinancialPlan(
            "Assessment inputs differ from their frozen bindings."
        )
    if claim.currency_code != inputs.currency_code:
        raise InvalidFinancialPlan(
            "Reconciliation currency differs from its frozen input."
        )
    for value in (claim.submitted, claim.reconciled_total, claim.reconciled_subtotal):
        if value is not None:
            checked_minor(value, inputs.currency_code)
    expenses = index(claim.expenses, lambda item: item.id)
    all_expenses = set(expenses)
    catalog = index((*claim.evidence, *policy.evidence), lambda item: item.id)
    for rule in policy.proposals:
        if set(rule.targets) - all_expenses:
            raise InvalidFinancialPlan("Rule references a foreign expense.")
        if references(rule) - catalog.keys() or any(
            not _policy_evidence(catalog[ref])
            for ref in (
                *rule.policy_evidence,
                *rule.rounding_evidence,
                *rule.allocation_evidence,
                *rule.headroom_evidence,
                *getattr(rule, "exception_evidence", ()),
                *getattr(rule, "cohort_evidence", ()),
            )
        ):
            raise InvalidFinancialPlan("Rule has foreign or incompatible evidence.")
        for value in rule_amounts(rule):
            checked_minor(value, inputs.currency_code)
    for edge in policy.precedence:
        if any(
            ref not in catalog or not _policy_evidence(catalog[ref])
            for ref in edge.evidence
        ):
            raise InvalidFinancialPlan(
                "Contractual precedence requires scoped policy evidence."
            )
    assumptions, supplied_policy, supplied_coverage = _scenarios(
        inputs, scenario, catalog
    )
    binding = _coverage_binding(inputs, policy, supplied_coverage)
    rules, aliases, edges, provenance, conflicts = _canonical_rules(policy)
    order, dependencies = _ordered_keys(
        {key: edges[key] | set(rule.depends_on) for key, rule in rules.items()}
    )
    _, contractual = _ordered_keys(edges)
    mapping = defaultdict(set)
    for item in expenses.values():
        for key in (item.id, item.invoice_id, *item.charge_ids, *item.adjustments):
            mapping[key].add(item.id)
    for cluster in claim.clusters:
        for key in (cluster.id, *cluster.invoice_ids):
            mapping[key].update(cluster.expense_ids)
    for key, rule in rules.items():
        mapping[key].update(rule.targets)
    for original, alias in aliases.items():
        mapping[original].update(rules[alias].targets)

    blockers = {}

    def add(issue, scope, *, pending=None, before=()):
        scope = tuple(sorted(scope))
        allowed = set(before)
        allowed |= {ancestor for key in tuple(allowed) for ancestor in contractual[key]}
        if pending is not None:
            allowed |= contractual[pending]
            allowed.discard(pending)
        identifier = stable_id("blocker", issue.model_dump(mode="json"), scope, pending)
        blockers[identifier] = PlanBlocker(
            id=identifier,
            issue=issue,
            expenses=scope,
            safe_before=tuple(sorted(allowed)),
            pending_operation=pending,
        )

    def generated(code, scope, *, pending=None, before=()):
        affects = (pending,) if pending else ("expenses",)
        add(Issue(code=code, affects=affects), scope, pending=pending, before=before)

    def affects(issue):
        global_refs = {
            "claim",
            "episode",
            "expenses",
            "policy-evidence",
            "benefit-trigger",
            "episode-identity",
            "eligibility",
        }
        affected = {expense for ref in issue.affects for expense in mapping[ref]}
        return (
            all_expenses
            if any(ref in global_refs for ref in issue.affects)
            else (affected or all_expenses)
        )

    caps = {
        key: item
        for key, item in rules.items()
        if isinstance(item, AvailableCoverageCap)
    }
    accounting_issues = set(checksum(issue) for issue in policy.accounting.issues)
    used_versions = {
        str(item.scope.policy_version_id)
        for item in policy.applicability
        if item.status == "ESTABLISHED" and item.scope is not None
    } | {
        str(scope.policy_version_id)
        for item in policy.applicability
        if item.status == "ESTABLISHED"
        for scope in item.predecessors
    }
    if policy.accounting.version_id:
        used_versions.add(str(policy.accounting.version_id))
    all_versions = {
        str(version.id) for period in inputs.periods for version in period.versions
    }
    for issue in (
        *claim.issues,
        *policy.issues,
        *policy.accounting.issues,
        *_finding_issues(policy),
    ):
        if not issue.material or issue.code in _IGNORED_ISSUES:
            continue
        if supplied_policy and issue.code in _SCENARIO_POLICY_GAPS:
            continue
        if (
            used_versions
            and issue.code
            in {"ELIGIBLE_MANIFEST_MISSING", "MANIFEST_SELECTION_REQUIRED"}
            and (set(issue.affects) & all_versions).isdisjoint(used_versions)
        ):
            continue
        if checksum(issue) in accounting_issues:
            if supplied_coverage and issue.code in {
                "ACCOUNTING_CUTOFF_UNRESOLVED",
                "COVERAGE_HISTORY_INCOMPLETE",
                "COVERAGE_HISTORY_UNVERIFIED",
                "BASE_ENTITLEMENT_UNKNOWN",
            }:
                continue
            if caps:
                for key, item in caps.items():
                    add(issue, item.targets, pending=key)
                continue
        if set(issue.evidence) - catalog.keys():
            raise InvalidFinancialPlan("A finding names foreign evidence.")
        if (
            set(issue.financial_after) - aliases.keys()
            or issue.financial_after
            and (
                not issue.evidence
                or not all(_policy_evidence(catalog[ref]) for ref in issue.evidence)
            )
        ):
            raise InvalidFinancialPlan(
                "Blocker placement requires known rules and policy evidence."
            )
        add(
            issue,
            affects(issue),
            before=tuple(aliases[key] for key in issue.financial_after),
        )
    if not expenses:
        generated("RECONCILED_EXPENSES_UNAVAILABLE", all_expenses)
    if claim.reconciled_total is None or claim.reconciled_total.amount_minor != sum(
        item.net.amount_minor for item in expenses.values()
    ):
        # Existing containment/identity issues apply their own scope. A mismatch also
        # prevents the plan from closing, while independent components may survive.
        generated("CLAIM_LEDGER_INCOMPLETE", ())
    for cluster in claim.clusters:
        if cluster.state == "WITHHELD" or cluster.unapportioned_adjustments:
            generated("INVOICE_BASIS_UNAVAILABLE", mapping[cluster.id] or all_expenses)

    for finding in policy.interpretations:
        if finding.subject != "CLASSIFICATION" or finding.status != "ESTABLISHED":
            continue
        classified = set(finding.targets)
        if (
            not classified <= expenses.keys()
            or not finding.evidence
            or (set(finding.evidence) - catalog.keys())
        ):
            raise InvalidFinancialPlan(
                "Classification has an invalid expense or evidence."
            )
        for key in classified:
            expense = expenses[key]
            if expense.category not in {"UNKNOWN", finding.category}:
                generated("CONFLICTING_EXPENSE_CLASSIFICATION", (key,))
            else:
                expenses[key] = expense.model_copy(
                    update={"category": finding.category}
                )

    def established(subjects, applies):
        supported = set()
        for finding in policy.interpretations:
            if (
                finding.subject not in subjects
                or finding.status != "ESTABLISHED"
                or finding.applies is not applies
            ):
                continue
            if set(finding.evidence) - catalog.keys() or not any(
                _policy_evidence(catalog[ref]) for ref in finding.evidence
            ):
                raise InvalidFinancialPlan(
                    "An established financial finding requires policy evidence."
                )
            supported |= expense_targets(finding.targets, all_expenses)
        return supported

    eligible = established({"HOSPITALIZATION", "TREATMENT"}, True)
    ineligible = established({"HOSPITALIZATION", "TREATMENT"}, False)
    excluded = established({"EXCLUSION"}, True)
    no_exception = established({"EXCEPTION"}, False)
    exception_applies = established({"EXCEPTION"}, True)
    complete_terms = established({"FINANCIAL_COMPLETENESS"}, True)
    material = _support_material(policy, catalog, all_expenses)
    valid_exclusions = (excluded & no_exception) - exception_applies
    excluded_rules = {
        target
        for item in rules.values()
        if isinstance(item, Exclude)
        for target in item.targets
    }
    for key in sorted(all_expenses):
        if (
            key not in eligible | (valid_exclusions & excluded_rules)
            or key in ineligible - valid_exclusions
        ):
            generated("EXPENSE_ELIGIBILITY_UNRESOLVED", (key,))
        if key not in complete_terms:
            generated("FINANCIAL_TERMS_UNCONFIRMED", (key,))
        if key not in material:
            generated("CONTRACTUAL_MATERIAL_UNRESOLVED", (key,))
        if key in excluded - excluded_rules:
            generated("EXCLUSION_OPERATION_MISSING", (key,))
    for key in order:
        rule = rules[key]
        reason = unsupported_basis(rule, expenses)
        if key in conflicts:
            reason = "CONFLICTING_CONSTRAINT_OCCURRENCE"
        if rule.basis_operation is not None and not set(rule.targets) <= set(
            rules[rule.basis_operation].targets
        ):
            raise InvalidFinancialPlan(
                "Named basis is not defined for the target expenses."
            )
        if isinstance(rule, AvailableCoverageCap):
            if rule.accounting_id != policy.accounting.id:
                raise InvalidFinancialPlan(
                    "Coverage cap names a foreign accounting observation."
                )
            if binding is None:
                reason = "AVAILABLE_COVERAGE_UNRESOLVED"
            if not rule.cohort_complete and (
                claim.reconciled_total is None
                or all_expenses
                - (valid_exclusions & excluded_rules)
                - set(rule.targets)
            ):
                reason = "COVERAGE_COHORT_UNRESOLVED"
        if isinstance(rule, Exclude) and not set(rule.targets) <= valid_exclusions:
            reason = "EXCLUSION_OR_EXCEPTION_UNRESOLVED"
        if not supplied_policy and not _rule_scope(rule, policy, catalog):
            # Scope must precede execution even when later placement is established.
            reason = "FINANCIAL_RULE_SCOPE_UNRESOLVED"
        if reason:
            generated(reason, rule.targets, pending=key)
    cap_scope = {target for rule in caps.values() for target in rule.targets}
    uncovered = all_expenses - cap_scope - (valid_exclusions & excluded_rules)
    if uncovered:
        generated("COVERAGE_CAP_NOT_ESTABLISHED", uncovered)

    for left, right in combinations(order, 2):
        first, second = rules[left], rules[right]
        if not set(first.targets).intersection(second.targets):
            continue
        if left not in contractual[right] and not can_commute(first, second):
            # Block the entire unresolved financial group on both possible paths.
            scope = set(first.targets) | set(second.targets)
            generated("UNRESOLVED_FINANCIAL_ORDER", scope, pending=left)
            generated("UNRESOLVED_FINANCIAL_ORDER", scope, pending=right)
        elif first.allocation == "REPORTING_LARGEST_REMAINDER" and has_line_dependency(
            first, second
        ):
            generated("DEPENDENT_ALLOCATION_UNRESOLVED", second.targets, pending=right)
    selected = _safe_execution(order, rules, dependencies, blockers, generated)
    while True:
        established_exclusions = {
            target
            for key in selected
            if isinstance(rules[key], Exclude)
            for target in rules[key].targets
        }
        incomplete = tuple(
            key
            for key in selected
            if key in caps
            and not caps[key].cohort_complete
            and all_expenses - established_exclusions - set(caps[key].targets)
        )
        if not incomplete:
            break
        for key in incomplete:
            generated("COVERAGE_COHORT_UNRESOLVED", caps[key].targets, pending=key)
        selected = _safe_execution(order, rules, dependencies, blockers, generated)
    omitted = {target for item in blockers.values() for target in item.expenses}
    instructions = []
    for key in selected:
        rule = rules[key]
        cap = binding if isinstance(rule, AvailableCoverageCap) else None
        occurrence = (
            stable_id("pool-cap", cap.pool_use)
            if cap
            else rule.occurrence_key("episode")
        )
        instructions.append(
            OperationInstance(
                occurrence=occurrence,
                rule=rule,
                depends_on=rule.depends_on,
                contractual_predecessors=tuple(sorted(edges[key] & set(selected))),
                coverage=cap,
                provenance=tuple(
                    sorted(provenance[key] | (set(cap.evidence) if cap else set()))
                ),
            )
        )
    return FinancialPlanV1(
        input_digest=inputs.digest,
        claim_digest=checksum(claim),
        policy_digest=checksum(policy),
        currency_code=inputs.currency_code,
        precision=inputs.precision,
        expenses=tuple(expenses[key] for key in sorted(expenses)),
        reconciled_total=claim.reconciled_total,
        operations=tuple(instructions),
        independent_expenses=tuple(sorted(all_expenses - omitted)),
        omitted_expenses=tuple(sorted(omitted)),
        blockers=tuple(
            item.model_copy(
                update={
                    "safe_before": tuple(
                        key for key in item.safe_before if key in selected
                    )
                }
            )
            for _, item in sorted(blockers.items())
        ),
        evidence_ids=tuple(sorted(catalog)),
        scenario_id=scenario.id if scenario else None,
        assumptions=assumptions,
    )


def _finding_issues(policy):
    """Keep material typed findings visible even in detached assessment inputs."""
    for item in policy.interpretations:
        if item.status in {"UNKNOWN", "CONFLICTED", "UNSUPPORTED"}:
            yield Issue(
                code="SEMANTIC_" + item.status,
                affects=item.targets,
                evidence=item.evidence,
                detail=item.conclusion,
                clarification=item.clarification,
                financial_after=item.financial_after,
            )
    for item in policy.material:
        if item.state != "SATISFIED":
            yield Issue(
                code="CONTRACTUAL_MATERIAL_" + item.state,
                affects=item.targets,
                evidence=item.evidence,
                detail=item.missing[0] if item.missing else None,
            )


def _support_material(policy, catalog, expenses):
    covered = set()
    for item in policy.material:
        if item.state != "SATISFIED":
            continue
        if any(
            ref not in catalog or not _policy_evidence(catalog[ref])
            for ref in item.evidence
        ):
            raise InvalidFinancialPlan(
                "Contractual material evidence is outside the plan scope."
            )
        covered |= expense_targets(item.targets, expenses)
    return covered


def _rule_scope(rule, policy, catalog):
    for row in policy.applicability:
        if (
            row.status != "ESTABLISHED"
            or row.scope is None
            or row.scope not in policy.elected_scopes
            or (
                set(rule.targets) - set(row.targets)
                and not set(row.targets) & {"claim", "episode", "expenses"}
            )
        ):
            continue
        allowed = {
            (scope.policy_version_id, scope.manifest_id)
            for scope in (row.scope, *row.predecessors)
            if scope in policy.elected_scopes
        }
        if all(
            isinstance(catalog[ref], PublishedEvidence)
            and (
                catalog[ref].record.scope.policy_version_id,
                catalog[ref].record.scope.manifest_id,
            )
            in allowed
            for ref in rule.policy_evidence
        ):
            return True
    return False


def _safe_execution(order, rules, dependencies, blockers, generated):
    # A withheld operation propagates to dependent calculations. Its targets also
    # propagate across any coupled operation unless contractual order proves a prefix.
    blocked = set()
    changed = True
    while changed:
        changed = False
        for key in order:
            if key in blocked:
                continue
            scope = rules[key].targets
            explicit = any(item.pending_operation == key for item in blockers.values())
            unresolved = any(
                set(scope).intersection(item.expenses) and key not in item.safe_before
                for item in blockers.values()
            )
            if explicit or unresolved or dependencies[key] & blocked:
                blocked.add(key)
                changed = True
                if not explicit:
                    generated("DEPENDENT_CALCULATION_BLOCKED", scope, pending=key)
    return tuple(key for key in order if key not in blocked)


def compile_plan(
    inputs: ReimbursementInputsV1,
    claim: ReconciledClaimV1,
    policy: PolicyAssessmentV1,
    *,
    scenario: ScenarioSelection | None = None,
) -> FinancialPlanV1:
    """Compile one established or explicitly authorized scenario calculation."""
    try:
        return validate_plan(_compile(inputs, claim, policy, scenario))
    except InvalidFinancialPlan:
        raise
    except (ValueError, OverflowError, TypeError) as exc:
        raise InvalidFinancialPlan(
            "Assessment contains invalid financial inputs."
        ) from exc

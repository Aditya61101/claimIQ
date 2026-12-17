"""Standalone task binding and policy assessment with explicit uncertainty."""

import re
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, TypeAdapter, model_validator

from claimiq.evaluation.contracts import Contract, Digest
from claimiq.extraction.ingestion import SchemaVersionOne
from claimiq.extraction.local import canonical_bytes
from claimiq.extraction.structured import CalendarDate, ExpenseCategory
from claimiq.extraction.validation import matching_number
from claimiq.policy_intelligence.retrieval_contracts import (
    PublishedScope,
    SearchQueries,
)

from .applicability import (
    AccountingSelection,
    CalendarWindow,
    CoverageAccounting,
    accounting,
    calendar_windows,
    elected_scopes,
)
from .contracts import (
    Evidence,
    EvidenceRefs,
    FactObservation,
    FactValue,
    Issue,
    Key,
    PublishedEvidence,
    RawEvidence,
    ReconciledClaimV1,
    ReconciliationDecision,
    Refs,
    RegisteredEvidence,
    ReimbursementInputsV1,
    Relationship,
    ScenarioAssumption,
    ServiceAttribution,
    StructuredEvidence,
    Text,
    UserEvidence,
    checksum,
    stable_id,
    unique,
)
from .diagnostics import RuleViolation
from .evidence import validate_frozen_evidence
from .facts import reconcile_claim
from .rules import (
    AvailableCoverageCap,
    Copay,
    Deductible,
    Exclude,
    MoneyLimit,
    ProportionateReduction,
    RuleProposal,
    UnitLimit,
)
from .values import Targets, expense_targets

TaskType = Literal["reconcile_claim", "assess_policy", "clarify_assessment"]
Status = Literal[
    "ESTABLISHED", "CONFLICTED", "UNKNOWN", "UNSUPPORTED", "NOT_APPLICABLE"
]
_PERCENT = re.compile(r"(?<![\w.,+\-−(])([0-9]{1,3}(?:\.[0-9]{1,6})?)[ \t]*%")


class TaskIdentity(Contract):
    task_id: UUID
    assessment_id: UUID
    task_type: TaskType
    task_version: SchemaVersionOne = 1
    inputs_digest: Digest


class ClarificationQuestion(Contract):
    id: Key
    target: Key
    prompt: Text
    choices: Refs = ()
    assertion_allowed: bool = Field(default=False, strict=True)
    scenario_allowed: bool = Field(default=False, strict=True)
    manifest_choices: Annotated[tuple[PublishedScope, ...], Field(max_length=64)] = ()


class TaskRequest(TaskIdentity):
    claim_digest: Digest
    permitted_targets: Annotated[tuple[Key, ...], Field(max_length=1024)]
    evidence_ids: Refs = ()
    questions: Annotated[tuple[ClarificationQuestion, ...], Field(max_length=32)] = ()
    selected_scopes: Annotated[tuple[PublishedScope, ...], Field(max_length=64)] = ()
    expense_group: Key | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def shape(self) -> Self:
        if (self.task_type == "clarify_assessment") != bool(self.questions):
            raise ValueError("Questions belong to a user clarification task.")
        if len(set(self.permitted_targets)) != len(self.permitted_targets):
            raise ValueError("Permitted targets must be unique.")
        if any(item.target not in self.permitted_targets for item in self.questions):
            raise ValueError("Question targets must be permitted.")
        unique(self.questions, lambda item: item.id)
        if len(canonical_bytes(self.model_dump(mode="json"))) > 32 * 1024:
            raise ValueError("Task metadata exceeds the task size budget.")
        return self


class ResponseBinding(TaskIdentity):
    request_digest: Digest


class Finding(Contract):
    id: Key
    subject: Literal[
        "HOSPITALIZATION",
        "TREATMENT",
        "CLASSIFICATION",
        "EXCLUSION",
        "EXCEPTION",
        "RULE_APPLICABILITY",
        "FACT",
        "RELATIONSHIP",
        "WAITING_PERIOD",
        "PRECEDENCE",
        "FINANCIAL_COMPLETENESS",
    ]
    status: Status
    targets: Targets
    evidence: Refs = ()
    conflicting_evidence: Refs = ()
    conclusion: Text | None = None
    clarification: Text | None = None
    depends_on: Refs = ()
    category: ExpenseCategory | None = None
    applies: bool | None = Field(default=None, strict=True)
    financial_after: Refs = ()

    @model_validator(mode="after")
    def support(self) -> Self:
        if self.financial_after and (
            self.subject != "RULE_APPLICABILITY"
            or self.status not in {"UNKNOWN", "CONFLICTED", "UNSUPPORTED"}
            or not self.evidence
        ):
            raise RuleViolation(
                "invalid_blocker_placement",
                "financial_after",
                "Use RULE_APPLICABILITY with UNKNOWN, CONFLICTED or UNSUPPORTED "
                "status and cite the policy evidence for the placement.",
            )
        if self.category is not None and self.subject != "CLASSIFICATION":
            raise ValueError("An expense category belongs to a classification.")
        if (
            self.status == "ESTABLISHED"
            and self.subject == "CLASSIFICATION"
            and (self.category is None or self.category == ExpenseCategory.UNKNOWN)
        ):
            raise ValueError("An established classification needs an expense category.")
        if self.applies is not None and self.status != "ESTABLISHED":
            raise ValueError("Only established findings may assert applicability.")
        if self.status in {"ESTABLISHED", "NOT_APPLICABLE"} and (
            not self.evidence or not self.conclusion
        ):
            raise ValueError("A finding needs evidence and an explicit conclusion.")
        if self.status == "CONFLICTED" and not self.conflicting_evidence:
            raise ValueError("A conflict needs conflicting evidence.")
        if self.status == "UNSUPPORTED" and not self.conclusion:
            raise ValueError("Describe the unsupported form.")
        return self


class FactProposal(Contract):
    target: Key
    observation_id: Key
    evidence: EvidenceRefs


class Applicability(Contract):
    id: Key
    status: Status
    targets: Targets
    trigger: Literal["ADMISSION", "DISCHARGE", "SERVICE"] | None = None
    day: CalendarDate | None = None
    scope: PublishedScope | None = None
    evidence: Refs = ()
    predecessors: Annotated[tuple[PublishedScope, ...], Field(max_length=16)] = ()
    detail: Text | None = None

    @model_validator(mode="after")
    def trigger_shape(self) -> Self:
        if self.status == "ESTABLISHED" and not (
            self.trigger and self.day and self.scope and self.evidence
        ):
            raise ValueError("A trigger needs a date, exact scope and evidence.")
        return self


class MaterialCoverage(Contract):
    id: Key
    targets: Targets
    state: Literal["SATISFIED", "GAP", "UNCERTAIN"]
    required: Annotated[
        tuple[
            Literal[
                "GRANT", "EXCLUSION", "EXCEPTION", "ENDORSEMENT", "RIDER", "SCHEDULE"
            ],
            ...,
        ],
        Field(min_length=1, max_length=6),
    ]
    evidence: Refs = ()
    missing: Annotated[tuple[Text, ...], Field(max_length=16)] = ()

    @model_validator(mode="after")
    def support(self) -> Self:
        if self.state == "SATISFIED" and (not self.evidence or self.missing):
            raise ValueError(
                "Satisfied material coverage needs evidence and no known gap."
            )
        if self.state == "GAP" and not self.missing:
            raise ValueError("Identify what contractual material is missing.")
        return self


class Precedence(Contract):
    before: Key
    after: Key
    evidence: EvidenceRefs


class ReconcileResponse(ResponseBinding):
    task_type: Literal["reconcile_claim"] = "reconcile_claim"
    findings: Annotated[tuple[Finding, ...], Field(max_length=128)] = ()
    facts: Annotated[tuple[FactProposal, ...], Field(max_length=128)] = ()
    relationships: Annotated[tuple[Relationship, ...], Field(max_length=128)] = ()
    decisions: Annotated[tuple[ReconciliationDecision, ...], Field(max_length=128)] = ()


class PolicyResponse(ResponseBinding):
    task_type: Literal["assess_policy"] = "assess_policy"
    findings: Annotated[tuple[Finding, ...], Field(max_length=128)] = ()
    applicability: Annotated[tuple[Applicability, ...], Field(max_length=64)] = ()
    material: Annotated[tuple[MaterialCoverage, ...], Field(max_length=64)] = ()
    proposals: Annotated[tuple[RuleProposal, ...], Field(max_length=128)] = ()
    precedence: Annotated[tuple[Precedence, ...], Field(max_length=128)] = ()
    retrieve: Annotated[tuple[SearchQueries, ...], Field(max_length=4)] = ()
    accounting: AccountingSelection | None = None


class Answer(Contract):
    question_id: Key


class CandidateAnswer(Answer):
    kind: Literal["CANDIDATE"] = "CANDIDATE"
    observation_id: Key


class AssertionAnswer(Answer):
    kind: Literal["ASSERTION"] = "ASSERTION"
    value: FactValue


class ScenarioAnswer(Answer):
    kind: Literal["SCENARIO"] = "SCENARIO"
    condition: Text


class ManifestAnswer(Answer):
    kind: Literal["MANIFEST"] = "MANIFEST"
    selection: PublishedScope


class SkipAnswer(Answer):
    kind: Literal["SKIP"] = "SKIP"


UserAnswer = Annotated[
    CandidateAnswer | AssertionAnswer | ScenarioAnswer | ManifestAnswer | SkipAnswer,
    Field(discriminator="kind"),
]


class ClarifyResponse(ResponseBinding):
    task_type: Literal["clarify_assessment"] = "clarify_assessment"
    answers: Annotated[tuple[UserAnswer, ...], Field(min_length=1, max_length=32)]


Response = Annotated[
    ReconcileResponse | PolicyResponse | ClarifyResponse,
    Field(discriminator="task_type"),
]
RESPONSE = TypeAdapter(Response)


def expense_group(claim: ReconciledClaimV1) -> str:
    return stable_id(
        "expense-group", checksum(claim), sorted(row.id for row in claim.expenses)
    )


def resolve_expense_group(
    request: TaskRequest, claim: ReconciledClaimV1, response: PolicyResponse
) -> PolicyResponse:
    group = request.expense_group
    if group is None:
        return response
    if group != expense_group(claim) or not claim.expenses:
        raise ValueError("The expense group is stale or outside the reconciled claim.")
    members = tuple(sorted(row.id for row in claim.expenses))

    def expand(rows):
        expanded = []
        for row in rows:
            if group in row.targets:
                if row.targets != (group,):
                    raise ValueError(
                        "A complete group cannot be combined with other targets."
                    )
                row = row.model_copy(update={"targets": members})
            expanded.append(row)
        return tuple(expanded)

    return response.model_copy(
        update={
            field: expand(getattr(response, field))
            for field in ("findings", "applicability", "material", "proposals")
        }
    )


class ClarificationEffect(Contract):
    observations: tuple[FactObservation, ...] = ()
    evidence: tuple[UserEvidence, ...] = ()
    assumptions: tuple[ScenarioAssumption, ...] = ()
    selections: tuple[PublishedScope, ...] = ()
    skipped: Refs = ()
    changed_targets: Annotated[tuple[Key, ...], Field(max_length=256)] = ()


class PolicyAssessmentV1(Contract):
    schema_version: SchemaVersionOne = 1
    input_digest: Digest
    claim_digest: Digest
    calendar: tuple[CalendarWindow, ...]
    elected_scopes: tuple[PublishedScope, ...]
    applicability: tuple[Applicability, ...] = ()
    material: tuple[MaterialCoverage, ...] = ()
    interpretations: tuple[Finding, ...] = ()
    interpretation_source: Literal["HOST"] | None = None
    proposals: tuple[RuleProposal, ...] = ()
    precedence: tuple[Precedence, ...] = ()
    accounting: CoverageAccounting
    evidence: tuple[PublishedEvidence, ...] = ()
    relied_on: tuple[Key, ...] = ()
    issues: tuple[Issue, ...] = ()


def _scopes(inputs, request):
    return elected_scopes(inputs, request.selected_scopes)[0]


def _policy_source(item):
    return (
        isinstance(item, PublishedEvidence)
        or isinstance(item, UserEvidence)
        and item.role == "POLICY"
    )


def _check_refs(catalog, refs, predicate=None, *, path="evidence"):
    for index, ref in enumerate(refs):
        location = f"{path}[{index}]"
        if ref not in catalog:
            raise RuleViolation(
                "evidence_not_admitted",
                location,
                "Use an evidence ID admitted to the active task.",
            )
        if predicate and not predicate(catalog[ref]):
            raise RuleViolation(
                "policy_evidence_required"
                if predicate is _policy_source
                else "claim_evidence_required",
                location,
                "Use admitted policy evidence, not claim or ledger evidence."
                if predicate is _policy_source
                else "Use admitted non-policy evidence for this field.",
            )


def _text(item: Evidence) -> tuple[str, ...]:
    if isinstance(item, PublishedEvidence):
        return tuple(piece.text for piece in item.record.excerpt)
    if isinstance(item, UserEvidence | RawEvidence):
        return (item.text,)
    if isinstance(item, StructuredEvidence) and item.anchor and item.anchor.quote:
        return (item.anchor.quote,)
    return ()


def _money_evidenced(amount, evidence, precision, codes):
    return any(
        isinstance(item, StructuredEvidence)
        and item.path.endswith("_minor")
        and item.value == amount.amount_minor
        or isinstance(item, RegisteredEvidence)
        and item.currency_code == amount.currency_code
        and item.value == amount.amount_minor
        or any(
            matching_number(
                text,
                text,
                amount.money(),
                precision,
                codes | set(re.findall(r"\b[A-Z]{3}\b", text)),
            )
            for text in _text(item)
        )
        for item in evidence
    )


def _check_rule(rule, inputs, claim, catalog, coverage, codes, *, path):
    for field in ("policy_evidence", "rounding_evidence", "allocation_evidence"):
        _check_refs(
            catalog, getattr(rule, field), _policy_source, path=f"{path}.{field}"
        )
    _check_refs(
        catalog,
        rule.claim_evidence,
        lambda item: not _policy_source(item),
        path=f"{path}.claim_evidence",
    )
    _check_refs(catalog, rule.parameter_evidence, path=f"{path}.parameter_evidence")
    expenses = {item.id: item for item in claim.expenses}
    if set(rule.targets) - expenses.keys():
        raise ValueError("A financial rule must target reconciled economic expenses.")
    if isinstance(rule, Exclude):
        _check_refs(
            catalog,
            rule.exception_evidence,
            _policy_source,
            path=f"{path}.exception_evidence",
        )
    monetary = []
    if isinstance(rule, MoneyLimit | UnitLimit | Deductible):
        monetary.append((rule.amount, rule.policy_evidence))
    if isinstance(rule, ProportionateReduction):
        room = expenses.get(rule.room_expense)
        if (
            room is None
            or room.category != "ROOM_AND_BOARD"
            or room.service_date != rule.bucket_date
            or room.unit != rule.unit
            or room.quantity != 1
        ):
            raise ValueError(
                "The room-rate template requires one evidenced billed room bucket."
            )
        if any(
            expenses[target].service_date != rule.bucket_date for target in rule.targets
        ):
            raise ValueError(
                "Related charges need attribution to the supported room bucket."
            )
        if rule.billed_room_rate not in {room.gross, room.net}:
            raise ValueError(
                "Billed room rate differs from the reconciled room charge."
            )
        monetary.extend(
            (
                (rule.allowed_room_rate, rule.policy_evidence),
                (rule.billed_room_rate, rule.claim_evidence),
            )
        )
    if isinstance(rule, UnitLimit):
        members = [expenses[target] for target in rule.targets]
        if rule.unit in {"DAY", "NIGHT"} and (
            any(
                item.service_date != rule.bucket_date
                or item.unit != rule.unit
                or item.quantity != 1
                for item in members
            )
            or rule.start
            and not rule.start <= rule.bucket_date < rule.end_exclusive
        ):
            raise ValueError("A daily cap requires evidenced per-bucket attribution.")
        if rule.unit == "SERVICE" and (
            any(item.unit != "SERVICE" or item.quantity is None for item in members)
            or sum(item.quantity for item in members) != rule.quantity
        ):
            raise ValueError(
                "A quantity cap requires the reconciled service quantities."
            )
    if isinstance(rule, Copay):
        rate = rule.patient_share or rule.insurer_share
        share = Fraction(rate.numerator, rate.denominator) * 100
        if not any(
            Fraction(Decimal(match.group(1))) == share
            for ref in rule.policy_evidence
            for text in _text(catalog[ref])
            for match in _PERCENT.finditer(text)
        ):
            raise ValueError("The cost-sharing number is absent from policy evidence.")
    for amount, references in monetary:
        if (
            amount.currency_code != inputs.currency_code
            or amount.amount_minor < 0
            or inputs.precision is None
        ):
            raise ValueError(
                "Rule amounts require the frozen currency and valid minor units."
            )
        if not _money_evidenced(
            amount, (catalog[ref] for ref in references), inputs.precision, codes
        ):
            raise ValueError("A monetary parameter is absent from its evidenced basis.")
    if isinstance(rule, AvailableCoverageCap) and rule.accounting_id != coverage.id:
        raise RuleViolation(
            "accounting_binding_mismatch",
            f"{path}.accounting_id",
            "Use the observation ID from the matching accounting preview "
            "or the default ID if no explicit selection is supplied.",
        )


def _check_findings(findings, targets, catalog, subjects=None):
    unique(findings, lambda item: item.id)
    for item in findings:
        if (
            set((*item.targets, *item.depends_on)) - targets
            or subjects
            and item.subject not in subjects
        ):
            raise ValueError(
                "A finding refers to an unavailable subject or dependency."
            )
        _check_refs(catalog, (*item.evidence, *item.conflicting_evidence))


def _covers_expenses(required, stated, calculator_version: int) -> bool:
    required = set(required)
    if calculator_version == 1:
        return required <= set(stated)
    return required <= expense_targets(stated, required)


def _check_applicability(
    item, scopes, claim, calendar, targets, catalog, *, path, calculator_version
):
    if (
        set(item.targets) - targets
        or item.scope
        and item.scope not in scopes
        or set(item.predecessors) - set(scopes)
    ):
        raise RuleViolation(
            "applicability_scope_or_target",
            path,
            "Use an elected scope and permitted assessment targets.",
        )
    _check_refs(
        catalog,
        item.evidence,
        _policy_source if item.status == "ESTABLISHED" else None,
        path=f"{path}.evidence",
    )
    if item.status != "ESTABLISHED":
        return
    if not any(
        isinstance(catalog[ref], PublishedEvidence)
        and catalog[ref].record.scope.manifest_id == item.scope.manifest_id
        for ref in item.evidence
    ):
        raise ValueError(
            "A contractual trigger must have evidence in its elected scope."
        )
    service_targets = set(item.targets)
    if calculator_version in (2, 3):
        service_targets = expense_targets(
            item.targets, {entry.id for entry in claim.expenses}
        )
    triggers = {
        "ADMISSION": {claim.episode.admission},
        "DISCHARGE": {claim.episode.discharge},
        "SERVICE": {
            entry.service_date
            for entry in claim.expenses
            if entry.id in service_targets
        },
    }
    if triggers[item.trigger] != {item.day} or not any(
        window.from_date <= item.day <= window.through_date
        and item.scope.policy_version_id == window.version_id
        and window.membership == "RECORDED"
        for window in calendar
    ):
        raise ValueError(
            "The trigger conflicts with reconciled facts or the frozen calendar."
        )


def _check_precedence(response, catalog):
    proposals = unique(response.proposals, lambda item: item.id)
    predecessors = {item.id: set(item.depends_on) for item in proposals.values()}
    for edge in response.precedence:
        _check_refs(catalog, edge.evidence, _policy_source)
        if edge.after not in predecessors or edge.before not in predecessors:
            raise ValueError("Precedence endpoints must be proposed rules.")
        predecessors[edge.after].add(edge.before)
    if any(deps - proposals.keys() for deps in predecessors.values()):
        raise ValueError("Unknown rule dependency.")
    remaining = set(predecessors)
    while remaining:
        ready = {key for key in remaining if not predecessors[key] & remaining}
        if not ready:
            raise ValueError("Cyclic financial rule dependencies.")
        remaining -= ready


def _unresolved_rule_order(response):
    # Calculation dependencies alone do not establish contractual precedence.
    ordered = {item.id: set() for item in response.proposals}
    for item in response.precedence:
        ordered[item.after].add(item.before)
    for parents in ordered.values():
        pending = set(parents)
        while pending:
            parent = pending.pop()
            unseen = ordered[parent] - parents
            parents.update(unseen)
            pending.update(unseen)
    for index, left in enumerate(response.proposals):
        for right in response.proposals[index + 1 :]:
            affected = tuple(sorted(set(left.targets) & set(right.targets)))
            if (
                affected
                and right.id not in ordered[left.id]
                and left.id not in ordered[right.id]
            ):
                yield Issue(
                    code="RULE_ORDER_UNRESOLVED",
                    affects=affected,
                    detail=f"Establish precedence between {left.id} and {right.id}.",
                )


def _check_questions(request, claim, inputs, targets):
    facts = {item.id: item for item in claim.facts}
    for question in request.questions:
        if question.target not in targets:
            raise ValueError("Question target is outside the assessment.")
        if question.choices and (
            question.target not in facts
            or set(question.choices) - set(facts[question.target].candidates)
        ):
            raise ValueError("Clarification choices must belong to the requested fact.")
        if question.assertion_allowed and question.target not in facts:
            raise ValueError("An assertion needs a typed fact target.")
        for selection in question.manifest_choices:
            if question.target != str(selection.policy_version_id):
                raise ValueError(
                    "Manifest question must target its exact policy version."
                )
            elected_scopes(inputs, (*request.selected_scopes, selection))


def validated_accounting(inputs, request, selection, catalog):
    if selection is not None:
        if "coverage" not in request.permitted_targets:
            raise ValueError("Accounting is not a permitted task target.")
        _check_refs(
            catalog, selection.evidence, _policy_source, path="accounting.evidence"
        )
        if not any(
            selection.version_id == scope.policy_version_id
            for scope in _scopes(inputs, request)
        ):
            raise ValueError("Accounting must use an elected policy version.")
    return accounting(inputs, selection, evidence_ids=tuple(catalog))


def require_applicable_cutoff(observation):
    if any(
        issue.code == "ACCOUNTING_VERSION_UNRESOLVED" for issue in observation.issues
    ):
        raise RuleViolation(
            "accounting_cutoff_version",
            "accounting",
            "Select the elected policy version governing the requested cutoff.",
        )
    return observation


def validate_response(
    inputs: ReimbursementInputsV1,
    claim: ReconciledClaimV1,
    request: TaskRequest,
    submitted: object,
    *,
    policy_evidence: tuple[PublishedEvidence, ...] = (),
    additional_evidence: tuple[UserEvidence, ...] = (),
    registered_currency_codes: frozenset[str] = frozenset(),
    require_accounting_cutoff: bool = False,
    validate_new_financial_findings: bool = False,
    calculator_version: int = 1,
) -> Response:
    """Validate response binding and mechanics against trusted inputs and evidence."""
    if calculator_version not in (1, 2, 3):
        raise ValueError("Unsupported calculator version.")
    validate_frozen_evidence(inputs)
    if (
        claim.input_digest != inputs.digest
        or request.inputs_digest != inputs.digest
        or request.claim_digest != checksum(claim)
    ):
        raise ValueError("Task inputs or reconciled claim differ from its binding.")
    if isinstance(submitted, Contract):
        submitted = submitted.model_dump(mode="json")
    response = RESPONSE.validate_python(submitted)
    if len(canonical_bytes(response.model_dump(mode="json"))) > 128 * 1024:
        raise ValueError("Response exceeds its byte budget.")
    if response.request_digest != checksum(request) or any(
        getattr(response, field) != getattr(request, field)
        for field in TaskIdentity.model_fields
    ):
        raise ValueError("Response does not belong to this exact task request.")
    scopes = _scopes(inputs, request)
    all_targets = {
        "claim",
        "episode",
        "coverage",
        "benefit-trigger",
        "policy-evidence",
        "eligibility",
        "expenses",
        "episode-identity",
        *(
            item.id
            for item in (
                *claim.facts,
                *claim.invoices,
                *claim.charges,
                *claim.expenses,
                *claim.adjustments,
                *claim.clusters,
            )
        ),
        *(str(item.id) for period in inputs.periods for item in period.versions),
    }
    targets = set(request.permitted_targets)
    if targets - all_targets:
        raise ValueError("Task targets are outside the assessment.")
    original_response = response
    if isinstance(response, PolicyResponse) and request.expense_group is not None:
        response = resolve_expense_group(request, claim, response)
        targets.update(row.id for row in claim.expenses)
    if any(
        not any(
            item.manifest_id == source.record.scope.manifest_id
            and item.policy_version_id == source.record.scope.policy_version_id
            for item in scopes
        )
        for source in policy_evidence
    ):
        raise ValueError("A policy evidence record is outside the elected scope.")
    available = unique(
        (*claim.evidence, *policy_evidence, *additional_evidence), lambda item: item.id
    )
    _check_refs(available, request.evidence_ids)
    catalog = {key: available[key] for key in request.evidence_ids}
    if (
        len(
            canonical_bytes([item.model_dump(mode="json") for item in catalog.values()])
        )
        + len(canonical_bytes(request.model_dump(mode="json")))
        > 32 * 1024
    ):
        raise ValueError("Task evidence exposure exceeds the task size budget.")
    if isinstance(response, ClarifyResponse):
        _check_questions(request, claim, inputs, targets)
        effect = clarification_effect(claim, request, response)
        elected_scopes(inputs, (*request.selected_scopes, *effect.selections))
        return response
    _check_findings(
        response.findings,
        targets,
        catalog,
        {"FACT", "RELATIONSHIP"} if isinstance(response, ReconcileResponse) else None,
    )
    if isinstance(response, ReconcileResponse):
        facts = {item.id: item for item in claim.facts}
        for item in response.facts:
            if (
                item.target not in targets
                or item.target not in facts
                or item.observation_id not in facts[item.target].candidates
            ):
                raise ValueError(
                    "Fact proposal must choose a permitted existing observation."
                )
            _check_refs(catalog, item.evidence)
            candidate = next(
                obs.reported
                for obs in claim.observations
                if obs.reported.id == item.observation_id
            )
            if not set(candidate.evidence).intersection(item.evidence):
                raise ValueError(
                    "A fact proposal needs evidence for the proposed observation."
                )
        for link in response.relationships:
            if {link.source, link.target} - targets:
                raise ValueError("Relationship endpoint was not permitted.")
            _check_refs(catalog, link.evidence, lambda item: not _policy_source(item))
        for decision in response.decisions:
            if decision.target not in targets:
                raise ValueError("Reconciliation decision target was not permitted.")
            _check_refs(
                catalog, decision.evidence, lambda item: not _policy_source(item)
            )
            if isinstance(decision, ServiceAttribution) and not any(
                decision.service_date.isoformat() in text
                for ref in decision.evidence
                for text in _text(catalog[ref])
            ):
                raise ValueError("Service date is absent from the attributed source.")
        if response.relationships or response.decisions:
            reconcile_claim(
                inputs,
                relationships=response.relationships,
                decisions=response.decisions,
            )
        return response
    # New submissions must not be journaled with an eligibility assertion that
    # the compiler will reject. Historical replay keeps its original validation.
    if validate_new_financial_findings:
        for index, finding in enumerate(response.findings):
            if (
                finding.status == "ESTABLISHED"
                and finding.applies is not None
                and finding.subject
                in {
                    "HOSPITALIZATION",
                    "TREATMENT",
                    "EXCLUSION",
                    "EXCEPTION",
                    "FINANCIAL_COMPLETENESS",
                }
                and not any(_policy_source(catalog[ref]) for ref in finding.evidence)
            ):
                raise RuleViolation(
                    "financial_finding_policy_required",
                    f"findings[{index}].evidence",
                    "Contractual applicability needs admitted policy evidence. "
                    "Record a purely factual observation as FACT instead.",
                )
    calendar = calendar_windows(inputs, claim)
    for index, item in enumerate(response.applicability):
        _check_applicability(
            item,
            scopes,
            claim,
            calendar,
            targets,
            catalog,
            path=f"applicability[{index}]",
            calculator_version=calculator_version,
        )
    for index, item in enumerate(response.material):
        if set(item.targets) - targets:
            raise ValueError("Material coverage target was not permitted.")
        _check_refs(
            catalog, item.evidence, _policy_source, path=f"material[{index}].evidence"
        )
    if any(item.scope not in scopes for item in response.retrieve):
        raise ValueError("A follow-up retrieval scope was not elected.")
    coverage = validated_accounting(inputs, request, response.accounting, catalog)
    if require_accounting_cutoff:
        require_applicable_cutoff(coverage)
    for index, item in enumerate(response.proposals):
        if set(item.targets) - targets:
            raise RuleViolation(
                "proposal_target_not_permitted",
                f"proposals[{index}].targets",
                "Use reconciled expense IDs or the exact task expense group.",
            )
        _check_rule(
            item,
            inputs,
            claim,
            catalog,
            coverage,
            set(registered_currency_codes) | {inputs.currency_code},
            path=f"proposals[{index}]",
        )
        for field in ("headroom_evidence", "cohort_evidence"):
            _check_refs(
                catalog,
                getattr(item, field, ()),
                _policy_source,
                path=f"proposals[{index}].{field}",
            )
        supported_scopes = {
            scope.manifest_id
            for finding in response.applicability
            if finding.status == "ESTABLISHED"
            and _covers_expenses(item.targets, finding.targets, calculator_version)
            for scope in (finding.scope, *finding.predecessors)
        }
        if supported_scopes and any(
            isinstance(catalog[ref], PublishedEvidence)
            and catalog[ref].record.scope.manifest_id not in supported_scopes
            for ref in item.policy_evidence
        ):
            raise ValueError("Rule evidence belongs to a different contract scope.")
    proposal_ids = {item.id for item in response.proposals}
    for index, finding in enumerate(response.findings):
        if finding.financial_after:
            _check_refs(
                catalog,
                finding.evidence,
                _policy_source,
                path=f"findings[{index}].evidence",
            )
            if set(finding.financial_after) - proposal_ids:
                raise RuleViolation(
                    "unknown_blocker_dependency",
                    f"findings[{index}].financial_after",
                    "Reference only proposal IDs in this response.",
                )
    _check_precedence(response, catalog)
    return original_response


def clarification_effect(
    claim: ReconciledClaimV1,
    request: TaskRequest,
    response: ClarifyResponse,
) -> ClarificationEffect:
    questions = unique(request.questions, lambda item: item.id)
    unique(response.answers, lambda item: item.question_id)
    facts = {item.id: item for item in claim.facts}
    candidates = {item.reported.id: item.reported for item in claim.observations}
    observations, evidence, assumptions, selections, skipped, changed = (
        [],
        [],
        [],
        [],
        [],
        set(),
    )
    for answer in response.answers:
        question = questions.get(answer.question_id)
        if question is None:
            raise ValueError("Unknown clarification question.")
        identifier = stable_id("clarified", str(request.task_id), question.id)
        if isinstance(answer, SkipAnswer):
            skipped.append(question.id)
            continue
        if isinstance(answer, ManifestAnswer):
            if answer.selection not in question.manifest_choices:
                raise ValueError("Manifest was not an eligible choice.")
            selections.append(answer.selection)
            changed.update(
                (question.target, "policy-evidence", "benefit-trigger", "coverage")
            )
            continue
        if isinstance(answer, ScenarioAnswer):
            if not question.scenario_allowed:
                raise ValueError("Scenario authorization was not requested.")
            evidence.append(
                UserEvidence(
                    id=identifier,
                    source_id=str(request.task_id),
                    role="FACT",
                    text=answer.condition,
                )
            )
            assumptions.append(
                ScenarioAssumption(
                    id=identifier,
                    condition=answer.condition,
                    affects=(question.target,),
                    authority="AUTHORIZED_SCENARIO",
                    evidence=(identifier,),
                )
            )
            continue
        fact = facts[question.target]
        if isinstance(answer, CandidateAnswer):
            if (
                answer.observation_id not in question.choices
                or answer.observation_id not in fact.candidates
            ):
                raise ValueError("Clarification selects a foreign fact candidate.")
            candidate = candidates[answer.observation_id]
            value = candidate.value
            observations.append(
                candidate.model_copy(
                    update={"id": identifier, "confirmation": "CLARIFIED"}
                )
            )
        else:
            if not question.assertion_allowed:
                raise ValueError("A new assertion was not requested.")
            value = answer.value
            evidence.append(
                UserEvidence(
                    id=identifier,
                    source_id=str(request.task_id),
                    role="FACT",
                    text=value,
                )
            )
            observations.append(
                FactObservation(
                    id=identifier,
                    subject=fact.subject,
                    field=fact.field,
                    value=value,
                    evidence=(identifier,),
                    authority="USER",
                    confirmation="CLARIFIED",
                )
            )
        if fact.state != "RESOLVED" or value != fact.value:
            changed.update((fact.id, *fact.affects))
    return ClarificationEffect(
        observations=tuple(observations),
        evidence=tuple(evidence),
        assumptions=tuple(assumptions),
        selections=tuple(selections),
        skipped=tuple(skipped),
        changed_targets=tuple(sorted(changed)),
    )


def invalidated_artifacts(
    changed_targets: tuple[Key, ...], dependencies: dict[Key, tuple[Key, ...]]
) -> tuple[Key, ...]:
    """Propagate a changed fact through dependent findings and proposals."""
    affected = set(changed_targets)
    pending = dict(dependencies)
    while invalid := {
        key for key, refs in pending.items() if affected.intersection(refs)
    }:
        affected.update(invalid)
        for key in invalid:
            del pending[key]
    return tuple(sorted(dependencies.keys() - pending.keys()))


def assess_policy(
    inputs: ReimbursementInputsV1,
    claim: ReconciledClaimV1,
    *,
    request: TaskRequest | None = None,
    submitted: object = None,
    policy_evidence: tuple[PublishedEvidence, ...] = (),
    registered_currency_codes: frozenset[str] = frozenset(),
    calculator_version: int = 1,
) -> PolicyAssessmentV1:
    if calculator_version not in (1, 2, 3):
        raise ValueError("Unsupported calculator version.")
    if claim.input_digest != inputs.digest:
        raise ValueError("Policy assessment inputs and reconciled claim do not match.")
    scopes, issues = elected_scopes(inputs, request.selected_scopes if request else ())
    calendar = calendar_windows(inputs, claim)
    issues = [
        *claim.issues,
        *issues,
        *(issue for window in calendar for issue in window.issues),
    ]
    periods_in_stay = {window.period_id for window in calendar if window.period_id}
    response = None
    if request is not None:
        response = validate_response(
            inputs,
            claim,
            request,
            submitted,
            policy_evidence=policy_evidence,
            registered_currency_codes=registered_currency_codes,
            calculator_version=calculator_version,
        )
        if not isinstance(response, PolicyResponse):
            raise ValueError("Policy assessment requires the assess_policy response.")
        response = resolve_expense_group(request, claim, response)
    coverage = accounting(
        inputs,
        response.accounting if response else None,
        evidence_ids=tuple(item.id for item in policy_evidence),
    )
    if len(periods_in_stay) > 1 and (
        not response
        or not response.applicability
        or any(
            item.status != "ESTABLISHED" or item.trigger == "SERVICE"
            for item in response.applicability
        )
        or len({item.scope.policy_version_id for item in response.applicability}) != 1
    ):
        issues.append(
            Issue(
                code="CROSS_PERIOD_ALLOCATION_UNSUPPORTED",
                affects=("benefit-trigger", "expenses"),
            )
        )
    if not response or not response.applicability:
        issues.append(
            Issue(code="CONTRACTUAL_TRIGGER_UNRESOLVED", affects=("benefit-trigger",))
        )
    if not response or not response.material:
        issues.append(
            Issue(code="CONTRACTUAL_MATERIAL_UNASSESSED", affects=("policy-evidence",))
        )
    if not response or not any(
        item.subject in {"HOSPITALIZATION", "TREATMENT"} for item in response.findings
    ):
        issues.append(Issue(code="ELIGIBILITY_UNASSESSED", affects=("eligibility",)))
    relied_on = set()
    if response:
        issues.extend(_unresolved_rule_order(response))
        for item in response.findings:
            relied_on.update((*item.evidence, *item.conflicting_evidence))
            if item.status in {"CONFLICTED", "UNKNOWN", "UNSUPPORTED"}:
                issues.append(
                    Issue(
                        code="SEMANTIC_" + item.status,
                        affects=item.targets,
                        evidence=item.evidence,
                        detail=item.conclusion,
                        clarification=item.clarification,
                        financial_after=item.financial_after,
                    )
                )
        for item in response.material:
            relied_on.update(item.evidence)
            if item.state != "SATISFIED":
                issues.append(
                    Issue(
                        code="CONTRACTUAL_MATERIAL_" + item.state,
                        affects=item.targets,
                        evidence=item.evidence,
                        detail=item.missing[0] if item.missing else None,
                    )
                )
        for item in response.applicability:
            relied_on.update(item.evidence)
            if item.status not in {"ESTABLISHED", "NOT_APPLICABLE"}:
                issues.append(
                    Issue(
                        code="APPLICABILITY_" + item.status,
                        affects=item.targets,
                        evidence=item.evidence,
                        detail=item.detail,
                    )
                )
        for item in response.proposals:
            relied_on.update(
                (
                    *item.policy_evidence,
                    *item.claim_evidence,
                    *item.parameter_evidence,
                    *item.rounding_evidence,
                    *item.allocation_evidence,
                )
            )
            if item.unresolved or "UNRESOLVED" in {item.rounding, item.allocation}:
                issues.append(
                    Issue(code="RULE_REQUIREMENT_UNRESOLVED", affects=item.targets)
                )
            if not any(
                row.status == "ESTABLISHED"
                and _covers_expenses(item.targets, row.targets, calculator_version)
                for row in response.applicability
            ):
                issues.append(
                    Issue(code="RULE_APPLICABILITY_UNRESOLVED", affects=item.targets)
                )
            if not any(
                row.state == "SATISFIED"
                and _covers_expenses(item.targets, row.targets, calculator_version)
                for row in response.material
            ):
                issues.append(
                    Issue(code="RULE_MATERIAL_UNRESOLVED", affects=item.targets)
                )
        for edge in response.precedence:
            relied_on.update(edge.evidence)
        if response.accounting:
            relied_on.update(response.accounting.evidence)
    return PolicyAssessmentV1(
        input_digest=inputs.digest,
        claim_digest=checksum(claim),
        calendar=calendar,
        elected_scopes=scopes,
        applicability=response.applicability if response else (),
        material=response.material if response else (),
        interpretations=response.findings if response else (),
        proposals=response.proposals if response else (),
        precedence=response.precedence if response else (),
        interpretation_source="HOST" if response else None,
        accounting=coverage,
        evidence=policy_evidence,
        relied_on=tuple(sorted(relied_on)),
        issues=tuple((*issues, *coverage.issues)),
    )

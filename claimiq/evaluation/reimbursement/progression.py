"""Project reimbursement tasks from frozen inputs and accepted responses."""

from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID, uuid5

from pydantic import ValidationError

from claimiq.core.serialization import canonical_bytes
from claimiq.evaluation.contracts import artifact_bytes, digest
from claimiq.evaluation.types import TaskKind, TaskStatus
from claimiq.evaluation.workflow import RecoveryIssue
from claimiq.models.evaluation import ReasoningTask
from claimiq.policy_intelligence.retrieval_contracts import (
    LexicalQuery,
    PublishedScope,
    SearchQueries,
)

from .applicability import calendar_windows, elected_scopes
from .assessment import (
    RESPONSE,
    ClarificationQuestion,
    ClarifyResponse,
    PolicyResponse,
    ReconcileResponse,
    TaskRequest,
    assess_policy,
    clarification_effect,
    expense_group,
    resolve_expense_group,
    validate_response,
)
from .calculator import _execute_validated, _verify_validated_trace
from .contracts import ReconciledClaimV1, ReimbursementInputsV1
from .diagnostics import NestedValidation, RuleViolation
from .durable_contracts import (
    AUDIT_LIMIT,
    PAGE_LIMIT,
    RECEIPT_LIMIT,
    Audit,
    Consumption,
    FinancialAudit,
    HostSubmission,
    Identity,
    ReceiptRef,
    RequestEnvelope,
    SearchAction,
    Snapshot,
    Submission,
    TaskRef,
    size,
)
from .facts import reconcile_claim
from .financial import FinancialExecutionError, InvalidFinancialPlan, ScenarioSelection
from .plan import compile_plan, validate_financial_structure
from .result import _project_result
from .values import Issue, checksum, stable_id

_GLOBAL_TARGETS = (
    "claim",
    "episode",
    "coverage",
    "benefit-trigger",
    "policy-evidence",
    "eligibility",
    "expenses",
    "episode-identity",
)


@dataclass(frozen=True)
class Task:
    row: ReasoningTask
    envelope: RequestEnvelope
    submission: Submission | None

    def marker(self) -> Consumption:
        if self.submission is None or self.row.response_sha256 is None:
            raise RecoveryIssue("A consumption marker requires durable acceptance.")
        return Consumption(
            step=self.envelope.step,
            task_id=self.envelope.request.task_id,
            interrupt_id=self.envelope.interrupt_id,
            response_sha256=self.row.response_sha256,
        )


def load_task(row, run_id: UUID) -> Task:
    envelope = RequestEnvelope.model_validate(row.request_payload)
    req = envelope.request
    if (
        req.assessment_id != run_id
        or req.task_id != row.id
        or envelope.step != row.sequence_number
        or row.interrupt_id != envelope.interrupt_id
        or row.task_type != req.task_type
        or row.task_kind != envelope.kind
        or row.task_version != req.task_version
        or envelope.model_dump(mode="json") != row.request_payload
    ):
        raise RecoveryIssue(
            "Task metadata differs from its recorded execution identity."
        )
    submission = None
    if row.response_payload is not None:
        if digest(row.response_payload) != row.response_sha256:
            raise RecoveryIssue("A task response digest does not match.")
        submission = Submission.model_validate(row.response_payload)
        if submission.model_dump(mode="json") != row.response_payload:
            raise RecoveryIssue("A task response is not in its canonical format.")
    elif row.response_sha256 is not None or row.status in {
        TaskStatus.APPLIED,
        TaskStatus.RESPONSE_ACCEPTED,
    }:
        raise RecoveryIssue("An accepted task is missing its response payload.")
    return Task(row, envelope, submission)


@dataclass
class Projection:
    inputs: ReimbursementInputsV1
    selections: tuple = ()
    observations: tuple = ()
    reconciliation: ReconcileResponse | None = None
    reconcile_task: UUID | None = None
    policy: PolicyResponse | None = None
    policy_request: TaskRequest | None = None
    policy_task: UUID | None = None
    policy_evidence: tuple = ()
    follow_up: tuple = ()
    questioned: set[str] = field(default_factory=set)
    clarification_tasks: set[UUID] = field(default_factory=set)
    exhausted: bool = False
    bounded_issues: set[str] = field(default_factory=set)
    calculator_version: int = 1

    _claim_sources: tuple | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _claim_version: int | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _claim_cache: ReconciledClaimV1 | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def claim(self):
        # Projection lives only within journal replay. Its input, observations
        # and reconciliation are immutable contracts replaced (not edited)
        # when applying a task. Reuse only the exact same source objects.
        sources = (self.inputs, self.observations, self.reconciliation)
        if (
            self._claim_sources is not None
            and self._claim_version == self.calculator_version
            and all(
                old is new
                for old, new in zip(self._claim_sources, sources, strict=True)
            )
        ):
            return self._claim_cache
        claim = reconcile_claim(
            self.inputs,
            clarifications=self.observations,
            relationships=self.reconciliation.relationships
            if self.reconciliation
            else (),
            decisions=self.reconciliation.decisions if self.reconciliation else (),
            calculator_version=self.calculator_version,
        )
        self._claim_sources = sources
        self._claim_version = self.calculator_version
        self._claim_cache = claim
        return claim


@dataclass(frozen=True)
class Next:
    kind: TaskKind
    task_type: str
    questions: tuple = ()
    actions: tuple = ()


def _questions(state: Projection, claim):
    questions = []
    prompted = (
        {
            key
            for finding in state.policy.findings
            if finding.clarification
            for key in finding.targets
        }
        if state.policy
        else set()
    )
    for fact in claim.facts:
        if fact.state == "CONFLICTED" and fact.field in {
            "ADMISSION",
            "DISCHARGE",
            "PATIENT_ID",
            "HOSPITAL_ID",
        }:
            questions.append(
                ClarificationQuestion(
                    id=stable_id("question", fact.id),
                    target=fact.id,
                    prompt=f"Choose a supported observation for {fact.field}, or skip.",
                    choices=fact.candidates,
                )
            )
        elif fact.id in prompted and fact.field in {"ADMISSION", "DISCHARGE"}:
            questions.append(
                ClarificationQuestion(
                    id=stable_id("assertion-question", fact.id),
                    target=fact.id,
                    prompt=f"Provide the date for {fact.field}, or skip.",
                    assertion_allowed=True,
                )
            )
    selected = {item.policy_version_id for item in state.selections}
    for period in state.inputs.periods:
        for version in period.versions:
            if (
                version.selected_manifest_id is None
                and version.id not in selected
                and len(version.manifests) >= 2
            ):
                questions.append(
                    ClarificationQuestion(
                        id=stable_id("manifest-choice", str(version.id)),
                        target=str(version.id),
                        prompt="Select an exact frozen policy manifest, or skip.",
                        manifest_choices=tuple(
                            PublishedScope(
                                policy_version_id=version.id,
                                manifest_id=item.id,
                            )
                            for item in version.manifests
                        ),
                    )
                )
    if state.inputs.mode == "QUICK" and claim.expenses:
        if any(
            item.kind == "USER" and item.role == "POLICY"
            for item in state.inputs.evidence
        ):
            questions.append(
                ClarificationQuestion(
                    id="authorize-quick-policy",
                    target="benefit-trigger",
                    prompt="Authorize using the supplied policy terms in a scenario.",
                    scenario_allowed=True,
                )
            )
        if state.inputs.supplied_coverage and state.inputs.supplied_coverage.cutoff:
            questions.append(
                ClarificationQuestion(
                    id="authorize-quick-balance",
                    target="coverage",
                    prompt="Authorize the supplied balance and cutoff for a scenario.",
                    scenario_allowed=True,
                )
            )
    return tuple(item for item in questions if item.id not in state.questioned)


def next_step(
    snapshot: Snapshot, state: Projection, tasks: tuple[Task, ...]
) -> Next | None:
    claim = state.claim()
    reasoning = sum(task.envelope.kind == TaskKind.REASONING for task in tasks)
    user = len(tasks) - reasoning
    questions = _questions(state, claim)
    if questions and user < snapshot.budgets.user_input:
        batch = []
        for question in questions[:4]:
            if (
                size([item.model_dump(mode="json") for item in (*batch, question)])
                > 16 * 1024
            ):
                break
            batch.append(question)
        return Next(TaskKind.USER_INPUT, "clarify_assessment", tuple(batch))
    if questions:
        state.bounded_issues.add("CLARIFICATION_BUDGET_EXHAUSTED")
    if (
        state.reconciliation is None
        and reasoning < snapshot.budgets.reasoning
        and claim.charges
        and (
            any(
                item.code
                in {
                    "POSSIBLE_DUPLICATE",
                    "UNRESOLVED_ITEMIZATION",
                    "ADJUSTMENT_BASIS_UNRESOLVED",
                    "AGGREGATE_BASIS_UNRESOLVED",
                }
                for item in claim.issues
            )
            or any(invo.line_basis == "UNKNOWN" for invo in claim.invoices)
        )
    ):
        return Next(TaskKind.REASONING, "reconcile_claim")
    if claim.expenses and (state.policy is None or state.follow_up):
        if reasoning >= snapshot.budgets.reasoning:
            state.exhausted = True
            return None
        scopes = elected_scopes(state.inputs, state.selections)[0]
        dates = calendar_windows(state.inputs, claim)
        active = {window.version_id for window in dates if window.version_id}
        chosen = tuple(
            item for item in scopes if not active or item.policy_version_id in active
        )
        if len(chosen) > 4 and not state.follow_up:
            state.bounded_issues.add("INITIAL_RETRIEVAL_SCOPE_LIMIT")
        actions = state.follow_up or tuple(
            SearchAction(
                action="search",
                request=SearchQueries(
                    scope=scope,
                    queries=tuple(
                        LexicalQuery(text=wording)
                        for wording in (
                            "hospitalization coverage",
                            "deductible co-payment exclusions",
                            "room rent sublimit",
                        )
                    ),
                    limit=3,
                ),
            )
            for scope in chosen[:4]
        )
        return Next(TaskKind.REASONING, "assess_policy", actions=actions)
    return None


def receipt_key(step: int, action) -> str:
    return f"{step:02d}:{stable_id('query', action.model_dump(mode='json'))}"


def claim_catalog(claim, receipts):
    exposed_raw = {
        item.id
        for row in receipts
        if row.key.startswith("claim-raw:")
        for item in row.payload.raw
    }
    identity_paths = {
        "/patient_name",
        "/patient_identifier",
        "/hospital_name",
        "/hospital_identifier",
    }
    exposed_raw -= {
        item.raw_evidence_id
        for item in claim.evidence
        if item.kind == "STRUCTURED" and item.path in identity_paths
    }
    return tuple(
        item
        for item in claim.evidence
        if (
            item.kind == "DERIVED"
            or item.kind == "USER"
            and item.role != "FACT"
            or item.kind == "RAW"
            and item.id in exposed_raw
            or item.kind == "STRUCTURED"
            and item.path.endswith("_minor")
        )
    )


def task_catalog(state, receipts, step):
    claim_items = claim_catalog(state.claim(), receipts)
    policy = {}
    for row in reversed(receipts):
        if row.key[:2].isdigit() and int(row.key[:2]) <= step:
            for item in row.payload.policy:
                policy.setdefault(item.id, item)
    return claim_items, tuple(policy.values())


def make_request(identity, state, step, planned, receipts) -> TaskRequest:
    claim = state.claim()
    scopes = elected_scopes(state.inputs, state.selections)[0]
    permissible = {
        *_GLOBAL_TARGETS,
        *(question.target for question in planned.questions),
    }
    if planned.task_type == "reconcile_claim":
        permissible.update(
            row.id
            for row in (
                *claim.facts,
                *claim.invoices,
                *claim.charges,
                *claim.adjustments,
            )
        )
    elif planned.task_type == "assess_policy":
        permissible.update(
            row.id for row in claim.facts if row.field in {"ADMISSION", "DISCHARGE"}
        )
    allowed_targets = list(
        sorted(
            set(_GLOBAL_TARGETS) | {question.target for question in planned.questions}
        )
    )
    for target in sorted(permissible - set(allowed_targets)):
        if len(allowed_targets) >= 1024 or size([*allowed_targets, target]) > 16 * 1024:
            break
        allowed_targets.append(target)
    request = TaskRequest(
        task_id=uuid5(identity.evaluation_id, f"{step}:{planned.task_type}"),
        assessment_id=identity.evaluation_id,
        task_type=planned.task_type,
        inputs_digest=state.inputs.digest,
        claim_digest=checksum(claim),
        permitted_targets=tuple(sorted(allowed_targets)),
        selected_scopes=scopes,
        questions=planned.questions,
        expense_group=expense_group(claim)
        if planned.task_type == "assess_policy"
        else None,
    )
    claim_items, policy_items = task_catalog(state, receipts, step)
    candidates = claim_items
    if planned.task_type == "assess_policy":
        source = next(
            (
                item
                for item in claim_items
                if item.kind == "STRUCTURED"
                or item.kind == "USER"
                and item.role == "EXPENSE"
            ),
            None,
        )
        supplied_policy = tuple(
            item
            for item in claim_items
            if item.kind == "USER" and item.role == "POLICY"
        )
        first = (source,) if source is not None else ()
        candidates = tuple(
            {
                item.id: item
                for item in (
                    *first,
                    *supplied_policy,
                    *policy_items,
                    *claim_items,
                )
            }.values()
        )
    evidence, count = [], len(canonical_bytes(request.model_dump(mode="json")))
    for item in candidates:
        if len(evidence) >= 32:
            break
        width = len(canonical_bytes(item.model_dump(mode="json"))) + len(item.id) + 4
        if count + width > PAGE_LIMIT - 2048:
            continue
        count += width
        evidence.append(item.id)
    return request.model_copy(update={"evidence_ids": tuple(evidence)})


def validate_submission(
    state,
    envelope,
    submission,
    receipts,
    *,
    require_accounting_cutoff=False,
    validate_new_financial_findings=False,
):
    if size(submission.model_dump(mode="json")) > RECEIPT_LIMIT:
        raise ValueError("The bound response exceeds its byte budget.")
    if (
        submission.sequence != envelope.step
        or submission.interrupt_id != envelope.interrupt_id
        or submission.kind != envelope.kind
        or submission.user_confirmed != (envelope.kind == TaskKind.USER_INPUT)
    ):
        raise RuleViolation(
            "task_binding_mismatch",
            "",
            "Copy the active task sequence, interrupt ID and kind; "
            "user_confirmed is true only for an authorized user-input task.",
        )
    try:
        data = HostSubmission.model_validate_json(
            canonical_bytes(submission.response), strict=True
        )
    except ValidationError as exc:
        raise NestedValidation(
            exc, HostSubmission.model_json_schema(), "response"
        ) from exc
    request = envelope.request
    _, policy_items = task_catalog(state, receipts, envelope.step)
    elected = elected_scopes(state.inputs, state.selections)[0]
    if data.follow_up and (
        request.task_type != "assess_policy"
        or any(action.request.scope not in elected for action in data.follow_up)
    ):
        raise ValueError("Follow-up retrieval must remain in an elected policy scope.")
    try:
        parsed = RESPONSE.validate_json(canonical_bytes(data.data), strict=True)
    except ValidationError as exc:
        raise NestedValidation(exc, RESPONSE.json_schema(), "response.data") from exc
    try:
        response = validate_response(
            state.inputs,
            state.claim(),
            request,
            parsed,
            policy_evidence=policy_items,
            require_accounting_cutoff=require_accounting_cutoff,
            validate_new_financial_findings=validate_new_financial_findings,
            calculator_version=state.calculator_version,
        )
        if validate_new_financial_findings and isinstance(response, PolicyResponse):
            claim = state.claim()
            validate_financial_structure(
                resolve_expense_group(request, claim, response), claim
            )
    except RuleViolation as exc:
        raise RuleViolation(
            exc.category, exc.detail("response.data")["path"], exc.expected
        ) from exc
    if (
        isinstance(response, PolicyResponse)
        and len(data.follow_up) + len(response.retrieve) > 4
    ):
        raise ValueError(
            "At most four combined follow-up retrieval actions are allowed."
        )
    clean = data.model_copy(update={"data": response.model_dump(mode="json")})
    return submission.model_copy(update={"response": clean.model_dump(mode="json")})


def follow_up_actions(data, response):
    lexical = response.retrieve if isinstance(response, PolicyResponse) else ()
    return (
        *data.follow_up,
        *(SearchAction(action="search", request=item) for item in lexical),
    )


def accepted_follow_up(submission):
    data = HostSubmission.model_validate(submission.response)
    return follow_up_actions(data, RESPONSE.validate_python(data.data))


def apply(state: Projection, task: Task, receipts) -> None:
    submission = validate_submission(state, task.envelope, task.submission, receipts)
    if submission != task.submission:
        raise RecoveryIssue("Persisted task response no longer validates canonically.")
    request = task.envelope.request
    data = HostSubmission.model_validate(submission.response)
    response = RESPONSE.validate_python(data.data)
    if isinstance(response, ReconcileResponse):
        state.reconciliation = response
        state.reconcile_task = (
            request.task_id if response.relationships or response.decisions else None
        )
    elif isinstance(response, PolicyResponse):
        state.policy = response
        state.policy_request = request
        state.policy_task = request.task_id
        _, state.policy_evidence = task_catalog(state, receipts, task.envelope.step)
        state.follow_up = follow_up_actions(data, response)
    else:
        assert isinstance(response, ClarifyResponse)
        effect = clarification_effect(state.claim(), request, response)
        state.questioned.update(answer.question_id for answer in response.answers)
        state.selections += effect.selections
        state.observations += effect.observations
        assumptions = []
        for item in effect.assumptions:
            if "coverage" in item.affects:
                refs = state.inputs.supplied_coverage.evidence
            else:
                refs = tuple(
                    source.id
                    for source in state.inputs.evidence
                    if source.kind == "USER" and source.role == "POLICY"
                )
            assumptions.append(
                item.model_copy(update={"evidence": (*item.evidence, *refs[:31])})
            )
        if effect.changed_targets or assumptions or effect.selections:
            state.clarification_tasks.add(request.task_id)
        if effect.evidence or assumptions:
            state.inputs = ReimbursementInputsV1.model_validate(
                {
                    **state.inputs.model_dump(mode="json"),
                    "evidence": (*state.inputs.evidence, *effect.evidence),
                    "assumptions": (*state.inputs.assumptions, *assumptions),
                }
            )
        if effect.changed_targets and state.reconciliation is not None:
            changed = set(effect.changed_targets)
            reconciliation = state.reconciliation
            relationships = tuple(
                item
                for item in reconciliation.relationships
                if changed.isdisjoint((item.source, item.target))
            )
            decisions = tuple(
                item
                for item in reconciliation.decisions
                if (
                    item.target not in changed
                    and not (
                        item.kind == "SERVICE_ATTRIBUTION" and "episode" in changed
                    )
                )
            )
            if relationships or decisions:
                state.reconciliation = reconciliation.model_copy(
                    update={
                        "relationships": relationships,
                        "decisions": decisions,
                    }
                )
            elif reconciliation.relationships or reconciliation.decisions:
                state.reconciliation = None
                state.reconcile_task = None
        if effect.changed_targets or effect.evidence or assumptions:
            state.policy = state.policy_request = state.policy_task = None
            state.policy_evidence = ()
            state.follow_up = ()


def replay(identity, snapshot, tasks, receipts, *, verify_pending=True):
    state = Projection(snapshot.inputs, calculator_version=snapshot.calculator_version)
    consumed = []
    for task in tasks:
        planned = next_step(snapshot, state, tuple(consumed))
        if planned is None or planned.kind != task.envelope.kind:
            raise RecoveryIssue(
                "Task kind differs from the frozen workflow progression."
            )
        expected = make_request(identity, state, task.envelope.step, planned, receipts)
        if planned.task_type == "reconcile_claim" and set(
            expected.permitted_targets
        ) < {
            *_GLOBAL_TARGETS,
            *(
                item.id
                for item in (
                    *state.claim().facts,
                    *state.claim().invoices,
                    *state.claim().charges,
                    *state.claim().adjustments,
                )
            ),
        }:
            state.bounded_issues.add("RECONCILIATION_TARGET_EXPOSURE_LIMIT")
        if (
            verify_pending or task.submission is not None
        ) and expected != task.envelope.request:
            raise RecoveryIssue(
                "The recorded request does not match its reproducible task."
            )
        if task.submission is None:
            break
        apply(state, task, receipts)
        consumed.append(task)
    return state


@dataclass
class AuditEncoding:
    """The one bounded canonical audit rendering from this replay."""

    payload: dict | None = None
    checksum: str | None = None


def final_audit(
    identity: Identity,
    snapshot: Snapshot,
    tasks,
    receipts,
    state: Projection,
    *,
    encoding: AuditEncoding | None = None,
) -> Audit:
    claim = state.claim()
    policy = assess_policy(
        state.inputs,
        claim,
        request=state.policy_request,
        submitted=state.policy,
        policy_evidence=state.policy_evidence,
        calculator_version=snapshot.calculator_version,
    )
    receipt_issues = tuple(
        Issue(code=item.payload.issue, affects=("policy-evidence",), material=False)
        for item in receipts
        if item.payload.issue
    )
    issues = (
        *policy.issues,
        *receipt_issues,
        *(
            Issue(code=code, affects=("policy-evidence",))
            for code in sorted(state.bounded_issues)
        ),
    )
    if state.exhausted or state.follow_up:
        issues += (
            Issue(code="INTERRUPTION_BUDGET_EXHAUSTED", affects=("policy-evidence",)),
        )
    policy = policy.model_copy(update={"issues": issues})
    authorizations = {
        key: item.id
        for item in state.inputs.assumptions
        if item.authority == "AUTHORIZED_SCENARIO"
        for key in item.affects
    }
    scenarios = ()
    if authorizations:
        scenarios = (
            ScenarioSelection(
                id="user-authorized",
                policy_assumption=authorizations.get("benefit-trigger"),
                coverage_assumption=authorizations.get("coverage"),
            ),
        )
    try:
        calculations = []
        for selection in (None, *scenarios):
            plan = compile_plan(state.inputs, claim, policy, scenario=selection)
            # compile_plan returns a fully revalidated immutable plan.
            # Independently execute it twice without reparsing its model.
            trace = _execute_validated(plan)
            _verify_validated_trace(plan, trace)
            calculations.append(FinancialAudit(plan=plan, trace=trace))
        base = calculations[0]
        assessment = _project_result(
            state.inputs,
            claim,
            policy,
            base.plan,
            base.trace,
            tuple(
                (selection, artifact.plan, artifact.trace)
                for selection, artifact in zip(scenarios, calculations[1:], strict=True)
            ),
            evaluation_id=identity.evaluation_id,
        )
    except (InvalidFinancialPlan, FinancialExecutionError) as exc:
        from claimiq.core.exceptions import ErrorCode
        from claimiq.services.common import DomainError

        raise DomainError(ErrorCode.EVALUATION_EXECUTION_ERROR) from exc
    effective = {state.reconcile_task, state.policy_task, *state.clarification_tasks}
    relied = set(policy.relied_on) | {
        ref
        for calc in calculations
        for step in calc.trace.steps
        for ref in step.evidence
    }
    sources = {item.id: item for item in claim.evidence}
    pending = list(relied)
    while pending:
        item = sources.get(pending.pop())
        parents = (
            item.inputs
            if item and item.kind == "DERIVED"
            else (item.raw_evidence_id,)
            if item and item.kind == "STRUCTURED" and item.raw_evidence_id
            else ()
        )
        new = set(parents) - relied
        pending.extend(new)
        relied.update(new)
    audit = Audit(
        snapshot_sha256=identity.snapshot_sha256,
        effective_inputs=state.inputs,
        claim=claim,
        policy=policy,
        assessment=assessment,
        calculations=tuple(calculations),
        tasks=tuple(
            TaskRef(
                id=task.row.id,
                sequence=task.envelope.step,
                response_digest=task.row.response_sha256,
                accepted=True,
                applied=True,
                relied_upon=task.row.id in effective,
            )
            for task in tasks
        ),
        receipt_refs=tuple(
            ReceiptRef(
                id=item.id,
                key=item.key,
                digest=item.digest,
                relied_upon=any(
                    source.id in relied
                    for source in (*item.payload.policy, *item.payload.raw)
                ),
            )
            for item in receipts
        ),
    )
    payload = audit.model_dump(mode="json")
    encoded = artifact_bytes(payload)
    if len(encoded) > AUDIT_LIMIT:
        from .budgets import ArtifactLimit

        raise ArtifactLimit("final_audit", limit_bytes=AUDIT_LIMIT)
    if encoding is not None:
        encoding.payload, encoding.checksum = payload, sha256(encoded).hexdigest()
    return audit

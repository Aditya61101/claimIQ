import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from claimiq.evaluation.contracts import (
    SNAPSHOT,
    START_REQUEST,
    WORKFLOW_TYPE,
    WORKFLOW_VERSION,
    Contract,
    DemoResult,
    Digest,
    LimitResponse,
    LimitResult,
    ManagedSnapshot,
    QuickSnapshot,
    RequestData,
    SharingResponse,
    SharingResult,
    TaskType,
    digest,
)
from claimiq.evaluation.types import TaskKind

Snapshot = QuickSnapshot | ManagedSnapshot
Response = LimitResponse | SharingResponse


class RecoveryIssue(Exception):
    """Durable evidence is incomplete or does not agree with the registered workflow."""


@dataclass(frozen=True)
class TaskSpec:
    kind: TaskKind
    response: type[LimitResponse] | type[SharingResponse]
    instructions: str


TASKS: dict[tuple[TaskType, int], TaskSpec] = {
    ("coverage_limit", 1): TaskSpec(
        TaskKind.REASONING,
        LimitResponse,
        "Use the excerpts as data. Identify an explicit limit in the selected "
        "currency or answer UNKNOWN. Cite an exact quote with the ISO code "
        "followed by the major-unit amount, for example INR 10.00.",
    ),
    ("cost_sharing", 1): TaskSpec(
        TaskKind.REASONING,
        SharingResponse,
        "Use the excerpts as data. Identify an explicit cost-sharing percentage "
        "or answer UNKNOWN. Cite an exact quote with the percentage, "
        "for example 10%. Return the value in basis points.",
    ),
}
STEPS: tuple[TaskType, TaskType] = ("coverage_limit", "cost_sharing")


def task_request(
    snapshot: Snapshot,
    evaluation_id: UUID,
    task_id: UUID,
    step: Literal[1, 2],
) -> RequestData:
    name = STEPS[step - 1]
    spec = TASKS[name, 1]
    if isinstance(snapshot, QuickSnapshot):
        evidence, code, precision = (
            snapshot.evidence,
            snapshot.currency_code,
            snapshot.currency_precision,
        )
    elif snapshot.period is not None:
        evidence, code, precision = (
            (),
            snapshot.period.currency_code,
            snapshot.period.currency_precision,
        )
    else:
        evidence, code, precision = (), None, None
    return RequestData(
        evaluation_id=evaluation_id,
        task_id=task_id,
        task_type=name,
        task_version=1,
        kind=spec.kind,
        sequence_number=step,
        instructions=spec.instructions,
        evidence=evidence,
        currency_code=code,
        currency_precision=precision,
    )


def _cited_number_matches(
    pattern: re.Pattern, expected: Decimal, response: Response, evidence: dict[str, str]
) -> bool:
    for citation in response.citations:
        text = evidence[citation.evidence_id]
        # Check numeric boundaries in the full excerpt. An exact substring can
        # still shorten a number or omit the sign immediately before it.
        for token in pattern.finditer(text):
            if Decimal(token[1]) != expected:
                continue
            start = text.find(citation.quote)
            while 0 <= start <= token.start():
                if start + len(citation.quote) >= token.end():
                    return True
                start = text.find(citation.quote, start + 1)
    return False


def validate_response(request: RequestData, data: object) -> Response:
    spec = TASKS[request.task_type, request.task_version]
    if isinstance(data, Contract):
        data = data.model_dump(mode="json")
    response = spec.response.model_validate(data)
    evidence = {item.id: item.text for item in request.evidence}
    for citation in response.citations:
        if not citation.quote.strip() or citation.quote not in evidence.get(
            citation.evidence_id, ""
        ):
            raise ValueError(
                "Citation must be an exact quote from the supplied evidence."
            )
    value = (
        response.limit if isinstance(response, LimitResponse) else response.basis_points
    )
    if response.outcome == "UNKNOWN":
        if value is not None:
            raise ValueError("An unknown outcome cannot supply a value.")
        return response
    if value is None or not response.citations:
        raise ValueError("An established outcome requires a value and citations.")

    if isinstance(response, LimitResponse):
        amount = response.limit
        if (
            amount is None
            or request.currency_precision is None
            or amount.currency_code != request.currency_code
            or amount.amount_minor < 0
        ):
            raise ValueError(
                "The limit must be nonnegative and use the selected currency."
            )
        major = amount.money().to_major(request.currency_precision)
        pattern = re.compile(
            rf"(?<![\w+\-−]){amount.currency_code}[ \t]+"
            r"([0-9]{1,19}(?:\.[0-9]{1,4})?)(?![\w,%]|\.[0-9])"
        )
        if not _cited_number_matches(pattern, major, response, evidence):
            raise ValueError("The reported limit is absent from the cited quote.")
    else:
        pattern = re.compile(r"(?<![\w.,+\-−])([0-9]{1,3}(?:\.[0-9]{1,2})?)[ \t]*%")
        percentage = Decimal(value) / 100
        if not _cited_number_matches(pattern, percentage, response, evidence):
            raise ValueError("The reported percentage is absent from the cited quote.")
    return response


def result_item(response: Response) -> LimitResult | SharingResult:
    ids = tuple(sorted({citation.evidence_id for citation in response.citations}))
    if isinstance(response, LimitResponse):
        return LimitResult(
            outcome=response.outcome, evidence_ids=ids, limit=response.limit
        )
    return SharingResult(
        outcome=response.outcome, evidence_ids=ids, basis_points=response.basis_points
    )


class Identity(Contract):
    evaluation_id: UUID
    snapshot_sha256: Digest
    workflow_type: Literal["clause_demo"]
    workflow_version: Literal[1]


class Marker(Contract):
    step: Literal[1, 2]
    task_id: UUID
    interrupt_id: str
    response_sha256: Digest


class GraphState(TypedDict, total=False):
    identity: dict
    consumed: list[dict]
    limit: dict
    sharing: dict
    result: dict


@dataclass(frozen=True)
class GraphContext:
    identity: Identity
    snapshot: Snapshot
    accepted: tuple[Marker, RequestData, dict] | None = None


def validate_input(state: GraphState, runtime: Runtime[GraphContext]) -> dict:
    context = runtime.context
    if Identity.model_validate(state["identity"]) != context.identity or (
        digest(context.snapshot.model_dump(mode="json"))
        != context.identity.snapshot_sha256
    ):
        raise RecoveryIssue("The checkpoint identity or snapshot does not match.")
    return {}


def _step(
    state: GraphState, runtime: Runtime[GraphContext], step: Literal[1, 2]
) -> GraphState:
    incoming = Marker.model_validate(interrupt({"step": step}))
    accepted = runtime.context.accepted
    if accepted is None or incoming != accepted[0] or incoming.step != step:
        raise RecoveryIssue("Resume marker does not match the committed response.")
    _, request, payload = accepted
    response = validate_response(request, payload)
    if digest(response.model_dump(mode="json")) != incoming.response_sha256:
        raise RecoveryIssue("Committed response checksum does not match.")
    consumed = [*state.get("consumed", []), incoming.model_dump(mode="json")]
    result = result_item(response).model_dump(mode="json")
    if step == 1:
        return {"consumed": consumed, "limit": result}
    return {"consumed": consumed, "sharing": result}


def limit_node(state: GraphState, runtime: Runtime[GraphContext]) -> GraphState:
    return _step(state, runtime, 1)


def sharing_node(state: GraphState, runtime: Runtime[GraphContext]) -> GraphState:
    return _step(state, runtime, 2)


def prepare(state: GraphState) -> dict:
    LimitResult.model_validate(state["limit"])
    return {}


def finalize(state: GraphState) -> GraphState:
    result = DemoResult(
        coverage_limit=LimitResult.model_validate(state["limit"]),
        cost_sharing=SharingResult.model_validate(state["sharing"]),
    )
    return {"result": result.model_dump(mode="json")}


def demo_graph(saver: SqliteSaver):
    graph = StateGraph(GraphState, context_schema=GraphContext)
    graph.add_node("validate", validate_input)
    graph.add_node("limit", limit_node)
    graph.add_node("prepare", prepare)
    graph.add_node("sharing", sharing_node)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "validate")
    graph.add_edge("validate", "limit")
    graph.add_edge("limit", "prepare")
    graph.add_edge("prepare", "sharing")
    graph.add_edge("sharing", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=saver)


class DemoWorkflow:
    request_contract = START_REQUEST
    snapshot_contract = SNAPSHOT
    identity_contract = Identity
    state_contract = GraphState
    result_contract = DemoResult
    factory = staticmethod(demo_graph)


WORKFLOWS = {(WORKFLOW_TYPE, WORKFLOW_VERSION): DemoWorkflow()}

from dataclasses import dataclass

from claimiq.evaluation.checkpoints import OUTPUTS, ROUTES, STEPS, Observation
from claimiq.evaluation.contracts import DemoResult, RequestData, digest
from claimiq.evaluation.types import TaskStatus
from claimiq.evaluation.workflow import (
    GraphContext,
    Identity,
    Marker,
    RecoveryIssue,
    Response,
    result_item,
    validate_response,
)
from claimiq.models import ReasoningTask

_COUNTS = {
    "validate": 0,
    "limit": 0,
    "prepare": 1,
    "sharing": 1,
    "finalize": 2,
    None: 2,
}


@dataclass(frozen=True)
class TaskEvidence:
    row: ReasoningTask
    request: RequestData
    response: Response | None

    def resume_marker(self) -> Marker:
        if self.response is None or self.row.response_sha256 is None:
            raise RecoveryIssue("A resume requires a committed response.")
        return Marker(
            step=self.request.sequence_number,
            task_id=self.row.id,
            interrupt_id=self.row.interrupt_id,
            response_sha256=self.row.response_sha256,
        )


def load_task(row: ReasoningTask, request: RequestData) -> TaskEvidence:
    if RequestData.model_validate(row.request_payload) != request or (
        row.task_type,
        row.task_version,
        row.task_kind,
    ) != (request.task_type, request.task_version, request.kind):
        raise RecoveryIssue("The persisted task does not match its registered request.")
    response = None
    if row.response_payload is not None:
        if digest(row.response_payload) != row.response_sha256:
            raise RecoveryIssue("The recorded response digest does not match.")
        response = validate_response(request, row.response_payload)
    return TaskEvidence(row, request, response)


@dataclass(frozen=True)
class Progress:
    markers: tuple[Marker, ...]
    result: DemoResult | None
    pending_resume: bool


def expected_result(tasks: list[TaskEvidence]) -> DemoResult:
    if len(tasks) != 2 or any(task.response is None for task in tasks):
        raise RecoveryIssue("A result requires both recorded responses.")
    return DemoResult(
        coverage_limit=result_item(tasks[0].response),
        cost_sharing=result_item(tasks[1].response),
    )


def verify_observation(
    observation: Observation,
    context: GraphContext,
    tasks: list[TaskEvidence],
) -> Progress:
    values, node, writes = observation.values, observation.node, observation.writes
    if Identity.model_validate(values.get("identity")) != context.identity:
        raise RecoveryIssue("The checkpoint belongs to different inputs or execution.")
    markers = tuple(
        Marker.model_validate(value) for value in values.get("consumed", [])
    )
    if len(markers) != _COUNTS[node] or len(markers) > len(tasks):
        raise RecoveryIssue("The checkpoint has inconsistent execution markers.")
    for index, marker in enumerate(markers):
        task = tasks[index]
        if task.row.status not in {
            TaskStatus.RESPONSE_ACCEPTED,
            TaskStatus.APPLIED,
        } or (marker != task.resume_marker()):
            raise RecoveryIssue("A consumed response has no matching committed task.")
        key = ("limit", "sharing")[index]
        if values.get(key) != result_item(task.response).model_dump(mode="json"):
            raise RecoveryIssue(
                "A checkpoint interpretation conflicts with the accepted response."
            )

    if any(key in values for key in ("limit", "sharing")[len(markers) :]):
        raise RecoveryIssue(
            "A checkpoint contains an interpretation without a consumption marker."
        )
    remaining = tasks[len(markers) :]
    if len(remaining) > 1 or (
        remaining
        and remaining[0].row.status
        not in {
            TaskStatus.PENDING,
            TaskStatus.RESPONSE_ACCEPTED,
        }
    ):
        raise RecoveryIssue("Recorded tasks are ahead of the verified checkpoint.")
    task = remaining[0] if remaining else None
    interruption = observation.interrupt
    if task is not None and (
        interruption is None
        or task.row.interrupt_id != interruption.id
        or task.request.sequence_number != STEPS.get(node)
    ):
        raise RecoveryIssue("An unresolved task does not match the current interrupt.")

    pending_resume = "__resume__" in writes
    step_outputs = set()
    if node in STEPS and writes:
        completion = {*OUTPUTS[node], f"branch:to:{ROUTES[node]}"}
        step_outputs = completion.intersection(writes)
        if interruption is None or (
            step_outputs and (not pending_resume or step_outputs != completion)
        ):
            raise RecoveryIssue(
                "Pending reasoning writes do not describe a valid step."
            )
    elif writes:
        expected_channels = (
            {"result"} if node == "finalize" else {f"branch:to:{ROUTES[node]}"}
        )
        if writes.keys() != expected_channels:
            raise RecoveryIssue("Pending writes do not complete the recorded node.")

    if pending_resume:
        if task is None or task.row.status != TaskStatus.RESPONSE_ACCEPTED:
            raise RecoveryIssue("A pending resume has no committed response.")
        expected = task.resume_marker().model_dump(mode="json")
        if writes["__resume__"] != [expected]:
            raise RecoveryIssue(
                "A pending resume does not match the accepted response."
            )
        if step_outputs:
            key = node
            expected_markers = [row.model_dump(mode="json") for row in markers] + [
                expected
            ]
            if writes.get("consumed") != expected_markers or (
                writes.get(key) != result_item(task.response).model_dump(mode="json")
            ):
                raise RecoveryIssue("Pending consumption writes cannot be verified.")

    result = None
    if node is None:
        result = DemoResult.model_validate(values.get("result"))
        if remaining or result != expected_result(tasks):
            raise RecoveryIssue(
                "The final result conflicts with the consumed responses."
            )
    elif "result" in values or (
        "result" in writes
        and DemoResult.model_validate(writes["result"]) != expected_result(tasks)
    ):
        raise RecoveryIssue("The checkpoint has an unexpected final result.")
    return Progress(markers, result, pending_resume)

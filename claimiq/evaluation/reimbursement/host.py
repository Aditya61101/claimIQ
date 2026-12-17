"""Host convenience contracts, translated to the unchanged durable submission."""

from functools import lru_cache
from typing import Annotated

from pydantic import Field

from claimiq.evaluation.contracts import Contract
from claimiq.evaluation.types import TaskKind

from .assessment import (
    ClarifyResponse,
    PolicyResponse,
    ReconcileResponse,
    ResponseBinding,
    TaskIdentity,
)
from .budgets import ArtifactLimit
from .diagnostics import NestedValidation, RuleViolation
from .durable_contracts import (
    RECEIPT_LIMIT,
    HostSubmission,
    ReimbursementStart,
    Submission,
    size,
)
from .values import checksum

_RESPONSE_MODELS = {
    "assess_policy": PolicyResponse,
    "reconcile_claim": ReconcileResponse,
    "clarify_assessment": ClarifyResponse,
}
_BINDINGS = frozenset(ResponseBinding.model_fields)


class CompactResponse(Contract):
    """Only the host's semantic decisions. The server binds the addressed task."""

    data: dict = Field(description="Semantic fields from decision_schema; no bindings.")
    user_confirmed: Annotated[bool, Field(strict=True)] = False
    follow_up: Annotated[tuple[dict, ...], Field(max_length=4)] = ()


def bind_response(envelope, response: CompactResponse) -> Submission:
    """Use the exact addressed journal occurrence, including for identical retries."""
    if _BINDINGS.intersection(response.data):
        raise RuleViolation(
            "server_binding_field",
            "response.data",
            "Omit server-owned task identity and digest fields from compact data.",
        )
    if response.user_confirmed != (envelope.kind == TaskKind.USER_INPUT):
        raise RuleViolation(
            "user_confirmation_required",
            "user_confirmed",
            "Use true only for a genuine confirmed user-input answer "
            "or authorized skip; "
            "reasoning tasks require false.",
        )
    request = envelope.request
    bound = Submission(
        workflow=envelope.workflow,
        sequence=envelope.step,
        interrupt_id=envelope.interrupt_id,
        kind=envelope.kind,
        user_confirmed=response.user_confirmed,
        response={
            "data": {
                **request.model_dump(
                    mode="json", include=set(TaskIdentity.model_fields)
                ),
                "request_digest": checksum(request),
                **response.data,
            },
            "follow_up": list(response.follow_up),
        },
    )
    if size(bound.model_dump(mode="json")) > RECEIPT_LIMIT:
        raise ArtifactLimit("reasoning_response", limit_bytes=RECEIPT_LIMIT)
    return bound


def compact_problem(problem):
    """Report paths in the caller's compact envelope, not the reconstructed one."""

    def path(value):
        return (
            value.removeprefix("response").lstrip(".")
            if (value == "response" or value.startswith("response."))
            else value
        )

    if isinstance(problem, NestedValidation):
        return NestedValidation(problem.error, problem.schema, path(problem.path))
    if isinstance(problem, RuleViolation):
        return RuleViolation(problem.category, path(problem.path), problem.expected)
    return problem


def _require_tags(root):
    """Pydantic needs the discriminant even if its model has a default."""

    def visit(node):
        if discriminator := node.get("discriminator"):
            tag = discriminator["propertyName"]
            for target in discriminator["mapping"].values():
                branch = root["$defs"][target.rsplit("/", 1)[-1]]
                branch["properties"][tag].pop("default", None)
                required = branch.setdefault("required", [])
                if tag not in required:
                    required.append(tag)
        for value in node.values():
            if isinstance(value, dict):
                visit(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        visit(item)

    visit(root)
    return root


def _without_titles(value):
    if isinstance(value, dict):
        return {
            key: _without_titles(item)
            for key, item in value.items()
            if key != "title" or not isinstance(item, str)
        }
    if isinstance(value, list):
        return [_without_titles(item) for item in value]
    return value


@lru_cache(maxsize=5)
def compact_schema(section, task_type=None):
    """Private immutable-by-convention schema source, generated from actual models."""
    if section == "reimbursement_start_schema":
        result = ReimbursementStart.model_json_schema()
        result["properties"]["reimbursement"] = result["properties"].pop("request")
        result["required"] = [
            "reimbursement" if key == "request" else key for key in result["required"]
        ]
        return "start", _without_titles(_require_tags(result))
    if section == "decision_schema":
        result = _RESPONSE_MODELS[task_type].model_json_schema()
        for key in _BINDINGS:
            result["properties"].pop(key, None)
        result["required"] = [
            key for key in result.get("required", ()) if key not in _BINDINGS
        ]
        return "data", _without_titles(_require_tags(result))
    if section == "follow_up_schema":
        result = HostSubmission.model_json_schema()
        return "follow_up", _without_titles(
            _require_tags(
                result["properties"]["follow_up"] | {"$defs": result["$defs"]}
            )
        )
    raise ValueError("Unknown host schema section.")

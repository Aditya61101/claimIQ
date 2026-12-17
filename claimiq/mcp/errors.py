import json
from dataclasses import dataclass
from uuid import UUID

from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from claimiq.core.exceptions import ClaimIQError, ErrorCode
from claimiq.evaluation.reimbursement.budgets import ArtifactLimit
from claimiq.evaluation.reimbursement.diagnostics import (
    NestedValidation,
    RuleViolation,
)
from claimiq.policy_intelligence.evidence import EvidenceLocatorError
from claimiq.services.common import ReimbursementValidationError
from claimiq.services.extraction_facts import InvalidEvidence
from claimiq.services.policy_intelligence import ChunkEditConflict

_ACTIONS = {
    ErrorCode.EVALUATION_SNAPSHOT_BUDGET: "Start with a smaller frozen input scope.",
    ErrorCode.EVALUATION_AUDIT_BUDGET: "Inspect the run and use a smaller scope.",
    ErrorCode.EVALUATION_ARTIFACT_LIMIT: "Use a smaller request, scope, or page.",
    ErrorCode.CONFIGURATION_ERROR: "Enable a dedicated synthetic workspace.",
    ErrorCode.INCOMPATIBLE_SCHEMA: "Inspect or initialize the workspace schema.",
    ErrorCode.EVALUATION_EXECUTION_ERROR: "Inspect and resume the existing run by ID.",
    ErrorCode.EVALUATION_RECOVERY_REQUIRED: "Restore matching state or cancel the run.",
    ErrorCode.INVALID_SOURCE: "Select a regular synthetic file in the workspace inbox.",
    ErrorCode.POLICY_CHUNK_LIMIT: "Use smaller source windows, batches or annotations.",
    ErrorCode.POLICY_INDEX_UNAVAILABLE: (
        "Inspect index readiness and gaps. Replay exact evidence from intact sources."
    ),
    ErrorCode.POLICY_QUERY_LIMIT: "Use a shorter literal query or smaller request.",
}

_EXPECTED = {
    "missing": "Required field.",
    "extra_forbidden": "This object accepts only published fields.",
    "int_type": "Use a JSON integer.",
    "bool_type": "Use a JSON boolean.",
    "string_type": "Use a JSON string.",
    "tuple_type": "Use a JSON array.",
    "list_type": "Use a JSON array.",
    "model_type": "Use a JSON object.",
    "dict_type": "Use a JSON object.",
    "uuid_type": "Use a UUID string.",
    "uuid_parsing": "Use a UUID string.",
    "date_type": "Use an ISO date string (YYYY-MM-DD).",
    "date_from_datetime_parsing": "Use an ISO date string (YYYY-MM-DD).",
    "date_from_datetime_inexact": "Use an ISO date string (YYYY-MM-DD).",
    "date_parsing": "Use an ISO date string (YYYY-MM-DD).",
    "string_pattern_mismatch": "Match the published string pattern.",
    "union_tag_not_found": "Supply the required discriminator field.",
    "union_tag_invalid": "Choose a published discriminator value.",
    "value_error": "Check the documented constraints for this object.",
}
_BOUNDS = {
    "greater_than_equal": ("minimum", "Minimum"),
    "less_than_equal": ("maximum", "Maximum"),
    "string_too_short": ("minLength", "Minimum characters"),
    "string_too_long": ("maxLength", "Maximum characters"),
    "too_short": ("minItems", "Minimum items"),
    "too_long": ("maxItems", "Maximum items"),
}
_MAX_DETAILS = 6
_LOCATOR_ACTIONS = {
    "malformed_locator": "Transfer the exact original evidence_ref without editing it.",
    "invalid_locator_signature": "Use the original evidence_ref from this workspace.",
    "locator_scope_mismatch": "Supply the exact original scope with the evidence_ref.",
    "unsupported_locator_version": "Use a release that supports this reference.",
    "historical_source_unavailable": "Check sources in the original scope.",
}
_EVIDENCE_GUIDANCE = {
    "field_path": (
        "field_path",
        "Point to a supplied scalar. Array indexes start at zero.",
    ),
    "anchor": (
        "anchor",
        "Use unit and segment IDs from this exact extraction version.",
    ),
    "quote": ("quote", "Copy the exact substring from the anchored segment."),
    "cell": ("cell", "Select a nonblank cell with one-based row and column."),
    "money_token": (
        "",
        "Cite the complete signed amount in the correct currency and precision.",
    ),
    "quantity_token": ("", "Cite the full numeric quantity with the correct value."),
}


@dataclass
class DeferredValidationError(Exception):
    error: ValidationError
    schema: dict
    prefix: str
    action: str = "Correct the listed fields using get_extraction_schema and retry."


def _resolve(root: dict, node: dict) -> dict:
    if "$ref" in node:
        node = root.get("$defs", {}).get(node["$ref"].rsplit("/", 1)[-1], {})
    branches = node.get("anyOf", ())
    if len(branches) == 2 and any(branch.get("type") == "null" for branch in branches):
        return _resolve(
            root, next(branch for branch in branches if branch.get("type") != "null")
        )
    return node


def _location(root: dict, location: tuple, *, extra: bool) -> tuple[str, dict]:
    node = root
    path = ""
    # The final extra field name is supplied by the caller, even if it is long.
    for part in location[:-1] if extra else location:
        node = _resolve(root, node)
        discriminator = node.get("discriminator", {})
        if isinstance(part, str) and part in discriminator.get("mapping", {}):
            node = {"$ref": discriminator["mapping"][part]}
            continue
        if isinstance(part, int) and 0 <= part <= 999_999 and "items" in node:
            path += f"[{part}]"
            node = node["items"]
            continue
        branches = [_resolve(root, branch) for branch in node.get("anyOf", [node])]
        properties = {
            key: val for b in branches for key, val in b.get("properties", {}).items()
        }
        if not isinstance(part, str) or part not in properties:
            break
        path += f".{part}" if path else part
        node = properties[part]
    return path or "$", _resolve(root, node)


def _guidance(root: dict, node: dict, category: str) -> str:
    branches = [_resolve(root, branch) for branch in node.get("anyOf", [node])]
    if category in _BOUNDS:
        key, label = _BOUNDS[category]
        for branch in branches:
            if key in branch:
                return f"{label}: {branch[key]}."
    if category in {
        "enum",
        "literal_error",
        "union_tag_invalid",
        "union_tag_not_found",
    }:
        discriminator = node.get("discriminator", {})
        for branch in branches:
            choices = branch.get("enum", list(discriminator.get("mapping", {})))
            if "const" in branch:
                choices = [branch["const"]]
            rendered = ", ".join(map(str, choices))
            if rendered and len(rendered) <= 160:
                field = discriminator.get("propertyName", "value")
                return f"Set {field} to one of: {rendered}."
    return _EXPECTED.get(category, "Use a value permitted by the published schema.")


def validation_error(
    exc: ValidationError, schema: dict, *, prefix: str = "", action: str | None = None
) -> CallToolResult:
    details = []
    for item in exc.errors(
        include_url=False, include_context=True, include_input=False
    ):
        category = item["type"]
        if category not in _EXPECTED.keys() | _BOUNDS.keys() | {
            "enum",
            "literal_error",
        }:
            category = "invalid_value"
        path, node = _location(schema, item["loc"], extra=category == "extra_forbidden")
        if prefix:
            path = prefix if path == "$" else f"{prefix}.{path}"
        violation = item.get("ctx", {}).get("error")
        if isinstance(violation, RuleViolation):
            detail = violation.detail("" if path == "$" else path)
        else:
            detail = {
                "path": path,
                "category": category,
                "expected": _guidance(schema, node, category),
            }
        if detail not in details:
            details.append(detail)
        if len(details) == _MAX_DETAILS:
            break
    return failure(
        {
            "code": "domain_invalid",
            "message": "Arguments do not match the published tool schema.",
            "action": (
                action or "Correct the listed fields using tools/list and retry."
            ),
            "details": details,
            "truncated": exc.error_count() > len(details),
        }
    )


def tool_error(
    exc: ClaimIQError, *, action_override: str | None = None
) -> CallToolResult:
    public = dict(exc.to_public_error())
    if isinstance(exc, ReimbursementValidationError):
        problem = exc.problem
        action = "Read the active task and correct the reported constraint."
        if isinstance(problem, NestedValidation):
            return validation_error(
                problem.error,
                problem.schema,
                prefix=".".join(part for part in (exc.prefix, problem.path) if part),
                action=action,
            )
        if isinstance(problem, RuleViolation):
            detail = problem.detail(exc.prefix)
            # Accounting validation is shared by submissions and previews.
            if exc.prefix == "accounting_preview.selection":
                detail["path"] = detail["path"].replace(
                    ".selection.accounting", ".selection", 1
                )
            public["details"] = [detail]
            public["truncated"] = False
        public["action"] = action
    if isinstance(exc, ArtifactLimit):
        public["budget_diagnostic"] = exc.budget
    if action := action_override or _ACTIONS.get(exc.code):
        public["action"] = action
    if isinstance(evaluation_id := getattr(exc, "evaluation_id", None), UUID):
        public["evaluation_id"] = str(evaluation_id)
    if isinstance(exc, ChunkEditConflict):
        current = exc.current
        public["action"] = "Read accepted receipts and resume at the current revision."
        public["generation_id"] = str(current.id)
        public["edit_revision"] = current.edit_revision
        public["next_block"] = current.next_block
    if isinstance(exc, EvidenceLocatorError):
        public["action"] = _LOCATOR_ACTIONS[exc.reason]
        public["reason"] = exc.reason
    if isinstance(exc, InvalidEvidence):
        field, expected = _EVIDENCE_GUIDANCE[exc.reason]
        public["action"] = (
            "Use schema examples and receipt IDs or read the cited segment."
        )
        public["details"] = [
            {
                "path": f"evidence[{exc.index}]" + (f".{field}" if field else ""),
                "category": exc.reason,
                "expected": expected,
            }
        ]
    return failure(public)


def failure(public: dict) -> CallToolResult:
    payload = {"error": public}
    return CallToolResult(
        is_error=True,
        structured_content=payload,
        content=[TextContent(type="text", text=json.dumps(payload))],
    )

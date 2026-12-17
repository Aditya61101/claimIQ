"""Bounded projections for reimbursement task and result MCP reads."""

from copy import deepcopy
from itertools import chain
from typing import Annotated

from pydantic import Field

from claimiq.evaluation.contracts import Digest
from claimiq.evaluation.types import TaskStatus
from claimiq.policy_intelligence.contracts import ChunkInput
from claimiq.policy_intelligence.evidence import decode, encode
from claimiq.services.common import ReimbursementValidationError, invalid
from claimiq.services.policy_scopes import catalog

from .applicability import accounting, calendar_windows
from .assessment import (
    ClarifyResponse,
    PolicyResponse,
    ReconcileResponse,
    require_applicable_cutoff,
    validated_accounting,
)
from .budgets import ArtifactLimit, exposure_budget, receipt_budget
from .durable_contracts import (
    PAGE_LIMIT,
    HostSubmission,
    ReimbursementStart,
    Submission,
    size,
)
from .host import compact_schema
from .progression import claim_catalog, replay, task_catalog
from .receipts import verify_sources
from .values import checksum

# Leave bounded space for the evaluation view, result/page cursor and text mirror.
_PROJECT_LIMIT = PAGE_LIMIT - 2048


def receipt_diagnostics(receipts, step=None):
    issues = {
        receipt.payload.issue
        for receipt in receipts
        if step is None or not receipt.key[:2].isdigit() or int(receipt.key[:2]) <= step
    }
    return [
        {"code": issue, **budget}
        for issue in sorted(issues - {None})
        if (budget := receipt_budget(issue))
    ]


class ResultCursor(ChunkInput):
    version: int = 1
    evaluation: str
    result_digest: Digest
    section: str
    offset: Annotated[int, Field(strict=True, ge=0)]


def _page(items, offset, limit):
    if not 0 <= offset <= len(items):
        raise invalid("The cursor falls outside the requested projection.")
    selected = []
    byte_count = 0
    for row in items[offset : offset + limit]:
        width = size(row) + 1
        if byte_count + width > _PROJECT_LIMIT:
            if not selected:
                raise ArtifactLimit("projection_page", limit_bytes=PAGE_LIMIT)
            break
        selected.append(row)
        byte_count += width
    stop = offset + len(selected)
    return selected, stop if stop < len(items) else None


def schema_page(section, offset, limit, task_type=None):
    if section == "start_schema":
        schema = {"start": ReimbursementStart.model_json_schema()}
    elif section in {
        "reimbursement_start_schema",
        "decision_schema",
        "follow_up_schema",
    }:
        name, root = compact_schema(section, task_type)
        schema = {name: root}
    else:
        response = {
            "assess_policy": PolicyResponse,
            "reconcile_claim": ReconcileResponse,
            "clarify_assessment": ClarifyResponse,
        }[task_type]
        # Both definitions namespaces are exposed under separate schema roots.
        schema = {
            "submission": Submission.model_json_schema(),
            "response_wrapper": HostSubmission.model_json_schema(),
            "response_data": response.model_json_schema(),
        }
    records = []
    for name, value in schema.items():
        definitions = value.get("$defs", {})
        records.append(
            {
                "schema": name,
                "root": {key: row for key, row in value.items() if key != "$defs"},
            }
        )
        records.extend(
            {"schema": name, "definition": key, "value": row}
            for key, row in sorted(definitions.items())
        )
    items, cursor = _page(records, offset, limit)
    # Cached compact definitions must not be shared with direct Python callers.
    if section in {"reimbursement_start_schema", "decision_schema", "follow_up_schema"}:
        items = deepcopy(items)
    result = {"contract_version": 1, "items": items, "next_offset": cursor}
    if section in {"decision_schema", "follow_up_schema"}:
        result["task_type"] = task_type
    return result


def pending_read(service, run_id, envelope, section, offset, limit, preview=None):
    evidence = service._load(run_id)
    if (
        not evidence.tasks
        or evidence.tasks[-1].row.status != TaskStatus.PENDING
        or evidence.tasks[-1].envelope != envelope
    ):
        raise invalid("The task changed. Read the evaluation status and current task.")
    context = evidence.context
    state = replay(context.identity, context.snapshot, evidence.tasks, context.receipts)
    return project_pending(evidence, state, envelope, section, offset, limit, preview)


def project_pending(evidence, state, envelope, section, offset, limit, preview=None):
    """Project a single verified journal view without repeating its replay."""
    context = evidence.context
    if section in {"response_schema", "decision_schema", "follow_up_schema"}:
        if (
            section == "follow_up_schema"
            and envelope.request.task_type != "assess_policy"
        ):
            raise invalid("Follow-up retrieval requires a policy assessment task.")
        return schema_page(section, offset, limit, envelope.request.task_type)
    claim = state.claim()
    if section == "expenses":
        rows = [item.model_dump(mode="json") for item in claim.expenses]
        page, next_offset = _page(rows, offset, limit)
        return {"items": page, "next_offset": next_offset}
    if section == "facts":
        rows = [
            item.model_dump(mode="json")
            for item in claim.facts
            if item.field in {"ADMISSION", "DISCHARGE"}
        ]
        observations = {item.reported.id: item.reported for item in claim.observations}
        for row in rows:
            row["candidate_dates"] = [
                {"id": key, "date": observations[key].value}
                for key in row["candidates"]
            ]
        page, next_offset = _page(rows, offset, limit)
        return {"items": page, "next_offset": next_offset}
    if section == "retrieval":
        rows = []
        for receipt in context.receipts:
            if not receipt.key[:2].isdigit() or int(receipt.key[:2]) > envelope.step:
                continue
            payload = receipt.payload
            rows.append(
                {
                    "batch_id": str(receipt.id),
                    "digest": receipt.digest,
                    "request": payload.request,
                    "issue": payload.issue,
                    "output": {
                        key: value
                        for key, value in payload.output.items()
                        if key not in {"evidence", "items", "excerpt"}
                    },
                }
            )
        items, next_offset = _page(rows, offset, limit)
        return {
            "items": items,
            "next_offset": next_offset,
            "budget_diagnostics": receipt_diagnostics(context.receipts, envelope.step),
        }
    if section == "accounting":
        if preview is not None:
            request = envelope.request
            if (
                request.task_type != "assess_policy"
                or preview.task_id != request.task_id
                or preview.scope not in request.selected_scopes
                or preview.scope.policy_version_id != preview.selection.version_id
            ):
                raise invalid(
                    "The accounting preview is outside the active task or scope."
                )
            claim_sources, policy_sources = task_catalog(
                state, context.receipts, envelope.step
            )
            catalog = {
                item.id: item
                for item in (*claim_sources, *policy_sources)
                if item.id in request.evidence_ids
            }
            try:
                observation = require_applicable_cutoff(
                    validated_accounting(
                        state.inputs, request, preview.selection, catalog
                    )
                )
            except ValueError as exc:
                raise ReimbursementValidationError(
                    exc, prefix="accounting_preview.selection"
                ) from exc
            return {
                "task_id": str(request.task_id),
                "scope": preview.scope.model_dump(mode="json"),
                "selection": preview.selection.model_dump(mode="json"),
                "observation": observation.model_dump(
                    mode="json",
                    exclude={"same_claim_movements"},
                )
                | {"same_claim_movement_count": len(observation.same_claim_movements)},
            }
        rows = [
            item.model_dump(mode="json")
            for item in calendar_windows(state.inputs, claim)
        ]
        windows, next_offset = _page(rows, offset, limit)
        return {
            "default_accounting_id": accounting(state.inputs).id,
            "calendar": windows,
            "next_offset": next_offset,
        }
    if section == "reconciliation":
        allowed = set(envelope.request.permitted_targets)
        rows = [
            {
                "kind": "invoice",
                "id": item.id,
                "totals": item.totals.model_dump(mode="json"),
                "line_basis": item.line_basis,
                "line_coverage": item.line_coverage,
            }
            for item in claim.invoices
            if item.id in allowed
        ] + [
            {
                "kind": "charge",
                "id": item.id,
                "invoice_id": item.invoice_id,
                "amount": item.amount.model_dump(mode="json"),
                "category": item.category,
                "evidence": [
                    key for key in item.evidence if key in envelope.request.evidence_ids
                ],
            }
            for item in claim.charges
            if item.id in allowed
        ]
        page, next_offset = _page(rows, offset, limit)
        return {"items": page, "next_offset": next_offset}
    claim_items, policy = task_catalog(state, context.receipts, envelope.step)
    allowed = set(envelope.request.evidence_ids)
    exposed = [
        row.model_dump(mode="json")
        for row in (*policy, *claim_items)
        if row.id in allowed
    ]
    result = envelope.model_dump(mode="json") | {
        "request_digest": checksum(envelope.request),
        "evidence": exposed,
        "expense_count": len(claim.expenses),
        "evidence_omitted": len(claim_items) + len(policy) - len(exposed),
    }
    if section == "decision_task":
        result.pop("interrupt_id")
        result.pop("request_digest")
        for field in ("assessment_id", "inputs_digest", "claim_digest"):
            result["request"].pop(field)
        if envelope.request.task_type == "assess_policy":
            result["default_accounting_id"] = accounting(state.inputs).id
    if size(result) > _PROJECT_LIMIT:
        raise ArtifactLimit("evidence_exposure", limit_bytes=PAGE_LIMIT, limit_count=32)
    diagnostics = receipt_diagnostics(context.receipts, envelope.step)
    if result["evidence_omitted"]:
        diagnostics.append(exposure_budget())
    if diagnostics:
        result["budget_diagnostics"] = diagnostics
    return result


def _summary(result):
    return result.model_dump(
        mode="json",
        include={
            "schema_version",
            "evaluation_id",
            "claim_id",
            "mode",
            "outcome",
            "currency_code",
            "precision",
            "submitted",
            "reconciled",
            "established_amount",
            "deductions",
            "plan_digest",
            "trace_digest",
            "reason",
        },
    ) | {
        "assessment_digest": result.digest,
        "expense_count": len(result.expenses),
        "issue_count": len(result.blockers),
        "scenario_amounts": [
            {"id": row.selection.id, "amount": row.amount.model_dump(mode="json")}
            for row in getattr(result, "scenarios", ())
        ],
    }


def _rows(audit, receipts, section):
    if section == "expenses":
        return [row.model_dump(mode="json") for row in audit.assessment.expenses]
    if section == "issues":
        return [row.model_dump(mode="json") for row in audit.assessment.blockers]
    if section == "assumptions":
        return [
            row.model_dump(mode="json") for row in audit.effective_inputs.assumptions
        ]
    if section == "evidence":
        merged = {row.id: row for item in receipts for row in item.payload.policy}
        for row in claim_catalog(audit.claim, receipts):
            merged.setdefault(row.id, row)
        return [
            {"id": row.id, "source": row.model_dump(mode="json")}
            for row in merged.values()
        ]
    if section == "audit":
        return [
            {"kind": kind, **item.model_dump(mode="json")}
            for kind, records in (
                ("task", audit.tasks),
                ("receipt", audit.receipt_refs),
            )
            for item in records
        ]
    if section == "checkpoints":
        return [
            {"scenario": calc.plan.scenario_id, **row.model_dump(mode="json")}
            for calc in audit.calculations
            for row in calc.trace.checkpoints
        ]
    return list(
        chain.from_iterable(
            _steps(calc.plan.scenario_id, calc.trace.steps, section)
            for calc in audit.calculations
        )
    )


def _steps(scenario, steps, section):
    for step in steps:
        if section == "operations":
            yield {
                "scenario": scenario,
                **step.model_dump(mode="json", exclude={"allocations", "rounded"}),
                "allocation_count": len(step.allocations),
                "rounding_count": len(step.rounded),
            }
        else:
            for row in step.allocations if section == "allocations" else step.rounded:
                yield {
                    "scenario": scenario,
                    "operation_id": step.operation_id,
                    **row.model_dump(mode="json"),
                }


def project_result(context, session, audit, checksum, section, token, limit):
    if section == "summary":
        if token:
            raise invalid("A summary does not consume a detail cursor.")
        subtotal = audit.claim.reconciled_subtotal
        summary = _summary(audit.assessment) | {
            "result_digest": checksum,
            "reconciled_expense_subtotal": subtotal.model_dump(mode="json")
            if subtotal
            else None,
        }
        diagnostics = receipt_diagnostics(context.receipts)
        if diagnostics:
            summary["budget_diagnostics"] = diagnostics
        return summary
    evaluation_id = context.identity.evaluation_id
    key = catalog(session).token_key
    offset = 0
    if token:
        cursor = decode(key, token, ResultCursor)
        if (
            cursor.version,
            cursor.evaluation,
            cursor.result_digest,
            cursor.section,
        ) != (1, str(evaluation_id), checksum, section):
            raise invalid("The cursor belongs to a different immutable projection.")
        offset = cursor.offset
    page, next_offset = _page(_rows(audit, context.receipts, section), offset, limit)
    result = {
        "projection_version": 1,
        "section": section,
        "result_digest": checksum,
        "items": page,
        "next_cursor": encode(
            key,
            ResultCursor(
                evaluation=str(evaluation_id),
                result_digest=checksum,
                section=section,
                offset=next_offset,
            ),
        )
        if next_offset is not None
        else None,
    }
    if section == "audit":
        state = replay(
            context.identity, context.snapshot, context.tasks, context.receipts
        )
        result.update(
            snapshot_sha256=audit.snapshot_sha256,
            stored_result_integrity="VERIFIED",
            financial_replay="VERIFIED",
            historical_source_replay=verify_sources(
                context.services,
                state.inputs,
                context.receipts,
                state.selections,
            ),
        )
    return result

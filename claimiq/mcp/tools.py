import json

from pydantic import ValidationError

from claimiq.core.exceptions import ErrorCode
from claimiq.domain.enums import PolicyVersionType
from claimiq.domain.money import Money
from claimiq.evaluation.contracts import EvaluationRecord
from claimiq.evaluation.reimbursement.budgets import audit_budget
from claimiq.evaluation.reimbursement.durable_contracts import (
    PAGE_LIMIT,
    RECEIPT_LIMIT,
    SNAPSHOT_LIMIT,
    WORKFLOW,
    ReimbursementStart,
    Submission,
)
from claimiq.evaluation.reimbursement.projections import (
    schema_page,
)
from claimiq.evaluation.types import EvaluationStatus
from claimiq.mcp import contracts as c
from claimiq.mcp.errors import DeferredValidationError
from claimiq.mcp.workspace import Workspace
from claimiq.services.common import invalid
from claimiq.services.contracts import (
    ClaimInput,
    ClaimRecord,
    CurrencyRecord,
    PersonInput,
    PersonRecord,
    PolicyInput,
    PolicyRecord,
    PolicyRegistration,
    PoolRecord,
    VersionRecord,
    VersionSnapshot,
)


def _next_step(run: EvaluationRecord) -> c.NextStep:
    match run.status:
        case EvaluationStatus.AWAITING_REASONING | EvaluationStatus.AWAITING_USER_INPUT:
            return "get_pending_task"
        case EvaluationStatus.CREATED | EvaluationStatus.RUNNING:
            return "resume_evaluation"
        case EvaluationStatus.COMPLETED:
            return "get_evaluation_result"
        case EvaluationStatus.RECOVERY_REQUIRED:
            return "recover_or_cancel"
        case _:
            return "none"


def _view(run: EvaluationRecord) -> c.EvaluationView:
    return c.EvaluationView(
        evaluation=run,
        next_step=_next_step(run),
        purpose="reimbursement_assessment"
        if run.workflow_type == WORKFLOW
        else "workflow_demonstration",
        budget_diagnostic=audit_budget(run.error_code),
    )


def _strict(model, payload):
    try:
        return model.model_validate_json(json.dumps(payload), strict=True)
    except ValidationError as exc:
        raise DeferredValidationError(
            exc,
            model.model_json_schema(),
            "",
            "Read the versioned contract with get_pending_task and correct the fields.",
        ) from None


def register_tools(tool):
    @tool(read=True)
    def get_workspace_status(ws: Workspace, args: c.Empty) -> c.WorkspaceStatus:
        """Inspect sharing and schema status before using persisted data."""
        return ws.status()

    @tool(idempotent=True)
    def initialize_workspace(ws: Workspace, args: c.Empty) -> c.WorkspaceStatus:
        """Explicitly migrate the designated demo workspace. Safe to repeat."""
        ws.require_sharing()
        return ws.status(initialize=True)

    @tool(read=True)
    def list_currencies(ws: Workspace, args: c.CurrencyList) -> c.Items[CurrencyRecord]:
        """Browse active currencies. Limit 1–100 (default 50). Default offset 0."""
        return c.Items(items=ws.services.currencies.list(**dict(args)))

    @tool(read=True)
    def get_currency(ws: Workspace, args: c.CurrencyLookup) -> CurrencyRecord:
        """Look up one ISO code (e.g. INR) and the precision for integer minor units."""
        return ws.services.currencies.get(args.code)

    @tool(read=True)
    def search_people(ws: Workspace, args: c.Search) -> c.Items[c.PersonSummary]:
        """Find demo people by name. Returns identifiers and names only."""
        return c.Items(
            items=[
                c.PersonSummary.model_validate(row)
                for row in ws.services.people.list(**dict(args))
            ]
        )

    @tool()
    def create_person(ws: Workspace, args: PersonInput) -> PersonRecord:
        """Create a synthetic person. Repeating the call can create another person."""
        return ws.services.people.create(args)

    @tool(read=True)
    def search_policies(ws: Workspace, args: c.Search) -> c.Items[c.PolicySummary]:
        """Find demo policies by query. Use policy_periods in inspect_policy_retrieval
        with the returned policy ID when a period ID is needed.
        """
        return c.Items(
            items=[
                c.PolicySummary.model_validate(row)
                for row in ws.services.policies.list(**dict(args))
            ]
        )

    @tool(read=True)
    def get_policy(ws: Workspace, args: c.PolicyId) -> PolicyRecord:
        """Read a demo policy's metadata by policy ID."""
        return ws.services.policies.get(args.policy_id)

    @tool(read=True)
    def get_policy_version(ws: Workspace, args: c.VersionId) -> VersionSnapshot:
        """Read live data by version ID from registration or publication."""
        return ws.services.policies.version(args.version_id)

    @tool()
    def register_policy(ws: Workspace, args: PolicyInput) -> PolicyRegistration:
        """Create policy, period and draft IDs. Use an active currency."""
        return ws.services.policies.register(args)

    @tool()
    def create_coverage_pool(ws: Workspace, args: c.PoolCreate) -> PoolRecord:
        """Create a pool for a period ID. A person ID makes it individual."""
        return ws.services.coverage.create_pool(
            args.period_id, args.name, person_id=args.person_id
        )

    @tool(
        destructive=True,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: "Refresh policy_versions for the exact period.",
            ErrorCode.DOMAIN_INVALID: "Check the successor kind and effective date.",
            ErrorCode.NOT_FOUND: "Check the period and published predecessor UUIDs.",
        },
    )
    def create_policy_successor_draft(
        ws: Workspace, args: c.SuccessorDraft
    ) -> VersionRecord:
        """With user approval, copy an exact published predecessor into a draft.

        An endorsement follows the latest published effective date. A correction
        keeps its predecessor's date. Review inherited pins and publish separately.
        """
        return ws.services.policies.create_version(
            args.period_id,
            args.predecessor_id,
            PolicyVersionType(args.kind),
            args.effective_from,
            endorsement_reference=args.endorsement_reference,
        )

    @tool(destructive=True, idempotent=True)
    def configure_policy_draft(
        ws: Workspace, args: c.ConfigureDraft
    ) -> c.DraftChangeResult:
        """Set one DRAFT member or entitlement. Repeat the same setting safely."""
        change = args.change
        if isinstance(change, c.MemberChange):
            updated = ws.services.policies.set_member(change.version_id, change.member)
        else:
            updated = ws.services.policies.set_entitlement(
                change.version_id,
                change.pool_id,
                Money(change.amount_minor, change.currency_code),
            )
        return c.DraftChangeResult(updated=updated)

    @tool(destructive=True)
    def publish_policy_version(ws: Workspace, args: c.VersionId) -> VersionRecord:
        """Publish a DRAFT after user approval and review of its exact document pins."""
        return ws.services.policies.publish(args.version_id)

    @tool(read=True)
    def search_claims(ws: Workspace, args: c.ClaimSearch) -> c.Items[c.ClaimSummary]:
        """Find demo claims using a query or owner filter. Omits clinical facts."""
        return c.Items(
            items=[
                c.ClaimSummary.model_validate(row)
                for row in ws.services.claims.list(**dict(args))
            ]
        )

    @tool(read=True)
    def get_claim(ws: Workspace, args: c.ClaimId) -> ClaimRecord:
        """Read a designated demo claim and its facts by claim ID."""
        return ws.services.claims.get(args.claim_id)

    @tool()
    def create_claim(ws: Workspace, args: ClaimInput) -> ClaimRecord:
        """Create a DRAFT using search_people. Omit reference to generate."""
        return ws.services.claims.create(args)

    @tool(destructive=True)
    def update_claim_facts(ws: Workspace, args: c.ClaimUpdate) -> ClaimRecord:
        """Update DRAFT or ACTIVE facts. Omission preserves. Null clears."""
        return ws.services.claims.update(args.claim_id, args.facts)

    @tool(destructive=True)
    def associate_claim_period(ws: Workspace, args: c.AssociateClaim) -> ClaimRecord:
        """Select the policy period for a draft claim. Null clears the association."""
        return ws.services.claims.associate(args.claim_id, args.period_id)

    @tool()
    def activate_claim(ws: Workspace, args: c.ClaimId) -> ClaimRecord:
        """Activate a DRAFT with period, hospital, dates and covered member."""
        return ws.services.claims.activate(args.claim_id)

    @tool()
    def import_document(ws: Workspace, args: c.DocumentImport) -> c.DocumentReceipt:
        """Copy a synthetic inbox file into a claim or DRAFT policy version."""
        service = ws.services.documents
        path = ws.import_source(args.filename)
        operation = (
            service.import_claim if args.target == "claim" else service.import_policy
        )
        imported = operation(args.target_id, path, args.document)
        revision = imported.revision
        return c.DocumentReceipt(
            document_id=imported.document.id,
            revision_id=revision.id,
            revision_number=revision.revision_number,
            file_size_bytes=revision.file_size_bytes,
            sha256=revision.sha256,
        )

    @tool(input_limit=SNAPSHOT_LIMIT, output_limit=PAGE_LIMIT)
    def start_evaluation(ws: Workspace, args: c.StartEvaluation) -> c.EvaluationView:
        """Start hospitalization_reimbursement@1 (QUICK/MANAGED) with its inputs.
        Read reimbursement_start_schema via get_pending_task first. The request field
        alone selects the legacy demonstration, not a reimbursement assessment.
        Reuse an operation_key with identical inputs to recover a lost start reply.
        """
        if args.workflow:
            payload = {"workflow": args.workflow, "request": args.reimbursement}
            if args.operation_key is not None:
                payload["operation_key"] = args.operation_key
            if args.budgets is not None:
                payload["budgets"] = args.budgets
            parsed = _strict(ReimbursementStart, payload)
            return _view(ws.services.evaluations.start(parsed.model_dump(mode="json")))
        return _view(ws.services.evaluations.start(args.request))

    @tool(read=True)
    def list_evaluations(
        ws: Workspace, args: c.EvaluationList
    ) -> c.Items[c.EvaluationView]:
        """Find existing evaluation runs by claim or lifecycle status."""
        return c.Items(
            items=[_view(run) for run in ws.services.evaluations.list(**dict(args))]
        )

    @tool(read=True)
    def get_evaluation_status(ws: Workspace, args: c.EvaluationId) -> c.EvaluationView:
        """Read a run's persisted status and next step without advancing it."""
        return _view(ws.services.evaluations.get_status(args.evaluation_id))

    @tool(
        read=True,
        input_limit=4096,
        output_limit=PAGE_LIMIT,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: "Re-read status and the current task; "
            "do not reuse stale pages.",
        },
    )
    def get_pending_task(ws: Workspace, args: c.PendingRead) -> c.PendingView | dict:
        """Read pending work or contracts. For reimbursement use decision_task, then
        decision_schema (semantic data only); guard pages with task_id and next_offset.
        reimbursement_start_schema needs no evaluation_id. Use follow_up_schema only
        for advanced policy retrieval. Legacy task and response_schema remain supported.
        """
        if args.section in {"start_schema", "reimbursement_start_schema"}:
            if args.evaluation_id is not None:
                raise invalid("Read the start schema without an evaluation identifier.")
            return schema_page(args.section, args.offset, args.limit)
        if args.evaluation_id is None:
            raise invalid("Supply the evaluation identifier.")
        service = ws.services.evaluations
        record, task = service.read_pending(
            args.evaluation_id,
            projection=(args.section, args.offset, args.limit, args.accounting_preview),
            task_id=args.task_id,
        )
        view = _view(record)
        if view.next_step == "get_pending_task" and task is None:
            view = view.model_copy(update={"next_step": "resume_evaluation"})
        if args.section != "task" and (
            task is None or record.workflow_type != WORKFLOW
        ):
            raise invalid("This projection requires a pending reimbursement task.")
        return c.PendingView(**dict(view), task=task)

    @tool(
        idempotent=True,
        input_limit=RECEIPT_LIMIT,
        output_limit=PAGE_LIMIT,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: "Inspect status; accepted answers cannot be "
            "replaced. "
            "Retry only the identical original answer or read the current task.",
            ErrorCode.NOT_FOUND: "Read the evaluation and current task; verify IDs.",
        },
    )
    def submit_task_response(ws: Workspace, args: c.SubmitResponse) -> c.SubmitView:
        """Answer exactly the addressed task; identical accepted retries are safe.
        For reimbursement prefer compact_response: data, explicit user_confirmed
        for genuine user input, optional follow_up. The server supplies all bindings.
        validate_only checks without accepting or advancing; submit again to apply.
        The original reimbursement_response and demo response remain supported.
        """
        response = args.response
        if args.compact_response is not None:
            response = args.compact_response
        elif args.reimbursement_response is not None:
            response = _strict(Submission, args.reimbursement_response)
        return c.SubmitView(
            **dict(
                _view(
                    ws.services.evaluations.submit_response(
                        args.evaluation_id,
                        args.task_id,
                        response,
                        validate_only=args.validate_only,
                    )
                )
            ),
            validation="validated_no_changes" if args.validate_only else None,
        )

    @tool()
    def resume_evaluation(ws: Workspace, args: c.EvaluationId) -> c.EvaluationView:
        """Explicitly continue an existing run using its persisted checkpoint."""
        return _view(ws.services.evaluations.resume(args.evaluation_id))

    @tool(read=True, input_limit=4096, output_limit=PAGE_LIMIT)
    def get_evaluation_result(ws: Workspace, args: c.ResultRead) -> c.ResultView:
        """Read a completed result or page immutable reimbursement details."""
        service = ws.services.evaluations
        view = _view(service.get_status(args.evaluation_id))
        result = None
        if (
            view.next_step == "get_evaluation_result"
            and view.evaluation.workflow_type == WORKFLOW
        ):
            result = service.get_reimbursement_projection(
                args.evaluation_id,
                args.section,
                args.cursor,
                args.limit,
            )
        elif args.section != "summary" or args.cursor:
            raise invalid("This projection requires a completed reimbursement result.")
        elif view.next_step == "get_evaluation_result":
            result = service.get_result(args.evaluation_id)
        return c.ResultView(**dict(view), result=result)

    @tool(destructive=True, idempotent=True)
    def cancel_evaluation(ws: Workspace, args: c.EvaluationId) -> c.EvaluationView:
        """Cancel a nonterminal run and preserve its audit history. Retry if busy."""
        return _view(ws.services.evaluations.cancel(args.evaluation_id))

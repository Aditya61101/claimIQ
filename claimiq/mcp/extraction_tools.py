"""Stage 4E adapters over the managed extraction application services."""

import json
from functools import partial

from pydantic import TypeAdapter, ValidationError

from claimiq.core.exceptions import ErrorCode
from claimiq.domain.enums import DocumentType
from claimiq.extraction.ingestion import (
    ExtractionRecord,
    ExtractionStatus,
    StartExtraction,
)
from claimiq.extraction.structured import (
    MAX_STRUCTURED_BYTES,
    StructuredFacts,
    StructuredSubmission,
)
from claimiq.extraction.types import MAX_BATCH_BYTES, ContentMode, ExtractionState
from claimiq.mcp import extraction_contracts as c
from claimiq.mcp.contracts import DocumentReceipt, Empty
from claimiq.mcp.errors import DeferredValidationError
from claimiq.mcp.workspace import Workspace
from claimiq.services.contracts import Page
from claimiq.services.document import DocumentAssociation, DocumentCatalogueEntry
from claimiq.storage.local import DocumentCategory

_ARGUMENT_LIMIT = 16 * 1024
_SUBMISSION_OVERHEAD = 4096
_FACTS = TypeAdapter(StructuredFacts)
_FACTS_SCHEMA = _FACTS.json_schema()
_ID_ACTION = "Discover exact IDs with list_documents or list_document_extractions."
_CORRECTION_ACTION = (
    "Inspect the version. Corrections require reprocess_document_extraction."
)
_REPORT_ISSUES = 8
_EXAMPLE_ANCHOR = {
    "unit_id": "00000000-0000-4000-8000-000000000001",
    "segment_id": "00000000-0000-4000-8000-000000000002",
}
_EXAMPLES = {
    "HOSPITAL_BILL": (
        {"field_path": "/patient_name", "quote": "Patient Morgan Sample"},
        {
            "field_path": "/line_items/0/reported_amount_minor",
            "cell": {"row": 1, "column": 4},
        },
    ),
    "DISCHARGE_SUMMARY": (
        {"field_path": "/hospital_name", "quote": "Northbank Demo Hospital"},
        {"field_path": "/reported_procedures/0", "quote": "IV fluid administration."},
    ),
    "POLICY_SCHEDULE": (
        {"field_path": "/reported_sum_insured_minor", "quote": "INR 500000.00"},
        {"field_path": "/insured_members/0/name", "cell": {"row": 1, "column": 1}},
    ),
}


def _mode(mode: ContentMode) -> c.WireMode:
    return "FULL_CONTENT" if mode is ContentMode.FULL else "EVIDENCE_ONLY"


def _options(args: c.ExtractionOptions) -> StartExtraction:
    return StartExtraction(
        mode=ContentMode.FULL
        if args.mode == "FULL_CONTENT"
        else ContentMode.EVIDENCE_ONLY,
        classification=args.classification,
    )


def _summary(row: ExtractionRecord) -> c.ExtractionSummary:
    return c.ExtractionSummary(
        extraction_id=row.id,
        revision_id=row.document_revision_id,
        document_id=row.document_id,
        category=row.document_category,
        version=row.version,
        classification=row.classification,
        mode=_mode(row.mode),
        layout=row.layout,
        state=row.state,
        previous_extraction_id=row.previous_extraction_id,
    )


def _next(status: ExtractionStatus) -> tuple[c.NextStep, ...]:
    row, coverage = status.extraction, status.coverage
    needs_raw_correction = (
        coverage.unreadable_units
        or coverage.explicitly_missing_units
        or coverage.limited_units
    )
    if row.state is ExtractionState.CANCELLED:
        return ("reprocess",)
    if row.state is ExtractionState.FINALIZED:
        if row.document_category is DocumentCategory.POLICY and needs_raw_correction:
            return ("reprocess",)
        return ()
    if status.structured_status == "INCOMPLETE":
        return ("reprocess",)
    steps = []
    if row.mode is ContentMode.FULL and not coverage.all_units_accounted_for:
        local_first = (
            row.document_category is DocumentCategory.POLICY
            and not coverage.submitted_units
            and not status.local_warnings
            and row.layout != "LOGICAL"
        )
        steps.append("run_local" if local_first else "submit_raw")
    if row.mode is ContentMode.EVIDENCE_ONLY and not (
        coverage.extracted_units or status.structured_status == "PRESENT"
    ):
        steps.append("submit_raw")
    if status.structured_status == "MISSING":
        steps.extend(("discover_schema", "submit_facts"))
    if not any(issue.blocking for issue in status.issues):
        if (
            row.document_category is DocumentCategory.POLICY
            and not coverage.all_units_available
        ):
            steps.extend(("read_raw", "reprocess"))
        steps.append("finalize")
    return tuple(steps)


def _ack(status: ExtractionStatus) -> c.MutationAck:
    row, coverage = status.extraction, status.coverage
    issues = sorted(status.issues, key=lambda issue: not issue.blocking)
    return c.MutationAck(
        extraction_id=row.id,
        revision_id=row.document_revision_id,
        version=row.version,
        state=row.state,
        mode=_mode(row.mode),
        layout=row.layout,
        classification=row.classification,
        submitted_units=coverage.submitted_units,
        unreadable_units=coverage.unreadable_units,
        indexing_ready=coverage.indexing_ready,
        independently_known_units=coverage.independently_known_units,
        host_claimed_units=coverage.host_claimed_units,
        structured_status=status.structured_status,
        issues=tuple(issues[:_REPORT_ISSUES]),
        issue_count=len(issues),
        next_steps=_next(status),
    )


def _window(request: c.DiscoveryPage) -> Page:
    return Page(limit=request.limit + 1, offset=request.offset)


def _paged[T](items: list[T], request: c.DiscoveryPage) -> c.ResultsPage[T]:
    return c.ResultsPage(
        items=items[: request.limit],
        next_offset=request.offset + request.limit
        if len(items) > request.limit
        else None,
    )


def register_extraction_tools(tool):
    register = partial(tool, input_limit=_ARGUMENT_LIMIT)

    @register(
        idempotent=True,
        error_actions={ErrorCode.INVALID_SOURCE: "Use the workspace's ordinary inbox."},
    )
    def prepare_document_inbox(ws: Workspace, args: Empty) -> c.StagingDestination:
        """Get the local destination for copying the authorized original attachment."""
        return c.StagingDestination(
            inbox_path=str(ws.prepare_inbox()),
            max_file_size_bytes=ws.settings.max_file_size_bytes,
        )

    @register(
        error_actions={
            ErrorCode.INVALID_SOURCE: "Stage the original in the prepared inbox.",
            ErrorCode.SOURCE_CHECKSUM_MISMATCH: "Check both file hashes.",
            ErrorCode.DOMAIN_INVALID: "Match document type and category.",
        }
    )
    def import_unassociated_document(
        ws: Workspace, args: c.UnassociatedImport
    ) -> DocumentReceipt:
        """Import staged bytes by filename and SHA-256, with no domain association."""
        imported = ws.services.documents.import_unassociated(
            ws.import_source(args.filename),
            args.document,
            args.category,
            expected_sha256=args.sha256,
        )
        revision = imported.revision
        return DocumentReceipt(
            document_id=imported.document.id,
            revision_id=revision.id,
            revision_number=revision.revision_number,
            file_size_bytes=revision.file_size_bytes,
            sha256=revision.sha256,
        )

    @register(
        idempotent=True,
        error_actions={
            ErrorCode.DOMAIN_INVALID: "Match the target to the managed category.",
            ErrorCode.DOMAIN_CONFLICT: "Check owner, exact pin and target state.",
            ErrorCode.NOT_FOUND: _ID_ACTION,
        },
    )
    def associate_document(
        ws: Workspace, args: c.AssociateDocument
    ) -> DocumentAssociation:
        """Explicitly attach to an editable claim or pin to a draft policy version."""
        category = (
            DocumentCategory.CLAIM
            if args.target == "claim"
            else DocumentCategory.POLICY
        )
        return ws.services.documents.associate(
            args.revision_id, category, args.target_id
        )

    @register(read=True, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def list_documents(
        ws: Workspace, args: c.DocumentList
    ) -> c.ResultsPage[DocumentCatalogueEntry]:
        """Find exact pins and SHA-256. Page limit 50. Continue with next_offset."""
        scope = args.scope.model_dump(exclude={"kind"})
        if isinstance(args.scope, c.UnassociatedDocuments):
            scope["unassociated_only"] = True
        return _paged(
            ws.services.documents.discover(**scope, page=_window(args.page)), args.page
        )

    @register(read=True, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def list_document_extractions(
        ws: Workspace, args: c.ExtractionList
    ) -> c.ResultsPage[c.ExtractionSummary]:
        """Discover versions. Filter unfinished work for recovery."""
        rows = ws.services.extractions.list(
            args.revision_id,
            unfinished_only=args.unfinished_only,
            page=_window(args.page),
        )
        return _paged([_summary(row) for row in rows], args.page)

    @register(read=True, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def get_document_extraction(
        ws: Workspace, args: c.ExtractionId
    ) -> c.ExtractionDetail:
        """Inspect coverage, issues, evidence and policy readiness."""
        status = ws.services.extractions.status(args.extraction_id)
        row = status.extraction
        return c.ExtractionDetail(
            extraction=_summary(row),
            declared_type=row.declared_type,
            revision_sha256=row.revision_sha256,
            raw_schema_version=row.raw_schema_version,
            coverage=status.coverage,
            structured_status=status.structured_status,
            evidence_counts=status.evidence_counts,
            issues=status.issues,
            local_warnings=status.local_warnings,
            next_steps=_next(status),
        )

    @register(
        idempotent=True,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: _CORRECTION_ACTION,
            ErrorCode.DOMAIN_INVALID: "Policies require FULL_CONTENT.",
            ErrorCode.NOT_FOUND: _ID_ACTION,
        },
    )
    def start_document_extraction(
        ws: Workspace, args: c.ExtractionStart
    ) -> c.MutationAck:
        """Open or recover version 1 for an exact managed revision."""
        return _ack(ws.services.extractions.start(args.revision_id, _options(args)))

    @register(
        destructive=True,
        idempotent=True,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: _CORRECTION_ACTION,
            ErrorCode.DOMAIN_INVALID: "Local parsing requires FULL_CONTENT.",
            ErrorCode.NOT_FOUND: _ID_ACTION,
        },
    )
    def update_document_extraction(
        ws: Workspace, args: c.ExtractionUpdate
    ) -> c.MutationAck:
        """Parse an open full-content version, finalize, or cancel."""
        svc = ws.services.extractions
        action = {
            "local": svc.run_local,
            "finalize": svc.finalize,
            "cancel": svc.cancel,
        }[args.action]
        return _ack(action(args.extraction_id))

    @register(
        error_actions={
            ErrorCode.DOMAIN_INVALID: "Exclude positions with retain_raw.",
            ErrorCode.NOT_FOUND: _ID_ACTION,
        }
    )
    def reprocess_document_extraction(
        ws: Workspace, args: c.ExtractionReprocess
    ) -> c.MutationAck:
        """Allocate a successor. Inspect history before retrying."""
        return _ack(
            ws.services.extractions.new_version(
                args.extraction_id,
                _options(args.options) if args.options else None,
                retain_raw=args.retain_raw,
                exclude_positions=frozenset(args.exclude_positions),
            )
        )

    @register(
        input_limit=MAX_BATCH_BYTES + _SUBMISSION_OVERHEAD,
        idempotent=True,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: _CORRECTION_ACTION,
            ErrorCode.DOMAIN_INVALID: "Check unit positions, keys, coverage and size.",
            ErrorCode.NOT_FOUND: _ID_ACTION,
        },
    )
    def submit_extraction_raw(ws: Workspace, args: c.RawSubmission) -> c.RawAck:
        """Accept up to 32 units and 512 KiB. Identical retries keep anchors."""
        receipt = ws.services.extractions.submit_raw_with_receipt(
            args.extraction_id, args.batch
        )
        return c.RawAck(**dict(_ack(receipt.status)), submitted=receipt.submitted)

    @register(read=True, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def get_extraction_raw(
        ws: Workspace, args: c.RawRead
    ) -> c.RawContent | c.RawAnchors:
        """Read content or anchors by view. Use page.limit (default 1, max 8)
        and page.offset (default 0). Continue with next_offset in page.offset.
        For one unit use position instead of page. For content only, add
        segment_position. For indexed policy evidence, prefer targeted chunk reads.
        """
        svc = ws.services.extractions
        if args.view == "anchors":
            page = svc.get_anchors(
                args.extraction_id, page=args.page, position=args.position
            )
            return c.RawAnchors(
                extraction_id=page.extraction_id,
                revision_id=page.document_revision_id,
                schema_version=page.schema_version,
                anchors=page.units,
                next_offset=page.next_offset,
            )
        result = svc.get_content(
            args.extraction_id,
            page=args.page,
            position=args.position,
            segment_position=args.segment_position,
        )
        return c.RawContent(
            extraction_id=result.extraction.id,
            revision_id=result.extraction.document_revision_id,
            schema_version=result.schema_version,
            units=result.units,
            next_offset=result.next_offset,
        )

    @register(read=True)
    def get_extraction_schema(
        ws: Workspace, args: c.SchemaLookup
    ) -> c.SchemaCatalogue | c.FactsSchema:
        """List structured contracts or fetch one facts schema."""
        svc = ws.services.extractions
        if args.document_type is None:
            return c.SchemaCatalogue(
                contracts=tuple(
                    c.SchemaKey(document_type=kind.value, schema_version=version)
                    for kind, version in svc.structured_contract_keys()
                )
            )
        contract = svc.structured_contract(
            DocumentType(args.document_type), args.schema_version
        )
        schema = contract.json_schema
        for field in ("document_type", "schema_version"):
            schema["properties"][field].pop("default", None)
            schema.setdefault("required", []).append(field)
        return c.FactsSchema(
            document_type=args.document_type,
            schema_version=args.schema_version,
            json_schema=schema,
            evidence_examples=tuple(
                {**example, "anchor": _EXAMPLE_ANCHOR}
                for example in _EXAMPLES[args.document_type]
            ),
            evidence_hint=(
                "Replace sample IDs with receipt IDs or current anchors. "
                "Cite the actual source. Successors use fresh IDs."
            ),
        )

    @register(
        input_limit=MAX_STRUCTURED_BYTES + _SUBMISSION_OVERHEAD,
        idempotent=True,
        error_actions={
            ErrorCode.DOMAIN_CONFLICT: _CORRECTION_ACTION,
            ErrorCode.DOMAIN_INVALID: (
                "Match classification and cite a scalar field with the same version's "
                "anchor. Quote the complete amount or select its table cell."
            ),
            ErrorCode.NOT_FOUND: "Check the ID or call get_currency.",
            ErrorCode.AMOUNT_OUT_OF_RANGE: "Use signed 64-bit minor units.",
        },
    )
    def submit_extraction_facts(ws: Workspace, args: c.FactsSubmission) -> c.FactsAck:
        """Submit up to 512 KiB of typed facts and evidence. Exact retries are safe."""
        svc = ws.services.extractions
        try:
            facts = _FACTS.validate_json(
                json.dumps(args.facts.model_dump()), strict=True
            )
        except ValidationError as exc:
            raise DeferredValidationError(exc, _FACTS_SCHEMA, "facts") from None
        receipt = svc.submit_structured_with_receipt(
            args.extraction_id,
            StructuredSubmission(facts=facts, evidence=args.evidence),
        )
        return c.FactsAck(
            **dict(_ack(receipt.status)),
            structured_id=receipt.id,
            evidence_counts=receipt.status.evidence_counts,
            derived_line_sum_minor=receipt.derived_line_sum_minor,
        )

    @register(read=True, error_actions={ErrorCode.NOT_FOUND: _ID_ACTION})
    def get_extraction_facts(ws: Workspace, args: c.FactsRead) -> c.FactsView:
        """Read issues and derived totals. Select facts or evidence explicitly."""
        result = ws.services.extractions.get_structured(args.extraction_id)
        if result is None:
            return c.FactsView(extraction_id=args.extraction_id, structured_id=None)
        return c.FactsView(
            extraction_id=result.extraction_id,
            structured_id=result.id,
            issues=result.issues,
            derived_line_sum_minor=result.derived_line_sum_minor,
            facts=result.facts.model_dump(mode="json", exclude_none=True)
            if args.view in {"facts", "full"}
            else None,
            evidence=result.evidence if args.view in {"evidence", "full"} else None,
        )

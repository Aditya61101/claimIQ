"""Run-scoped retrieval receipts. Live reads occur only before a receipt commits."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import Text, cast, select
from sqlalchemy.orm import Session

from claimiq.core.exceptions import ErrorCode
from claimiq.evaluation.contracts import artifact_bytes, digest
from claimiq.evaluation.types import EvaluationStatus
from claimiq.evaluation.workflow import RecoveryIssue
from claimiq.models.evaluation import EvaluationEvidenceBatch, EvaluationRun
from claimiq.policy_intelligence.retrieval_contracts import (
    PolicyEvidence,
    PublishedScope,
)
from claimiq.services.common import (
    DomainError,
    ServiceContext,
    insert,
    invalid,
    require,
)
from claimiq.services.policy_retrieval import PolicyRetrievalService

from .applicability import elected_scopes
from .assembly import _raw
from .durable_contracts import (
    MAX_RECEIPTS,
    RECEIPT_LIMIT,
    RUN_RECEIPT_LIMIT,
    ExpandAction,
    LookupAction,
    ReadAction,
    ReceiptPayload,
    ReplayAction,
    Retrieval,
    SearchAction,
    size,
)
from .evidence import collect_policy_evidence
from .values import stable_id

_ACTION = TypeAdapter(Retrieval)
_OMISSION_RESERVE = 2048
_OMISSION_KEY = "retrieval-budget"


@dataclass(frozen=True)
class Receipt:
    id: UUID
    key: str
    digest: str
    payload: ReceiptPayload


@dataclass
class ReadProof:
    """One drive's bounded, exact verified receipt bytes; never service state."""

    evaluation_id: UUID | None = None
    inputs: object = None
    rows: dict = field(default_factory=dict)


def load_receipts(
    session: Session, evaluation_id: UUID, inputs, *, proof: ReadProof | None = None
) -> tuple[Receipt, ...]:
    statement = (
        select(EvaluationEvidenceBatch)
        .where(EvaluationEvidenceBatch.evaluation_id == evaluation_id)
        .order_by(EvaluationEvidenceBatch.batch_key)
        .limit(MAX_RECEIPTS + 1)
    )
    if proof is None:
        rows = tuple(session.scalars(statement))
    else:
        # The whole stored JSON text, not merely the claimed database digest,
        # is read afresh. A changed byte or metadata invalidates the proof.
        if proof.evaluation_id != evaluation_id or proof.inputs is not inputs:
            proof.evaluation_id, proof.inputs = evaluation_id, inputs
            proof.rows.clear()
        rows = tuple(
            session.execute(
                statement.with_only_columns(
                    EvaluationEvidenceBatch.id,
                    EvaluationEvidenceBatch.batch_key,
                    EvaluationEvidenceBatch.schema_version,
                    EvaluationEvidenceBatch.input_sha256,
                    EvaluationEvidenceBatch.payload_sha256,
                    cast(EvaluationEvidenceBatch.payload, Text).label("raw_payload"),
                )
            )
        )
    if len(rows) > MAX_RECEIPTS:
        raise RecoveryIssue("Evidence receipts exceed the frozen run budget.")
    raw = {item.id: item for item in inputs.evidence if item.kind == "RAW"}
    candidates = {
        candidate.id: candidate.inspection
        for period in inputs.periods
        for version in period.versions
        for candidate in version.manifests
    }
    loaded = []
    verified = {}
    total = 0
    for row in rows:
        key = (
            row.id,
            row.batch_key,
            row.schema_version,
            row.input_sha256,
            row.payload_sha256,
        )
        if proof is not None and (prior := proof.rows.get(key)) is not None:
            raw_payload, width, receipt = prior
            if raw_payload == row.raw_payload:
                total += width
                if total > RUN_RECEIPT_LIMIT:
                    raise RecoveryIssue(
                        "Evidence receipts exceed the frozen run budget."
                    )
                loaded.append(receipt)
                verified[key] = prior
                continue
        data = row.payload if proof is None else json.loads(row.raw_payload)
        # Byte bounds and the persisted SHA-256 use the same canonical
        # encoding. Compute it once, but still hash every stored receipt.
        encoded = artifact_bytes(data)
        total += len(encoded)
        if total > RUN_RECEIPT_LIMIT:
            raise RecoveryIssue("Evidence receipts exceed the frozen run budget.")
        if (
            row.schema_version != 1
            or len(encoded) > RECEIPT_LIMIT
            or sha256(encoded).hexdigest() != row.payload_sha256
        ):
            raise RecoveryIssue(
                "An evidence receipt failed its payload digest or bounds."
            )
        payload = ReceiptPayload.model_validate(data)
        if digest(payload.request) != row.input_sha256:
            raise RecoveryIssue("An evidence receipt failed its input digest.")
        action = payload.request.get("action")
        if action not in {"raw", "budget"}:
            request = _ACTION.validate_python(payload.request).request
            scope = request.scope
            if (
                not isinstance(scope, PublishedScope)
                or scope.manifest_id not in candidates
            ):
                raise RecoveryIssue(
                    "An evidence receipt references a foreign policy scope."
                )
            frozen = candidates[scope.manifest_id]
            if frozen.scope.policy_version_id != scope.policy_version_id:
                raise RecoveryIssue(
                    "A receipt combines different policy manifest and version IDs."
                )
            for item in payload.policy:
                record = item.record
                if (
                    record.scope != frozen.scope
                    or not any(
                        entry.generation_id == record.generation_id
                        and entry.document_revision_id == record.document_revision_id
                        and entry.document_id == record.document_id
                        and entry.revision_sha256 == record.revision_sha256
                        for entry in frozen.pins
                    )
                    or item.id != stable_id("policy", record.evidence_ref)
                ):
                    raise RecoveryIssue(
                        "Admitted evidence does not belong to its frozen receipt scope."
                    )
        if (payload.raw and action != "raw") or (
            payload.policy and action in {"raw", "budget"}
        ):
            raise RecoveryIssue("Evidence receipt has mixed source kinds.")
        if any(raw.get(item.id) != item for item in payload.raw):
            raise RecoveryIssue(
                "Admitted claim evidence differs from the frozen extraction."
            )
        receipt = Receipt(row.id, row.batch_key, row.payload_sha256, payload)
        loaded.append(receipt)
        if proof is not None:
            verified[key] = (row.raw_payload, len(encoded), receipt)
    if proof is not None:
        proof.rows = verified
    return tuple(loaded)


def _full_record(record: PolicyEvidence) -> PolicyEvidence:
    # Phase 5 shared results omit the repeated scope from JSON, not from the model.
    return PolicyEvidence.model_validate(
        {field: getattr(record, field) for field in PolicyEvidence.model_fields}
    )


def _retrieve(service, inputs, action, selections):
    request = action.request
    if request.scope not in elected_scopes(inputs, selections)[0]:
        raise ValueError("Retrieval is outside the selected frozen scope.")
    if isinstance(action, SearchAction):
        result = service.search_many(request)
        records = result.evidence
    elif isinstance(action, LookupAction):
        result = service.lookup_clause(request)
        records = ()
    elif isinstance(action, ReadAction):
        result = service.read_chunk(request)
        records = (result.evidence,)
    elif isinstance(action, ExpandAction):
        result = service.expand(request)
        records = tuple(item.evidence for item in result.items)
    else:
        assert isinstance(action, ReplayAction)
        result = service.replay(request)
        records = (result,)
    admitted = collect_policy_evidence(
        service,
        inputs,
        tuple(_full_record(record) for record in records),
        selections=selections,
    )
    return ReceiptPayload(
        request=action.model_dump(mode="json"),
        output=result.model_dump(mode="json"),
        policy=admitted,
    )


def _store(context, evaluation_id, key, receipt):
    data = receipt.model_dump(mode="json")
    with context.operation(write=True, include_fts=False) as session:
        run = require(session, EvaluationRun, evaluation_id)
        if run.status in {
            EvaluationStatus.COMPLETED,
            EvaluationStatus.CANCELLED,
            EvaluationStatus.FAILED,
        }:
            raise RecoveryIssue("A terminal run cannot admit evidence.")
        rows = list(
            session.scalars(
                select(EvaluationEvidenceBatch)
                .where(EvaluationEvidenceBatch.evaluation_id == evaluation_id)
                .limit(MAX_RECEIPTS + 1)
            )
        )
        existing = next((row for row in rows if row.batch_key == key), None)
        if existing is not None:
            if existing.input_sha256 != digest(receipt.request):
                raise RecoveryIssue(
                    "A receipt key was reused for a different retrieval."
                )
            return
        total = sum(size(row.payload) for row in rows)
        if (
            len(rows) >= MAX_RECEIPTS - 1
            or total + size(data) > RUN_RECEIPT_LIMIT - _OMISSION_RESERVE
        ):
            key = _OMISSION_KEY
            if any(row.batch_key == key for row in rows):
                return
            receipt = ReceiptPayload(
                request={"action": "budget"}, output={}, issue="EVIDENCE_RUN_BUDGET"
            )
            data = receipt.model_dump(mode="json")
        if len(rows) >= MAX_RECEIPTS or total + size(data) > RUN_RECEIPT_LIMIT:
            raise RecoveryIssue("The run cannot retain a bounded omission receipt.")
        insert(
            session,
            EvaluationEvidenceBatch(
                evaluation_id=evaluation_id,
                batch_key=key,
                schema_version=1,
                input_sha256=digest(receipt.request),
                payload_sha256=digest(data),
                payload=data,
            ),
        )


def admit(
    context: ServiceContext, evaluation_id: UUID, inputs, key: str, action, selections
) -> None:
    with context.operation(include_fts=False) as session:
        existing = {
            item.key: item for item in load_receipts(session, evaluation_id, inputs)
        }
    request = action.model_dump(mode="json")
    if key in existing:
        if existing[key].payload.request != request:
            raise RecoveryIssue("Existing receipt does not match the frozen request.")
        return
    if _OMISSION_KEY in existing:
        return
    try:
        receipt = _retrieve(PolicyRetrievalService(context), inputs, action, selections)
    except DomainError as exc:
        if exc.code == ErrorCode.DATABASE_BUSY:
            raise
        receipt = ReceiptPayload(
            request=request, output={}, issue="POLICY_RETRIEVAL_UNAVAILABLE"
        )
    if size(receipt.model_dump(mode="json")) > RECEIPT_LIMIT:
        receipt = ReceiptPayload(
            request=request, output={}, issue="EVIDENCE_RECEIPT_BUDGET"
        )
    _store(context, evaluation_id, key, receipt)


def admit_raw(context, evaluation_id, inputs, key, items) -> None:
    if not items:
        return
    with context.operation(include_fts=False) as session:
        receipts = load_receipts(session, evaluation_id, inputs)
        if any(row.key in {key, _OMISSION_KEY} for row in receipts):
            return
        verified_units = set()
        rows = {}
        for item in items:
            if _raw(session, item.location, verified_units, rows) != item:
                raise RecoveryIssue("Raw evidence changed before admission.")
    payload = ReceiptPayload(
        request={"action": "raw", "evidence_ids": [item.id for item in items]},
        output={},
        raw=tuple(items),
    )
    if size(payload.model_dump(mode="json")) > RECEIPT_LIMIT:
        payload = ReceiptPayload(
            request=payload.request, output={}, issue="RAW_EVIDENCE_RECEIPT_BUDGET"
        )
    _store(context, evaluation_id, key, payload)


def verify_requested_locators(context, state, actions):
    """Check typed source selectors before accepting a host's follow-up."""
    retrieval = PolicyRetrievalService(context)
    candidates = {
        item.id: item.inspection
        for period in state.inputs.periods
        for version in period.versions
        for item in version.manifests
    }
    for action in actions:
        request = action.request
        pins = candidates[request.scope.manifest_id].pins
        revision = getattr(request, "revision_filter", None)
        document = getattr(request, "document_hint", None)
        if (
            revision
            and all(item.document_revision_id != revision for item in pins)
            or document
            and all(item.document_id != document for item in pins)
        ):
            raise invalid("The source selector is outside the frozen manifest.")
        if isinstance(action, (ReplayAction, ExpandAction, ReadAction)) or (
            isinstance(action, LookupAction) and request.cursor is not None
        ):
            _retrieve(retrieval, state.inputs, action, state.selections)


def verify_sources(context, inputs, receipts, selections) -> str:
    try:
        retrieval = PolicyRetrievalService(context)
        for receipt in receipts:
            if receipt.payload.policy:
                collect_policy_evidence(
                    retrieval,
                    inputs,
                    tuple(item.record for item in receipt.payload.policy),
                    selections=selections,
                )
            if receipt.payload.raw:
                with context.operation(include_fts=False) as session:
                    verified_units = set()
                    if any(
                        _raw(session, item.location, verified_units) != item
                        for item in receipt.payload.raw
                    ):
                        return "UNAVAILABLE_OR_CHANGED"
    except (DomainError, ValueError):
        return "UNAVAILABLE_OR_CHANGED"
    return "VERIFIED"

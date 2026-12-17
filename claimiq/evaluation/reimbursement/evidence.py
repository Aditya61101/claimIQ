"""Bridge frozen reimbursement scopes to existing authenticated policy replay."""

from collections import defaultdict

from claimiq.extraction.validation import at_path
from claimiq.policy_intelligence.retrieval_contracts import (
    EvidenceRequest,
    PolicyEvidence,
    PublishedScope,
    SearchQueries,
)
from claimiq.services.policy_retrieval import PolicyRetrievalService

from .applicability import elected_scopes
from .contracts import (
    PublishedEvidence,
    RawEvidence,
    RegisteredEvidence,
    ReimbursementInputsV1,
    StructuredEvidence,
    stable_id,
)


def validate_frozen_evidence(inputs: ReimbursementInputsV1) -> None:
    """Check nested source ownership in a de-serialized, trusted snapshot."""
    docs = {item.revision_id: item for item in inputs.documents}
    catalog = {item.id: item for item in inputs.evidence}
    structured = {}
    for source in inputs.evidence:
        if (
            isinstance(source, RegisteredEvidence)
            and source.claim_id != inputs.claim_id
        ):
            raise ValueError("Registered evidence belongs to another claim.")
        if isinstance(source, RawEvidence):
            location = source.location
            row = docs.get(location.revision_id)
            if row is None or row.extraction_id != location.extraction_id:
                raise ValueError("Raw source is outside the selected extraction.")
        if isinstance(source, StructuredEvidence):
            row = docs.get(source.revision_id)
            if (
                row is None
                or row.extraction_id != source.extraction_id
                or row.structured is None
                or row.structured.id != source.structured_id
                or row.structured.extraction_id != source.extraction_id
                or row.structured.document_revision_id != source.revision_id
            ):
                raise ValueError("Invalid accepted structured field or source.")
            if row.revision_id not in structured:
                anchors = defaultdict(list)
                for anchor in row.structured.evidence:
                    anchors[anchor.id].append(anchor)
                structured[row.revision_id] = (
                    row.structured.facts.model_dump(mode="json"),
                    anchors,
                )
            facts, anchors = structured[row.revision_id]
            if at_path(facts, source.path) != source.value or (
                source.anchor
                and (
                    source.anchor not in anchors.get(source.anchor.id, ())
                    or source.anchor.field_path != source.path
                )
            ):
                raise ValueError("Invalid accepted structured field or source.")
            if source.raw_evidence_id:
                raw = catalog.get(source.raw_evidence_id)
                anchor = source.anchor
                if (
                    not isinstance(raw, RawEvidence)
                    or anchor is None
                    or anchor.anchor is None
                    or raw.location.revision_id != source.revision_id
                    or raw.location.extraction_id != source.extraction_id
                    or raw.location.unit_id != anchor.anchor.unit_id
                    or raw.location.segment_id != anchor.anchor.segment_id
                    or anchor.quote
                    and anchor.quote != raw.text
                    or anchor.cell
                    and getattr(raw.location, "cell", None) != anchor.cell
                ):
                    raise ValueError(
                        "Structured anchor does not match its raw evidence."
                    )
        if isinstance(source, PublishedEvidence):
            raise ValueError(
                "Retrieved policy evidence belongs to the execution catalog."
            )


def _selected_scope(inputs, scope, selections):
    scopes, _ = elected_scopes(inputs, selections)
    if not isinstance(scope, PublishedScope) or scope not in scopes:
        raise ValueError("Policy retrieval requires an elected frozen published scope.")


def search_policy(
    service: PolicyRetrievalService,
    inputs: ReimbursementInputsV1,
    request: SearchQueries,
    *,
    selections: tuple[PublishedScope, ...] = (),
):
    """Execute one authorized Phase 5 batch, preserving its misses and omissions."""
    _selected_scope(inputs, request.scope, selections)
    return service.search_many(request)


def collect_policy_evidence(
    service: PolicyRetrievalService,
    inputs: ReimbursementInputsV1,
    records: tuple[PolicyEvidence, ...],
    *,
    selections: tuple[PublishedScope, ...] = (),
) -> tuple[PublishedEvidence, ...]:
    """Verify exact Phase 5 responses against their original signed stored slices."""
    if len(records) > 64:
        raise ValueError("At most 64 evidence records can be validated in a batch.")
    scopes, _ = elected_scopes(inputs, selections)
    allowed = {(item.policy_version_id, item.manifest_id): item for item in scopes}
    candidates = {
        candidate.id: candidate
        for period in inputs.periods
        for version in period.versions
        for candidate in version.manifests
    }
    results = {}
    for record in records:
        scope = allowed.get((record.scope.policy_version_id, record.scope.manifest_id))
        if scope is None:
            raise ValueError("Evidence is outside the elected published scope.")
        frozen = candidates[scope.manifest_id].inspection
        if record.scope != frozen.scope or not any(
            pin.generation_id == record.generation_id
            and pin.document_revision_id == record.document_revision_id
            and pin.document_id == record.document_id
            and pin.revision_sha256 == record.revision_sha256
            for pin in frozen.pins
        ):
            raise ValueError("Evidence does not match the frozen generation.")
        replay = service.replay(
            EvidenceRequest(scope=scope, evidence_ref=record.evidence_ref)
        )
        # Rank and discovery method are properties of the read, not of the signed slice.
        fields = {"rank", "method", "matched_channels"}
        if any(
            getattr(replay, key) != getattr(record, key)
            for key in PolicyEvidence.model_fields.keys() - fields
        ):
            raise ValueError("Policy evidence differs from the authenticated replay.")
        identifier = stable_id("policy", record.evidence_ref)
        results.setdefault(identifier, PublishedEvidence(id=identifier, record=record))
    return tuple(results[key] for key in sorted(results))

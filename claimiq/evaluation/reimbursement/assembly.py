"""Read-only QUICK and MANAGED assembly through existing application transactions."""

from collections import defaultdict
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from claimiq.domain.enums import PolicyVersionStatus
from claimiq.evaluation.coverage_history import freeze_history_provenance
from claimiq.extraction.ingestion import ExtractionState
from claimiq.extraction.structured import DischargeSummary, HospitalBill
from claimiq.extraction.validation import at_path
from claimiq.models import (
    Claim,
    ClaimDocument,
    ClaimSettlement,
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
    DocumentExtraction,
    DocumentRevision,
    ExtractedPage,
    ExtractedSegment,
    Policy,
    PolicyMember,
    PolicyPeriod,
    PolicyVersion,
)
from claimiq.models.policy_retrieval import PolicyRetrievalManifest
from claimiq.policy_intelligence.retrieval_contracts import (
    PublishedScope,
    ScopeInspection,
)
from claimiq.repositories.extraction import ExtractionRepository
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.common import ServiceContext, currency, invalid, now, require
from claimiq.services.extraction_content import verify_units
from claimiq.services.extraction_facts import facts_result
from claimiq.services.policy_scopes import catalog, resolve

from .budgets import ArtifactLimit
from .contracts import (
    Adjustment,
    CellLocation,
    ChargeObservation,
    DocumentInput,
    Entitlement,
    FactObservation,
    FrozenPool,
    InvoiceObservation,
    InvoiceTotals,
    Issue,
    ManagedInput,
    ManifestCandidate,
    MoneyValue,
    Movement,
    PeriodInput,
    PolicyVersionInput,
    QuickInput,
    RawEvidence,
    RegisteredEvidence,
    ReimbursementInputsV1,
    StructuredEvidence,
    TextLocation,
    stable_id,
    unique,
)


def assemble_quick(
    context: ServiceContext, request: QuickInput
) -> ReimbursementInputsV1:
    """Validate registry precision and freeze bounded caller-supplied inputs."""
    with context.operation(include_fts=False) as session:
        return freeze_quick(session, request)


def freeze_quick(session: Session, request: QuickInput) -> ReimbursementInputsV1:
    precision = currency(session, request.currency_code).minor_unit
    user_facts = _user_facts(request.facts)
    return ReimbursementInputsV1(
        mode="QUICK",
        currency_code=request.currency_code,
        precision=precision,
        declared=request.declared,
        evidence=_ordered(request.evidence),
        facts=user_facts,
        invoices=_ordered(request.invoices),
        charges=_ordered(request.charges),
        adjustments=_ordered(request.adjustments),
        relationships=tuple(
            sorted(
                request.relationships,
                key=lambda item: (
                    item.kind,
                    item.source,
                    item.target,
                    item.evidence,
                ),
            )
        ),
        supplied_coverage=request.coverage,
        assumptions=_ordered(request.assumptions),
    )


def _ordered(items):
    return tuple(sorted(items, key=lambda item: item.id))


def _user_facts(facts):
    if any(item.authority != "USER" or item.confirmation != "NONE" for item in facts):
        raise ValueError("Supplied observations require user authority.")
    return _ordered(facts)


def _unresolved(facts, name):
    return any(item.field_path == "/" + name for item in facts.unresolved)


def _source_row(session, model, key, rows=None):
    # Hold strong ORM references only for the current read transaction.
    # SQLAlchemy's weak identity map otherwise repeatedly loads shared
    # extraction/segment/page records for citations in the same source.
    if rows is None:
        return require(session, model, key)
    identity = (model, key)
    if identity not in rows:
        # Bound retained raw text even for large multi-document workloads.
        if len(rows) >= 128:
            rows.pop(next(iter(rows)))
        rows[identity] = require(session, model, key)
    return rows[identity]


def _raw(session, location, verified_units=None, rows=None):
    segment = _source_row(session, ExtractedSegment, location.segment_id, rows)
    unit = _source_row(session, ExtractedPage, location.unit_id, rows)
    extraction = _source_row(session, DocumentExtraction, location.extraction_id, rows)
    if (
        segment.unit_id != unit.id
        or segment.extraction_id != extraction.id
        or unit.extraction_id != extraction.id
        or extraction.document_revision_id != location.revision_id
        or extraction.state != ExtractionState.FINALIZED
    ):
        raise invalid("Raw evidence is outside its exact finalized extraction.")
    if verified_units is None or unit.id not in verified_units:
        verify_units(ExtractionRepository(session), extraction.id, [unit])
        if verified_units is not None:
            verified_units.add(unit.id)
    if isinstance(location, CellLocation):
        row, column = location.cell.row - 1, location.cell.column - 1
        try:
            text = (segment.cells or [])[row][column]
        except IndexError:
            raise invalid("Raw table cell is absent.") from None
    else:
        body = segment.text or ""
        if location.end > len(body):
            raise invalid("Raw slice is outside the stored segment.")
        text = body[location.start : location.end]
    if not text.strip():
        raise invalid("Raw evidence is blank.")
    return RawEvidence(
        id=stable_id("raw", location.model_dump(mode="json")),
        location=location,
        origin=unit.origin,
        method=segment.method,
        text=text,
    )


class ClaimSources:
    """Collect exact source identities and bounded Phase 4 projections."""

    def __init__(self, session: Session):
        self.session = session
        self.repo = ExtractionRepository(session)
        self.verified_units = set()
        self._source_rows = {}
        self._structured_fields = None
        self.evidence = {}
        self.facts = []
        self.invoices = []
        self.charges = []
        self.adjustments = []
        self.issues = []

    def read_documents(self, claim: Claim, request: ManagedInput):
        statement = (
            select(DocumentRevision)
            .join(
                ClaimDocument, ClaimDocument.document_id == DocumentRevision.document_id
            )
            .where(ClaimDocument.claim_id == claim.id)
            .order_by(
                DocumentRevision.document_id, DocumentRevision.revision_number.desc()
            )
        )
        if request.revision_ids is not None:
            if len(set(request.revision_ids)) != len(request.revision_ids):
                raise invalid("Claim revision selections must be unique.")
            statement = statement.where(DocumentRevision.id.in_(request.revision_ids))
        else:
            # The claim inventory uses each attached document's current revision.
            # Explicit revision IDs can select historical evidence.
            current = (
                select(
                    DocumentRevision.document_id,
                    func.max(DocumentRevision.revision_number).label("number"),
                )
                .join(
                    ClaimDocument,
                    ClaimDocument.document_id == DocumentRevision.document_id,
                )
                .where(ClaimDocument.claim_id == claim.id)
                .group_by(DocumentRevision.document_id)
                .subquery()
            )
            statement = statement.join(
                current,
                (current.c.document_id == DocumentRevision.document_id)
                & (current.c.number == DocumentRevision.revision_number),
            )
        rows = list(self.session.scalars(statement.limit(129)))
        if len(rows) > 128:
            raise ArtifactLimit("claim_revision_inventory", limit_count=128)
        if request.revision_ids is not None and {row.id for row in rows} != set(
            request.revision_ids
        ):
            raise invalid("Revision selection is outside the owned claim.")
        explicit = unique(request.extractions, lambda item: item.revision_id)
        docs = []
        if not rows:
            self.issues.append(
                Issue(code="CLAIM_DOCUMENTS_ABSENT", affects=("claim", "expenses"))
            )
        for rev in rows:
            choices = tuple(
                self.session.scalars(
                    select(DocumentExtraction.id)
                    .where(
                        DocumentExtraction.document_revision_id == rev.id,
                        DocumentExtraction.state == ExtractionState.FINALIZED,
                    )
                    .order_by(DocumentExtraction.id)
                    .limit(65)
                )
            )
            if len(choices) > 64:
                raise ArtifactLimit("eligible_extraction_versions", limit_count=64)
            selection = explicit.pop(rev.id, None)
            extraction_id = (
                selection.extraction_id
                if selection
                else choices[0]
                if len(choices) == 1
                else None
            )
            if extraction_id and extraction_id not in choices:
                raise invalid(
                    "Select a finalized extraction of this exact claim revision."
                )
            doc = DocumentInput(
                document_id=rev.document_id,
                revision_id=rev.id,
                digest=rev.sha256,
                extraction_id=extraction_id,
                eligible_extractions=choices,
            )
            if not extraction_id:
                self.issues.append(
                    Issue(
                        code="EXTRACTION_SELECTION_MISSING",
                        affects=(str(rev.id), "claim"),
                        detail="No finalized extraction."
                        if not choices
                        else "Select an exact finalized extraction.",
                    )
                )
            else:
                extraction = require(self.session, DocumentExtraction, extraction_id)
                row = self.repo.structured(extraction_id)
                if row is not None:
                    doc = doc.model_copy(
                        update={"structured": facts_result(self.repo, extraction, row)}
                    )
                else:
                    self.issues.append(
                        Issue(
                            code="STRUCTURED_FACTS_MISSING",
                            affects=(str(rev.id), "claim"),
                        )
                    )
            docs.append(doc)
        if explicit:
            raise invalid(
                "An extraction selection refers to a revision outside the inventory."
            )
        owned = {(doc.revision_id, doc.extraction_id) for doc in docs}
        for location in request.raw_locations:
            if (location.revision_id, location.extraction_id) not in owned:
                raise invalid(
                    "Raw evidence is outside the authorized claim extraction."
                )
            evidence = _raw(
                self.session, location, self.verified_units, self._source_rows
            )
            self.evidence[evidence.id] = evidence
        return tuple(sorted(docs, key=lambda item: item.revision_id))

    def field(self, doc, path, value):
        record = doc.structured
        if self._structured_fields is None or self._structured_fields[0] is not record:
            anchors = defaultdict(list)
            for anchor in record.evidence:
                anchors[anchor.field_path].append(anchor)
            self._structured_fields = (
                record,
                record.facts.model_dump(mode="json"),
                anchors,
            )
        _, payload, anchors = self._structured_fields
        if at_path(payload, path) != value:
            raise invalid("Structured field is inconsistent with its accepted value.")
        refs = []
        for anchor in anchors.get(path, ()):
            evidence_id = stable_id("structured", str(record.id), path, str(anchor.id))
            raw_id = None
            if anchor.anchor:
                keys = dict(
                    revision_id=doc.revision_id,
                    extraction_id=doc.extraction_id,
                    unit_id=anchor.anchor.unit_id,
                    segment_id=anchor.anchor.segment_id,
                )
                if anchor.cell:
                    location = CellLocation(**keys, cell=anchor.cell)
                else:
                    segment = _source_row(
                        self.session,
                        ExtractedSegment,
                        anchor.anchor.segment_id,
                        self._source_rows,
                    )
                    text = segment.text or ""
                    start = text.find(anchor.quote)
                    if start < 0:
                        raise invalid(
                            "Accepted structured quote no longer matches its source."
                        )
                    # Keep the Phase 4 segment-relative quote. A unique match
                    # also provides an exact character slice.
                    location = (
                        TextLocation(**keys, start=start, end=start + len(anchor.quote))
                        if (text.find(anchor.quote, start + 1) < 0)
                        else None
                    )
                if location is not None:
                    raw = _raw(
                        self.session, location, self.verified_units, self._source_rows
                    )
                    self.evidence[raw.id] = raw
                    raw_id = raw.id
            self.evidence[evidence_id] = StructuredEvidence(
                id=evidence_id,
                revision_id=doc.revision_id,
                extraction_id=doc.extraction_id,
                structured_id=record.id,
                path=path,
                value=value,
                anchor=anchor,
                raw_evidence_id=raw_id,
            )
            refs.append(evidence_id)
        if not refs:
            evidence_id = stable_id("structured", str(record.id), path)
            self.evidence[evidence_id] = StructuredEvidence(
                id=evidence_id,
                revision_id=doc.revision_id,
                extraction_id=doc.extraction_id,
                structured_id=record.id,
                path=path,
                value=value,
            )
            refs.append(evidence_id)
        if len(refs) > 32:
            raise invalid("Too many anchors for one accepted field.")
        return tuple(refs)

    def registered(self, claim, field, name, value, code=None):
        identifier = stable_id("registered", str(claim.id), name)
        self.evidence[identifier] = RegisteredEvidence(
            id=identifier,
            claim_id=claim.id,
            field=name,
            value=value,
            currency_code=code,
        )
        if field:
            self.facts.append(
                FactObservation(
                    id=identifier,
                    field=field,
                    value=value,
                    evidence=(identifier,),
                    authority="REGISTERED",
                    issuer="claimiq.person" if field == "PATIENT_ID" else None,
                )
            )

    def document_facts(self, doc, code):
        record = doc.structured
        if record is None:
            return
        facts = record.facts
        if not isinstance(facts, HospitalBill | DischargeSummary):
            return
        attributes = {
            "admission_date": "ADMISSION",
            "discharge_date": "DISCHARGE",
            "patient_name": "PATIENT_NAME",
            "patient_identifier": "PATIENT_ID",
            "hospital_name": "HOSPITAL_NAME",
        }
        if isinstance(facts, HospitalBill):
            attributes.update(
                hospital_identifier="HOSPITAL_ID", invoice_date="INVOICE_DATE"
            )
        else:
            attributes["reported_diagnosis"] = "DIAGNOSIS"
        subject = stable_id("invoice", str(record.id))
        data = facts.model_dump(mode="json")
        for name, field in attributes.items():
            if _unresolved(facts, name):
                continue
            if (value := data.get(name)) is not None:
                refs = self.field(doc, "/" + name, value)
                issuer = None
                target = subject if field == "INVOICE_DATE" else "episode"
                if field == "PATIENT_ID":
                    # A facility-issued identifier belongs to that issuer. It
                    # cannot be compared to the workspace's internal person UUID.
                    facility = None
                    if not _unresolved(facts, "hospital_identifier"):
                        facility = getattr(facts, "hospital_identifier", None)
                    if not facility and not _unresolved(facts, "hospital_name"):
                        facility = facts.hospital_name
                    if not facility and (
                        _unresolved(facts, "hospital_identifier")
                        or _unresolved(facts, "hospital_name")
                    ):
                        continue
                    issuer = stable_id("issuer", facility)
                    target = issuer
                if field == "HOSPITAL_ID":
                    # Phase 4 does not retain a registered identifier namespace.
                    issuer = None
                self.facts.append(
                    FactObservation(
                        id=stable_id("observed", str(record.id), name),
                        subject=target,
                        field=field,
                        value=value,
                        issuer=issuer,
                        evidence=refs,
                        authority="EXTRACTED",
                        confirmation="EXTRACTION_ASSERTED"
                        if any(
                            item.field_path == "/" + name and item.user_confirmed
                            for item in record.evidence
                        )
                        else "NONE",
                    )
                )
        for item in (*facts.unresolved, *record.issues):
            self.issues.append(
                Issue(
                    code="EXTRACTION_REVIEW",
                    affects=(str(doc.revision_id),),
                    detail=getattr(item, "detail", None) or str(item.code)
                    if hasattr(item, "code")
                    else item.field_path,
                )
            )
        if not isinstance(facts, HospitalBill):
            return
        if (
            not code
            or facts.currency_code != code
            or _unresolved(facts, "currency_code")
        ):
            self.issues.append(
                Issue(
                    code="BILL_CURRENCY_UNRESOLVED",
                    affects=(str(doc.revision_id), "expenses"),
                )
            )
            return
        financial_fields = {
            "invoice_number",
            "hospital_identifier",
            "patient_identifier",
            "line_items",
            "line_item_coverage",
            "line_sum_basis",
            "adjustments",
            "reported_gross_minor",
            "reported_net_minor",
            "reported_billed_minor",
            "reported_payable_minor",
            "reported_paid_minor",
        }
        for item in facts.unresolved:
            root = item.field_path.split("/")[1]
            if root in financial_fields and at_path(data, item.field_path) is not None:
                self.issues.append(
                    Issue(
                        code="BILL_FACT_UNRESOLVED",
                        affects=(subject, "expenses"),
                        detail=item.field_path,
                    )
                )
                return
        amounts, total_refs = {}, []
        for kind in ("gross", "net", "billed", "payable", "paid"):
            name = f"reported_{kind}_minor"
            if (value := data[name]) is not None:
                total_refs.extend(self.field(doc, "/" + name, value))
                if value < 0:
                    self.issues.append(
                        Issue(
                            code="NEGATIVE_INVOICE_TOTAL", affects=(subject, "expenses")
                        )
                    )
                    return
                amounts[kind] = value
        if facts.invoice_number:
            total_refs.extend(self.field(doc, "/invoice_number", facts.invoice_number))
        if not total_refs:
            total_refs.extend(self.field(doc, "/currency_code", code))
        if len(total_refs) > 32:
            raise invalid("Too many source references for invoice control totals.")
        issuer = (
            stable_id("issuer", facts.hospital_identifier)
            if facts.hospital_identifier
            else None
        )
        patient = (
            stable_id("patient", issuer, facts.patient_identifier)
            if issuer and facts.patient_identifier
            else None
        )
        basis = "GROSS" if facts.line_sum_basis == "REPORTED_GROSS" else "UNKNOWN"
        # A labeled net total supplies an aggregate basis. Differences between
        # net and billed are left to reconciliation and never inferred as discounts.
        aggregate = "NET" if "net" in amounts and "billed" not in amounts else "UNKNOWN"
        self.invoices.append(
            InvoiceObservation(
                id=subject,
                source_id=str(doc.document_id),
                revision_id=doc.revision_id,
                extraction_id=doc.extraction_id,
                content_digest=doc.digest,
                currency_code=code,
                invoice_number=facts.invoice_number,
                patient_key=patient,
                issuer=issuer,
                totals=InvoiceTotals(**amounts),
                line_coverage=facts.line_item_coverage,
                line_basis=basis,
                aggregate_basis=aggregate,
                evidence=tuple(total_refs),
            )
        )
        for index, line in enumerate(facts.line_items):
            path = f"/line_items/{index}"
            refs = self.field(
                doc, path + "/original_description", line.original_description
            )
            money = None
            if line.reported_amount_minor is not None:
                if line.reported_amount_minor < 0:
                    self.issues.append(
                        Issue(code="NEGATIVE_BILL_LINE", affects=(subject, "expenses"))
                    )
                    continue
                refs += self.field(
                    doc, path + "/reported_amount_minor", line.reported_amount_minor
                )
                money = MoneyValue(
                    amount_minor=line.reported_amount_minor, currency_code=code
                )
            self.charges.append(
                ChargeObservation(
                    id=stable_id(
                        "charge",
                        str(doc.revision_id),
                        str(doc.extraction_id),
                        line.line_id,
                    ),
                    invoice_id=subject,
                    line_id=line.line_id,
                    description=line.original_description,
                    amount=money,
                    category=line.category,
                    evidence=refs,
                )
            )
        for index, event in enumerate(facts.adjustments):
            refs = self.field(
                doc,
                f"/adjustments/{index}/reported_amount_minor",
                event.reported_amount_minor,
            )
            # The Phase 4 schema reports amounts and labels without establishing
            # sign conventions, target, or whether an adjustment is included.
            identifier = stable_id(
                "adjustment", str(doc.revision_id), str(doc.extraction_id), index
            )
            self.adjustments.append(
                Adjustment(
                    id=identifier,
                    invoice_id=subject,
                    event_key=identifier,
                    kind="DEPOSIT" if event.kind == "DEPOSIT" else "ADJUSTMENT",
                    amount=MoneyValue(
                        amount_minor=event.reported_amount_minor, currency_code=code
                    ),
                    basis="PAYMENT" if event.kind == "DEPOSIT" else "UNKNOWN",
                    evidence=refs,
                )
            )


def _periods(session, claim, request, facts, documents):
    associated = (
        require(session, PolicyPeriod, claim.policy_period_id)
        if claim.policy_period_id
        else None
    )
    policy_id = associated.policy_id if associated else request.policy_id
    if request.policy_id and request.policy_id != policy_id:
        raise invalid(
            "A candidate policy must match the claim's registered association."
        )
    if policy_id is None:
        if request.period_ids or request.manifests:
            raise invalid("Candidate periods require an explicitly authorized policy.")
        return associated, ()
    require(session, Policy, policy_id)
    dates = [
        date.fromisoformat(item.value)
        for item in facts
        if item.field in {"ADMISSION", "DISCHARGE", "SERVICE_DATE"}
    ]
    dates.extend(
        day
        for doc in documents
        if doc.structured
        and isinstance(doc.structured.facts, HospitalBill | DischargeSummary)
        for name in ("admission_date", "discharge_date")
        if not _unresolved(doc.structured.facts, name)
        if (day := getattr(doc.structured.facts, name)) is not None
    )
    ids = set(request.period_ids)
    if len(ids) != len(request.period_ids):
        raise invalid("Candidate period identities must be unique.")
    if associated:
        ids.add(associated.id)
    if any(require(session, PolicyPeriod, item).policy_id != policy_id for item in ids):
        raise invalid("Candidate periods cross policy ownership.")
    selected = PolicyPeriod.id.in_(ids)
    if dates:
        selected = or_(
            selected,
            (
                (PolicyPeriod.start_date <= max(dates))
                & (PolicyPeriod.end_date_exclusive > min(dates))
            ),
        )
    rows = tuple(
        session.scalars(
            select(PolicyPeriod)
            .where(
                PolicyPeriod.policy_id == policy_id,
                selected if ids or dates else True,
            )
            .order_by(PolicyPeriod.start_date, PolicyPeriod.id)
            .limit(17)
        )
    )
    if len(rows) > 16:
        raise ArtifactLimit("candidate_periods", limit_count=16)
    return associated, rows


def _policies(session, claim, periods, code, requested):
    manifest_picks = unique(requested, lambda item: item.policy_version_id)
    repo = PolicyRepository(session)
    frozen, pools, entitlements, issues = [], {}, {}, []
    candidates = 0
    active = catalog(session) if periods else None
    for period in periods:
        versions = []
        if code != period.currency_code:
            if (
                manifest_picks
                and session.scalar(
                    select(PolicyVersion.id)
                    .where(
                        PolicyVersion.policy_period_id == period.id,
                        PolicyVersion.status == PolicyVersionStatus.PUBLISHED,
                        PolicyVersion.id.in_(manifest_picks),
                    )
                    .limit(1)
                )
                is not None
            ):
                raise invalid("A selected manifest has incompatible policy currency.")
            issues.append(
                Issue(
                    code="POLICY_CURRENCY_MISMATCH",
                    affects=(str(period.id), "policy-evidence"),
                )
            )
            continue
        published = repo.published(period.id, limit=65)
        if len(published) > 64:
            raise ArtifactLimit("published_versions_per_period", limit_count=64)
        for row in published:
            picked = manifest_picks.pop(row.id, None)
            rows = tuple(
                session.scalars(
                    select(PolicyRetrievalManifest.id)
                    .where(
                        PolicyRetrievalManifest.policy_version_id == row.id,
                    )
                    .order_by(PolicyRetrievalManifest.id)
                    .limit(65)
                )
            )
            if picked and picked.manifest_id not in rows:
                raise invalid("The selected manifest must belong to the exact version.")
            candidates += len(rows)
            if candidates > 64:
                raise ArtifactLimit("sealed_manifest_candidates", limit_count=64)
            manifests = []
            for manifest_id in rows:
                exact = PublishedScope(
                    policy_version_id=row.id, manifest_id=manifest_id
                )
                resolved = resolve(session, exact, active)
                if resolved.manifest_digest is None:
                    raise invalid(
                        "The published scope has no verified manifest digest."
                    )
                manifests.append(
                    ManifestCandidate(
                        manifest_digest=resolved.manifest_digest,
                        inspection=ScopeInspection(
                            scope=resolved.identity,
                            status=resolved.status(),
                            pins=resolved.pins,
                        ),
                    )
                )
            member = session.scalar(
                select(PolicyMember).where(
                    PolicyMember.policy_version_id == row.id,
                    PolicyMember.person_id == claim.person_id,
                )
            )
            entitlement_id = member.coverage_pool_version_id if member else None
            if entitlement_id:
                ent = require(session, CoveragePoolVersion, entitlement_id)
                pool = require(session, CoveragePool, ent.coverage_pool_id)
                if (
                    ent.policy_version_id != row.id
                    or ent.policy_period_id != period.id
                    or pool.policy_period_id != period.id
                    or pool.pool_type == "INDIVIDUAL"
                    and pool.person_id != claim.person_id
                    or pool.pool_type == "SHARED"
                    and pool.person_id is not None
                ):
                    raise invalid(
                        "Member entitlement and pool ownership are inconsistent."
                    )
                pools[pool.id] = (pool, period)
                entitlements[ent.id] = Entitlement(
                    id=ent.id,
                    version_id=row.id,
                    pool_id=pool.id,
                    base_minor=ent.base_sum_insured_minor,
                )
            versions.append(
                PolicyVersionInput(
                    id=row.id,
                    number=row.version_number,
                    effective_from=row.effective_from,
                    supersedes_version_id=row.supersedes_version_id,
                    version_type=row.version_type,
                    published_at=row.published_at,
                    member_id=member.id if member else None,
                    verified_person_id=member.person_id if member else None,
                    coverage_start=member.coverage_start_date if member else None,
                    pool_version_id=entitlement_id,
                    manifests=tuple(manifests),
                    selected_manifest_id=picked.manifest_id if picked else None,
                )
            )
        frozen.append(
            PeriodInput(
                id=period.id,
                policy_id=period.policy_id,
                start=period.start_date,
                end_exclusive=period.end_date_exclusive,
                currency_code=period.currency_code,
                versions=_ordered(versions),
            )
        )
    if manifest_picks:
        raise invalid(
            "The manifest selection is outside the authorized published versions."
        )
    frozen_pools = []
    provenance = freeze_history_provenance(session, pools)
    remaining = 4096
    for pool, period in sorted(pools.values(), key=lambda item: item[0].id):
        rows = session.execute(
            select(
                CoverageTransaction, ClaimSettlement.claim_id, ClaimDocument.claim_id
            )
            .outerjoin(
                ClaimSettlement,
                ClaimSettlement.id == CoverageTransaction.claim_settlement_id,
            )
            .outerjoin(
                DocumentRevision,
                DocumentRevision.id == CoverageTransaction.source_revision_id,
            )
            .outerjoin(
                ClaimDocument, ClaimDocument.document_id == DocumentRevision.document_id
            )
            .where(CoverageTransaction.coverage_pool_id == pool.id)
            .order_by(CoverageTransaction.effective_date, CoverageTransaction.id)
            .limit(remaining + 1)
        ).all()
        omitted = len(rows) > remaining
        movements = ()
        if not omitted:
            remaining -= len(rows)
            linked = {
                item.id
                for item, settlement_claim, source_claim in rows
                if claim.id in {settlement_claim, source_claim}
            }
            linked.update(
                item.id for item, _, _ in rows if item.reverses_transaction_id in linked
            )
            movements = tuple(
                Movement(
                    id=item.id,
                    effective_on=item.effective_date,
                    amount_minor=item.amount_minor,
                    kind=item.transaction_type,
                    same_claim=item.id in linked,
                    reverses=item.reverses_transaction_id,
                )
                for item, _, _ in rows
            )
        else:
            issues.append(
                Issue(
                    code="ACCOUNTING_MOVEMENTS_OMITTED",
                    affects=(str(pool.id), "coverage"),
                )
            )
        frozen_pools.append(
            FrozenPool(
                id=pool.id,
                period_id=period.id,
                currency_code=period.currency_code,
                kind=pool.pool_type,
                owner_id=pool.person_id,
                history=pool.history_status,
                history_as_of=pool.history_as_of_date,
                movements=movements,
                omitted=omitted,
                history_provenance=provenance[pool.id],
            )
        )
    return tuple(frozen), tuple(frozen_pools), _ordered(entitlements.values()), issues


def assemble_managed(
    context: ServiceContext, request: ManagedInput
) -> ReimbursementInputsV1:
    """Assemble detached facts and exact pins in one coherent domain read."""
    with context.operation(include_fts=False) as session:
        return freeze_managed(session, request)


def freeze_managed(session: Session, request: ManagedInput) -> ReimbursementInputsV1:
    claim = require(session, Claim, request.claim_id)
    if claim.claim_type != "HOSPITALIZATION":
        raise invalid("Select a hospitalization claim.")
    sources = ClaimSources(session)
    sources.evidence.update(unique(request.user_evidence, lambda item: item.id))
    _user_facts(request.user_facts)
    if any(set(item.evidence) - sources.evidence.keys() for item in request.user_facts):
        raise invalid("User facts require supplied evidence.")
    sources.facts.extend(request.user_facts)
    for field, name, value in (
        ("PATIENT_ID", "person_id", str(claim.person_id)),
        (
            "ADMISSION",
            "admission_date",
            claim.admission_date.isoformat() if claim.admission_date else None,
        ),
        (
            "DISCHARGE",
            "discharge_date",
            claim.discharge_date.isoformat() if claim.discharge_date else None,
        ),
        ("HOSPITAL_NAME", "hospital_name", claim.hospital_name),
        ("DIAGNOSIS", "diagnosis", claim.diagnosis),
        (None, "claim_reference", claim.claim_reference),
        (None, "insurer_claim_reference", claim.insurer_claim_reference),
    ):
        if value is not None:
            sources.registered(claim, field, name, value)
    documents = sources.read_documents(claim, request)
    associated, periods = _periods(session, claim, request, sources.facts, documents)
    priority = claim.claimed_currency_code or (
        associated.currency_code if associated else None
    )
    if request.currency_code and priority and request.currency_code != priority:
        raise invalid("Requested currency differs from the registered claim currency.")
    declared_codes = {
        doc.structured.facts.currency_code
        for doc in documents
        if doc.structured
        and isinstance(doc.structured.facts, HospitalBill)
        and doc.structured.facts.currency_code
        and not _unresolved(doc.structured.facts, "currency_code")
    }
    if not declared_codes:
        declared_codes = {period.currency_code for period in periods}
    code = (
        priority
        or request.currency_code
        or (next(iter(declared_codes)) if len(declared_codes) == 1 else None)
    )
    precision = currency(session, code, active=False).minor_unit if code else None
    if code is None:
        sources.issues.append(
            Issue(code="CLAIM_CURRENCY_UNRESOLVED", affects=("claim", "expenses"))
        )
    for doc in documents:
        sources.document_facts(doc, code)
    frozen, pools, entitlements, issues = _policies(
        session, claim, periods, code, request.manifests
    )
    if not periods:
        issues.append(
            Issue(
                code="POLICY_PERIOD_UNRESOLVED",
                affects=("benefit-trigger", "coverage"),
            )
        )
    declared = None
    if claim.claimed_amount_minor is not None:
        declared = MoneyValue(
            amount_minor=claim.claimed_amount_minor, currency_code=code
        )
        sources.registered(
            claim, None, "claimed_amount_minor", claim.claimed_amount_minor, code
        )
    return ReimbursementInputsV1(
        mode="MANAGED",
        currency_code=code,
        precision=precision,
        claim_id=claim.id,
        person_id=claim.person_id,
        claim_status=claim.status,
        associated_period_id=associated.id if associated else None,
        observed_at=now(),
        declared=declared,
        documents=documents,
        periods=frozen,
        pools=pools,
        entitlements=entitlements,
        evidence=_ordered(sources.evidence.values()),
        facts=_ordered(sources.facts),
        invoices=_ordered(sources.invoices),
        charges=_ordered(sources.charges),
        adjustments=_ordered(sources.adjustments),
        issues=tuple((*sources.issues, *issues)),
    )

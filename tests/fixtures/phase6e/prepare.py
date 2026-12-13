"""Build disposable persisted acceptance sources with actual Phase 2/4/5 APIs."""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

from claimiq.domain.enums import DocumentType, PolicyVersionType
from claimiq.domain.money import Money
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit, StartExtraction
from claimiq.extraction.structured import (
    BillLine,
    EvidenceAnchor,
    EvidenceInput,
    HospitalBill,
    StructuredSubmission,
)
from claimiq.models import ExtractedSegment
from claimiq.policy_intelligence.contracts import StartGeneration
from claimiq.policy_intelligence.retrieval_contracts import (
    ManifestSelection,
    SealManifest,
)
from claimiq.services.contracts import (
    ClaimInput,
    DocumentInput,
    HistoryAttestationInput,
    MemberInput,
    MovementInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from sqlalchemy import select

ADMISSION = "2026-07-06"
DISCHARGE = "2026-07-09"
BOUNDARY = date(2026, 7, 8)


def minor(rupees):
    return rupees * 100


def money(rupees):
    return {"currency_code": "INR", "amount_minor": minor(rupees)}


def amount(rupees):
    return f"INR {rupees:,.2f}"


@dataclass(frozen=True)
class Prepared:
    claim_id: UUID
    scopes: tuple[dict, ...]
    indexed_chunks: int
    documents: int


def write_source(directory, name, text):
    path = directory / name
    path.write_text(text + "\n", encoding="utf-8")
    return path


def raw(app, revision, groups):
    extraction = app.services.extractions
    opened = extraction.start(revision, StartExtraction()).extraction.id
    extraction.submit_raw(
        opened,
        RawBatch(
            units=(
                SourceUnit(
                    position=1,
                    key="document",
                    state="EXTRACTED",
                    segments=tuple(Segment(text="\n".join(group)) for group in groups),
                ),
            )
        ),
    )
    return opened


def prepare_bill(app, root, case, claim, bill, patient):
    services = app.services
    fields = {
        "/patient_name": f"Member {patient}",
        "/hospital_name": "Glass Fields Synthetic Hospital",
        "/currency_code": "Currency INR",
        "/invoice_number": f"Invoice {bill['id']}",
    }
    if "discharge" in bill:
        fields["/discharge_date"] = f"Discharged {bill['discharge']}"
    total = sum(row[2] for row in bill["lines"])
    fields["/reported_gross_minor"] = f"Gross {amount(total)}"
    for index, (code, description, rupees) in enumerate(bill["lines"]):
        fields[f"/line_items/{index}/reported_amount_minor"] = (
            f"{code} {description} {amount(rupees)}"
        )
    text = "\n".join(fields.values())
    path = write_source(root, f"{case['key']}-{bill['id']}.txt", text)
    imported = services.documents.import_claim(
        claim.id,
        path,
        DocumentInput(display_name=path.stem, document_type="HOSPITAL_BILL"),
    )
    paragraphs = [
        list(fields.values())[i : i + 100] for i in range(0, len(fields), 100)
    ]
    extraction = raw(app, imported.revision.id, paragraphs)
    with app.database.session() as session:
        anchors = {
            text: EvidenceAnchor(unit_id=row.unit_id, segment_id=row.id)
            for row in session.scalars(
                select(ExtractedSegment).where(
                    ExtractedSegment.extraction_id == extraction
                )
            )
            for text in row.text.splitlines()
        }
    facts = HospitalBill(
        patient_name=fields["/patient_name"],
        hospital_name=fields["/hospital_name"],
        invoice_number=bill["id"],
        currency_code="INR",
        discharge_date=bill.get("discharge"),
        reported_gross_minor=minor(total),
        line_item_coverage="COMPLETE",
        line_sum_basis="REPORTED_GROSS",
        line_items=tuple(
            BillLine(
                line_id=key,
                original_description=description,
                reported_amount_minor=minor(rupees),
            )
            for key, description, rupees in bill["lines"]
        ),
    )
    services.extractions.submit_structured(
        extraction,
        StructuredSubmission(
            facts=facts,
            evidence=tuple(
                EvidenceInput(field_path=field, quote=value, anchor=anchors[value])
                for field, value in fields.items()
            ),
        ),
    )
    services.extractions.finalize(extraction)
    return imported.revision.id


def wording(
    app, root, key, version, text, *, chunks=1, role=DocumentType.POLICY_WORDING
):
    services = app.services
    # The uniquely printed labels create independently searchable native blocks.
    paragraphs = [text] + [
        f"{1 + i // 90}.{1 + i % 90} Administrative directory {key} entry {i}. "
        f"Requests related to print batches are directed to archive tray {i % 17}."
        for i in range(1, chunks)
    ]
    path = write_source(root, f"{key}.txt", "\n".join(paragraphs))
    imported = services.documents.import_policy(
        version,
        path,
        DocumentInput(display_name=key, document_type=role),
    )
    revision = imported.revision.id
    groups = [paragraphs[i : i + 100] for i in range(0, len(paragraphs), 100)]
    extraction = raw(app, revision, groups)
    services.extractions.finalize(extraction)
    generation = services.policy_intelligence.start(
        extraction,
        StartGeneration(operation_key="acceptance-chunks", origin="LOCAL"),
    )
    ready = services.policy_intelligence.run_local(generation.id)
    services.policy_retrieval.build_index(ready.id)
    return ManifestSelection(
        revision_id=revision, generation_id=ready.id
    ), ready.chunk_count


def scope(services, version, *pins):
    services.policies.publish(version)
    sealed = services.policy_retrieval.seal_manifest(
        SealManifest(policy_version_id=version, selections=pins),
    )
    return {
        "kind": "published_policy",
        "policy_version_id": str(version),
        "manifest_id": str(sealed.id),
    }


def attest_history(services, pool_id, cutoff):
    review = services.coverage.review_history(pool_id, cutoff)
    services.coverage.attest_history(
        pool_id,
        HistoryAttestationInput(
            operation_id=uuid4(),
            currency_code=review.currency_code,
            cutoff=review.cutoff,
            review_digest=review.review_digest,
            basis="Synthetic acceptance fixture history reviewed.",
            confirmed=True,
        ),
    )


def setup_managed(app, directory: Path, case, *, chunks=1):
    s = app.services
    directory.mkdir(parents=True, exist_ok=True)
    person = s.people.create(PersonInput(full_name=f"Member {case['key']}"))
    transition = case.get("transition")
    first = s.policies.register(
        PolicyInput(
            display_name=f"Glass Fern {case['key']}",
            insurer_name="Glass Fern Synthetic Mutual",
            policyholder_id=person.id,
            period=PeriodInput(
                start_date="2026-01-01",
                currency_code="INR",
                end_date_exclusive=BOUNDARY
                if transition == "renewal"
                else "2027-01-01",
            ),
        )
    )
    owner = person.id if case.get("individual") else None
    pool = s.coverage.create_pool(
        first.period.id, "Synthetic inpatient fund", person_id=owner
    )
    ent = Money(500_000, "INR")
    s.policies.set_entitlement(first.version.id, pool.id, ent)
    s.policies.set_member(
        first.version.id, MemberInput(person_id=person.id, coverage_pool_id=pool.id)
    )
    history_day = date(2026, 7, 7) if transition == "renewal" else date(2026, 12, 31)
    history = case.get("history", "COMPLETE")
    if history != "COMPLETE":
        s.coverage.set_history(pool.id, history, as_of=history_day)
    claim = s.claims.create(
        ClaimInput(
            person_id=person.id,
            admission_date=ADMISSION,
            discharge_date=DISCHARGE,
        )
    )
    s.claims.associate(claim.id, first.period.id)
    revisions = [
        prepare_bill(app, directory, case, claim, bill, case["key"])
        for bill in case["bills"]
    ]
    balance = case.get("balance", 5000)
    pin, indexed = wording(
        app,
        directory,
        f"{case['key']}-base",
        first.version.id,
        f"9.71 Hospitalization coverage. {case['clause']} "
        f"Recorded ledger cutoff {DISCHARGE}.",
        chunks=chunks,
    )
    pins = [pin]
    if case.get("gap"):
        path = write_source(
            directory,
            f"{case['key']}-placeholder.txt",
            "Register of unavailable incorporated sources",
        )
        placeholder = s.documents.import_policy(
            first.version.id,
            path,
            DocumentInput(display_name="Rider placeholder", document_type="OTHER"),
        )
        pins.append(
            ManifestSelection(
                revision_id=placeholder.revision.id,
                gap="NO_READY_EXTRACTION",
            )
        )
    scopes = [scope(s, first.version.id, *pins)]
    if balance != 5000:
        s.coverage.record(
            pool.id,
            MovementInput(
                transaction_type="UTILIZATION",
                amount_minor=minor(balance - 5000),
                effective_date=date(2026, 7, 7)
                if case.get("same_claim")
                else date(2026, 7, 2),
                source_type="USER_REPORTED",
                source_revision_id=revisions[0] if case.get("same_claim") else None,
            ),
        )
    if history == "COMPLETE":
        attest_history(s, pool.id, history_day)
    documents = len(revisions) + len(pins)
    if transition:
        if transition == "endorsement":
            version = s.policies.create_version(
                first.period.id,
                first.version.id,
                PolicyVersionType.ENDORSEMENT,
                BOUNDARY,
            ).id
            next_pins = [pin]
            role = DocumentType.ENDORSEMENT
            text = (
                "9.72 Hospitalization coverage. Effective on July 8, admission-date "
                "terms continue to govern an admitted stay. A later post-boundary "
                "admission uses INR 775; ledger accounting uses the discharge date."
            )
        else:
            renewal = s.policies.renew(
                first.policy.id,
                PeriodInput(
                    start_date=BOUNDARY,
                    end_date_exclusive="2027-01-01",
                    currency_code="INR",
                ),
            )
            version = renewal.version.id
            new_pool = s.coverage.create_pool(renewal.period.id, "Second renewal fund")
            s.policies.set_entitlement(version, new_pool.id, ent)
            s.policies.set_member(
                version, MemberInput(person_id=person.id, coverage_pool_id=new_pool.id)
            )
            attest_history(s, new_pool.id, date(2026, 12, 31))
            next_pins = []
            role = DocumentType.POLICY_WORDING
            text = (
                "9.72 Hospitalization coverage. Benefits after renewal use a "
                "separate fund "
                "and must be allocated by daily service record."
            )
        next_pin, count = wording(
            app,
            directory,
            f"{case['key']}-successor",
            version,
            text,
            chunks=chunks,
            role=role,
        )
        scopes.append(scope(s, version, *next_pins, next_pin))
        indexed += count
        documents += 1
    return Prepared(claim.id, tuple(scopes), indexed, documents)

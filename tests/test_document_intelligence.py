from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import DocumentType
from claimiq.domain.money import MAX_MINOR_AMOUNT, Money
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit, StartExtraction
from claimiq.extraction.structured import (
    BillLine,
    DischargeSummary,
    EvidenceAnchor,
    EvidenceInput,
    HospitalBill,
    LineCoverage,
    PolicySchedule,
    StructuredSubmission,
    TableCell,
    UnresolvedFact,
)
from claimiq.extraction.types import (
    ClassificationState,
    ContentMode,
    ExtractionState,
    Method,
    Origin,
    UnitState,
    Verification,
)
from claimiq.extraction.validation import matching_number
from claimiq.models import (
    DocumentExtraction,
    ExtractedPage,
    ExtractedSegment,
    ExtractionEvidence,
    StructuredExtraction,
)
from claimiq.services import extraction
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    ClaimInput,
    DocumentInput,
    Page,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from docx import Document
from PIL import Image
from pydantic import ValidationError
from reportlab.pdfgen import canvas
from sqlalchemy.exc import IntegrityError


@pytest.fixture
def settings(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "workspace",
        tesseract_cmd=str(tmp_path / "synthetic-unavailable-tesseract.exe"),
    )
    MigrationManager(settings).upgrade_to_head()
    return settings


@pytest.fixture
def app(settings):
    with create_application(settings) as app:
        yield app


def source_text(tmp_path, name="source.txt", text="Synthetic source"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def claim_document(app, source, document_type=DocumentType.OTHER):
    service = app.services
    person = service.people.create(PersonInput(full_name="Synthetic patient"))
    claim = service.claims.create(ClaimInput(person_id=person.id))
    return service.documents.import_claim(
        claim.id,
        source,
        DocumentInput(display_name="Synthetic", document_type=document_type),
    )


def policy_document(app, source, document_type=DocumentType.POLICY_WORDING):
    service = app.services
    person = service.people.create(PersonInput(full_name="Synthetic holder"))
    policy = service.policies.register(
        PolicyInput(
            display_name="Synthetic policy",
            insurer_name="Synthetic insurer",
            policyholder_id=person.id,
            period=PeriodInput(
                start_date="2026-01-01",
                end_date_exclusive="2027-01-01",
                currency_code="INR",
            ),
        )
    )
    return service.documents.import_policy(
        policy.version.id,
        source,
        DocumentInput(display_name="Synthetic", document_type=document_type),
    )


def make_pdf(path, pages=2, *, image=None):
    pdf = canvas.Canvas(str(path))
    for number in range(1, pages + 1):
        if image:
            pdf.drawImage(str(image), 50, 700, width=200, height=150)
        else:
            pdf.drawString(50, 700, f"Synthetic page {number}.")
        pdf.showPage()
    pdf.save()
    return path


def pdf_unit(number, text=None, *, state=UnitState.EXTRACTED):
    return SourceUnit(
        position=number,
        key=f"page:{number}",
        page_number=number,
        state=state,
        segments=(Segment(text=text),) if text else (),
    )


def text_batch(text, *, origin=Origin.HOST):
    return RawBatch(
        origin=origin,
        units=(
            SourceUnit(
                position=1,
                key="document",
                state=UnitState.EXTRACTED,
                segments=(Segment(text=text),),
            ),
        ),
    )


def bill(**changes):
    return HospitalBill(
        **{
            "patient_name": "Synthetic patient",
            "hospital_name": "Synthetic hospital",
            "currency_code": "KWD",
            "reported_gross_minor": 1_000_250,
            **changes,
        }
    )


def anchor(svc, extraction_id, *, segment=0):
    (unit,) = svc.get_content(extraction_id).units
    return EvidenceAnchor(unit_id=unit.id, segment_id=unit.segments[segment].id)


def test_raw_coverage_restart_retry_and_version_history(settings, tmp_path):
    path = make_pdf(tmp_path / "policy.pdf")
    first = RawBatch(units=(pdf_unit(1, "  verbatim\npage  "),), claimed_unit_count=2)
    with create_application(settings) as app:
        imported = policy_document(app, path)
        svc = app.services.extractions
        record = svc.start(imported.revision.id).extraction
        assert svc.start(imported.revision.id).extraction == record
        key = record.id
        assert record.revision_sha256 == imported.revision.sha256
        assert (
            record.document_id == imported.document.id
            and record.raw_schema_version == 1
        )
        assert record.state is ExtractionState.DRAFT
        assert svc.submit_raw(key, first).coverage.unsubmitted_positions == (2,)
        assert svc.finalize(key).extraction.state is ExtractionState.REVIEW_REQUIRED
    with create_application(settings) as app:
        svc = app.services.extractions
        (original_unit,) = svc.get_content(key).units
        assert original_unit.origin is Origin.HOST
        assert original_unit.segments[0].text == "  verbatim\npage  "
        assert (
            svc.submit_raw(key, first).extraction.state
            is ExtractionState.REVIEW_REQUIRED
        )
        with pytest.raises(DomainError) as error:
            svc.submit_raw(
                key, RawBatch(units=(pdf_unit(1, "different"), pdf_unit(2, "new")))
            )
        assert error.value.code == ErrorCode.DOMAIN_CONFLICT
        assert svc.status(key).coverage.submitted_units == 1
        with pytest.raises(DomainError):
            svc.submit_raw(key, RawBatch(units=(pdf_unit(3, "out of range"),)))
        missing = RawBatch(units=(pdf_unit(2, state=UnitState.MISSING),))
        svc.submit_raw(key, missing)
        done = svc.finalize(key)
        assert done.extraction.state is ExtractionState.FINALIZED
        assert (
            done.coverage.all_units_accounted_for
            and not done.coverage.all_units_available
        )
        assert (
            done.coverage.explicitly_missing_units == 1
            and not done.coverage.indexing_ready
        )
        assert svc.finalize(key) == svc.submit_raw(key, missing) == done
        with pytest.raises(DomainError):
            svc.submit_raw(key, RawBatch(units=(pdf_unit(2, "silent override"),)))
        with pytest.raises(DomainError):
            svc.cancel(key)
        next_ = svc.new_version(key, retain_raw=True, exclude_positions=frozenset({2}))
        assert next_.extraction.previous_extraction_id == key
        assert (
            next_.extraction.version == 2
            and next_.coverage.unsubmitted_positions == (2,)
        )
        (retained,) = svc.get_content(next_.extraction.id).units
        assert (
            retained.id != original_unit.id
            and retained.segments[0].text == original_unit.segments[0].text
        )
        svc.submit_raw(
            next_.extraction.id, RawBatch(units=(pdf_unit(2, "replacement"),))
        )
        assert svc.finalize(next_.extraction.id).coverage.indexing_ready
        assert svc.status(key) == done
        assert [
            item.version for item in svc.list(imported.revision.id, page=Page(limit=1))
        ] == [2]
        assert (
            app.services.documents.lookup(imported.revision.id).read_bytes()
            == path.read_bytes()
        )


def test_native_pdf_and_ocr_failure_can_be_reprocessed(app, tmp_path):
    svc = app.services.extractions
    native = policy_document(app, make_pdf(tmp_path / "normal.pdf"))
    key = svc.start(native.revision.id).extraction.id
    result = svc.run_local(key)
    assert result.coverage.independently_known_units == 2
    assert result.coverage.all_units_available
    assert svc.run_local(key) == result
    units = svc.get_content(key).units
    assert [unit.page_number for unit in units] == [1, 2]
    assert {unit.origin for unit in units} == {Origin.LOCAL}
    assert units[0].segments[0].method is Method.NATIVE
    assert svc.finalize(key).coverage.indexing_ready

    image = tmp_path / "scan.png"
    Image.new("RGB", (500, 400), "white").save(image)
    scanned = policy_document(
        app, make_pdf(tmp_path / "scan.pdf", pages=1, image=image)
    )
    key = svc.start(scanned.revision.id).extraction.id
    result = svc.run_local(key)
    (unreadable,) = svc.get_content(key).units
    assert unreadable.state is UnitState.UNREADABLE
    assert any("OCRUnavailableError" in warning for warning in unreadable.warnings)
    assert result.coverage.unreadable_units == 1
    assert svc.finalize(key).coverage.all_units_accounted_for
    next_ = svc.new_version(key).extraction.id
    svc.submit_raw(
        next_,
        RawBatch(units=(pdf_unit(1, "Manually read schedule"),), origin=Origin.MANUAL),
    )
    assert svc.finalize(next_).coverage.indexing_ready
    assert svc.get_content(next_).units[0].origin is Origin.MANUAL


def test_bill_evidence_precision_currencies_zero_and_reconciliation(app, tmp_path):
    svc = app.services.extractions
    imported = claim_document(app, source_text(tmp_path), DocumentType.HOSPITAL_BILL)
    key = svc.start(
        imported.revision.id, StartExtraction(mode=ContentMode.EVIDENCE_ONLY)
    ).extraction.id
    facts = bill(
        line_item_coverage=LineCoverage.COMPLETE,
        line_sum_basis="REPORTED_GROSS",
        reported_paid_minor=0,
        line_items=(
            BillLine(
                line_id="one",
                original_description="Room",
                reported_amount_minor=1_000_251,
            ),
            BillLine(
                line_id="two", original_description="Room", reported_amount_minor=0
            ),
        ),
        unresolved=(
            UnresolvedFact(field_path="/reported_payable_minor", reason="NOT_REPORTED"),
        ),
    )
    batch = RawBatch(
        units=(
            SourceUnit(
                position=1,
                key="document",
                state=UnitState.EXTRACTED,
                segments=(
                    Segment(text="Gross KWD 1,000.250; paid KWD 0.000."),
                    Segment(table=(("Room", "KWD 1,000.251"), ("Room", "KWD 0.000"))),
                ),
            ),
        )
    )
    svc.submit_raw(key, batch)
    first, second = anchor(svc, key), anchor(svc, key, segment=1)
    gross = EvidenceInput(
        field_path="/reported_gross_minor", quote="KWD 1,000.250", anchor=first
    )
    paid = EvidenceInput(
        field_path="/reported_paid_minor", quote="paid KWD 0.000", anchor=first
    )
    line = EvidenceInput(
        field_path="/line_items/0/reported_amount_minor",
        cell=TableCell(row=1, column=2),
        anchor=second,
        user_confirmed=True,
    )
    reported = EvidenceInput(field_path="/patient_name", quote="Synthetic patient")
    submission = StructuredSubmission(
        facts=facts, evidence=(gross, paid, line, reported)
    )

    for wrong in (
        gross.model_copy(update={"quote": "KWD 1,000.25"}),
        gross.model_copy(update={"quote": "KWD -1,000.250"}),
        gross.model_copy(update={"field_path": "/line_items/8/reported_amount_minor"}),
        gross.model_copy(update={"field_path": "/reported_paid_minor"}),
        line.model_copy(update={"cell": TableCell(row=1, column=1)}),
    ):
        with pytest.raises(DomainError):
            svc.submit_structured(
                key, StructuredSubmission(facts=facts, evidence=(wrong,))
            )
    assert svc.get_structured(key) is None
    result = svc.submit_structured(key, submission)
    assert (
        result.facts.reported_paid_minor == 0
        and result.facts.reported_payable_minor is None
    )
    assert result.derived_line_sum_minor == 1_000_251
    assert {issue.code for issue in result.issues} >= {
        "LINE_GROSS_DISCREPANCY",
        "UNRESOLVED_FACT",
    }
    assert [item.verification for item in result.evidence] == [
        Verification.MATCHED_HOST_CONTENT,
        Verification.MATCHED_HOST_CONTENT,
        Verification.MATCHED_HOST_CONTENT,
        Verification.HOST_REPORTED,
    ]
    done = svc.finalize(key)
    assert done.extraction.state is ExtractionState.FINALIZED
    assert not done.coverage.all_units_available and not done.coverage.indexing_ready
    assert done.evidence_counts["USER_CONFIRMED"] == 1
    assert svc.get_structured(key) == svc.submit_structured(key, submission) == result
    with pytest.raises(DomainError):
        svc.submit_structured(
            key, StructuredSubmission(facts=bill(reported_gross_minor=0))
        )
    assert svc.new_version(key, retain_raw=True).structured_status == "MISSING"


def test_discharge_and_schedule_contracts_do_not_mutate_domain(app, tmp_path):
    svc = app.services.extractions
    imported = claim_document(
        app,
        source_text(tmp_path, text="Synthetic hospital"),
        DocumentType.DISCHARGE_SUMMARY,
    )
    key = svc.start(imported.revision.id).extraction.id
    svc.run_local(key)
    with app.database.session() as session:
        domain_tables = (
            "claims",
            "policy_versions",
            "policy_members",
            "coverage_pools",
            "coverage_transactions",
            "claim_settlements",
        )
        before = [
            session.connection().exec_driver_sql(f"SELECT * FROM {name}").all()
            for name in domain_tables
        ]
    incomplete = StructuredSubmission(
        facts=DischargeSummary(patient_name="Synthetic patient")
    )
    svc.submit_structured(key, incomplete)
    assert svc.finalize(key).extraction.state is ExtractionState.REVIEW_REQUIRED
    key = svc.new_version(key, retain_raw=True).extraction.id
    inputs = DischargeSummary(
        patient_name="Synthetic patient",
        hospital_name="Synthetic hospital",
        admission_date="2026-04-01",
        discharge_date="2026-04-01",
        unresolved=(
            UnresolvedFact(field_path="/reported_diagnosis", reason="UNKNOWN"),
        ),
    )
    result = svc.submit_structured(
        key,
        StructuredSubmission(
            facts=inputs,
            evidence=(
                EvidenceInput(
                    anchor=anchor(svc, key),
                    field_path="/hospital_name",
                    quote="Synthetic hospital",
                ),
            ),
        ),
    )
    assert result.evidence[0].verification is Verification.MATCHED_LOCAL_TEXT
    assert svc.finalize(key).extraction.state is ExtractionState.FINALIZED
    with app.database.session() as session:
        assert before == [
            session.connection().exec_driver_sql(f"SELECT * FROM {name}").all()
            for name in domain_tables
        ]

    schedule = policy_document(
        app,
        source_text(tmp_path, "schedule.txt", "Synthetic INR 100"),
        DocumentType.POLICY_SCHEDULE,
    )
    path_id = schedule.revision.id
    with pytest.raises(DomainError):
        svc.start(path_id, StartExtraction(mode=ContentMode.EVIDENCE_ONLY))
    key = svc.start(path_id).extraction.id
    svc.run_local(key)
    schedule_facts = PolicySchedule(
        insurer_name="Synthetic insurer",
        policyholder_name="Synthetic holder",
        policy_number="S-01",
        coverage_start_date="2026-01-01",
        coverage_end_date_exclusive="2027-01-01",
        reported_coverage_end_date="2026-12-31",
        reported_end_date_basis="INCLUSIVE",
        currency_code="INR",
        coverage_type="Synthetic family cover",
        entitlement_type="SHARED",
        reported_sum_insured_minor=10_000,
    )
    svc.submit_structured(
        key,
        StructuredSubmission(
            facts=schedule_facts,
            evidence=(
                EvidenceInput(
                    anchor=anchor(svc, key),
                    field_path="/reported_sum_insured_minor",
                    quote="INR 100",
                ),
            ),
        ),
    )
    assert svc.finalize(key).coverage.indexing_ready
    assert {item.document_type for item in svc.structured_contracts()} == {
        DocumentType.HOSPITAL_BILL,
        DocumentType.DISCHARGE_SUMMARY,
        DocumentType.POLICY_SCHEDULE,
    }


def test_cross_extraction_evidence_and_revision_ownership(app, tmp_path):
    svc = app.services.extractions
    document = claim_document(app, source_text(tmp_path), DocumentType.HOSPITAL_BILL)
    revision = document.revision
    one = svc.start(revision.id).extraction.id
    with pytest.raises(IntegrityError), app.database.transaction() as session:
        session.add(
            DocumentExtraction(
                document_revision_id=revision.id,
                version=1,
                classification="HOSPITAL_BILL",
                mode="FULL",
                layout="DOCUMENT",
                state="DRAFT",
                known_units=1,
                local_warnings=[],
                created_at=revision.created_at,
                updated_at=revision.created_at,
            )
        )
    svc.submit_raw(one, text_batch("KWD 1000.250"))
    two = svc.new_version(one, retain_raw=True).extraction.id
    evidence = EvidenceInput(
        field_path="/reported_gross_minor",
        quote="KWD 1000.250",
        anchor=anchor(svc, one),
    )
    with pytest.raises(DomainError):
        svc.submit_structured(
            two, StructuredSubmission(facts=bill(), evidence=(evidence,))
        )
    owner = svc.submit_structured(two, StructuredSubmission(facts=bill()))
    with pytest.raises(IntegrityError), app.database.transaction() as session:
        session.add(
            ExtractionEvidence(
                extraction_id=two,
                structured_id=owner.id,
                position=1,
                unit_id=evidence.anchor.unit_id,
                segment_id=evidence.anchor.segment_id,
                field_path=evidence.field_path,
                quote=evidence.quote,
                verification=Verification.MATCHED_HOST_CONTENT,
                user_confirmed=False,
            )
        )

    replacement = app.services.documents.replace(
        document.document.id, source_text(tmp_path, "replacement.txt")
    )
    third = svc.start(
        replacement.id, StartExtraction(classification=ClassificationState.UNKNOWN)
    ).extraction
    assert third.version == 1 and third.previous_extraction_id is None
    assert third.declared_type is DocumentType.HOSPITAL_BILL
    assert third.classification is ClassificationState.UNKNOWN
    assert [row.version for row in svc.list(revision.id)] == [2, 1]
    with pytest.raises(DomainError) as error:
        svc.start(uuid4())
    assert error.value.code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    ("text", "quote", "amount", "precision", "matches"),
    [
        ("Total INR -1,000.00", "1,000.00", 100_000, 2, False),
        ("Total INR -1,000.00", "-1,000.00", -100_000, 2, True),
        ("(120.00)", "120.00", 12_000, 2, False),
        ("(120.00)", "(120.00)", -12_000, 2, True),
        ("USD 10.00", "10.00", 1000, 2, False),
        ("INR 1,00,000.00", "INR 1,00,000.00", 10_000_000, 2, True),
        ("INR 100.005", "100.005", 10_000, 2, False),
        ("INR 1 000", "000", 0, 2, False),
        ("INR 00100", "100", 100, 0, False),
        ("INR 1’000", "000", 0, 2, False),
        ("INR 1'000", "1", 100, 2, False),
        ("Total −\u00a0INR\u00a0100.00", "100.00", 10_000, 2, False),
        ("Total INR −\u00a0100.00", "−\u00a0100.00", -10_000, 2, True),
    ],
)
def test_complete_monetary_source_tokens(text, quote, amount, precision, matches):
    assert (
        matching_number(text, quote, Money(amount, "INR"), precision, {"INR", "USD"})
        is matches
    )


def test_host_claimed_extent_is_distinct_from_independent_extent(app, tmp_path):
    path = source_text(tmp_path, "unknown.dat")
    imported = policy_document(app, path)
    svc = app.services.extractions
    key = svc.start(imported.revision.id).extraction.id
    assert svc.run_local(key).local_warnings == ("LOCAL_FORMAT_UNSUPPORTED",)
    snippet = SourceUnit(
        position=1,
        key="opaque-section",
        state=UnitState.EXTRACTED,
        segments=(Segment(text="Synthetic accepted content"),),
    )
    svc.submit_raw(key, RawBatch(claimed_unit_count=1, units=(snippet,)))
    status = svc.finalize(key)
    assert status.extraction.state is ExtractionState.FINALIZED
    assert (
        status.coverage.all_units_accounted_for and status.coverage.all_units_available
    )
    assert status.coverage.host_claimed_units == 1
    assert (
        status.coverage.independently_known_units is None
        and not status.coverage.indexing_ready
    )


def test_blank_and_large_local_files_report_distinct_outcomes(app, tmp_path):
    path = tmp_path / "blank.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.showPage()
    pdf.save()
    imported = policy_document(app, path)
    svc = app.services.extractions
    key = svc.start(imported.revision.id).extraction.id
    assert svc.run_local(key).coverage.blank_units == 1
    assert not svc.finalize(key).coverage.indexing_ready

    path = tmp_path / "large.txt"
    with path.open("wb") as stream:
        stream.truncate(12 * 1024 * 1024 + 1)
    imported = policy_document(app, path)
    key = svc.start(imported.revision.id).extraction.id
    status = svc.run_local(key)
    assert "LOCAL_FILE_LIMIT" in status.local_warnings
    assert status.coverage.unsubmitted_positions == (1,)
    assert not status.coverage.all_units_available


def test_bounds_and_safe_errors(app, tmp_path, caplog):
    svc = app.services.extractions
    document = claim_document(app, source_text(tmp_path), DocumentType.HOSPITAL_BILL)
    key = svc.start(document.revision.id).extraction.id
    with pytest.raises(DomainError):
        svc.get_content(key, page=Page(limit=9))
    too_large = SourceUnit(
        position=1,
        key="document",
        state=UnitState.EXTRACTED,
        segments=tuple(Segment(text="界" * 30_000) for _ in range(2)),
    )
    with pytest.raises(DomainError):
        svc.submit_raw(key, RawBatch(units=(too_large,)))
    assert svc.status(key).coverage.submitted_units == 0
    for amount in (1.25, True, MAX_MINOR_AMOUNT + 1, "1000"):
        with pytest.raises(ValidationError):
            bill(reported_gross_minor=amount)
    with pytest.raises(ValidationError):
        DischargeSummary(admission_date=1234)
    with pytest.raises(DomainError) as error:
        svc.submit_structured(
            key,
            StructuredSubmission(
                facts=bill(
                    line_item_coverage="COMPLETE",
                    line_items=(
                        BillLine(
                            line_id="a",
                            original_description="Private sample",
                            reported_amount_minor=MAX_MINOR_AMOUNT,
                        ),
                        BillLine(
                            line_id="b",
                            original_description="Private sample",
                            reported_amount_minor=1,
                        ),
                    ),
                )
            ),
        )
    assert error.value.code is ErrorCode.AMOUNT_OUT_OF_RANGE
    assert "Private sample" not in repr(error.value.to_public_error()) + caplog.text
    assert svc.get_structured(key) is None
    managed = app.services.documents.lookup(document.revision.id)
    managed.write_bytes(b"tampered bytes!")
    with pytest.raises(StorageError) as error:
        svc.submit_raw(key, text_batch("Private sample"))
    assert error.value.code is ErrorCode.MANAGED_FILE_CHANGED
    assert str(managed) not in str(error.value)
    assert svc.cancel(key).extraction.state is ExtractionState.CANCELLED


def test_docx_preserves_table_cells_without_page_numbers(app, tmp_path):
    source = tmp_path / "tables.docx"
    word = Document()
    word.add_paragraph("Synthetic schedule")
    table = word.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "First"
    table.cell(2, 1).text = "  last cell  "
    word.save(source)
    doc = policy_document(app, source)
    svc = app.services.extractions
    key = svc.start(doc.revision.id).extraction.id
    svc.run_local(key)
    (unit,) = svc.get_content(key).units
    assert unit.page_number is None and unit.key == "document"
    assert unit.segments[1].table == (("First", ""), ("", ""), ("", "  last cell  "))


def test_concurrent_ingestion_and_finalize(app, tmp_path):
    revision = policy_document(app, make_pdf(tmp_path / "concurrent.pdf")).revision
    svc = app.services.extractions
    key = svc.start(revision.id).extraction.id
    barrier = Barrier(3)

    def submit(number):
        barrier.wait(timeout=10)
        return svc.submit_raw(key, RawBatch(units=(pdf_unit(number, "Synthetic"),)))

    def finalize():
        barrier.wait(timeout=10)
        return svc.finalize(key)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(submit, number) for number in (1, 2)]
        finalizer = pool.submit(finalize)
        assert all(
            future.result(timeout=15).coverage.submitted_units for future in futures
        )
        assert finalizer.result(timeout=15).extraction.state in {
            ExtractionState.REVIEW_REQUIRED,
            ExtractionState.FINALIZED,
        }
    assert svc.finalize(key).coverage.indexing_ready


def test_cancellation_can_commit_during_local_processing(app, tmp_path, monkeypatch):
    doc = policy_document(app, source_text(tmp_path))
    svc = app.services.extractions
    key = svc.start(doc.revision.id).extraction.id
    running, resume = Event(), Event()
    real = extraction.read_local

    def delayed(storage, revision, path, *, probe):
        running.set()
        assert resume.wait(10)
        return real(storage, revision, path, probe=probe)

    monkeypatch.setattr(extraction, "read_local", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(svc.run_local, key)
        try:
            assert running.wait(10)
            assert svc.cancel(key).extraction.state is ExtractionState.CANCELLED
        finally:
            resume.set()
        with pytest.raises(DomainError) as error:
            future.result(timeout=20)
        assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    assert svc.get_content(key).units == ()


def test_receipt_ids_remain_stable_with_mixed_retries_and_targeted_reads(app, tmp_path):
    doc = policy_document(app, make_pdf(tmp_path / "receipt.pdf"))
    svc = app.services.extractions
    key = svc.start(doc.revision.id).extraction.id
    one, two = pdf_unit(1, "One"), pdf_unit(2, "Two")
    first = svc.submit_raw_with_receipt(key, RawBatch(units=(one,)))
    second = svc.submit_raw_with_receipt(key, RawBatch(units=(two, one)))
    assert [item.position for item in second.submitted] == [2, 1]
    assert first.submitted[0] == second.submitted[1]
    paged = svc.get_content(key, page=Page(limit=1))
    assert paged.next_offset == 1
    exact = svc.get_content(key, position=2, segment_position=1)
    assert exact.next_offset is None
    assert exact.units[0].segments[0].id == second.submitted[0].segment_ids[0]
    assert svc.get_anchors(key, position=2).units == second.submitted[:1]
    assert svc.get_content(key, position=2, segment_position=2).units == ()
    assert [item.id for item in svc.list(unfinished_only=True)] == [key]
    assert svc.finalize(key).coverage.indexing_ready
    assert svc.list(unfinished_only=True) == []


def test_structured_receipt_matches_legacy_result_without_returning_payload(
    app, tmp_path
):
    doc = claim_document(app, source_text(tmp_path), DocumentType.HOSPITAL_BILL)
    svc = app.services.extractions
    key = svc.start(
        doc.revision.id, StartExtraction(mode=ContentMode.EVIDENCE_ONLY)
    ).extraction.id
    data = StructuredSubmission(facts=bill())
    receipt = svc.submit_structured_with_receipt(key, data)
    assert svc.submit_structured(key, data).id == receipt.id
    assert svc.status(key) == receipt.status
    assert "facts" not in receipt.model_dump()
    assert "evidence" not in receipt.model_dump()


@pytest.mark.parametrize(
    "damage",
    [
        "facts",
        "quote",
        "confirmation",
        "verification",
        "source",
        "position",
        "size",
        "issues",
        "derived",
    ],
)
def test_structured_reads_and_retries_reject_changed_evidence(app, tmp_path, damage):
    doc = claim_document(app, source_text(tmp_path), DocumentType.HOSPITAL_BILL)
    svc = app.services.extractions
    key = svc.start(
        doc.revision.id, StartExtraction(mode=ContentMode.EVIDENCE_ONLY)
    ).extraction.id
    svc.submit_raw(key, text_batch("Gross KWD 1,000.250."))
    location = anchor(svc, key)
    data = StructuredSubmission(
        facts=bill(),
        evidence=(
            EvidenceInput(
                field_path="/reported_gross_minor",
                quote="KWD 1,000.250",
                anchor=location,
            ),
        ),
    )
    result = svc.submit_structured(key, data)
    assert svc.finalize(key).extraction.state is ExtractionState.FINALIZED
    assert svc.get_structured(key) == result
    assert svc.submit_structured_with_receipt(key, data).id == result.id
    with app.database.transaction() as session:
        row = session.get(StructuredExtraction, result.id)
        cite = session.get(ExtractionEvidence, result.evidence[0].id)
        if damage == "facts":
            row.payload = row.payload | {"reported_gross_minor": 1}
        elif damage == "quote":
            cite.quote = "KWD 1"
        elif damage == "confirmation":
            cite.user_confirmed = True
        elif damage == "verification":
            cite.verification = Verification.MATCHED_LOCAL_TEXT
        elif damage == "source":
            session.get(ExtractedSegment, location.segment_id).text = "Changed"
        elif damage == "size":
            session.get(ExtractedPage, location.unit_id).payload_bytes += 1
        elif damage == "issues":
            row.issues = []
        elif damage == "derived":
            row.derived_line_sum_minor = 100
        else:
            cite.position = 2
    with pytest.raises(DomainError) as read_error:
        svc.get_structured(key)
    assert read_error.value.code == ErrorCode.DOMAIN_CONFLICT
    with pytest.raises(DomainError) as retry_error:
        svc.submit_structured_with_receipt(key, data)
    assert retry_error.value.code == ErrorCode.DOMAIN_CONFLICT


@pytest.mark.parametrize("damage", ["text", "origin", "size", "order", "missing"])
def test_raw_reads_retries_and_retained_versions_verify_source_units(
    app, tmp_path, damage
):
    doc = policy_document(app, source_text(tmp_path))
    svc = app.services.extractions
    key = svc.start(doc.revision.id).extraction.id
    batch = text_batch("Synthetic wording.")
    receipt = svc.submit_raw_with_receipt(key, batch)
    assert svc.finalize(key).coverage.indexing_ready
    (unit,) = receipt.submitted
    assert svc.submit_raw_with_receipt(key, batch).submitted == receipt.submitted
    assert svc.get_content(key, position=1, segment_position=1).units
    with app.database.transaction() as session:
        page = session.get(ExtractedPage, unit.unit_id)
        segment = session.get(ExtractedSegment, unit.segment_ids[0])
        if damage == "text":
            segment.text = "Changed wording."
        elif damage == "origin":
            page.origin = Origin.MANUAL
        elif damage == "size":
            page.payload_bytes += 1
        elif damage == "order":
            segment.position = 2
        else:
            session.delete(segment)
    operations = (
        lambda: svc.get_content(key),
        lambda: svc.get_content(key, position=1, segment_position=1),
        lambda: svc.submit_raw_with_receipt(key, batch),
        lambda: svc.finalize(key),
        lambda: svc.new_version(key, retain_raw=True),
    )
    for operation in operations:
        with pytest.raises(DomainError) as error:
            operation()
        assert error.value.code == ErrorCode.DOMAIN_CONFLICT
    assert len(svc.list(doc.revision.id)) == 1
    # Reprocessing without copying damaged raw units remains possible.
    successor = svc.new_version(key)
    assert successor.extraction.previous_extraction_id == key
    assert svc.get_content(successor.extraction.id).units == ()


def test_start_retry_reuses_coverage_without_running_parser(app, tmp_path, monkeypatch):
    imported = policy_document(app, make_pdf(tmp_path / "start.pdf", pages=2))
    svc = app.services.extractions
    first = svc.start(imported.revision.id)

    def unexpected(*_args, **_kwargs):
        pytest.fail("Synchronous parser was called again for an accepted start")

    monkeypatch.setattr(extraction, "read_local", unexpected)
    assert svc.start(imported.revision.id) == first
    app.services.documents.lookup(imported.revision.id).write_bytes(b"different bytes")
    with pytest.raises(StorageError):
        svc.start(imported.revision.id)

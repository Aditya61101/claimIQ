from datetime import date
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import (
    CoverageHistoryStatus,
    CoverageTransactionType,
    DocumentType,
    PolicyVersionType,
)
from claimiq.domain.money import Money
from claimiq.evaluation.contracts import MoneyValue
from claimiq.evaluation.reimbursement.applicability import (
    AccountingSelection,
    accounting,
    calendar_version,
    elected_scopes,
)
from claimiq.evaluation.reimbursement.assessment import (
    ClarificationQuestion,
    ClarifyResponse,
    TaskRequest,
    assess_policy,
    clarification_effect,
    invalidated_artifacts,
    validate_response,
)
from claimiq.evaluation.reimbursement.contracts import (
    Adjustment,
    ChargeObservation,
    ExtractionPin,
    FactObservation,
    InvoiceObservation,
    InvoiceTotals,
    ManagedInput,
    QuickInput,
    ReimbursementInputsV1,
    Relationship,
    TextLocation,
    UserEvidence,
    checksum,
)
from claimiq.evaluation.reimbursement.diagnostics import RuleViolation
from claimiq.evaluation.reimbursement.facts import reconcile_claim
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit, StartExtraction
from claimiq.extraction.structured import (
    BillLine,
    EvidenceAnchor,
    EvidenceInput,
    HospitalBill,
    StructuredSubmission,
    UnresolvedFact,
)
from claimiq.extraction.types import UnitState
from claimiq.models import EvaluationRun, ExtractedPage
from claimiq.policy_intelligence.contracts import StartGeneration
from claimiq.policy_intelligence.retrieval_contracts import (
    LexicalQuery,
    ManifestSelection,
    PublishedScope,
    SealManifest,
    SearchQueries,
)
from claimiq.policy_intelligence.retrieval_types import GapReason
from claimiq.policy_intelligence.types import ChunkOrigin
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    ClaimFacts,
    ClaimInput,
    DocumentInput,
    HistoryAttestationInput,
    MemberInput,
    MovementInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from sqlalchemy import func, select

E = ("bill-source",)
PATIENT = "patient-1"
HOSPITAL = "facility-1"


def money(minor):
    return MoneyValue(amount_minor=minor, currency_code="INR")


def invoice(key, gross=10_000, **options):
    return InvoiceObservation(
        id=key,
        source_id=options.pop("source_id", key),
        currency_code="INR",
        evidence=E,
        invoice_number=options.pop("invoice_number", key),
        patient_key=PATIENT,
        issuer=HOSPITAL,
        totals=options.pop("totals", InvoiceTotals(gross=gross)),
        **options,
    )


def line(id_, invoice_id, minor, **options):
    return ChargeObservation(
        id=id_,
        line_id=options.pop("line_id", id_),
        invoice_id=invoice_id,
        description="Same service",
        amount=money(minor),
        evidence=E,
        **options,
    )


def link(kind, source, target):
    return Relationship(kind=kind, source=source, target=target, evidence=E)


def inputs(*, invoices=(), charges=(), facts=(), relationships=(), adjustments=()):
    return ReimbursementInputsV1(
        mode="QUICK",
        currency_code="INR",
        precision=2,
        declared=money(10_000),
        evidence=(
            UserEvidence(id=E[0], source_id="bill", role="EXPENSE", text="INR 100.00"),
            UserEvidence(
                id="wording",
                source_id="policy",
                role="POLICY",
                text="Cap INR 100.00. Co-pay 12.5%. A rider may apply.",
            ),
        ),
        invoices=invoices,
        charges=charges,
        facts=facts,
        relationships=relationships,
        adjustments=adjustments,
    )


def fact(key, field, value, issuer=None):
    return FactObservation(
        id=key, field=field, value=value, issuer=issuer, evidence=E, authority="USER"
    )


def test_claim_declaration_is_not_expense():
    result = reconcile_claim(inputs())
    assert result.submitted == money(10_000)
    assert not result.expenses and result.reconciled_total is None


@pytest.mark.parametrize(
    ("coverage", "basis", "amounts", "expected"),
    [
        ("COMPLETE", "GROSS", (5_000, 5_000), [5_000, 5_000]),
        ("PARTIAL", "GROSS", (4_000,), [4_000, 6_000]),
        ("PARTIAL", "UNKNOWN", (4_000,), []),
        ("COMPLETE", "GROSS", (3_000,), []),
    ],
)
def test_bill_itemization(coverage, basis, amounts, expected):
    root = invoice("summary")
    detail = invoice(
        "detail", kind="ITEMIZATION", line_coverage=coverage, line_basis=basis
    )
    result = reconcile_claim(
        inputs(
            invoices=(root, detail),
            charges=tuple(
                line(f"item{i}", detail.id, value) for i, value in enumerate(amounts)
            ),
            relationships=(link("ITEMIZES", detail.id, root.id),),
        )
    )
    assert sorted(item.net.amount_minor for item in result.expenses) == expected
    if expected:
        assert result.reconciled_total == money(10_000)
        assert any(item.kind == "DERIVED" for item in result.evidence)
    else:
        assert result.reconciled_total is None


def test_repeat_and_same_price_distinct_line_ids():
    root = invoice("bill", line_coverage="COMPLETE", line_basis="GROSS")
    lines = (
        line("a", "bill", 5_000, line_id="source1"),
        line("repeat", "bill", 5_000, line_id="source1"),
        line("b", "bill", 5_000, line_id="source2"),
    )
    original = inputs(invoices=(root,), charges=lines)
    result = reconcile_claim(original)
    assert result.reconciled_total == money(10_000)
    assert len(result.expenses) == 2
    assert result == reconcile_claim(
        ReimbursementInputsV1.model_validate_json(original.model_dump_json())
    )
    with pytest.raises(ValueError, match="exact duplicate"):
        reconcile_claim(original, relationships=(link("DISTINCT", "repeat", "a"),))


def test_byte_identical_invoices_and_possible_duplicates():
    def result(digests):
        a, b = tuple(
            invoice(
                name,
                invoice_number="invoice-no",
                content_digest=hash_,
                line_coverage="COMPLETE",
                line_basis="GROSS",
            )
            for name, hash_ in zip(("a", "b"), digests, strict=True)
        )
        return reconcile_claim(
            inputs(
                invoices=(a, b),
                charges=(
                    line("la", "a", 10_000, line_id="L1"),
                    line("lb", "b", 10_000, line_id="L1"),
                ),
            )
        )

    identical = result(("1" * 64, "1" * 64))
    assert identical.reconciled_total == money(10_000) and len(identical.expenses) == 1
    ambiguous = result(("1" * 64, "2" * 64))
    assert ambiguous.reconciled_total is None and not ambiguous.expenses
    assert any(item.code == "POSSIBLE_DUPLICATE" for item in ambiguous.issues)


def test_multiple_invoices_replacement_and_receipt():
    root = invoice("a", aggregate_basis="GROSS")
    replacement = invoice("b", gross=12_000, aggregate_basis="GROSS")
    receipt = invoice("receipt", 0, kind="RECEIPT", totals=InvoiceTotals(paid=10_000))
    unrelated = invoice("c", gross=4_000, aggregate_basis="GROSS")
    frozen = inputs(
        invoices=(root, replacement, receipt, unrelated),
        relationships=(
            link("SUPERSEDES", "b", "a"),
            link("PAYS", "receipt", "b"),
        ),
    )
    result = reconcile_claim(frozen)
    assert result.reconciled_total == money(16_000)
    assert len(result.expenses) == 2
    with pytest.raises(ValueError, match="Cyclic"):
        reconcile_claim(frozen, relationships=(link("SUPERSEDES", "a", "b"),))


def test_partial_replacement_keeps_unaffected_line():
    # The new itemization identifies exactly the corrected service and final control.
    old = invoice("old", gross=12_000, line_basis="GROSS", line_coverage="COMPLETE")
    revised = invoice(
        "correction", gross=12_000, kind="ITEMIZATION", line_basis="GROSS"
    )
    result = reconcile_claim(
        inputs(
            invoices=(old, revised),
            charges=(
                line("old-a", "old", 5_000),
                line("old-b", "old", 7_000),
                line("new-a", "correction", 5_000),
            ),
            relationships=(
                link("ITEMIZES", "correction", "old"),
                link("SUPERSEDES", "new-a", "old-a"),
            ),
        )
    )
    assert result.reconciled_total == money(12_000)
    assert {charge for item in result.expenses for charge in item.charge_ids} == {
        "new-a",
        "old-b",
    }


def test_net_discount_and_duplicate_adjustment():
    root = invoice(
        "a",
        totals=InvoiceTotals(gross=10_000, net=9_000),
        line_basis="NET",
        line_coverage="COMPLETE",
    )
    discount = Adjustment(
        id="adjustment",
        invoice_id=root.id,
        event_key="discount-1",
        amount=money(-1000),
        kind="DISCOUNT",
        basis="INCLUDED_IN_LINE_NET",
        evidence=E,
    )
    deposit = Adjustment(
        id="deposit",
        invoice_id=root.id,
        event_key="deposit-1",
        amount=money(2000),
        kind="DEPOSIT",
        basis="PAYMENT",
        evidence=E,
    )
    result = reconcile_claim(
        inputs(
            invoices=(root,),
            charges=(line("L", "a", 9000),),
            adjustments=(
                discount,
                discount.model_copy(update={"id": "repeat"}),
                deposit,
            ),
        )
    )
    assert result.reconciled_total == result.expenses[0].net == money(9000)


def test_credit_note_and_unknown_invoice_allocation():
    bill = invoice("a", aggregate_basis="GROSS")
    credit = invoice("credit", kind="CREDIT_NOTE")
    event = Adjustment(
        id="price-credit",
        invoice_id=credit.id,
        event_key="CN1",
        kind="CREDIT",
        amount=money(-1000),
        basis="GROSS_TO_NET",
        evidence=E,
    )
    result = reconcile_claim(
        inputs(
            invoices=(bill, credit),
            adjustments=(event,),
            relationships=(link("ADJUSTS", credit.id, bill.id),),
        )
    )
    assert result.reconciled_total == money(9000)
    assert result.expenses[0].adjustments == (event.id,)


def test_conflicting_identity_and_dates_withhold_episode():
    obs = (
        fact("a", "ADMISSION", "2026-07-01"),
        fact("b", "ADMISSION", "2026-07-02"),
        fact("c", "DISCHARGE", "2026-07-03"),
        fact("d", "DISCHARGE", "2026-07-04"),
        fact("id1", "PATIENT_ID", "one", HOSPITAL),
        fact("id2", "PATIENT_ID", "two", HOSPITAL),
        fact("h1", "HOSPITAL_ID", "XX", "registry"),
        fact("h2", "HOSPITAL_ID", "YY", "registry"),
    )
    result = reconcile_claim(
        inputs(invoices=(invoice("bill", aggregate_basis="GROSS"),), facts=obs)
    )
    assert all(
        item.state == "CONFLICTED" for item in result.facts if item.subject == "episode"
    )
    assert result.episode.admission is result.episode.discharge is None
    assert result.reconciled_total is None


def test_currency_mismatch_and_amount_conflict():
    root = invoice(
        "a", totals=InvoiceTotals(gross=1000, net=800), aggregate_basis="GROSS"
    )
    assert (
        reconcile_claim(inputs(invoices=(root,))).issues[0].code
        == "CONFLICTING_GROSS_AND_NET"
    )
    with pytest.raises(ValueError, match="currency"):
        inputs(
            invoices=(root,),
            charges=(
                line("L", "a", 1000).model_copy(
                    update={
                        "amount": MoneyValue(amount_minor=1000, currency_code="USD")
                    }
                ),
            ),
        )


def request_for(frozen, claim, task_type, targets, **options):
    return TaskRequest(
        task_id=uuid4(),
        assessment_id=uuid4(),
        task_type=task_type,
        inputs_digest=frozen.digest,
        claim_digest=checksum(claim),
        permitted_targets=targets,
        **options,
    )


def response_for(request, **options):
    return {
        **{
            name: getattr(request, name)
            for name in (
                "task_id",
                "assessment_id",
                "task_type",
                "task_version",
                "inputs_digest",
            )
        },
        "request_digest": checksum(request),
        **options,
    }


def test_reasoning_unknown_unsupported_and_authentic_numeric_claims():
    frozen = inputs(invoices=(invoice("bill", aggregate_basis="GROSS"),))
    claim = reconcile_claim(frozen)
    expense = claim.expenses[0].id
    request = request_for(
        frozen,
        claim,
        "assess_policy",
        ("claim", expense),
        evidence_ids=(E[0], "wording"),
    )
    proposal = {
        "kind": "MONEY_LIMIT",
        "id": "limit",
        "obligation": "clause-1",
        "event": "stay",
        "basis": "CURRENT_ELIGIBLE",
        "targets": [expense],
        "claim_evidence": list(E),
        "policy_evidence": ["wording"],
        "amount": money(10_000).model_dump(),
    }
    response = response_for(
        request,
        proposals=[proposal],
        findings=[
            {
                "id": "unknown",
                "subject": "HOSPITALIZATION",
                "status": "UNKNOWN",
                "targets": ["claim"],
            },
            {
                "id": "conflict",
                "subject": "PRECEDENCE",
                "status": "CONFLICTED",
                "targets": ["claim"],
                "conflicting_evidence": ["wording"],
            },
            {
                "id": "tariff",
                "subject": "RULE_APPLICABILITY",
                "status": "UNSUPPORTED",
                "targets": [expense],
                "conclusion": "Bespoke tariff",
                "evidence": ["wording"],
            },
        ],
    )
    result = assess_policy(frozen, claim, request=request, submitted=response)
    assert len(result.proposals) == 1 and result.interpretation_source == "HOST"
    codes = {item.code for item in result.issues}
    assert {
        "SEMANTIC_UNKNOWN",
        "SEMANTIC_CONFLICTED",
        "SEMANTIC_UNSUPPORTED",
        "RULE_APPLICABILITY_UNRESOLVED",
    } <= codes
    # The token matches. The excerpt leaves scope and exceptions open.
    invalid = {**proposal, "amount": money(1000).model_dump()}
    with pytest.raises(ValueError, match="absent"):
        validate_response(frozen, claim, request, {**response, "proposals": [invalid]})
    with pytest.raises(ValueError, match="exact task"):
        validate_response(frozen, claim, request, {**response, "task_id": uuid4()})
    with pytest.raises(RuleViolation) as exc:
        copay = {key: value for key, value in proposal.items() if key != "amount"}
        copay.update(
            kind="COPAY",
            patient_share={"numerator": 1, "denominator": 8},
            policy_evidence=[E[0]],
        )
        validate_response(frozen, claim, request, {**response, "proposals": [copay]})
    assert exc.value.category == "policy_evidence_required"
    assert exc.value.path == "proposals[0].policy_evidence[0]"
    with pytest.raises(ValueError, match="Rates"):
        copay.update(patient_share={"numerator": 8, "denominator": 1})
        validate_response(frozen, claim, request, {**response, "proposals": [copay]})


def test_clarification_and_dependency_invalidation():
    frozen = inputs(
        facts=(
            fact("a", "ADMISSION", "2026-01-01"),
            fact("b", "ADMISSION", "2026-01-02"),
        )
    )
    claim = reconcile_claim(frozen)
    target = next(item.id for item in claim.facts if item.field == "ADMISSION")
    request = request_for(
        frozen,
        claim,
        "clarify_assessment",
        (target,),
        questions=(
            ClarificationQuestion(
                id="date", target=target, prompt="Which date?", choices=("a", "b")
            ),
            ClarificationQuestion(
                id="scenario",
                target=target,
                prompt="Authorize scenario?",
                scenario_allowed=True,
            ),
        ),
    )
    accepted = validate_response(
        frozen,
        claim,
        request,
        response_for(
            request,
            answers=[
                {"kind": "CANDIDATE", "question_id": "date", "observation_id": "b"},
                {
                    "kind": "SCENARIO",
                    "question_id": "scenario",
                    "condition": "Use supplied policy terms.",
                },
            ],
        ),
    )
    assert isinstance(accepted, ClarifyResponse)
    effect = clarification_effect(claim, request, accepted)
    assert effect.observations[0].evidence == E
    adjusted = reconcile_claim(
        frozen,
        clarifications=effect.observations,
        clarification_evidence=effect.evidence,
    )
    assert adjusted.episode.admission == date(2026, 1, 2)
    assert claim.episode.admission is None
    assert effect.assumptions[0].authority == "AUTHORIZED_SCENARIO"
    assert invalidated_artifacts(
        effect.changed_targets, {"trigger": (target,), "rule": ("trigger",)}
    ) == (
        "rule",
        "trigger",
    )


@pytest.fixture
def app(tmp_path):
    settings = Settings(data_dir=tmp_path / "synthetic-workspace")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        yield app


def _raw(app, revision, text):
    service = app.services.extractions
    opened = service.start(revision, StartExtraction()).extraction.id
    service.submit_raw(
        opened,
        RawBatch(
            units=(
                SourceUnit(
                    position=1,
                    key="document",
                    state=UnitState.EXTRACTED,
                    segments=(Segment(text=text),),
                ),
            )
        ),
    )
    return opened


def _raw_anchor(app, extraction):
    from claimiq.models import ExtractedSegment

    with app.database.session() as session:
        row = session.scalar(
            select(ExtractedSegment).where(ExtractedSegment.extraction_id == extraction)
        )
        return EvidenceAnchor(unit_id=row.unit_id, segment_id=row.id)


def _policy_entities(app, tmp_path, *, complete=False, wording_text=None):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic member"))
    policy = svc.policies.register(
        PolicyInput(
            display_name="Synthetic",
            insurer_name="Synthetic insurer",
            policyholder_id=person.id,
            period=PeriodInput(
                start_date="2026-01-01",
                end_date_exclusive="2027-01-01",
                currency_code="INR",
            ),
        )
    )
    pool = svc.coverage.create_pool(policy.period.id, "Shared synthetic pool")
    svc.policies.set_entitlement(policy.version.id, pool.id, Money(100_000, "INR"))
    svc.policies.set_member(
        policy.version.id, MemberInput(person_id=person.id, coverage_pool_id=pool.id)
    )
    claim = svc.claims.create(
        ClaimInput(
            person_id=person.id,
            admission_date="2026-06-30",
            discharge_date="2026-07-02",
        )
    )
    svc.claims.associate(claim.id, policy.period.id)
    text = (
        "Hospitalization and room rent are covered. Apply the available coverage "
        "recorded at July 1, 2026."
        if complete
        else "Room rent is INR 100.00 per day. Read the rider."
    )
    if wording_text is not None:
        text = wording_text
    path = tmp_path / "wording.txt"
    path.write_text(text)
    wording = svc.documents.import_policy(
        policy.version.id,
        path,
        DocumentInput(
            display_name="Wording",
            document_type=DocumentType.POLICY_WORDING,
        ),
    )
    if not complete:
        rider_path = tmp_path / "rider.txt"
        rider_path.write_text("Synthetic rider placeholder.")
        rider = svc.documents.import_policy(
            policy.version.id,
            rider_path,
            DocumentInput(
                display_name="Rider",
                document_type=DocumentType.OTHER,
            ),
        )
    extraction = _raw(app, wording.revision.id, text)
    svc.extractions.finalize(extraction)
    gen = svc.policy_intelligence.start(
        extraction, StartGeneration(operation_key="phase6", origin=ChunkOrigin.LOCAL)
    )
    built = svc.policy_intelligence.run_local(gen.id)
    svc.policy_retrieval.build_index(built.id)
    svc.policies.publish(policy.version.id)
    pinned = ManifestSelection(revision_id=wording.revision.id, generation_id=built.id)
    gap = (
        None
        if complete
        else ManifestSelection(
            revision_id=rider.revision.id,
            gap=GapReason.NO_READY_EXTRACTION,
        )
    )
    manifest = svc.policy_retrieval.seal_manifest(
        SealManifest(
            policy_version_id=policy.version.id,
            selections=(pinned,) if gap is None else (pinned, gap),
        )
    )
    return person, claim, policy, pool, pinned, gap, manifest


def _bill(app, tmp_path, claim, *, complete=False, unresolved=()):
    svc = app.services
    text = (
        "Synthetic member at Synthetic hospital. Bill currency INR. "
        "Room charge INR 100.00. Gross INR 100.00."
        if complete
        else "Synthetic hospital. Room charge INR 100.00."
    )
    path = tmp_path / "bill.txt"
    path.write_text(text)
    bill = svc.documents.import_claim(
        claim.id,
        path,
        DocumentInput(
            display_name="Bill",
            document_type=DocumentType.HOSPITAL_BILL,
        ),
    )
    extraction = _raw(app, bill.revision.id, text)
    anchor = _raw_anchor(app, extraction)
    evidence = {
        "/line_items/0/reported_amount_minor": (
            "Room charge INR 100.00" if complete else "INR 100.00"
        )
    }
    if complete:
        evidence.update(
            {
                "/patient_name": "Synthetic member",
                "/hospital_name": "Synthetic hospital",
                "/currency_code": "Bill currency INR",
                "/reported_gross_minor": "Gross INR 100.00",
            }
        )
    svc.extractions.submit_structured(
        extraction,
        StructuredSubmission(
            facts=HospitalBill(
                unresolved=unresolved,
                currency_code="INR",
                invoice_number="INV-1",
                hospital_identifier="H1",
                patient_identifier="P1",
                patient_name="Synthetic member",
                hospital_name="Synthetic hospital",
                reported_gross_minor=10_000,
                line_item_coverage="COMPLETE",
                line_sum_basis="REPORTED_GROSS",
                line_items=(
                    BillLine(
                        line_id="room",
                        original_description="Room charge",
                        reported_amount_minor=10_000,
                    ),
                ),
            ),
            evidence=tuple(
                EvidenceInput(field_path=path, quote=quote, anchor=anchor)
                for path, quote in evidence.items()
            ),
        ),
    )
    svc.extractions.finalize(extraction)
    raw = TextLocation(
        revision_id=bill.revision.id,
        extraction_id=extraction,
        unit_id=anchor.unit_id,
        segment_id=anchor.segment_id,
        start=0,
        end=len(text),
    )
    return bill, extraction, raw


def _attest_history(services, pool_id, cutoff):
    review = services.coverage.review_history(pool_id, cutoff)
    return services.coverage.attest_history(
        pool_id,
        HistoryAttestationInput(
            operation_id=uuid4(),
            currency_code=review.currency_code,
            cutoff=review.cutoff,
            review_digest=review.review_digest,
            basis="Synthetic fixture history reviewed through the cutoff.",
            confirmed=True,
        ),
    )


def test_managed_inputs_freeze_attestation_provenance(app, tmp_path):
    svc = app.services
    _, claim, policy, pool, _, _, _ = _policy_entities(app, tmp_path)
    request = ManagedInput(claim_id=claim.id)
    cutoff = date(2026, 12, 31)
    svc.coverage.set_history(pool.id, CoverageHistoryStatus.COMPLETE, as_of=cutoff)
    legacy = svc.reimbursement.assemble_managed(request)
    (legacy_pool,) = legacy.pools
    assert legacy_pool.history_provenance.kind == "LEGACY_UNVERIFIED"
    assert legacy_pool.history_provenance.receipt is None

    historical = legacy.model_dump(mode="json")
    historical["pools"][0].pop("history_provenance")
    restored = ReimbursementInputsV1.model_validate(historical)
    assert restored.model_dump(mode="json") == historical
    selection = AccountingSelection(
        cutoff=date(2026, 7, 1),
        version_id=policy.version.id,
        evidence=("cutoff",),
    )
    legacy_account = accounting(legacy, selection, evidence_ids=("cutoff",))
    assert legacy_account.recorded_balance == money(100_000)
    assert legacy_account.available is None
    codes = {item.code for item in legacy_account.issues}
    assert codes == {"COVERAGE_HISTORY_UNVERIFIED"}
    assert accounting(restored, selection, evidence_ids=("cutoff",)).available == money(
        100_000
    )

    review = svc.coverage.review_history(pool.id, cutoff)
    receipt = svc.coverage.attest_history(
        pool.id,
        HistoryAttestationInput(
            operation_id=uuid4(),
            currency_code=review.currency_code,
            cutoff=review.cutoff,
            review_digest=review.review_digest,
            basis="Synthetic user reviewed prior movements.",
            confirmed=True,
        ),
    )
    frozen = svc.reimbursement.assemble_managed(request)
    (frozen_pool,) = frozen.pools
    assert frozen_pool.history_provenance.kind == "USER_ATTESTED"
    frozen_receipt = frozen_pool.history_provenance.receipt
    assert frozen_receipt.model_dump(mode="json") == receipt.model_dump(mode="json")
    payload = frozen.model_dump(mode="json")
    assert ReimbursementInputsV1.model_validate(payload).digest == frozen.digest
    assert accounting(frozen, selection, evidence_ids=("cutoff",)).available == money(
        100_000
    )
    invalid_payload = frozen.model_dump(mode="json")
    invalid_receipt = invalid_payload["pools"][0]["history_provenance"]["receipt"]
    invalid_receipt["currency_code"] = "JPY"
    with pytest.raises(ValueError, match="receipt does not match"):
        ReimbursementInputsV1.model_validate(invalid_payload)

    svc.coverage.record(
        pool.id,
        MovementInput(
            transaction_type="UTILIZATION",
            effective_date="2026-06-30",
            amount_minor=-1000,
            source_type="USER_REPORTED",
        ),
    )
    updated = svc.reimbursement.assemble_managed(request)
    (updated_pool,) = updated.pools
    assert updated_pool.history_provenance.kind == "UNATTESTED"
    assert updated_pool.history is CoverageHistoryStatus.UNKNOWN
    assert accounting(updated, selection, evidence_ids=("cutoff",)).available is None
    assert frozen.model_dump(mode="json") == payload


@pytest.mark.parametrize(
    "path",
    [
        "/reported_gross_minor",
        "/line_items/0/reported_amount_minor",
        "/line_item_coverage",
        "/invoice_number",
    ],
)
def test_managed_populated_unresolved_bill_is_not_reconciled(app, tmp_path, path):
    svc = app.services
    _, claim, _, _, _, _, _ = _policy_entities(app, tmp_path)
    _bill(
        app,
        tmp_path,
        claim,
        unresolved=(UnresolvedFact(field_path=path, reason="AMBIGUOUS"),),
    )
    frozen = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assert not frozen.invoices and not frozen.charges
    assert any(issue.code == "BILL_FACT_UNRESOLVED" for issue in frozen.issues)
    assert reconcile_claim(frozen).reconciled_total is None


def test_managed_unresolved_identity_is_not_an_observation(app, tmp_path):
    svc = app.services
    _, claim, _, _, _, _, _ = _policy_entities(app, tmp_path)
    _bill(
        app,
        tmp_path,
        claim,
        unresolved=(UnresolvedFact(field_path="/patient_name", reason="AMBIGUOUS"),),
    )
    frozen = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assert not any(item.field == "PATIENT_NAME" for item in frozen.facts)
    assert frozen.documents[0].structured.facts.patient_name == "Synthetic member"


def test_managed_raw_locator_requires_verified_unit(app, tmp_path):
    svc = app.services
    _, claim, _, _, _, _, _ = _policy_entities(app, tmp_path)
    path = tmp_path / "additional.txt"
    text = "Synthetic supporting evidence."
    path.write_text(text)
    document = svc.documents.import_claim(
        claim.id,
        path,
        DocumentInput(display_name="Additional", document_type=DocumentType.OTHER),
    )
    extraction = _raw(app, document.revision.id, text)
    svc.extractions.finalize(extraction)
    anchor = _raw_anchor(app, extraction)
    location = TextLocation(
        revision_id=document.revision.id,
        extraction_id=extraction,
        unit_id=anchor.unit_id,
        segment_id=anchor.segment_id,
        start=0,
        end=len(text),
    )
    request = ManagedInput(claim_id=claim.id, raw_locations=(location,))
    frozen = svc.reimbursement.assemble_managed(request)
    assert any(item.kind == "RAW" and item.text == text for item in frozen.evidence)
    with app.database.transaction() as session:
        session.get(ExtractedPage, anchor.unit_id).payload_bytes += 1
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(request)


def test_real_claim_extraction_manifest_and_replay(app, tmp_path):
    svc = app.services
    person, claim, policy, pool, pinned, gap, manifest = _policy_entities(app, tmp_path)
    bill, extraction, raw = _bill(app, tmp_path, claim)
    _attest_history(svc, pool.id, date(2026, 12, 31))
    frozen = svc.reimbursement.assemble_managed(
        ManagedInput(claim_id=claim.id, raw_locations=(raw,))
    )
    result = reconcile_claim(frozen)
    assert result.reconciled_total == money(10_000) and frozen.claim_status == "DRAFT"
    assert frozen.documents[0].extraction_id == extraction
    evidence = [
        item for item in frozen.evidence if item.kind == "STRUCTURED" and item.anchor
    ]
    assert evidence[0].raw_evidence_id
    (scope,) = elected_scopes(frozen)[0]
    assert scope.manifest_id == manifest.id
    assert {item.code for item in elected_scopes(frozen)[1]} == {
        "POLICY_PIN_GAP",
        "POLICY_INDEX_PARTIAL",
    }
    response = svc.reimbursement.search(
        frozen, SearchQueries(scope=scope, queries=(LexicalQuery(text="room rent"),))
    )
    hit = response.evidence[0]
    catalog = svc.reimbursement.collect_evidence(frozen, (hit,))
    assert catalog[0].record.excerpt == hit.excerpt
    (expense,) = result.expenses
    claim_evidence = frozen.charges[0].evidence[0]
    task = request_for(
        frozen,
        result,
        "assess_policy",
        (expense.id, "coverage"),
        evidence_ids=(catalog[0].id, claim_evidence),
    )
    accepted = svc.reimbursement.assess_policy(
        frozen,
        result,
        request=task,
        records=(hit,),
        submitted=response_for(
            task,
            applicability=[
                {
                    "id": "admission-trigger",
                    "status": "ESTABLISHED",
                    "trigger": "ADMISSION",
                    "day": "2026-06-30",
                    "scope": scope.model_dump(),
                    "targets": [expense.id],
                    "evidence": [catalog[0].id],
                }
            ],
            material=[
                {
                    "id": "required-rider",
                    "targets": [expense.id],
                    "state": "GAP",
                    "required": ["GRANT", "RIDER"],
                    "missing": ["rider"],
                    "evidence": [catalog[0].id],
                }
            ],
        ),
    )
    # The authentic excerpt says nothing about admission as the trigger.
    # Mechanical validation alone does not adjudicate that interpretation.
    assert accepted.interpretation_source == "HOST"
    assert any(issue.code == "CONTRACTUAL_MATERIAL_GAP" for issue in accepted.issues)
    foreign_scope = hit.scope.model_copy(update={"manifest_id": uuid4()})
    with pytest.raises(ValueError, match="elected"):
        svc.reimbursement.collect_evidence(
            frozen, (hit.model_copy(update={"scope": foreign_scope}),)
        )
    with pytest.raises((DomainError, ValueError)):
        svc.reimbursement.collect_evidence(
            frozen, (hit.model_copy(update={"evidence_ref": "tampered"}),)
        )
    with pytest.raises(ValueError, match="replay"):
        fake = hit.excerpt[0].model_copy(update={"text": "different"})
        svc.reimbursement.collect_evidence(
            frozen, (hit.model_copy(update={"excerpt": (fake,)}),)
        )
    cutoff = AccountingSelection(
        cutoff="2026-07-01", version_id=policy.version.id, evidence=(catalog[0].id,)
    )
    observation = accounting(frozen, cutoff, evidence_ids=(catalog[0].id,))
    assert observation.available == money(100_000)
    foreign = svc.claims.create(ClaimInput(person_id=person.id))
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(
            ManagedInput(claim_id=foreign.id, revision_ids=(bill.revision.id,))
        )
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(
            ManagedInput(
                claim_id=claim.id,
                raw_locations=(raw.model_copy(update={"end": raw.end + 1}),),
            )
        )
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(
            ManagedInput(
                claim_id=claim.id,
                extractions=(
                    ExtractionPin(revision_id=bill.revision.id, extraction_id=uuid4()),
                ),
            )
        )
    svc.claims.update(
        claim.id, ClaimFacts(admission_date="2026-05-01", discharge_date="2026-05-02")
    )
    svc.coverage.record(
        pool.id,
        MovementInput(
            transaction_type=CoverageTransactionType.UTILIZATION,
            effective_date="2026-06-01",
            amount_minor=-100_000,
            source_type="USER_REPORTED",
        ),
    )
    reread = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assert reconcile_claim(reread).episode.admission == date(2026, 5, 1)
    invalidated = accounting(reread, cutoff, evidence_ids=(catalog[0].id,))
    assert invalidated.recorded_balance == money(0)
    assert invalidated.available is None
    _attest_history(svc, pool.id, date(2026, 12, 31))
    reread = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assert accounting(reread, cutoff, evidence_ids=(catalog[0].id,)).available == money(
        0
    )
    assert (
        reconcile_claim(frozen) == result
        and accounting(
            frozen,
            cutoff,
            evidence_ids=(catalog[0].id,),
        )
        == observation
    )
    with app.database.session() as session:
        assert session.scalar(select(func.count()).select_from(EvaluationRun)) == 0


def test_policy_transition_and_manifest_selection(app, tmp_path):
    svc = app.services
    _, claim, policy, _, pinned, gap, original = _policy_entities(app, tmp_path)
    endorsement = svc.policies.create_version(
        policy.period.id,
        policy.version.id,
        PolicyVersionType.ENDORSEMENT,
        effective_from=date(2026, 7, 1),
    )
    svc.policies.publish(endorsement.id)
    correction = svc.policies.create_version(
        policy.period.id,
        endorsement.id,
        PolicyVersionType.CORRECTION,
        effective_from=date(2026, 7, 1),
    )
    svc.policies.publish(correction.id)
    other = svc.policy_retrieval.seal_manifest(
        SealManifest(
            policy_version_id=policy.version.id,
            selections=(
                ManifestSelection(
                    revision_id=pinned.revision_id,
                    gap=GapReason.NO_READY_EXTRACTION,
                ),
                gap,
            ),
        )
    )
    frozen = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    result = assess_policy(frozen, reconcile_claim(frozen))
    assert [item.version_id for item in result.calendar] == [
        policy.version.id,
        correction.id,
    ]
    assert not result.applicability and not result.elected_scopes
    assert {
        "CONTRACTUAL_TRIGGER_UNRESOLVED",
        "MANIFEST_SELECTION_REQUIRED",
        "ELIGIBLE_MANIFEST_MISSING",
    } <= {item.code for item in result.issues}
    assert {
        candidate.id
        for period in frozen.periods
        for version in period.versions
        for candidate in version.manifests
    } == {other.id, original.id}
    assert calendar_version(frozen.periods[0], date(2027, 1, 1)) is None
    selected = PublishedScope(
        policy_version_id=policy.version.id, manifest_id=original.id
    )
    assert elected_scopes(frozen, (selected,))[0] == (selected,)
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(
            ManagedInput(
                claim_id=claim.id,
                manifests=(
                    PublishedScope(
                        policy_version_id=correction.id, manifest_id=original.id
                    ),
                ),
            )
        )


def test_quick_registry_service(app):
    data = app.services.reimbursement.assemble_quick(
        QuickInput(
            currency_code="JPY",
            declared=MoneyValue(
                amount_minor=3,
                currency_code="JPY",
            ),
        )
    )
    assert data.precision == 0 and data.claim_id is None


@pytest.mark.parametrize(
    ("history", "cutoff_day", "amount_minor", "available", "issue"),
    [
        ("UNKNOWN", 1, -40_000, None, "COVERAGE_HISTORY_INCOMPLETE"),
        ("PARTIAL", 1, -40_000, None, "COVERAGE_HISTORY_INCOMPLETE"),
        ("COMPLETE", 1, -100_001, None, "NEGATIVE_RECORDED_BALANCE"),
        ("COMPLETE", 1, -100_000, 0, None),
        ("COMPLETE", 3, -40_000, None, "COVERAGE_HISTORY_INCOMPLETE"),
    ],
)
def test_frozen_accounting_matrix(
    app, tmp_path, history, cutoff_day, amount_minor, available, issue
):
    svc = app.services
    _, claim, policy, pool, _, _, _ = _policy_entities(app, tmp_path)
    if history == "PARTIAL":
        svc.coverage.set_history(
            pool.id, CoverageHistoryStatus.PARTIAL, as_of=date(2026, 7, 2)
        )
    svc.coverage.record(
        pool.id,
        MovementInput(
            transaction_type="UTILIZATION",
            amount_minor=amount_minor,
            effective_date="2026-06-30",
            source_type="USER_REPORTED",
        ),
    )
    if history == "COMPLETE":
        _attest_history(svc, pool.id, date(2026, 7, 2))
    frozen = svc.reimbursement.assemble_managed(
        ManagedInput(
            claim_id=claim.id,
            user_evidence=(
                UserEvidence(
                    id="cutoff",
                    source_id="user",
                    role="COVERAGE",
                    text="Accounting date supplied for fixture.",
                ),
            ),
        )
    )
    cutoff = date(2026, 7, cutoff_day)
    result = accounting(
        frozen,
        AccountingSelection(
            cutoff=cutoff,
            version_id=policy.version.id,
            evidence=("cutoff",),
        ),
    )
    existing = svc.coverage.balance(pool.id, policy.version.id, cutoff)
    assert result.recorded_balance.money() == existing.recorded_available
    assert result.available == (money(available) if available is not None else None)
    assert {item.code for item in result.issues} == ({issue} if issue else set())
    assert accounting(frozen).available is None


def test_same_claim_posting_and_reversal_remain_visible(app, tmp_path):
    svc = app.services
    _, claim, policy, pool, _, _, _ = _policy_entities(app, tmp_path)
    bill, _, _ = _bill(app, tmp_path, claim)
    move = svc.coverage.record(
        pool.id,
        MovementInput(
            transaction_type="UTILIZATION",
            amount_minor=-2500,
            effective_date="2026-07-01",
            source_type="INSURER_DOCUMENT",
            source_revision_id=bill.revision.id,
        ),
    )
    reversal = svc.coverage.reverse(
        move.id, effective_date=date(2026, 7, 2), source_type="USER_REPORTED"
    )
    _attest_history(svc, pool.id, date(2026, 7, 2))
    frozen = svc.reimbursement.assemble_managed(
        ManagedInput(
            claim_id=claim.id,
            user_evidence=(
                UserEvidence(
                    id="cutoff",
                    source_id="user",
                    role="COVERAGE",
                    text="July 2 excluding any retrospective add back.",
                ),
            ),
        )
    )
    select = AccountingSelection(
        cutoff="2026-07-02", version_id=policy.version.id, evidence=("cutoff",)
    )
    blocked = accounting(frozen, select)
    assert set(blocked.same_claim_movements) == {move.id, reversal.id}
    assert blocked.recorded_balance == money(100_000) and blocked.available is None
    assert "SAME_CLAIM_POSTING_UNRESOLVED" in {item.code for item in blocked.issues}
    assert accounting(
        frozen,
        select.model_copy(
            update={
                "same_claim_basis": "AS_RECORDED",
            }
        ),
    ).available == money(100_000)


def test_cross_renewal_candidate_and_foreign_scope(app, tmp_path):
    svc = app.services
    _, claim, policy, _, _, _, _ = _policy_entities(app, tmp_path)
    renewal = svc.policies.renew(
        policy.policy.id,
        PeriodInput(
            start_date="2027-01-01",
            end_date_exclusive="2028-01-01",
            currency_code="INR",
        ),
    )
    other = svc.people.create(PersonInput(full_name="Renewal member"))
    pool = svc.coverage.create_pool(renewal.period.id, "Renewal pool")
    svc.policies.set_entitlement(renewal.version.id, pool.id, Money(100_000, "INR"))
    svc.policies.set_member(
        renewal.version.id, MemberInput(person_id=other.id, coverage_pool_id=pool.id)
    )
    svc.policies.publish(renewal.version.id)
    svc.claims.update(
        claim.id, ClaimFacts(admission_date="2026-12-31", discharge_date="2027-01-01")
    )
    frozen = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assessment = assess_policy(frozen, reconcile_claim(frozen))
    assert tuple(item.period_id for item in assessment.calendar) == (
        policy.period.id,
        renewal.period.id,
    )
    assert any(
        item.code == "CROSS_PERIOD_ALLOCATION_UNSUPPORTED" for item in assessment.issues
    )
    assert any(item.code == "MEMBERSHIP_UNRESOLVED" for item in assessment.issues)
    assert any(item.code == "CLAIM_DOCUMENTS_ABSENT" for item in assessment.issues)


def test_explicit_extraction_from_two_finalized_candidates(app, tmp_path):
    svc = app.services
    _, claim, _, _, _, _, _ = _policy_entities(app, tmp_path)
    bill, first, location = _bill(app, tmp_path, claim)
    read = svc.extractions.get_structured(first)
    second = svc.extractions.new_version(first, retain_raw=True).extraction.id
    svc.extractions.submit_structured(second, StructuredSubmission(facts=read.facts))
    svc.extractions.finalize(second)
    candidate = svc.reimbursement.assemble_managed(ManagedInput(claim_id=claim.id))
    assert set(candidate.documents[0].eligible_extractions) == {first, second}
    assert candidate.documents[0].extraction_id is None
    assert reconcile_claim(candidate).reconciled_total is None
    chosen = svc.reimbursement.assemble_managed(
        ManagedInput(
            claim_id=claim.id,
            extractions=(
                ExtractionPin(revision_id=bill.revision.id, extraction_id=first),
            ),
        )
    )
    assert chosen.documents[0].extraction_id == first
    with pytest.raises(DomainError):
        svc.reimbursement.assemble_managed(
            ManagedInput(
                claim_id=claim.id,
                extractions=(
                    ExtractionPin(revision_id=bill.revision.id, extraction_id=second),
                ),
                raw_locations=(location,),
            )
        )


def test_daily_rule_needs_evidenced_service_attribution():
    frozen = inputs(invoices=(invoice("a", aggregate_basis="GROSS"),))
    claim = reconcile_claim(frozen)
    expense = claim.expenses[0].id
    request = request_for(
        frozen, claim, "assess_policy", (expense,), evidence_ids=(E[0], "wording")
    )
    proposal = {
        "kind": "UNIT_LIMIT",
        "id": "room-cap",
        "obligation": "room-limit",
        "event": "stay",
        "unit": "DAY",
        "bucket_date": "2026-01-01",
        "quantity": 1,
        "basis": "CURRENT_ELIGIBLE",
        "targets": [expense],
        "claim_evidence": list(E),
        "policy_evidence": ["wording"],
        "amount": money(10_000).model_dump(),
    }
    with pytest.raises(ValueError, match="per-bucket attribution"):
        validate_response(
            frozen, claim, request, response_for(request, proposals=[proposal])
        )
    proposal.update(
        kind="MONEY_LIMIT", amount={"currency_code": "INR", "amount_minor": 10.01}
    )
    for key in ("unit", "bucket_date", "quantity"):
        proposal.pop(key)
    with pytest.raises(ValueError, match="valid integer"):
        validate_response(
            frozen, claim, request, response_for(request, proposals=[proposal])
        )


@pytest.mark.parametrize(
    ("field", "values", "issuer"),
    [
        ("PATIENT_ID", ("one", "two"), "registry"),
        ("HOSPITAL_ID", ("one", "two"), "registry"),
        ("PATIENT_NAME", ("one", "two"), None),
    ],
)
def test_v3_does_not_exempt_identity_conflicts(field, values, issuer):
    frozen = inputs(
        invoices=(invoice("bill", aggregate_basis="GROSS"),),
        facts=tuple(
            fact(f"f{i}", field, value, issuer) for i, value in enumerate(values)
        ),
    )
    result = reconcile_claim(frozen, calculator_version=3)
    assert result.reconciled_total is None
    assert any(issue.code == "FACT_CONFLICT" for issue in result.issues)


def test_v3_date_conflict_does_not_exempt_unreconciled_bill():
    frozen = inputs(
        invoices=(invoice("bill", line_coverage="COMPLETE", line_basis="GROSS"),),
        charges=(line("line", "bill", 100),),
        facts=(
            fact("a", "ADMISSION", "2026-06-29"),
            fact("b", "ADMISSION", "2026-06-30"),
        ),
    )
    result = reconcile_claim(frozen, calculator_version=3)
    assert result.reconciled_total is None
    assert any(issue.code == "FACT_CONFLICT" for issue in result.issues)

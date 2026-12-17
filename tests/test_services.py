from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from threading import Barrier, Event
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core import database as database_module
from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.exceptions import ErrorCode, IncompatibleSchemaError, StorageError
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import (
    ClaimStatus,
    CoverageHistoryStatus,
    CoverageTransactionType,
    DocumentType,
    PolicyVersionStatus,
    PolicyVersionType,
    SettlementOutcome,
    SourceType,
)
from claimiq.domain.money import (
    MAX_MINOR_AMOUNT,
    MIN_MINOR_AMOUNT,
    CurrencyMismatchError,
    Money,
)
from claimiq.models import (
    ClaimDocument,
    CoverageHistoryAttestation,
    Currency,
    Document,
    DocumentRevision,
    Policy,
)
from claimiq.repositories.document import DocumentRepository
from claimiq.services.common import DomainError, ServiceContext
from claimiq.services.contracts import (
    ClaimFacts,
    ClaimInput,
    DocumentInput,
    HistoryAttestationInput,
    MemberInput,
    MovementInput,
    Page,
    PeriodInput,
    PersonInput,
    PolicyInput,
    SettlementInput,
)
from claimiq.storage.local import DocumentCategory, LocalStorage
from sqlalchemy import event, func, inspect, select

START = date(2026, 1, 1)
MID = date(2026, 6, 1)
ADMISSION = date(2026, 7, 1)
DISCHARGE = date(2026, 7, 2)
END = date(2027, 1, 1)


@pytest.fixture
def app(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    assert MigrationManager(settings).upgrade_to_head().status is SchemaStatus.CURRENT
    with create_application(settings) as application:
        yield application


def published_policy(
    services, code="INR", *, individual=False, entitlement=10_000, publish=True
):
    person = services.people.create(PersonInput(full_name="Synthetic person"))
    registration = services.policies.register(
        PolicyInput(
            display_name=f"Sample {code}",
            insurer_name="Synthetic insurer",
            policy_number=f"{code}-TEST",
            policyholder_id=person.id,
            period=PeriodInput(
                start_date=START, end_date_exclusive=END, currency_code=code
            ),
        )
    )
    pool = services.coverage.create_pool(
        registration.period.id, "Test pool", person_id=person.id if individual else None
    )
    services.policies.set_entitlement(
        registration.version.id,
        pool.id,
        Money(entitlement, code) if entitlement is not None else None,
    )
    services.policies.set_member(
        registration.version.id,
        MemberInput(
            person_id=person.id,
            coverage_pool_id=pool.id,
        ),
    )
    if publish:
        services.policies.publish(registration.version.id)
    return person, registration, pool


def draft_claim(services, person_id, reference="SYNTHETIC", **facts):
    return services.claims.create(
        ClaimInput(
            person_id=person_id,
            claim_reference=reference,
            **facts,
        )
    )


def utilization(amount=-1_500, *, reference=None, settlement_id=None):
    return MovementInput(
        transaction_type=CoverageTransactionType.UTILIZATION,
        effective_date=date(2026, 2, 1),
        source_type=SourceType.USER_REPORTED,
        amount_minor=amount,
        external_reference=reference,
        claim_settlement_id=settlement_id,
    )


def test_simple_service_usage_requires_current_migration(tmp_path):
    settings = Settings(data_dir=tmp_path / "empty")
    with create_application(settings) as app:
        assert inspect(app.database.engine).get_table_names() == []
        with pytest.raises(IncompatibleSchemaError):
            app.services.people.list()
        assert inspect(app.database.engine).get_table_names() == []
    assert MigrationManager(settings).inspect().status is SchemaStatus.UNINITIALIZED


def test_synthetic_full_claim_document_and_policy_history(app, tmp_path):
    svc = app.services
    person, registration, pool = published_policy(svc, publish=False)
    period, initial = registration.period, registration.version
    family_member = svc.people.create(PersonInput(full_name="Synthetic family member"))
    svc.policies.set_member(
        initial.id, MemberInput(person_id=family_member.id, coverage_pool_id=pool.id)
    )
    policy_path = tmp_path / "wording.txt"
    policy_path.write_text("Synthetic initial wording", encoding="utf-8")
    original_wording = svc.documents.import_policy(
        initial.id,
        policy_path,
        DocumentInput(
            display_name="Wording", document_type=DocumentType.POLICY_WORDING
        ),
    )
    svc.policies.publish(initial.id)
    svc.coverage.record(pool.id, utilization(reference="prior-01"))
    endorsement = svc.policies.create_version(
        period.id,
        initial.id,
        PolicyVersionType.ENDORSEMENT,
        MID,
    )
    svc.policies.set_entitlement(endorsement.id, pool.id, Money(15_000, "INR"))
    policy_path.write_text("Synthetic policy wording", encoding="utf-8")
    wording = svc.documents.replace(
        original_wording.document.id, policy_path, policy_version_id=endorsement.id
    )
    assert svc.policies.publish(endorsement.id).status is PolicyVersionStatus.PUBLISHED
    assert svc.policies.resolve(registration.policy.id, START).id == initial.id
    assert svc.policies.resolve(registration.policy.id, ADMISSION).id == endorsement.id
    assert (
        svc.policies.version(initial.id).entitlements[0].base_sum_insured_minor
        == 10_000
    )
    assert (
        svc.policies.version(endorsement.id).documents[0].document_revision_id
        == wording.id
    )
    assert svc.policies.version(initial.id).documents[0].document_revision_id == (
        original_wording.revision.id
    )
    assert svc.documents.lookup(original_wording.revision.id).read_text() == (
        "Synthetic initial wording"
    )
    with pytest.raises(DomainError, match="conflicts"):
        svc.documents.pin_policy_revision(endorsement.id, wording.id)
    with pytest.raises(DomainError, match="conflicts"):
        svc.policies.set_entitlement(endorsement.id, pool.id, Money(1, "INR"))

    claim = draft_claim(
        svc,
        family_member.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
        claimed_amount_minor=1_000,
        claimed_currency_code="JPY",
    )
    svc.claims.associate(claim.id, period.id)
    assert svc.claims.activate(claim.id).status is ClaimStatus.ACTIVE
    assert svc.claims.get(claim.id).claimed_currency_code == "JPY"
    assert svc.claims.list(policy_id=registration.policy.id)[0].id == claim.id

    bill = tmp_path / "bill.txt"
    bill.write_text("Synthetic first bill", encoding="utf-8")
    imported = svc.documents.import_claim(
        claim.id,
        bill,
        DocumentInput(
            display_name="Hospital bill",
            document_type=DocumentType.HOSPITAL_BILL,
        ),
    )
    bill.write_text("Synthetic corrected bill", encoding="utf-8")
    revised = svc.documents.replace(imported.document.id, bill)
    assert revised.supersedes_revision_id == imported.revision.id
    assert (
        svc.documents.lookup(imported.revision.id).read_text() == "Synthetic first bill"
    )
    assert svc.documents.lookup(revised.id).read_text() == "Synthetic corrected bill"
    assert svc.documents.current_claim_revision(imported.document.id).id == revised.id
    assert svc.documents.for_claim(claim.id)[0].id == imported.document.id
    assert svc.documents.for_policy_version(endorsement.id)[0].revision_id == wording.id

    settlement = svc.settlements.record(
        claim.id,
        SettlementInput(
            outcome=SettlementOutcome.PARTIALLY_APPROVED,
            source_type=SourceType.INSURER_DOCUMENT,
            source_revision_id=revised.id,
            settled_amount_minor=500,
            settlement_currency_code="JPY",
        ),
    )
    assert svc.settlements.list(claim.id)[0].id == settlement.id
    assert len(svc.coverage.movements(pool.id)) == 1
    balance = svc.coverage.for_member(endorsement.id, person.id, ADMISSION)
    assert balance.recorded_available == Money(13_500, "INR")
    assert not balance.history_complete_as_of
    assert svc.policies.for_person(person.id)[0].is_policyholder
    assert svc.policies.for_person(person.id)[0].is_insured_member
    assert svc.policies.list(query="inr-test")[0].id == registration.policy.id


@pytest.mark.parametrize(
    ("code", "major", "minor"),
    [
        ("INR", "1.23", 123),
        ("EUR", "1.23", 123),
        ("JPY", "123", 123),
        ("KWD", "0.123", 123),
    ],
)
def test_authoritative_currency_precision(app, code, major, minor):
    result = app.services.currencies.money(Decimal(major), code)
    assert result == Money(minor, code)
    with pytest.raises(CurrencyMismatchError):
        result + Money(1, "GBP")


def test_inactive_currency_and_atomic_registration(app):
    svc = app.services
    with app.database.transaction() as session:
        session.get(Currency, "EUR").is_active = False
    assert svc.currencies.money(Decimal("1.20"), "EUR", historical=True) == Money(
        120, "EUR"
    )
    with pytest.raises(DomainError):
        svc.currencies.money(Decimal("1.20"), "EUR")
    with pytest.raises(DomainError):
        svc.policies.register(
            PolicyInput(
                display_name="Incomplete",
                insurer_name="Test",
                period=PeriodInput(
                    start_date=START, end_date_exclusive=END, currency_code="EUR"
                ),
            )
        )
    with app.database.session() as session:
        assert session.scalar(select(func.count()).select_from(Policy)) == 0
        assert session.get(Currency, "EUR").minor_unit == 2


def test_people_are_detached_distinct_and_paged(app):
    people = app.services.people
    first = people.create(PersonInput(full_name="Duplicate"))
    second = people.create(PersonInput(full_name="Duplicate"))
    assert first.id != second.id
    assert len(people.list(query="duplicate", page=Page(limit=1))) == 1
    changed = people.update(first.id, PersonInput(full_name="Modified"))
    assert changed.model_dump()["full_name"] == "Modified"
    assert people.get(second.id).full_name == "Duplicate"


def test_policy_publication_correction_and_renewal(app):
    svc = app.services
    owner, reg, initial_pool = published_policy(svc, "EUR")
    newcomer = svc.people.create(PersonInput(full_name="New person"))
    renewal = svc.policies.renew(
        reg.policy.id,
        PeriodInput(
            start_date=END,
            end_date_exclusive=date(2028, 1, 1),
            currency_code="KWD",
        ),
    )
    with pytest.raises(DomainError):
        svc.policies.publish(renewal.version.id)
    individual = svc.coverage.create_pool(
        renewal.period.id, "Personal", person_id=owner.id
    )
    svc.policies.set_entitlement(renewal.version.id, individual.id, None)
    with pytest.raises(DomainError):
        svc.policies.set_member(
            renewal.version.id,
            MemberInput(person_id=newcomer.id, coverage_pool_id=individual.id),
        )
    svc.policies.set_member(
        renewal.version.id,
        MemberInput(person_id=owner.id, coverage_pool_id=individual.id),
    )
    svc.policies.publish(renewal.version.id)
    svc.coverage.record(initial_pool.id, utilization())
    balance = svc.coverage.for_member(renewal.version.id, owner.id, END)
    assert balance.recorded_available is None and balance.movements_total == Money(
        0, "KWD"
    )
    correction = svc.policies.create_version(
        reg.period.id,
        reg.version.id,
        PolicyVersionType.CORRECTION,
        START,
    )
    svc.policies.publish(correction.id)
    assert svc.policies.resolve(reg.policy.id, START).id == correction.id
    assert (
        svc.policies.version(reg.version.id).version.status
        is PolicyVersionStatus.PUBLISHED
    )
    with pytest.raises(DomainError):
        svc.policies.create_version(
            reg.period.id, reg.version.id, PolicyVersionType.CORRECTION, START
        )
    svc.policies.archive(reg.policy.id)
    assert svc.policies.resolve(reg.policy.id, START).id == correction.id
    with pytest.raises(DomainError):
        svc.policies.create_version(
            reg.period.id, correction.id, PolicyVersionType.ENDORSEMENT, MID
        )


def test_ledger_reversal_duplicate_sign_and_negative_balance(app):
    svc = app.services
    person, reg, pool = published_policy(svc, "KWD", individual=True, entitlement=100)
    original = svc.coverage.record(pool.id, utilization(reference="event-1"))
    with pytest.raises(DomainError) as duplicate:
        svc.coverage.record(pool.id, utilization(reference="event-1"))
    assert duplicate.value.code is ErrorCode.DOMAIN_CONFLICT
    with pytest.raises(DomainError):
        svc.coverage.record(pool.id, utilization(amount=50))
    assert svc.coverage.balance(
        pool.id, reg.version.id, MID
    ).recorded_available == Money(-1_400, "KWD")
    svc.coverage.set_history(pool.id, CoverageHistoryStatus.PARTIAL, as_of=MID)
    svc.coverage.set_history(pool.id, CoverageHistoryStatus.COMPLETE, as_of=MID)
    reversed_row = svc.coverage.reverse(
        original.id,
        effective_date=MID,
        source_type=SourceType.USER_REPORTED,
    )
    assert reversed_row.amount_minor == -original.amount_minor
    result = svc.coverage.for_member(reg.version.id, person.id, MID)
    assert (
        result.recorded_available == Money(100, "KWD") and result.history_complete_as_of
    )
    with pytest.raises(DomainError):
        svc.coverage.reverse(
            original.id, effective_date=MID, source_type=SourceType.USER_REPORTED
        )
    with pytest.raises(DomainError):
        svc.coverage.reverse(
            reversed_row.id, effective_date=MID, source_type=SourceType.USER_REPORTED
        )


def test_history_review_is_read_only_scoped_and_detects_backdated_changes(app):
    svc = app.services
    _, reg, pool = published_policy(svc, "KWD")
    initial = svc.coverage.review_history(pool.id, MID)
    assert initial.pool.history_status is CoverageHistoryStatus.UNKNOWN
    assert initial.currency_code == "KWD"
    assert initial.cutoff == MID
    assert initial.movement_count == 0
    assert initial.movements_total == Money(0, "KWD")
    assert len(initial.review_digest) == 64
    assert svc.coverage.review_history(pool.id, MID) == initial
    earlier = svc.coverage.review_history(pool.id, START)
    assert earlier.review_digest != initial.review_digest

    with pytest.raises(DomainError) as outside:
        svc.coverage.review_history(pool.id, END)
    assert outside.value.code is ErrorCode.DOMAIN_INVALID
    assert not svc.coverage.balance(pool.id, reg.version.id, MID).history_complete_as_of

    svc.coverage.record(
        pool.id,
        utilization(reference="later").model_copy(update={"effective_date": ADMISSION}),
    )
    assert svc.coverage.review_history(pool.id, MID) == initial
    data = utilization(reference="inside")
    original = svc.coverage.record(
        pool.id, data, retry_existing=True, expected_currency="KWD"
    )
    reviewed = svc.coverage.review_history(pool.id, MID)
    assert reviewed.movement_count == 1
    assert reviewed.movements_total == Money(-1500, "KWD")
    assert reviewed.review_digest != initial.review_digest
    retried = svc.coverage.record(
        pool.id, data, retry_existing=True, expected_currency="KWD"
    )
    assert retried == original
    assert svc.coverage.review_history(pool.id, MID) == reviewed

    svc.coverage.reverse(
        original.id, effective_date=MID, source_type=SourceType.USER_REPORTED
    )
    reversed_review = svc.coverage.review_history(pool.id, MID)
    assert reversed_review.movement_count == 2
    assert reversed_review.movements_total == initial.movements_total
    assert reversed_review.review_digest != initial.review_digest
    assert reversed_review.review_digest != reviewed.review_digest
    assert reversed_review.pool.history_status is CoverageHistoryStatus.UNKNOWN

    svc.coverage.set_history(pool.id, CoverageHistoryStatus.PARTIAL, as_of=MID)
    updated_review = svc.coverage.review_history(pool.id, MID)
    assert updated_review.review_digest != reversed_review.review_digest


def history_input(review):
    return HistoryAttestationInput(
        operation_id=uuid4(),
        currency_code=review.currency_code,
        cutoff=review.cutoff,
        review_digest=review.review_digest,
        basis="User reviewed all movements through the cutoff.",
        confirmed=True,
    )


def test_reviewed_history_confirmation_retry_and_invalidation(app):
    svc = app.services
    coverage = svc.coverage
    _, reg, pool = published_policy(svc, "KWD")
    movement = utilization(reference="original")
    original = coverage.record(pool.id, movement)
    review = coverage.review_history(pool.id, MID)
    data = history_input(review)
    with pytest.raises(DomainError) as missing:
        coverage.attest_history(pool.id, data.model_copy(update={"confirmed": False}))
    assert missing.value.code is ErrorCode.DOMAIN_INVALID
    with pytest.raises(DomainError) as wrong:
        wrong_currency = data.model_copy(update={"currency_code": "INR"})
        coverage.attest_history(pool.id, wrong_currency)
    assert wrong.value.code is ErrorCode.DOMAIN_INVALID
    assert coverage.review_history(pool.id, MID) == review

    receipt = coverage.attest_history(pool.id, data)
    assert receipt.id == data.operation_id
    assert receipt.review_digest == review.review_digest
    assert coverage.attest_history(pool.id, data) == receipt
    assert coverage.balance(pool.id, reg.version.id, MID).history_complete_as_of
    current = coverage.review_history(pool.id, MID)
    assert current.active_attestation_id == receipt.id
    retried = coverage.record(
        pool.id, movement, retry_existing=True, expected_currency="KWD"
    )
    assert retried == original
    assert coverage.review_history(pool.id, MID) == current

    late = utilization(reference="later")
    late = late.model_copy(update={"effective_date": ADMISSION})
    coverage.record(pool.id, late)
    assert coverage.review_history(pool.id, MID) == current
    later_balance = coverage.balance(pool.id, reg.version.id, ADMISSION)
    assert not later_balance.history_complete_as_of

    coverage.reverse(
        original.id, effective_date=MID, source_type=SourceType.USER_REPORTED
    )
    invalidated = coverage.review_history(pool.id, MID)
    assert invalidated.active_attestation_id is None
    assert invalidated.pool.history_status is CoverageHistoryStatus.UNKNOWN
    assert invalidated.pool.history_as_of_date is None
    assert not coverage.balance(pool.id, reg.version.id, MID).history_complete_as_of
    assert coverage.attest_history(pool.id, data) == receipt
    assert coverage.review_history(pool.id, MID) == invalidated
    with pytest.raises(DomainError) as conflict_error:
        coverage.attest_history(pool.id, data.model_copy(update={"basis": "Changed"}))
    assert conflict_error.value.code is ErrorCode.DOMAIN_CONFLICT


def test_history_attestation_rejects_stale_review_and_legacy_aba(app):
    coverage = app.services.coverage
    _, _, pool = published_policy(app.services)
    review = coverage.review_history(pool.id, MID)
    data = history_input(review)
    coverage.set_history(pool.id, CoverageHistoryStatus.PARTIAL, as_of=MID)
    coverage.set_history(pool.id, CoverageHistoryStatus.UNKNOWN)
    current = coverage.review_history(pool.id, MID)
    assert current.pool == review.pool
    assert current.review_digest != review.review_digest
    with pytest.raises(DomainError) as stale:
        coverage.attest_history(pool.id, data)
    assert stale.value.code is ErrorCode.DOMAIN_CONFLICT

    data = history_input(current)
    coverage.record(pool.id, utilization())
    with pytest.raises(DomainError) as stale:
        coverage.attest_history(pool.id, data)
    assert stale.value.code is ErrorCode.DOMAIN_CONFLICT
    reviewed = coverage.review_history(pool.id, MID)
    receipt = coverage.attest_history(pool.id, history_input(reviewed))
    assert coverage.review_history(pool.id, MID).active_attestation_id == receipt.id
    coverage.record(pool.id, utilization())
    invalidated = coverage.review_history(pool.id, MID)
    assert invalidated.active_attestation_id is None
    assert invalidated.pool.history_status is CoverageHistoryStatus.UNKNOWN
    coverage.attest_history(pool.id, history_input(invalidated))

    coverage.set_history(pool.id, CoverageHistoryStatus.COMPLETE, as_of=MID)
    legacy = coverage.review_history(pool.id, MID)
    assert legacy.active_attestation_id is None
    assert legacy.pool.history_status is CoverageHistoryStatus.COMPLETE


def test_concurrent_history_attestation_retries_are_exact(app):
    coverage = app.services.coverage
    _, _, pool = published_policy(app.services)
    data = history_input(coverage.review_history(pool.id, MID))
    barrier = Barrier(2)

    def attest():
        barrier.wait(timeout=10)
        return coverage.attest_history(pool.id, data)

    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(attest) for _ in range(2)]
        first, second = [job.result(timeout=20) for job in jobs]
    assert first == second
    assert coverage.review_history(pool.id, MID).active_attestation_id == first.id


def test_attestation_operation_identity_cannot_cross_pools(app):
    svc = app.services
    person, reg, pool = published_policy(svc)
    other = svc.coverage.create_pool(reg.period.id, "Other pool", person_id=person.id)
    review = svc.coverage.review_history(pool.id, MID)
    data = history_input(review)
    receipt = svc.coverage.attest_history(pool.id, data)
    other_review = svc.coverage.review_history(other.id, MID)
    with pytest.raises(DomainError) as conflict_error:
        svc.coverage.attest_history(other.id, data)
    assert conflict_error.value.code == ErrorCode.DOMAIN_CONFLICT
    changed = data.model_copy(update={"review_digest": other_review.review_digest})
    with pytest.raises(DomainError) as conflict_error:
        svc.coverage.attest_history(other.id, changed)
    assert conflict_error.value.code == ErrorCode.DOMAIN_CONFLICT
    assert svc.coverage.review_history(other.id, MID) == other_review
    assert svc.coverage.attest_history(pool.id, data) == receipt


def test_attestation_and_movement_invalidation_roll_back_together(app, monkeypatch):
    coverage = app.services.coverage
    _, _, pool = published_policy(app.services)
    initial = coverage.review_history(pool.id, MID)
    data = history_input(initial)
    advance = coverage._advance_history

    def fail_advance(session, pool_id, active_id):
        advance(session, pool_id, active_id)
        session.flush()
        raise RuntimeError("injected after attestation writes")

    with monkeypatch.context() as patch:
        patch.setattr(coverage, "_advance_history", fail_advance)
        with pytest.raises(RuntimeError, match="injected after attestation"):
            coverage.attest_history(pool.id, data)
    assert coverage.review_history(pool.id, MID) == initial
    with app.database.session() as session:
        assert session.get(CoverageHistoryAttestation, data.operation_id) is None

    receipt = coverage.attest_history(pool.id, data)
    reviewed = coverage.review_history(pool.id, MID)
    invalidate = coverage._invalidate_history

    def fail_invalidate(session, row, effective_date):
        invalidate(session, row, effective_date)
        session.flush()
        raise RuntimeError("injected after movement writes")

    movement = utilization(reference="rollback")
    with monkeypatch.context() as patch:
        patch.setattr(coverage, "_invalidate_history", fail_invalidate)
        with pytest.raises(RuntimeError, match="injected after movement"):
            coverage.record(pool.id, movement)
    assert coverage.movements(pool.id) == []
    assert coverage.review_history(pool.id, MID) == reviewed
    coverage.record(pool.id, movement)
    assert coverage.review_history(pool.id, MID).active_attestation_id is None
    assert coverage.attest_history(pool.id, data) == receipt


def test_history_attestation_races_with_backdated_movement(app):
    coverage = app.services.coverage
    _, _, pool = published_policy(app.services)
    data = history_input(coverage.review_history(pool.id, MID))
    barrier = Barrier(2)

    def attest():
        barrier.wait(timeout=10)
        try:
            return coverage.attest_history(pool.id, data)
        except DomainError as error:
            assert error.code == ErrorCode.DOMAIN_CONFLICT
            return None

    def post():
        barrier.wait(timeout=10)
        return coverage.record(pool.id, utilization(reference="race"))

    with ThreadPoolExecutor(max_workers=2) as workers:
        attestation = workers.submit(attest)
        posting = workers.submit(post)
        receipt = attestation.result(timeout=20)
        movement = posting.result(timeout=20)
    assert coverage.movements(pool.id) == [movement]
    reviewed = coverage.review_history(pool.id, MID)
    assert reviewed.active_attestation_id is None
    assert reviewed.pool.history_status is CoverageHistoryStatus.UNKNOWN
    with app.database.session() as session:
        stored = session.get(CoverageHistoryAttestation, data.operation_id)
        assert (stored is None) == (receipt is None)


def test_explicit_ledger_retry_requires_exact_reference_and_currency(app):
    svc = app.services
    _, reg, pool = published_policy(svc, "KWD", entitlement=10_000)
    movement = utilization(reference="movement-once")
    with pytest.raises(DomainError) as missing:
        svc.coverage.record(pool.id, movement, retry_existing=True)
    assert missing.value.code is ErrorCode.DOMAIN_INVALID
    with pytest.raises(DomainError) as missing:
        svc.coverage.record(
            pool.id,
            utilization(),
            retry_existing=True,
            expected_currency="KWD",
        )
    assert missing.value.code is ErrorCode.DOMAIN_INVALID
    with pytest.raises(DomainError) as currency_error:
        svc.coverage.record(
            pool.id, movement, retry_existing=True, expected_currency="INR"
        )
    assert currency_error.value.code is ErrorCode.DOMAIN_INVALID
    assert not svc.coverage.movements(pool.id)

    def post(data):
        return svc.coverage.record(
            pool.id, data, retry_existing=True, expected_currency="KWD"
        )

    original = post(movement)
    assert post(movement) == original
    for change in (
        {"amount_minor": -1600},
        {"effective_date": MID},
        {"notes": "Different inputs."},
    ):
        with pytest.raises(DomainError) as conflict_error:
            post(movement.model_copy(update=change))
        assert conflict_error.value.code is ErrorCode.DOMAIN_CONFLICT
    with pytest.raises(DomainError) as duplicate:
        svc.coverage.record(pool.id, movement)
    assert duplicate.value.code is ErrorCode.DOMAIN_CONFLICT
    assert svc.coverage.movements(pool.id) == [original]
    balance = svc.coverage.balance(pool.id, reg.version.id, MID)
    assert balance.recorded_available == Money(8500, "KWD")

    def reverse(**changes):
        parameters = {
            "effective_date": MID,
            "source_type": SourceType.USER_REPORTED,
            "external_reference": "reverse-once",
            "retry_existing": True,
            "expected_currency": "KWD",
        }
        return svc.coverage.reverse(original.id, **(parameters | changes))

    reversal = reverse()
    assert reverse() == reversal
    assert post(movement) == original
    for change in (
        {"external_reference": "another-reference"},
        {"notes": "Different reversal."},
    ):
        with pytest.raises(DomainError) as conflict_error:
            reverse(**change)
        assert conflict_error.value.code is ErrorCode.DOMAIN_CONFLICT
    with pytest.raises(DomainError) as wrong_currency:
        reverse(expected_currency="INR")
    assert wrong_currency.value.code is ErrorCode.DOMAIN_INVALID
    assert svc.coverage.movements(pool.id) == [original, reversal]
    balance = svc.coverage.balance(pool.id, reg.version.id, MID)
    assert balance.recorded_available == Money(10_000, "KWD")


def test_concurrent_ledger_retries_return_the_same_immutable_receipt(app):
    svc = app.services
    _, reg, pool = published_policy(svc)

    def compete(operation):
        barrier = Barrier(2)

        def run():
            barrier.wait(timeout=10)
            return operation()

        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = [workers.submit(run) for _ in range(2)]
            first, second = [job.result(timeout=20) for job in jobs]
        assert first == second
        return first

    original = compete(
        lambda: svc.coverage.record(
            pool.id,
            utilization(reference="concurrent-movement"),
            retry_existing=True,
            expected_currency="INR",
        )
    )
    reversal = compete(
        lambda: svc.coverage.reverse(
            original.id,
            effective_date=MID,
            source_type=SourceType.USER_REPORTED,
            external_reference="concurrent-reversal",
            retry_existing=True,
            expected_currency="INR",
        )
    )
    assert svc.coverage.movements(pool.id) == [original, reversal]
    balance = svc.coverage.balance(pool.id, reg.version.id, MID)
    assert balance.recorded_available == Money(10_000, "INR")


def test_claim_period_review_and_terminal_transitions(app):
    svc = app.services
    person, reg, _ = published_policy(svc)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=END,
    )
    assert svc.claims.associate(claim.id, reg.period.id).requires_period_review
    with pytest.raises(DomainError) as review:
        svc.claims.activate(claim.id)
    assert "further review" in review.value.args[0]
    svc.claims.update(claim.id, ClaimFacts(discharge_date=DISCHARGE))
    svc.claims.activate(claim.id)
    with pytest.raises(DomainError):
        svc.claims.associate(claim.id, None)
    svc.claims.archive(claim.id)
    for operation in (
        lambda: svc.claims.update(claim.id, ClaimFacts(diagnosis="Synthetic")),
        lambda: svc.claims.cancel(claim.id),
    ):
        with pytest.raises(DomainError):
            operation()
    second = draft_claim(svc, person.id, "CANCEL")
    assert svc.claims.cancel(second.id).status is ClaimStatus.CANCELLED


def test_activation_requires_membership_across_effective_versions(app):
    svc = app.services
    person, reg, pool = published_policy(svc)
    successor = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, DISCHARGE
    )
    other = svc.people.create(PersonInput(full_name="Synthetic second member"))
    svc.policies.set_member(
        successor.id, MemberInput(person_id=other.id, coverage_pool_id=pool.id)
    )
    svc.policies.remove_member(successor.id, person.id)
    svc.policies.publish(successor.id)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
    )
    svc.claims.associate(claim.id, reg.period.id)
    with pytest.raises(DomainError) as error:
        svc.claims.activate(claim.id)
    assert "membership is incomplete" in error.value.args[0]
    assert svc.claims.get(claim.id).status is ClaimStatus.DRAFT


def test_failed_session_cleanup_preserves_original_business_error(app, monkeypatch):
    original = Database.session

    @contextmanager
    def failing_close(database):
        try:
            with original(database) as session:
                yield session
        finally:
            raise RuntimeError("synthetic failure closing the session")

    with monkeypatch.context() as patch:
        patch.setattr(Database, "session", failing_close)
        with pytest.raises(DomainError) as error:
            app.services.policies.register(
                PolicyInput(
                    display_name="Rolled back",
                    insurer_name="Synthetic insurer",
                    period=PeriodInput(
                        start_date=START, end_date_exclusive=END, currency_code="ZZZ"
                    ),
                )
            )
        assert error.value.code is ErrorCode.NOT_FOUND
        assert error.value.__notes__ == [
            "Database session cleanup could not be confirmed."
        ]
    assert not app.services.policies.list()


def test_settlement_corrections_and_multi_currency_totals(app):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic claimant"))
    claim = draft_claim(svc, person.id)
    data = SettlementInput(
        outcome=SettlementOutcome.APPROVED,
        source_type=SourceType.USER_REPORTED,
        settled_amount_minor=10,
        settlement_currency_code="EUR",
    )
    first = svc.settlements.record(claim.id, data)
    second = svc.settlements.correct(
        claim.id, first.id, data.model_copy(update={"settled_amount_minor": 20})
    )
    svc.settlements.record(
        claim.id, data.model_copy(update={"settlement_currency_code": "JPY"})
    )
    assert {row.id for row in svc.settlements.list(claim.id, effective=True)} != {
        first.id
    }
    assert len(svc.settlements.list(claim.id)) == 3
    assert svc.settlements.totals(claim.id).amounts == (
        Money(20, "EUR"),
        Money(10, "JPY"),
    )
    assert second.supersedes_settlement_id == first.id
    with pytest.raises(DomainError):
        svc.settlements.correct(claim.id, first.id, data)
    with pytest.raises(DomainError):
        svc.settlements.record(
            claim.id, data.model_copy(update={"outcome": SettlementOutcome.REJECTED})
        )


def test_same_claim_evidence_and_foreign_policy_document_ownership(app, tmp_path):
    svc = app.services
    person, left, _ = published_policy(svc)
    _, right, _ = published_policy(svc, "EUR")
    a, b = draft_claim(svc, person.id, "A"), draft_claim(svc, person.id, "B")
    source = tmp_path / "evidence.txt"
    source.write_text("Synthetic evidence", encoding="utf-8")
    bill = svc.documents.import_claim(
        a.id,
        source,
        DocumentInput(
            display_name="Evidence", document_type=DocumentType.SETTLEMENT_LETTER
        ),
    )
    with pytest.raises(DomainError):
        svc.settlements.record(
            b.id,
            SettlementInput(
                outcome=SettlementOutcome.UNKNOWN,
                source_type=SourceType.INSURER_DOCUMENT,
                source_revision_id=bill.revision.id,
            ),
        )
    left_draft = svc.policies.create_version(
        left.period.id, left.version.id, PolicyVersionType.ENDORSEMENT, MID
    )
    right_draft = svc.policies.create_version(
        right.period.id, right.version.id, PolicyVersionType.ENDORSEMENT, MID
    )
    document = svc.documents.import_policy(
        left_draft.id,
        source,
        DocumentInput(
            display_name="Wording", document_type=DocumentType.POLICY_WORDING
        ),
    )
    with pytest.raises(DomainError):
        svc.documents.pin_policy_revision(right_draft.id, document.revision.id)
    with pytest.raises(DomainError):
        svc.documents.pin_policy_revision(left_draft.id, bill.revision.id)


def test_policy_association_pins_exact_revision_and_rejects_other_owners(app, tmp_path):
    svc = app.services
    _, left, _ = published_policy(svc, publish=False)
    _, right, _ = published_policy(svc, "EUR", publish=False)
    source = tmp_path / "wording.txt"
    source.write_text("Synthetic original", encoding="utf-8")
    imported = svc.documents.import_unassociated(
        source,
        DocumentInput(
            display_name="Wording", document_type=DocumentType.POLICY_WORDING
        ),
        DocumentCategory.POLICY,
    )
    doc, first = imported.document.id, imported.revision.id
    (original,) = svc.documents.discover(unassociated_only=True)
    assert original.revision_id == first and not original.associated
    assert not svc.policies.version(left.version.id).documents
    attach = svc.documents.associate(first, DocumentCategory.POLICY, left.version.id)
    assert (
        svc.documents.associate(first, DocumentCategory.POLICY, left.version.id)
        == attach
    )
    assert svc.documents.discover(unassociated_only=True) == []
    with pytest.raises(DomainError) as error:
        svc.documents.associate(first, DocumentCategory.POLICY, right.version.id)
    assert error.value.code == ErrorCode.DOMAIN_CONFLICT
    source.write_text("Synthetic revised", encoding="utf-8")
    new = svc.documents.replace(doc, source, policy_version_id=left.version.id)
    with pytest.raises(DomainError):
        svc.documents.associate(first, DocumentCategory.POLICY, left.version.id)
    svc.policies.publish(left.version.id)
    assert svc.documents.for_policy_version(left.version.id)[0].revision_id == new.id
    sequel = svc.policies.create_version(
        left.period.id,
        left.version.id,
        PolicyVersionType.ENDORSEMENT,
        MID,
    )
    svc.documents.unpin_policy_document(sequel.id, doc)
    svc.documents.associate(first, DocumentCategory.POLICY, sequel.id)
    assert svc.documents.for_policy_version(sequel.id)[0].revision_id == first
    assert svc.documents.for_policy_version(left.version.id)[0].revision_id == new.id
    assert svc.documents.lookup(first).read_text() == "Synthetic original"
    with pytest.raises(DomainError):
        svc.documents.associate(new.id, DocumentCategory.POLICY, left.version.id)


def test_claim_attachment_is_explicit_and_has_one_owner_under_concurrency(
    app, tmp_path
):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic person"))
    claims = [draft_claim(svc, person.id, reference) for reference in ("A", "B")]
    source = tmp_path / "synthetic.txt"
    source.write_text("Synthetic insurer evidence", encoding="utf-8")
    imported = svc.documents.import_unassociated(
        source,
        DocumentInput(
            display_name="Evidence", document_type=DocumentType.SETTLEMENT_LETTER
        ),
        DocumentCategory.CLAIM,
    )
    revision = imported.revision.id
    for claim in claims:
        assert svc.documents.for_claim(claim.id) == []
        with pytest.raises(DomainError):
            svc.settlements.record(
                claim.id,
                SettlementInput(
                    outcome=SettlementOutcome.UNKNOWN,
                    source_type=SourceType.INSURER_DOCUMENT,
                    source_revision_id=revision,
                ),
            )
    barrier = Barrier(2)

    def associate(claim):
        barrier.wait(timeout=5)
        try:
            return svc.documents.associate(revision, DocumentCategory.CLAIM, claim.id)
        except DomainError as exc:
            assert exc.code == ErrorCode.DOMAIN_CONFLICT
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        associations = list(pool.map(associate, claims))
    (winner,) = (result for result in associations if result)
    assert (
        svc.documents.associate(revision, DocumentCategory.CLAIM, winner.target_id)
        == winner
    )
    successor = svc.documents.replace(imported.document.id, source)
    assert svc.documents.current_claim_revision(imported.document.id).id == successor.id
    with pytest.raises(DomainError):
        svc.documents.associate(revision, DocumentCategory.CLAIM, winner.target_id)
    with pytest.raises(DomainError):
        svc.documents.associate(successor.id, DocumentCategory.POLICY, winner.target_id)


def test_settlement_linked_ledger_validates_assignment_and_keeps_amounts_independent(
    app,
):
    svc = app.services
    person, reg, shared = published_policy(svc)
    personal = svc.coverage.create_pool(reg.period.id, "Personal", person_id=person.id)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
    )
    svc.claims.associate(claim.id, reg.period.id)
    svc.claims.activate(claim.id)
    settlement = svc.settlements.record(
        claim.id,
        SettlementInput(
            outcome=SettlementOutcome.APPROVED,
            source_type=SourceType.USER_REPORTED,
            settled_amount_minor=55,
            settlement_currency_code="KWD",
        ),
    )
    movement = MovementInput(
        transaction_type=CoverageTransactionType.UTILIZATION,
        amount_minor=-1500,
        effective_date=DISCHARGE,
        source_type=SourceType.USER_REPORTED,
        claim_settlement_id=settlement.id,
    )
    with pytest.raises(DomainError):
        svc.coverage.record(personal.id, movement)
    assert svc.coverage.record(shared.id, movement).amount_minor == -1500
    svc.coverage.record(
        shared.id,
        MovementInput(
            transaction_type=CoverageTransactionType.RESTORATION,
            amount_minor=500,
            effective_date=DISCHARGE,
            source_type=SourceType.USER_REPORTED,
        ),
    )
    svc.coverage.record(
        shared.id,
        MovementInput(
            transaction_type=CoverageTransactionType.ADJUSTMENT,
            amount_minor=-10,
            effective_date=DISCHARGE,
            source_type=SourceType.USER_REPORTED,
        ),
    )
    assert svc.coverage.balance(
        shared.id, reg.version.id, DISCHARGE
    ).recorded_available == Money(8990, "INR")
    assert svc.settlements.totals(claim.id).amounts == (Money(55, "KWD"),)


@pytest.mark.parametrize("failure", ["rollback", "committed", "cleanup", "probe"])
def test_document_compensation_preserves_commit_uncertainty(
    app, tmp_path, monkeypatch, failure
):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic claimant"))
    claim = draft_claim(svc, person.id)
    path = tmp_path / "bill.txt"
    path.write_text("Synthetic bill", encoding="utf-8")
    unrelated = app.storage.import_file(path, DocumentCategory.CLAIM)
    operation = ServiceContext.operation
    injected = RuntimeError("Synthetic write boundary failure")
    inject = True

    @contextmanager
    def failing_operation(context, *, write=False):
        nonlocal inject
        first_write = write and inject
        if first_write:
            inject = False
        with operation(context, write=write) as session:
            yield session
            if first_write and failure != "committed":
                raise injected
        if first_write:
            raise injected

    def secondary_failure(*_args):
        raise RuntimeError("Synthetic cleanup failure")

    monkeypatch.setattr(ServiceContext, "operation", failing_operation)
    if failure == "cleanup":
        monkeypatch.setattr(LocalStorage, "delete", secondary_failure)
    if failure == "probe":
        monkeypatch.setattr(DocumentRepository, "has_managed_file", secondary_failure)
    with pytest.raises(RuntimeError) as error:
        svc.documents.import_claim(
            claim.id,
            path,
            DocumentInput(
                display_name="Test", document_type=DocumentType.HOSPITAL_BILL
            ),
        )
    assert error.value is injected
    assert bool(getattr(injected, "__notes__", ())) is (failure in {"cleanup", "probe"})
    with app.database.session() as session:
        for model in (Document, DocumentRevision, ClaimDocument):
            assert session.scalar(select(func.count()).select_from(model)) == (
                failure == "committed"
            )
    files = list(app.settings.claim_documents_dir.iterdir())
    assert len(files) == (1 if failure == "rollback" else 2)
    assert app.storage.lookup(DocumentCategory.CLAIM, unrelated.storage_id).exists()


def test_concurrent_period_version_and_revision_numbering(app, tmp_path):
    svc = app.services
    person, reg, pool = published_policy(svc)
    period = PeriodInput(
        start_date=END, end_date_exclusive=date(2028, 1, 1), currency_code="EUR"
    )

    def compete(operation, other=None):
        barrier = Barrier(2)
        connections = set()

        def rendezvous(connection, _cursor, statement, *_args):
            if statement == "BEGIN IMMEDIATE":
                connections.add(connection.connection.driver_connection)
                barrier.wait(timeout=10)

        def run(job):
            try:
                return job()
            except DomainError as error:
                return error

        event.listen(app.database.engine, "before_cursor_execute", rendezvous)
        try:
            with ThreadPoolExecutor(max_workers=2) as workers:
                jobs = [
                    workers.submit(run, job) for job in (operation, other or operation)
                ]
                results = [job.result(timeout=20) for job in jobs]
            assert len(connections) == 2
            return results
        finally:
            event.remove(app.database.engine, "before_cursor_execute", rendezvous)

    renewals = compete(lambda: svc.policies.renew(reg.policy.id, period))
    assert sum(isinstance(value, DomainError) for value in renewals) == 1
    assert len(svc.policies.periods(reg.policy.id)) == 2
    drafts = compete(
        lambda: svc.policies.create_version(
            reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, MID
        )
    )
    assert {value.version_number for value in drafts} == {2, 3}
    published = svc.policies.publish(drafts[0].id)
    with pytest.raises(DomainError):
        svc.policies.publish(drafts[1].id)
    assert svc.policies.resolve(reg.policy.id, MID).id == published.id

    claim = draft_claim(svc, person.id)
    source = tmp_path / "concurrent.txt"
    source.write_text("Synthetic contention", encoding="utf-8")
    loaded = svc.documents.import_claim(
        claim.id,
        source,
        DocumentInput(
            display_name="Concurrent", document_type=DocumentType.HOSPITAL_BILL
        ),
    )
    revisions = compete(lambda: svc.documents.replace(loaded.document.id, source))
    assert {value.revision_number for value in revisions} == {2, 3}
    history = svc.documents.revisions(loaded.document.id)
    assert history[0].supersedes_revision_id == history[1].id
    assert history[1].supersedes_revision_id == history[2].id
    entered = svc.coverage.record(pool.id, utilization())
    reversals = compete(
        lambda: svc.coverage.reverse(
            entered.id, effective_date=MID, source_type=SourceType.USER_REPORTED
        )
    )
    assert sum(isinstance(value, DomainError) for value in reversals) == 1
    assert (
        sum(
            row.reverses_transaction_id == entered.id
            for row in svc.coverage.movements(pool.id)
        )
        == 1
    )
    transitions = compete(
        lambda: svc.claims.archive(claim.id), lambda: svc.claims.cancel(claim.id)
    )
    errors = [result for result in transitions if isinstance(result, DomainError)]
    assert [error.code for error in errors] == [ErrorCode.DOMAIN_CONFLICT]
    winner = next(
        result for result in transitions if not isinstance(result, DomainError)
    )
    assert svc.claims.get(claim.id).status is winner.status


@pytest.mark.parametrize(
    ("code", "major"), [("EUR", "1.23"), ("JPY", "123"), ("KWD", "0.123")]
)
def test_international_policy_claim_and_settlement(app, code, major):
    svc = app.services
    person, reg, pool = published_policy(svc, code)
    amount = svc.currencies.money(Decimal(major), code)
    assert amount == Money(123, code)
    with pytest.raises(CurrencyMismatchError):
        _ = amount + Money(1, "INR")
    with pytest.raises(DomainError) as error:
        svc.policies.set_entitlement(
            svc.policies.create_version(
                reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, MID
            ).id,
            pool.id,
            Money(123, "INR"),
        )
    assert error.value.code is ErrorCode.DOMAIN_INVALID
    claim = draft_claim(
        svc,
        person.id,
        claimed_amount_minor=123,
        claimed_currency_code=code,
        hospital_name="Synthetic hospital",
        admission_date=START,
        discharge_date=START,
    )
    svc.claims.associate(claim.id, reg.period.id)
    assert svc.claims.activate(claim.id).claimed_currency_code == code
    svc.coverage.record(pool.id, utilization(-123))
    assert svc.coverage.balance(pool.id, reg.version.id, MID).recorded_available == (
        Money(10_000, code) - amount
    )
    record = svc.settlements.record(
        claim.id,
        SettlementInput(
            outcome=SettlementOutcome.APPROVED,
            source_type=SourceType.USER_REPORTED,
            settled_amount_minor=123,
            settlement_currency_code=code,
        ),
    )
    assert record.settlement_currency_code == code
    assert svc.settlements.totals(claim.id).amounts == (amount,)


@pytest.mark.parametrize("via_settlement", [False, True])
def test_claim_edits_preserve_financial_links(app, tmp_path, via_settlement):
    svc = app.services
    person, reg, pool = published_policy(svc)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
    )
    svc.claims.associate(claim.id, reg.period.id)
    evidence = {}
    if via_settlement:
        settlement = svc.settlements.record(
            claim.id,
            SettlementInput(
                outcome=SettlementOutcome.UNKNOWN, source_type=SourceType.USER_REPORTED
            ),
        )
        evidence["claim_settlement_id"] = settlement.id
    else:
        source = tmp_path / "bill.txt"
        source.write_text("synthetic bill", encoding="utf-8")
        bill = svc.documents.import_claim(
            claim.id,
            source,
            DocumentInput(
                display_name="Bill", document_type=DocumentType.HOSPITAL_BILL
            ),
        )
        evidence["source_revision_id"] = bill.revision.id
    movement = svc.coverage.record(
        pool.id,
        utilization().model_copy(update={"effective_date": ADMISSION, **evidence}),
    )
    with pytest.raises(DomainError, match="conflicts"):
        svc.claims.associate(claim.id, None)
    svc.claims.activate(claim.id)
    with pytest.raises(DomainError, match="conflicts"):
        svc.claims.update(claim.id, ClaimFacts(admission_date=DISCHARGE))
    assert (
        svc.claims.update(claim.id, ClaimFacts(diagnosis="Synthetic")).admission_date
        == ADMISSION
    )
    assert svc.coverage.movements(pool.id)[0].id == movement.id


def test_claim_admission_cannot_invalidate_existing_dated_settlement(app):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic claimant"))
    claim = draft_claim(svc, person.id)
    svc.settlements.record(
        claim.id,
        SettlementInput(
            outcome=SettlementOutcome.UNKNOWN,
            source_type=SourceType.USER_REPORTED,
            settlement_date=ADMISSION,
        ),
    )
    with pytest.raises(DomainError) as error:
        svc.claims.update(claim.id, ClaimFacts(admission_date=DISCHARGE))
    assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    assert svc.claims.get(claim.id).admission_date is None


@pytest.mark.parametrize("via_settlement", [False, True])
def test_reversal_preserves_history_after_policy_and_settlement_corrections(
    app, tmp_path, via_settlement
):
    svc = app.services
    person, reg, original_pool = published_policy(svc)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
    )
    svc.claims.associate(claim.id, reg.period.id)
    svc.claims.activate(claim.id)
    payment = SettlementInput(
        outcome=SettlementOutcome.APPROVED,
        source_type=SourceType.USER_REPORTED,
        settled_amount_minor=100,
        settlement_currency_code="INR",
    )
    original = svc.settlements.record(claim.id, payment)
    supplemental = svc.settlements.record(
        claim.id, payment.model_copy(update={"settled_amount_minor": 20})
    )
    movement_source = SourceType.USER_REPORTED
    revision_id = None
    settlement_id = original.id if via_settlement else None
    if not via_settlement:
        source = tmp_path / "ledger.txt"
        source.write_text("Synthetic utilization confirmation", encoding="utf-8")
        revision_id = svc.documents.import_claim(
            claim.id,
            source,
            DocumentInput(
                display_name="Ledger evidence", document_type=DocumentType.OTHER
            ),
        ).revision.id
        movement_source = SourceType.INSURER_DOCUMENT
    movement = svc.coverage.record(
        original_pool.id,
        utilization(settlement_id=settlement_id).model_copy(
            update={
                "effective_date": ADMISSION,
                "source_revision_id": revision_id,
                "source_type": movement_source,
            }
        ),
    )
    corrected = svc.settlements.correct(
        claim.id, original.id, payment.model_copy(update={"settled_amount_minor": 80})
    )
    with pytest.raises(DomainError) as error:
        svc.coverage.record(
            original_pool.id,
            utilization(settlement_id=original.id).model_copy(
                update={"effective_date": ADMISSION}
            ),
        )
    assert error.value.code is ErrorCode.DOMAIN_INVALID
    new_pool = svc.coverage.create_pool(
        reg.period.id, "Individual", person_id=person.id
    )
    correction = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.CORRECTION, START
    )
    svc.policies.set_entitlement(correction.id, new_pool.id, Money(2_000, "INR"))
    svc.policies.set_member(
        correction.id, MemberInput(person_id=person.id, coverage_pool_id=new_pool.id)
    )
    svc.policies.remove_entitlement(correction.id, original_pool.id)
    svc.policies.publish(correction.id)
    reversal = svc.coverage.reverse(
        movement.id,
        effective_date=DISCHARGE,
        source_type=movement_source,
        source_revision_id=revision_id,
    )
    assert reversal.claim_settlement_id == settlement_id
    assert reversal.source_revision_id == revision_id
    assert reversal.amount_minor == -movement.amount_minor
    assert svc.coverage.movements(original_pool.id, as_of=ADMISSION) == [movement]
    assert {row.id for row in svc.settlements.list(claim.id, effective=True)} == {
        corrected.id,
        supplemental.id,
    }
    assert svc.settlements.totals(claim.id).amounts == (Money(100, "INR"),)


def test_stay_can_span_coverage_pools_but_linked_posting_requires_one(app):
    svc = app.services
    person, reg, shared = published_policy(svc)
    individual = svc.coverage.create_pool(
        reg.period.id, "Individual", person_id=person.id
    )
    endorsement = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, DISCHARGE
    )
    svc.policies.set_entitlement(endorsement.id, individual.id, Money(2000, "INR"))
    svc.policies.set_member(
        endorsement.id, MemberInput(person_id=person.id, coverage_pool_id=individual.id)
    )
    svc.policies.remove_entitlement(endorsement.id, shared.id)
    svc.policies.publish(endorsement.id)
    claim = draft_claim(
        svc,
        person.id,
        hospital_name="Synthetic hospital",
        admission_date=ADMISSION,
        discharge_date=DISCHARGE,
    )
    svc.claims.associate(claim.id, reg.period.id)
    assert svc.claims.activate(claim.id).status is ClaimStatus.ACTIVE
    settlement = svc.settlements.record(
        claim.id,
        SettlementInput(
            outcome=SettlementOutcome.UNKNOWN, source_type=SourceType.USER_REPORTED
        ),
    )
    for pool in (shared, individual):
        with pytest.raises(DomainError) as error:
            svc.coverage.record(
                pool.id,
                utilization(settlement_id=settlement.id).model_copy(
                    update={"effective_date": DISCHARGE}
                ),
            )
        assert error.value.code is ErrorCode.DOMAIN_INVALID


def test_same_date_correction_chain_leaves_later_endorsement_intact(app):
    svc = app.services
    _, reg, _ = published_policy(svc)
    endor = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, MID
    )
    svc.policies.publish(endor.id)
    with pytest.raises(DomainError) as error:
        svc.policies.create_version(
            reg.period.id,
            reg.version.id,
            PolicyVersionType.ENDORSEMENT,
            date(2026, 2, 1),
        )
    assert error.value.code is ErrorCode.DOMAIN_INVALID
    previous = reg.version
    for _ in range(2):
        correction = svc.policies.create_version(
            reg.period.id, previous.id, PolicyVersionType.CORRECTION, START
        )
        previous = svc.policies.publish(correction.id)
    assert svc.policies.resolve(reg.policy.id, START).id == previous.id
    assert svc.policies.resolve(reg.policy.id, MID).id == endor.id
    assert (
        svc.policies.version(endor.id).version.supersedes_version_id == reg.version.id
    )


def test_document_lookup_distinguishes_modified_and_missing_files(app, tmp_path):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic claimant"))
    claim = draft_claim(svc, person.id)
    path = tmp_path / "bill.txt"
    path.write_bytes(b"original")
    imported = svc.documents.import_claim(
        claim.id,
        path,
        DocumentInput(display_name="Bill", document_type=DocumentType.HOSPITAL_BILL),
    )
    managed = svc.documents.lookup(imported.revision.id)
    for changed in (b"modified", b"short"):
        managed.write_bytes(changed)
        with pytest.raises(StorageError) as error:
            svc.documents.lookup(imported.revision.id)
        assert error.value.code is ErrorCode.MANAGED_FILE_CHANGED
    managed.unlink()
    with pytest.raises(StorageError) as error:
        svc.documents.lookup(imported.revision.id)
    assert error.value.code is ErrorCode.MANAGED_FILE_NOT_FOUND
    assert svc.documents.revision(imported.revision.id) == imported.revision


def test_archived_policy_document_blocks_publication(app, tmp_path):
    svc = app.services
    _, reg, _ = published_policy(svc, publish=False)
    path = tmp_path / "wording.txt"
    path.write_text("synthetic policy", encoding="utf-8")
    document = svc.documents.import_policy(
        reg.version.id,
        path,
        DocumentInput(
            display_name="Wording", document_type=DocumentType.POLICY_WORDING
        ),
    )
    svc.documents.archive(document.document.id)
    with pytest.raises(DomainError) as error:
        svc.policies.publish(reg.version.id)
    assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    assert (
        svc.policies.version(reg.version.id).version.status is PolicyVersionStatus.DRAFT
    )
    assert svc.documents.lookup(document.revision.id).is_file()


def test_unpin_archived_document_repairs_draft(app, tmp_path):
    svc = app.services
    _, reg, _ = published_policy(svc, publish=False)
    document = import_policy_wording(svc, reg.version.id, tmp_path)
    svc.documents.archive(document.document.id)
    with pytest.raises(DomainError) as blocked:
        svc.policies.publish(reg.version.id)
    assert blocked.value.code is ErrorCode.DOMAIN_CONFLICT

    svc.documents.unpin_policy_document(reg.version.id, document.document.id)
    assert svc.documents.for_policy_version(reg.version.id) == []
    with pytest.raises(DomainError) as missing:
        svc.documents.unpin_policy_document(reg.version.id, document.document.id)
    assert missing.value.code is ErrorCode.NOT_FOUND
    assert svc.policies.publish(reg.version.id).status is PolicyVersionStatus.PUBLISHED
    assert svc.documents.get(document.document.id).archived_at is not None
    assert svc.documents.revision(document.revision.id) == document.revision
    assert svc.documents.lookup(document.revision.id).read_text() == "synthetic wording"


def import_policy_wording(svc, version_id, tmp_path):
    path = tmp_path / "unpin-wording.txt"
    path.write_text("synthetic wording", encoding="utf-8")
    return svc.documents.import_policy(
        version_id,
        path,
        DocumentInput(
            display_name="Wording", document_type=DocumentType.POLICY_WORDING
        ),
    )


def test_unpin_preserves_published_history_and_rejects_wrong_policy(app, tmp_path):
    svc = app.services
    _, reg, _ = published_policy(svc, publish=False)
    _, other, _ = published_policy(svc, "EUR", publish=False)
    document = import_policy_wording(svc, reg.version.id, tmp_path)
    svc.policies.publish(reg.version.id)
    draft = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, MID
    )
    with pytest.raises(DomainError) as wrong_policy:
        svc.documents.unpin_policy_document(other.version.id, document.document.id)
    assert wrong_policy.value.code is ErrorCode.DOMAIN_INVALID
    with pytest.raises(DomainError) as published:
        svc.documents.unpin_policy_document(reg.version.id, document.document.id)
    assert published.value.code is ErrorCode.DOMAIN_CONFLICT

    svc.documents.unpin_policy_document(draft.id, document.document.id)
    assert svc.documents.for_policy_version(draft.id) == []
    assert (
        svc.documents.for_policy_version(reg.version.id)[0].revision_id
        == document.revision.id
    )
    assert svc.documents.get(document.document.id) == document.document
    assert svc.documents.revisions(document.document.id) == [document.revision]
    assert svc.documents.lookup(document.revision.id).read_text() == "synthetic wording"


def test_unpin_serializes_with_simultaneous_publication(app, tmp_path):
    svc = app.services
    _, reg, _ = published_policy(svc, publish=False)
    document = import_policy_wording(svc, reg.version.id, tmp_path)
    barrier = Barrier(2)
    connections = set()

    def rendezvous(connection, _cursor, statement, *_args):
        if statement == "BEGIN IMMEDIATE":
            connections.add(connection.connection.driver_connection)
            barrier.wait(timeout=10)

    event.listen(app.database.engine, "before_cursor_execute", rendezvous)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            unpin = workers.submit(
                svc.documents.unpin_policy_document,
                reg.version.id,
                document.document.id,
            )
            publication = workers.submit(svc.policies.publish, reg.version.id)
            assert (
                publication.result(timeout=20).status is PolicyVersionStatus.PUBLISHED
            )
            error = unpin.exception(timeout=20)
    finally:
        event.remove(app.database.engine, "before_cursor_execute", rendezvous)

    assert len(connections) == 2
    pins = svc.documents.for_policy_version(reg.version.id)
    if error is None:
        assert pins == []
    else:
        assert isinstance(error, DomainError)
        assert error.code is ErrorCode.DOMAIN_CONFLICT
        assert [pin.revision_id for pin in pins] == [document.revision.id]
    assert svc.documents.lookup(document.revision.id).is_file()


@pytest.mark.parametrize("entitlement", [None, 0])
def test_history_date_and_unknown_versus_zero_entitlement(app, entitlement):
    svc = app.services
    _, reg, pool = published_policy(svc, entitlement=entitlement)
    svc.coverage.set_history(pool.id, CoverageHistoryStatus.COMPLETE, as_of=MID)
    svc.coverage.record(pool.id, utilization())
    early = svc.coverage.balance(pool.id, reg.version.id, START)
    assert early.movements_total == Money(0, "INR")
    assert early.history_complete_as_of
    assert svc.coverage.balance(pool.id, reg.version.id, MID).history_complete_as_of
    late = svc.coverage.balance(pool.id, reg.version.id, ADMISSION)
    expected = None if entitlement is None else Money(-1500, "INR")
    assert late.recorded_available == expected
    assert not late.history_complete_as_of


def test_coverage_rejects_irreversible_amount_and_reports_balance_overflow(app):
    svc = app.services
    _, reg, pool = published_policy(svc, entitlement=MAX_MINOR_AMOUNT)
    with pytest.raises(DomainError) as error:
        svc.coverage.record(pool.id, utilization(MIN_MINOR_AMOUNT))
    assert error.value.code is ErrorCode.AMOUNT_OUT_OF_RANGE
    assert not svc.coverage.movements(pool.id)
    svc.coverage.record(
        pool.id,
        utilization(1).model_copy(
            update={"transaction_type": CoverageTransactionType.RESTORATION}
        ),
    )
    with pytest.raises(DomainError) as error:
        svc.coverage.balance(pool.id, reg.version.id, MID)
    assert error.value.code is ErrorCode.AMOUNT_OUT_OF_RANGE


def test_service_writer_lock_returns_safe_busy_error(app):
    with app.database.engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")

        def configure_wait(connection, *_):
            connection.execute("PRAGMA busy_timeout=0")

        event.listen(app.database.engine, "checkout", configure_wait)
        try:
            with pytest.raises(DomainError) as error:
                app.services.people.create(
                    PersonInput(full_name="Synthetic private name")
                )
            assert error.value.code is ErrorCode.DATABASE_BUSY
            assert "private" not in str(error.value.to_public_error())
            assert app.services.people.list() == []
        finally:
            event.remove(app.database.engine, "checkout", configure_wait)
            with app.database.engine.connect() as contender:
                contender.exec_driver_sql("PRAGMA busy_timeout=5000")
    assert app.services.people.create(PersonInput(full_name="Synthetic retry")).id


def test_service_pool_exhaustion_returns_safe_busy_error(app, monkeypatch):
    create_engine = database_module.create_engine

    def small_pool(*args, **kwargs):
        kwargs.update(pool_size=1, max_overflow=0, pool_timeout=0)
        return create_engine(*args, **kwargs)

    monkeypatch.setattr(database_module, "create_engine", small_pool)
    database = Database(app.settings)
    try:
        context = ServiceContext(database)
        with database.engine.connect():
            with pytest.raises(DomainError) as error:
                with context.operation(write=True):
                    pytest.fail("A saturated pool must not enter the transaction.")
            assert error.value.code is ErrorCode.DATABASE_BUSY
            assert error.value.to_public_error() == {
                "code": "database_busy",
                "message": "The workspace is busy. Retry the operation.",
            }
        with context.operation() as session:
            assert session.scalar(select(func.count()).select_from(Currency)) > 0
    finally:
        database.close()


def test_replacement_rechecks_archival_and_compensates_after_copy(
    app, tmp_path, monkeypatch
):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic claimant"))
    claim = draft_claim(svc, person.id)
    source = tmp_path / "bill.txt"
    source.write_text("Synthetic bill", encoding="utf-8")
    document = svc.documents.import_claim(
        claim.id,
        source,
        DocumentInput(display_name="Bill", document_type=DocumentType.HOSPITAL_BILL),
    )
    original_import = app.storage.import_file
    copied = Event()
    archived = Event()

    def pause_after_copy(path, category):
        result = original_import(path, category)
        copied.set()
        assert archived.wait(timeout=10)
        return result

    monkeypatch.setattr(app.storage, "import_file", pause_after_copy)
    with create_application(app.settings) as other, ThreadPoolExecutor(1) as worker:
        replacement = worker.submit(svc.documents.replace, document.document.id, source)
        try:
            assert copied.wait(timeout=10)
            other.services.documents.archive(document.document.id)
        finally:
            archived.set()
        with pytest.raises(DomainError) as error:
            replacement.result(timeout=10)
    assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    assert svc.documents.revisions(document.document.id) == [document.revision]
    assert list(app.settings.claim_documents_dir.iterdir()) == [
        svc.documents.lookup(document.revision.id)
    ]


def test_archived_policy_preserves_history_and_rejects_definition_mutations(app):
    svc = app.services
    _, reg, pool = published_policy(svc)
    draft = svc.policies.create_version(
        reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, MID
    )
    svc.policies.archive(reg.policy.id)
    period = PeriodInput(
        start_date=END, end_date_exclusive=date(2028, 1, 1), currency_code="INR"
    )
    for mutate in (
        lambda: svc.policies.renew(reg.policy.id, period),
        lambda: svc.policies.publish(draft.id),
        lambda: svc.coverage.create_pool(reg.period.id, "New pool"),
    ):
        with pytest.raises(DomainError) as error:
            mutate()
        assert error.value.code is ErrorCode.DOMAIN_CONFLICT
    assert svc.policies.resolve(reg.policy.id, START).id == reg.version.id
    assert svc.policies.resolve(reg.policy.id, END) is None
    svc.coverage.record(pool.id, utilization())
    assert svc.coverage.balance(pool.id, reg.version.id, MID).recorded_available == (
        Money(8500, "INR")
    )

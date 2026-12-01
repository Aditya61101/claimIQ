from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from threading import Barrier

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.exceptions import ErrorCode, IncompatibleSchemaError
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
from claimiq.domain.money import CurrencyMismatchError, Money
from claimiq.models import ClaimDocument, Currency, Document, DocumentRevision, Policy
from claimiq.repositories.document import DocumentRepository
from claimiq.services.common import DomainError, ServiceContext
from claimiq.services.contracts import (
    ClaimFacts,
    ClaimInput,
    DocumentInput,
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


def published_policy(services, code="INR", *, individual=False, entitlement=10_000):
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
    person, registration, pool = published_policy(svc)
    period, initial = registration.period, registration.version
    svc.coverage.record(pool.id, utilization(reference="prior-01"))
    endorsement = svc.policies.create_version(
        period.id,
        initial.id,
        PolicyVersionType.ENDORSEMENT,
        MID,
    )
    svc.policies.set_entitlement(endorsement.id, pool.id, Money(15_000, "INR"))
    policy_path = tmp_path / "wording.txt"
    policy_path.write_text("Synthetic policy wording", encoding="utf-8")
    wording = svc.documents.import_policy(
        endorsement.id,
        policy_path,
        DocumentInput(
            display_name="Wording",
            document_type=DocumentType.POLICY_WORDING,
        ),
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
        == wording.revision.id
    )
    with pytest.raises(DomainError, match="conflicts"):
        svc.documents.pin_policy_revision(endorsement.id, wording.revision.id)
    with pytest.raises(DomainError, match="conflicts"):
        svc.policies.set_entitlement(endorsement.id, pool.id, Money(1, "INR"))

    claim = draft_claim(
        svc,
        person.id,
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
    assert (
        svc.documents.for_policy_version(endorsement.id)[0].revision_id
        == wording.revision.id
    )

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

    def compete(operation):
        barrier = Barrier(2)
        connections = set()

        def rendezvous(connection, _cursor, statement, *_args):
            if statement == "BEGIN IMMEDIATE":
                connections.add(connection.connection.driver_connection)
                barrier.wait(timeout=10)

        def run():
            try:
                return operation()
            except DomainError as error:
                return error

        event.listen(app.database.engine, "before_cursor_execute", rendezvous)
        try:
            with ThreadPoolExecutor(max_workers=2) as workers:
                jobs = [workers.submit(run) for _ in range(2)]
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

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.database import Base
from claimiq.models import (
    Claim,
    ClaimDocument,
    ClaimSettlement,
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
    Currency,
    Document,
    DocumentRevision,
    Person,
    Policy,
    PolicyDocument,
    PolicyMember,
    PolicyPeriod,
    PolicyVersion,
)
from claimiq.storage.local import DocumentCategory
from sqlalchemy import inspect

START = date(2026, 1, 1)
END = date(2027, 1, 1)
PUBLISHED = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def app(tmp_path):
    with create_application(Settings(data_dir=tmp_path / "synthetic-workspace")) as app:
        assert inspect(app.database.engine).get_table_names() == []
        Base.metadata.create_all(app.database.engine)
        yield app


@pytest.fixture
def graph(app, tmp_path):
    with app.database.transaction() as session:

        def save(*rows):
            session.add_all(rows)
            session.flush()

        save(
            Currency(code="INR", name="Indian Rupee", minor_unit=2),
            Currency(code="EUR", name="Euro", minor_unit=2),
            Currency(code="USD", name="US Dollar", minor_unit=2),
            Currency(code="JPY", name="Yen", minor_unit=0),
            Currency(code="KWD", name="Kuwaiti Dinar", minor_unit=3),
        )
        holder, father, mother = (
            Person(full_name="Synthetic holder"),
            Person(full_name="Synthetic father"),
            Person(full_name="Synthetic mother"),
        )
        save(holder, father, mother)
        floater = Policy(
            policyholder_id=holder.id,
            insurer_name="Synthetic insurer",
            display_name="Family policy",
        )
        individual = Policy(
            policyholder_id=holder.id,
            insurer_name="Synthetic insurer",
            display_name="Individual policy",
        )
        save(floater, individual)
        inr = PolicyPeriod(
            policy_id=floater.id,
            period_number=1,
            start_date=START,
            end_date_exclusive=END,
            currency_code="INR",
        )
        eur = PolicyPeriod(
            policy_id=individual.id,
            period_number=1,
            start_date=START,
            end_date_exclusive=END,
            currency_code="EUR",
        )
        save(inr, eur)
        first = PolicyVersion(
            policy_period_id=inr.id,
            version_number=1,
            effective_from=START,
            version_type="INITIAL",
            status="PUBLISHED",
            published_at=PUBLISHED,
        )
        euro_version = PolicyVersion(
            policy_period_id=eur.id,
            version_number=1,
            effective_from=START,
            version_type="INITIAL",
            status="PUBLISHED",
            published_at=PUBLISHED,
        )
        save(first, euro_version)
        endorsed = PolicyVersion(
            policy_period_id=inr.id,
            version_number=2,
            effective_from=date(2026, 6, 1),
            version_type="ENDORSEMENT",
            status="PUBLISHED",
            published_at=PUBLISHED,
            supersedes_version_id=first.id,
        )
        save(endorsed)
        shared_pool = CoveragePool(
            policy_period_id=inr.id,
            display_name="Family pool",
            pool_type="SHARED",
        )
        individual_pool = CoveragePool(
            policy_period_id=eur.id,
            display_name="Individual pool",
            pool_type="INDIVIDUAL",
            person_id=holder.id,
        )
        save(shared_pool, individual_pool)
        base = CoveragePoolVersion(
            policy_period_id=inr.id,
            coverage_pool_id=shared_pool.id,
            policy_version_id=first.id,
            base_sum_insured_minor=10_000,
        )
        increase = CoveragePoolVersion(
            policy_period_id=inr.id,
            coverage_pool_id=shared_pool.id,
            policy_version_id=endorsed.id,
            base_sum_insured_minor=15_000,
        )
        ind_version = CoveragePoolVersion(
            policy_period_id=eur.id,
            coverage_pool_id=individual_pool.id,
            policy_version_id=euro_version.id,
        )
        save(base, increase, ind_version)
        for version, pool_version in ((first, base), (endorsed, increase)):
            save(
                *(
                    PolicyMember(
                        policy_version_id=version.id,
                        person_id=person.id,
                        coverage_pool_version_id=pool_version.id,
                    )
                    for person in (holder, mother, father)
                )
            )
        save(
            PolicyMember(
                policy_version_id=euro_version.id,
                person_id=holder.id,
                coverage_pool_version_id=ind_version.id,
                relationship_to_holder="SELF",
            )
        )
        utilization = CoverageTransaction(
            coverage_pool_id=shared_pool.id,
            transaction_type="UTILIZATION",
            source_type="USER_REPORTED",
            amount_minor=-1_000,
            effective_date=date(2026, 3, 2),
        )
        claim = Claim(
            person_id=father.id,
            policy_period_id=inr.id,
            claim_reference="SYN-01",
            claim_type="HOSPITALIZATION",
            admission_date=date(2026, 7, 1),
            discharge_date=date(2026, 7, 4),
            claimed_amount_minor=3_500,
            claimed_currency_code="INR",
        )
        jpy_claim = Claim(
            person_id=holder.id,
            policy_period_id=eur.id,
            claim_reference="SYN-02",
            claim_type="HOSPITALIZATION",
            claimed_amount_minor=500,
            claimed_currency_code="JPY",
        )
        save(utilization, claim, jpy_claim)
        bill = Document(
            document_category=DocumentCategory.CLAIM,
            document_type="HOSPITAL_BILL",
            display_name="Synthetic bill",
        )
        schedule = Document(
            document_category=DocumentCategory.POLICY,
            document_type="POLICY_SCHEDULE",
            display_name="Synthetic schedule",
        )
        save(bill, schedule)

        def revision(document, category, number, previous=None):
            source = tmp_path / f"{document.display_name}-{number}.txt"
            source.write_text(f"Synthetic document revision {number}", encoding="utf-8")
            file = app.storage.import_file(source, category)
            return DocumentRevision(
                document_id=document.id,
                document_category=category,
                revision_number=number,
                storage_id=file.storage_id,
                relative_path=file.relative_path.as_posix(),
                original_filename=file.original_filename,
                file_size_bytes=file.size_bytes,
                sha256=file.sha256,
                supersedes_revision_id=previous,
            )

        bill1 = revision(bill, DocumentCategory.CLAIM, 1)
        schedule1 = revision(schedule, DocumentCategory.POLICY, 1)
        save(bill1, schedule1)
        bill2 = revision(bill, DocumentCategory.CLAIM, 2, bill1.id)
        save(bill2)
        save(
            ClaimDocument(claim_id=claim.id, document_id=bill.id),
            PolicyDocument(
                policy_version_id=first.id,
                document_id=schedule.id,
                document_revision_id=schedule1.id,
            ),
        )
        settlement = ClaimSettlement(
            claim_id=claim.id,
            outcome="PARTIALLY_APPROVED",
            settled_amount_minor=2_000,
            settlement_currency_code="INR",
            source_type="INSURER_DOCUMENT",
            source_revision_id=bill2.id,
        )
        euro_settlement = ClaimSettlement(
            claim_id=jpy_claim.id,
            outcome="UNKNOWN",
            source_type="USER_REPORTED",
        )
        save(settlement, euro_settlement)

    return SimpleNamespace(
        holder=holder,
        father=father,
        mother=mother,
        floater=floater,
        inr=inr,
        eur=eur,
        first=first,
        endorsed=endorsed,
        euro_version=euro_version,
        base=base,
        ind_version=ind_version,
        shared_pool=shared_pool,
        individual_pool=individual_pool,
        claim=claim,
        jpy_claim=jpy_claim,
        bill=bill,
        schedule=schedule,
        bill1=bill1,
        bill2=bill2,
        schedule1=schedule1,
        utilization=utilization,
        settlement=settlement,
        euro_settlement=euro_settlement,
    )

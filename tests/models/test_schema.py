import os
import subprocess
import sys
import warnings
from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest
from claimiq.core.database import Base
from claimiq.models import (
    Claim,
    ClaimDocument,
    CoveragePool,
    CoveragePoolVersion,
    CoverageTransaction,
    Currency,
    DocumentRevision,
    Person,
    PolicyDocument,
    PolicyMember,
    PolicyPeriod,
    PolicyVersion,
)
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError, StatementError
from sqlalchemy.orm import configure_mappers, selectinload

TABLES = {
    "policy_printed_clause_anchors",
    "policy_printed_clause_keys",
    "policy_refinement_windows",
    "policy_retrieval_manifests",
    "policy_retrieval_manifest_entries",
    "policy_index_catalog",
    "policy_chunk_index_state",
    "policy_chunk_generations",
    "policy_chunks",
    "policy_chunk_spans",
    "policy_chunk_receipts",
    "document_extractions",
    "extracted_pages",
    "extracted_segments",
    "structured_extractions",
    "extraction_evidence",
    "evaluation_runs",
    "evaluation_evidence_batches",
    "evaluation_snapshots",
    "reasoning_tasks",
    "currencies",
    "persons",
    "policies",
    "policy_periods",
    "policy_versions",
    "coverage_history_attestations",
    "coverage_history_revisions",
    "coverage_pools",
    "coverage_pool_versions",
    "policy_members",
    "coverage_transactions",
    "claims",
    "claim_settlements",
    "documents",
    "document_revisions",
    "policy_documents",
    "claim_documents",
}


def test_import_does_not_create_workspace(tmp_path):
    root = tmp_path / "untouched"
    subprocess.run(
        [
            sys.executable,
            "-W",
            "error",
            "-c",
            "import claimiq.models; from sqlalchemy.orm import configure_mappers; "
            "configure_mappers()",
        ],
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(root)},
        check=True,
    )
    assert not root.exists()


def test_schema_and_mappers(app):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        configure_mappers()

    assert set(Base.metadata.tables) == TABLES
    inspector = inspect(app.database.engine)
    assert set(inspector.get_table_names()) == TABLES
    for table in TABLES:
        assert inspector.get_pk_constraint(table)["name"] == f"pk_{table}"
        for constraint in inspector.get_foreign_keys(table):
            assert constraint["name"]
            assert constraint["options"]["ondelete"] == "RESTRICT"
        for constraint in inspector.get_check_constraints(table):
            assert constraint["name"].startswith(f"ck_{table}_")
    with app.database.session() as session:
        assert session.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        assert session.execute(text("PRAGMA foreign_key_check")).all() == []


def test_uuid_and_utc_timestamp_round_trip(app):
    date_with_offset = datetime(2026, 1, 1, 10, tzinfo=timezone(timedelta(hours=5)))
    person = Person(full_name="Synthetic person", created_at=date_with_offset)
    with app.database.transaction() as session:
        session.add(person)
    with app.database.session() as session:
        loaded = session.get(Person, person.id)
        assert isinstance(loaded.id, UUID) and loaded.id.version == 4
        assert loaded.created_at == datetime(2026, 1, 1, 5, tzinfo=UTC)
        assert loaded.created_at.tzinfo is UTC
        assert loaded.updated_at.tzinfo is UTC
    with pytest.raises(StatementError, match="must include a timezone"):
        with app.database.transaction() as session:
            session.add(
                Person(full_name="Naive timestamp", created_at=datetime(2026, 1, 1))
            )


def test_international_claim_snapshot_and_ledger(app, graph):
    with app.database.session() as session:
        currencies = dict(
            session.execute(select(Currency.code, Currency.minor_unit)).all()
        )
        assert currencies == {"INR": 2, "EUR": 2, "USD": 2, "JPY": 0, "KWD": 3}
        version = session.scalar(
            select(PolicyVersion)
            .where(PolicyVersion.id == graph.endorsed.id)
            .options(
                selectinload(PolicyVersion.supersedes),
                selectinload(PolicyVersion.members).selectinload(
                    PolicyMember.coverage_pool_version
                ),
            )
        )
        assert version.supersedes.id == graph.first.id
        assert {member.person_id for member in version.members} == {
            graph.holder.id,
            graph.father.id,
            graph.mother.id,
        }
        assert {
            member.coverage_pool_version.policy_version_id for member in version.members
        } == {version.id}
        with pytest.raises(InvalidRequestError, match="lazy='raise'"):
            _ = version.period

        pool = session.get(
            type(graph.shared_pool),
            graph.shared_pool.id,
            options=[
                selectinload(CoveragePool.versions),
                selectinload(CoveragePool.transactions),
            ],
        )
        assert {
            row.policy_version_id: row.base_sum_insured_minor for row in pool.versions
        } == {
            graph.first.id: 10_000,
            graph.endorsed.id: 15_000,
        }
        assert [entry.amount_minor for entry in pool.transactions] == [-1_000]
        assert pool.history_status == "UNKNOWN"
        assert graph.ind_version.base_sum_insured_minor is None
        assert (
            session.scalar(select(func.count()).select_from(CoverageTransaction)) == 1
        )

        claim = session.get(
            Claim,
            graph.jpy_claim.id,
            options=[selectinload(Claim.policy_period)],
        )
        assert (claim.claimed_amount_minor, claim.claimed_currency_code) == (500, "JPY")
        assert claim.policy_period.currency_code == "EUR"
        assert claim.status == "DRAFT"

        revision = session.get(
            DocumentRevision,
            graph.bill2.id,
            options=[
                selectinload(DocumentRevision.document),
                selectinload(DocumentRevision.supersedes),
            ],
        )
        assert revision.supersedes.id == graph.bill1.id
        assert revision.document.id == graph.bill.id
        assert app.storage.lookup(
            revision.document_category, revision.storage_id
        ).is_file()
        assert graph.settlement.source_revision_id == revision.id
        assert graph.settlement.settled_amount_minor == 2_000


@pytest.mark.parametrize(
    ("row", "field", "value", "constraint"),
    [
        ("holder", "full_name", lambda g: "\t\u2003", "ck_persons_full_name_length"),
        ("holder", "full_name", lambda g: "x" * 256, "ck_persons_full_name_length"),
        ("inr", "period_number", lambda g: 0, "ck_policy_periods_period_number_range"),
        (
            "inr",
            "start_date",
            lambda g: g.inr.end_date_exclusive,
            "ck_policy_periods_valid_dates",
        ),
        ("inr", "currency_code", lambda g: "XXX", "FOREIGN KEY constraint failed"),
        (
            "inr",
            "jurisdiction_country_code",
            lambda g: "in",
            "ck_policy_periods_jurisdiction_country_format",
        ),
        (
            "inr",
            "jurisdiction_subdivision",
            lambda g: "MH",
            "ck_policy_periods_subdivision_requires_country",
        ),
        (
            "first",
            "published_at",
            lambda g: None,
            "ck_policy_versions_publication_status",
        ),
        ("first", "status", lambda g: "DRAFT", "ck_policy_versions_publication_status"),
        (
            "endorsed",
            "supersedes_version_id",
            lambda g: g.euro_version.id,
            "FOREIGN KEY constraint failed",
        ),
        (
            "endorsed",
            "supersedes_version_id",
            lambda g: g.endorsed.id,
            "ck_policy_versions_no_self_supersession",
        ),
        (
            "shared_pool",
            "person_id",
            lambda g: g.father.id,
            "ck_coverage_pools_owner_matches_type",
        ),
        (
            "individual_pool",
            "person_id",
            lambda g: None,
            "ck_coverage_pools_owner_matches_type",
        ),
        (
            "shared_pool",
            "history_status",
            lambda g: "COMPLETE",
            "ck_coverage_pools_complete_history_as_of",
        ),
        (
            "base",
            "base_sum_insured_minor",
            lambda g: -1,
            "ck_coverage_pool_versions_base_sum_insured_minor_range",
        ),
        (
            "base",
            "coverage_pool_id",
            lambda g: g.individual_pool.id,
            "FOREIGN KEY constraint failed",
        ),
        (
            "base",
            "policy_version_id",
            lambda g: g.euro_version.id,
            "FOREIGN KEY constraint failed",
        ),
        (
            "claim",
            "claimed_amount_minor",
            lambda g: -1,
            "ck_claims_claimed_amount_minor_range",
        ),
        (
            "claim",
            "claimed_amount_minor",
            lambda g: 1.5,
            "ck_claims_claimed_amount_minor_range",
        ),
        (
            "claim",
            "claimed_currency_code",
            lambda g: None,
            "ck_claims_claimed_money_pair",
        ),
        (
            "claim",
            "discharge_date",
            lambda g: date(2025, 1, 1),
            "ck_claims_hospitalization_dates",
        ),
        ("claim", "claim_reference", lambda g: " ", "ck_claims_claim_reference_length"),
        (
            "claim",
            "claim_reference",
            lambda g: g.jpy_claim.claim_reference,
            "UNIQUE constraint failed",
        ),
        (
            "settlement",
            "settled_amount_minor",
            lambda g: None,
            "ck_claim_settlements_settlement_money_pair",
        ),
        (
            "settlement",
            "settled_amount_minor",
            lambda g: -1,
            "ck_claim_settlements_settled_amount_minor_range",
        ),
        (
            "settlement",
            "supersedes_settlement_id",
            lambda g: g.euro_settlement.id,
            "FOREIGN KEY constraint failed",
        ),
        (
            "settlement",
            "supersedes_settlement_id",
            lambda g: g.settlement.id,
            "ck_claim_settlements_no_self_supersession",
        ),
        (
            "settlement",
            "source_revision_id",
            lambda g: None,
            "ck_claim_settlements_insurer_document_evidence",
        ),
        (
            "bill",
            "document_type",
            lambda g: "POLICY_WORDING",
            "ck_documents_category_matches_type",
        ),
        ("bill2", "sha256", lambda g: "z" * 64, "ck_document_revisions_sha256_format"),
        ("bill2", "sha256", lambda g: "a" * 63, "ck_document_revisions_sha256_format"),
        (
            "bill2",
            "relative_path",
            lambda g: "C:/synthetic.txt",
            "ck_document_revisions_canonical_relative_path",
        ),
        (
            "bill2",
            "supersedes_revision_id",
            lambda g: g.schedule1.id,
            "FOREIGN KEY constraint failed",
        ),
        (
            "bill2",
            "file_size_bytes",
            lambda g: -1,
            "ck_document_revisions_file_size_bytes_range",
        ),
        ("bill2", "revision_number", lambda g: 1, "UNIQUE constraint failed"),
        (
            "utilization",
            "amount_minor",
            lambda g: 1,
            "ck_coverage_transactions_utilization_negative",
        ),
        (
            "utilization",
            "amount_minor",
            lambda g: 0,
            "ck_coverage_transactions_amount_minor_range",
        ),
        (
            "utilization",
            "transaction_type",
            lambda g: "RESTORATION",
            "ck_coverage_transactions_restoration_positive",
        ),
        (
            "utilization",
            "transaction_type",
            lambda g: "REVERSAL",
            "ck_coverage_transactions_reversal_reference",
        ),
        (
            "utilization",
            "reverses_transaction_id",
            lambda g: g.utilization.id,
            "CHECK constraint failed",
        ),
        (
            "utilization",
            "source_type",
            lambda g: "INSURER_DOCUMENT",
            "ck_coverage_transactions_insurer_document_evidence",
        ),
    ],
)
def test_row_and_scoped_constraints(app, graph, row, field, value, constraint):
    target = getattr(graph, row)
    with pytest.raises(IntegrityError, match=constraint):
        with app.database.transaction() as session:
            loaded = session.get(type(target), target.id)
            setattr(loaded, field, value(graph))
            session.flush()


@pytest.mark.parametrize(
    ("code", "precision", "constraint"),
    [
        ("usd", 2, "ck_currencies_code_format"),
        ("USD\0", 2, "ck_currencies_code_format"),
        ("ZZZ", 5, "ck_currencies_minor_unit_range"),
    ],
)
def test_currency_reference_value_checks(app, code, precision, constraint):
    with pytest.raises(IntegrityError, match=constraint):
        with app.database.transaction() as session:
            session.add(
                Currency(code=code, name="Synthetic currency", minor_unit=precision)
            )


def test_enum_check_enforced_even_for_raw_sql(app, graph):
    with pytest.raises(IntegrityError, match="ck_claims_status"):
        with app.database.transaction() as session:
            session.execute(text("UPDATE claims SET status = 'APPROVED'"))


@pytest.mark.parametrize(
    ("factory", "constraint"),
    [
        (
            lambda g: PolicyPeriod(
                policy_id=g.floater.id,
                period_number=1,
                start_date=g.inr.start_date,
                end_date_exclusive=g.inr.end_date_exclusive,
                currency_code="USD",
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: PolicyVersion(
                policy_period_id=g.inr.id,
                version_number=1,
                effective_from=g.inr.start_date,
                version_type="INITIAL",
                status="DRAFT",
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: CoveragePool(
                policy_period_id=g.inr.id,
                pool_type="SHARED",
                display_name="Other",
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: CoveragePool(
                policy_period_id=g.eur.id,
                pool_type="INDIVIDUAL",
                person_id=g.holder.id,
                display_name="Other",
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: PolicyMember(
                policy_version_id=g.first.id,
                person_id=g.holder.id,
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: PolicyMember(
                policy_version_id=g.euro_version.id,
                person_id=g.mother.id,
                coverage_pool_version_id=g.base.id,
            ),
            "FOREIGN KEY constraint failed",
        ),
        (
            lambda g: CoveragePoolVersion(
                policy_period_id=g.inr.id,
                coverage_pool_id=g.shared_pool.id,
                policy_version_id=g.first.id,
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: PolicyDocument(
                policy_version_id=g.endorsed.id,
                document_id=g.schedule.id,
                document_revision_id=g.bill1.id,
            ),
            "FOREIGN KEY constraint failed",
        ),
        (
            lambda g: PolicyDocument(
                policy_version_id=g.first.id,
                document_id=g.schedule.id,
                document_revision_id=g.schedule1.id,
            ),
            "UNIQUE constraint failed",
        ),
        (
            lambda g: ClaimDocument(
                claim_id=g.jpy_claim.id,
                document_id=g.bill.id,
            ),
            "UNIQUE constraint failed",
        ),
    ],
)
def test_scoped_insert_constraints(app, graph, factory, constraint):
    with pytest.raises(IntegrityError, match=constraint):
        with app.database.transaction() as session:
            session.add(factory(graph))


def test_reversals_are_unique_and_stay_in_their_pool(app, graph):
    def reverse(pool_id):
        return CoverageTransaction(
            coverage_pool_id=pool_id,
            transaction_type="REVERSAL",
            amount_minor=1_000,
            effective_date=date(2026, 7, 1),
            source_type="USER_REPORTED",
            reverses_transaction_id=graph.utilization.id,
        )

    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        with app.database.transaction() as session:
            session.add(reverse(graph.individual_pool.id))
    with app.database.transaction() as session:
        session.add(reverse(graph.shared_pool.id))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
        with app.database.transaction() as session:
            session.add(reverse(graph.shared_pool.id))


def test_storage_identity_is_category_scoped(app, graph):
    def revision(category, document_id, number, storage_id=graph.bill1.storage_id):
        directory = "policies" if category == "policy" else "claims"
        return DocumentRevision(
            document_id=document_id,
            document_category=category,
            revision_number=number,
            storage_id=storage_id,
            relative_path=f"documents/{directory}/{storage_id}",
            original_filename="duplicate-content.txt",
            file_size_bytes=graph.bill1.file_size_bytes,
            sha256=graph.bill1.sha256,
        )

    with app.database.transaction() as session:
        session.add(revision("policy", graph.schedule.id, 2))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
        with app.database.transaction() as session:
            session.add(revision("claim", graph.bill.id, 3))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        with app.database.transaction() as session:
            session.add(revision("policy", graph.bill.id, 3, "f" * 32 + ".txt"))


def test_restrict_delete_even_with_children_loaded(app, graph):
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        with app.database.transaction() as session:
            holder = session.get(
                Person,
                graph.holder.id,
                options=[selectinload(Person.policies)],
            )
            assert holder.policies
            session.delete(holder)
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        with app.database.transaction() as session:
            session.delete(session.get(Currency, "INR"))
    with app.database.transaction() as session:
        session.get(Currency, "INR").is_active = False
    with app.database.session() as session:
        assert session.get(PolicyPeriod, graph.inr.id).currency_code == "INR"
        assert session.get(Currency, "INR").is_active is False

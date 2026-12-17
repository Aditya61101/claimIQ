from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager
from claimiq.domain.money import MAX_MINOR_AMOUNT, Money
from claimiq.evaluation.reimbursement.assembly import _policies
from claimiq.evaluation.reimbursement.budgets import ArtifactLimit
from claimiq.evaluation.snapshots import _movement_totals
from claimiq.models import CoverageTransaction, PolicyPeriod, PolicyVersion
from claimiq.policy_intelligence.retrieval_contracts import PublishedScope, SealManifest
from claimiq.repositories.policy import PolicyRepository
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    MemberInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)
from claimiq.services.policy_scopes import catalog, resolve
from sqlalchemy import event


@pytest.fixture
def app(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    MigrationManager(settings).upgrade_to_head()
    with create_application(settings) as app:
        yield app


def _policy(app):
    svc = app.services
    person = svc.people.create(PersonInput(full_name="Synthetic person"))
    policy = svc.policies.register(
        PolicyInput(
            display_name="Synthetic policy",
            insurer_name="Synthetic insurer",
            period=PeriodInput(
                start_date="2026-01-01",
                end_date_exclusive="2027-01-01",
                currency_code="INR",
            ),
        )
    )
    pool = svc.coverage.create_pool(policy.period.id, "Shared")
    svc.policies.set_entitlement(policy.version.id, pool.id, Money(100_000, "INR"))
    svc.policies.set_member(
        policy.version.id, MemberInput(person_id=person.id, coverage_pool_id=pool.id)
    )
    svc.policies.publish(policy.version.id)
    return person, policy, pool


def test_streamed_movement_totals_match_exact_reference_at_every_date(app):
    person, policy, pool = _policy(app)
    other = app.services.coverage.create_pool(
        policy.period.id, "Individual", person_id=person.id
    )
    days = (date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1))
    movements = [
        (pool.id, date(2026, 1, 1), MAX_MINOR_AMOUNT),
        (pool.id, days[0], MAX_MINOR_AMOUNT),
        (pool.id, date(2026, 2, 2), -MAX_MINOR_AMOUNT),
        (pool.id, days[1], -MAX_MINOR_AMOUNT),
        (pool.id, date(2026, 4, 2), 500),
        (other.id, days[2], -92),
        *((pool.id, days[2], i + 1) for i in range(600)),
    ]
    with app.database.transaction() as session:
        session.add_all(
            CoverageTransaction(
                coverage_pool_id=identifier,
                effective_date=day,
                amount_minor=amount,
                transaction_type="RESTORATION" if amount > 0 else "UTILIZATION",
                source_type="USER_REPORTED",
            )
            for identifier, day, amount in movements
        )
    pools = {pool.id, other.id}
    with app.database.session() as session:
        totals = _movement_totals(session, pools, days)
    assert totals == {
        identifier: {
            day: sum(
                amount
                for pool_id, when, amount in movements
                if pool_id == identifier and when <= day
            )
            for day in days
        }
        for identifier in pools
    }
    assert totals[pool.id][days[0]] == 2 * MAX_MINOR_AMOUNT
    assert totals[pool.id][days[1]] == 0


def test_published_version_limit_is_enforced_before_assembly(app):
    person, policy, _ = _policy(app)
    with app.database.transaction() as session:
        # Seed a large inventory directly so the test isolates read limits.
        session.add_all(
            PolicyVersion(
                policy_period_id=policy.period.id,
                version_number=number,
                effective_from=date(2026, 1, 1),
                version_type="CORRECTION",
                status="PUBLISHED",
                published_at=datetime.now(UTC),
                supersedes_version_id=policy.version.id,
            )
            for number in range(2, 1001)
        )
    with app.database.session() as session:
        period = session.get(PolicyPeriod, policy.period.id)
        rows = PolicyRepository(session).published(period.id, limit=65)
        assert [row.version_number for row in rows] == list(range(1000, 935, -1))
        with pytest.raises(ArtifactLimit) as error:
            _policies(
                session, SimpleNamespace(person_id=person.id), [period], "INR", ()
            )
        assert error.value.budget == {
            "artifact": "published_versions_per_period",
            "limit_count": 64,
        }


def test_published_manifest_resolution_loads_inventory_once(app):
    _, policy, _ = _policy(app)
    manifest = app.services.policy_retrieval.seal_manifest(
        SealManifest(policy_version_id=policy.version.id, selections=())
    )
    scope = PublishedScope(policy_version_id=policy.version.id, manifest_id=manifest.id)
    queries = []

    def collect(_conn, _cursor, statement, *_):
        queries.append(statement.lower())

    event.listen(app.database.engine, "before_cursor_execute", collect)
    try:
        with app.database.session() as session:
            result = resolve(session, scope, catalog(session))
        assert result.manifest_digest == manifest.digest
        assert result.pins == ()
        assert sum("from policy_documents" in q for q in queries) == 1
        assert sum("from policy_retrieval_manifest_entries" in q for q in queries) == 1
    finally:
        event.remove(app.database.engine, "before_cursor_execute", collect)


def test_currency_mismatch_does_not_accept_selected_manifest(app):
    person, policy, _ = _policy(app)
    manifest = app.services.policy_retrieval.seal_manifest(
        SealManifest(policy_version_id=policy.version.id, selections=())
    )
    scope = PublishedScope(policy_version_id=policy.version.id, manifest_id=manifest.id)
    claim = SimpleNamespace(person_id=person.id)
    with app.database.session() as session:
        period = session.get(PolicyPeriod, policy.period.id)
        periods, pools, entitlements, issues = _policies(
            session, claim, [period], "JPY", ()
        )
        assert periods == pools == entitlements == ()
        assert [item.code for item in issues] == ["POLICY_CURRENCY_MISMATCH"]
        with pytest.raises(DomainError) as error:
            _policies(session, claim, [period], "JPY", (scope,))
        assert error.value.code is ErrorCode.DOMAIN_INVALID

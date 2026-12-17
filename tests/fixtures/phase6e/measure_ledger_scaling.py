"""Synthetic microbenchmark; no timing thresholds or real customer data."""

from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from tracemalloc import get_traced_memory, start, stop

from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager
from claimiq.evaluation.snapshots import _movement_totals
from claimiq.models import CoverageTransaction
from claimiq.services.contracts import PeriodInput, PersonInput, PolicyInput
from sqlalchemy import insert, select

MOVEMENTS = 20_000


def _previous_totals(session, pools, days):
    """The former full-ledger materialization and repeated summation."""
    movements = defaultdict(list)
    for pool_id, day, amount in session.execute(
        select(
            CoverageTransaction.coverage_pool_id,
            CoverageTransaction.effective_date,
            CoverageTransaction.amount_minor,
        )
        .where(
            CoverageTransaction.coverage_pool_id.in_(pools),
            CoverageTransaction.effective_date <= days[-1],
        )
        .order_by(CoverageTransaction.effective_date)
    ):
        movements[pool_id].append((day, amount))
    return {
        pool: {
            day: sum(amount for when, amount in movements[pool] if when <= day)
            for day in days
        }
        for pool in pools
    }


def main():
    with TemporaryDirectory() as folder:
        settings = Settings(data_dir=Path(folder).resolve())
        MigrationManager(settings).upgrade_to_head()
        with create_application(settings) as app:
            svc = app.services
            person = svc.people.create(PersonInput(full_name="Synthetic"))
            policy = svc.policies.register(
                PolicyInput(
                    display_name="Synthetic",
                    insurer_name="Synthetic",
                    period=PeriodInput(
                        start_date="2026-01-01",
                        end_date_exclusive="2027-01-01",
                        currency_code="INR",
                    ),
                )
            )
            shared = svc.coverage.create_pool(policy.period.id, "Shared")
            individual = svc.coverage.create_pool(
                policy.period.id, "Individual", person_id=person.id
            )
            pools = {shared.id, individual.id}
            begin = date(2026, 1, 1)
            days = tuple(begin + timedelta(days=i * 5) for i in range(64))
            with app.database.transaction() as session:
                session.execute(
                    insert(CoverageTransaction),
                    [
                        {
                            "coverage_pool_id": (shared.id, individual.id)[i % 2],
                            "effective_date": begin + timedelta(days=(i * 13) % 316),
                            "amount_minor": -100 if i % 3 else 50,
                            "transaction_type": "UTILIZATION"
                            if i % 3
                            else "RESTORATION",
                            "source_type": "USER_REPORTED",
                        }
                        for i in range(MOVEMENTS)
                    ],
                )
            with app.database.session() as session:
                expected = _previous_totals(session, pools, days)
                assert _movement_totals(session, pools, days) == expected
                for label, fn in (
                    ("previous", _previous_totals),
                    ("streamed", _movement_totals),
                ):
                    samples = []
                    for _ in range(5):
                        before = perf_counter()
                        assert fn(session, pools, days) == expected
                        samples.append((perf_counter() - before) * 1000)
                    start()
                    try:
                        assert fn(session, pools, days) == expected
                        _, peak = get_traced_memory()
                    finally:
                        stop()
                    print(
                        f"{label}: median={median(samples):.2f} ms, "
                        f"peak traced={peak / 1024 / 1024:.2f} MiB"
                    )


if __name__ == "__main__":
    main()

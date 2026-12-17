"""Owner-only setup of the dated, synthetic Test B/D ledger movements.

No general ledger writes are exposed to the host. Review actual pinned fixture
evidence and the operator's confirmation separately before recording history.
"""

import argparse
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.mcp.workspace import isolated_workspace
from claimiq.services.contracts import HistoryAttestationInput, MovementInput, Page

if __package__:
    from .handoff import KIND, SOURCE
else:
    from handoff import KIND, SOURCE


@dataclass(frozen=True)
class Source:
    policy_number: str
    member: str
    pool_type: str
    attachment: str
    entitlement: int
    movement: int
    effective_date: date
    cutoff: date


# Only factual dated movements and completeness dates from the public fixtures.
# E deliberately has no dated utilization record or complete-history authority.
SOURCES = {
    "B": Source(
        "GF-ASTER-26",
        "Aster Sample",
        "INDIVIDUAL",
        "B-ledger.txt",
        2_000_000,
        -1_680_000,
        date(2026, 2, 13),
        date(2026, 3, 11),
    ),
    "D": Source(
        "GF-DELTA",
        "Delta Example",
        "SHARED",
        "D-schedule-ledger.txt",
        1_000_000,
        -400_000,
        date(2026, 1, 22),
        date(2026, 5, 10),
    ),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def workspace(handoff):
    require(handoff.is_absolute(), "Choose the explicit absolute handoff directory.")
    require(
        json.loads((handoff / "manifest.json").read_text(encoding="utf-8"))["kind"]
        == KIND,
        "Use the generated Phase 6E manual handoff.",
    )
    settings = Settings(data_dir=handoff / "workspace")
    require(
        isolated_workspace(settings), "MCP must designate this synthetic workspace."
    )
    require(
        MigrationManager(settings).inspect().status == SchemaStatus.CURRENT,
        "Initialize through MCP before owner-only ledger setup.",
    )
    return settings


def operate(
    app,
    case,
    policy_id,
    version_id,
    pool_id,
    revision_id,
    *,
    action="review",
    owner_confirmed=False,
    review_digest=None,
):
    require(action in {"review", "post", "attest"}, "Unknown action.")
    require(
        action == "review" or owner_confirmed is True,
        "The owner must explicitly authorize the exact write.",
    )
    source = SOURCES[case]
    svc = app.services
    policy = svc.policies.get(policy_id)
    review = svc.coverage.review_history(pool_id, source.cutoff)
    pool = review.pool
    period = next(
        (
            item
            for item in svc.policies.periods(policy_id, page=Page(limit=100))
            if item.id == pool.policy_period_id
        ),
        None,
    )
    require(
        period is not None and policy.archived_at is None,
        "The supplied pool does not belong to this active policy.",
    )
    numbers = {n for n in (policy.policy_number, period.policy_number) if n is not None}
    require(numbers == {source.policy_number}, "Wrong fixture policy number.")
    require(
        period.currency_code == review.currency_code == "INR"
        and period.start_date == date(2026, 1, 1)
        and period.end_date_exclusive == date(2027, 1, 1),
        "Wrong fixture period or currency.",
    )
    require(pool.pool_type == source.pool_type, "Wrong fixture pool type.")
    resolved = svc.policies.resolve(policy_id, source.cutoff)
    require(
        resolved is not None and resolved.id == version_id,
        "Select the exact published cutoff version.",
    )
    snapshot = svc.policies.version(version_id)
    entitlements = [
        item for item in snapshot.entitlements if item.coverage_pool_id == pool_id
    ]
    require(
        len(entitlements) == 1
        and entitlements[0].base_sum_insured_minor == source.entitlement,
        "Wrong fixture entitlement.",
    )
    members = [
        member
        for member in snapshot.members
        if member.coverage_pool_version_id == entitlements[0].id
    ]
    names = {svc.people.get(member.person_id).full_name for member in members}
    require(
        len(members) == 1 and names == {source.member},
        "Wrong fixture member or pool assignment.",
    )
    if case == "B":
        require(
            pool.person_id == members[0].person_id
            and members[0].membership_number == "A-290",
            "Wrong individual membership.",
        )
    else:
        require(pool.person_id is None, "D must use its shared pool.")
    revision = svc.documents.revision(revision_id)
    expected = (SOURCE / source.attachment).read_bytes()
    require(
        revision.original_filename == source.attachment
        and hashlib.sha256(expected).hexdigest() == revision.sha256
        and revision.file_size_bytes == len(expected)
        and any(pin.document_revision_id == revision_id for pin in snapshot.documents),
        "The exact synthetic ledger attachment must be pinned in the cutoff version.",
    )
    app.storage.verify(
        revision.document_category,
        revision.storage_id,
        size=revision.file_size_bytes,
        checksum=revision.sha256,
    )
    data = MovementInput(
        transaction_type="UTILIZATION",
        amount_minor=source.movement,
        effective_date=source.effective_date,
        source_type="USER_REPORTED",
        source_revision_id=revision_id,
        external_reference=f"phase6e-manual-{case}-dated-ledger-v1",
        notes="Owner-approved synthetic reported prior utilization.",
    )
    movements = svc.coverage.movements(pool_id, page=Page(limit=2))
    require(
        len(movements) <= 1
        and all(
            all(getattr(row, key) == value for key, value in data.model_dump().items())
            for row in movements
        ),
        "Unexpected movements exist. Stop; do not overwrite history.",
    )
    if action == "post":
        require(
            movements or review.active_attestation_id is None,
            "History was already attested without the expected movement.",
        )
        svc.coverage.record(pool_id, data, retry_existing=True, expected_currency="INR")
        review = svc.coverage.review_history(pool_id, source.cutoff)
    elif action == "attest":
        require(
            len(movements) == 1
            and review.movement_count == 1
            and review.movements_total.amount_minor == source.movement,
            "Record and review exactly the dated fixture movement first.",
        )
        require(
            review.active_attestation_id is None,
            "An attestation already exists; inspect review rather than replacing it.",
        )
        require(
            review_digest == review.review_digest,
            "The history review digest changed. Review it and confirm again.",
        )
        svc.coverage.attest_history(
            pool_id,
            HistoryAttestationInput(
                operation_id=uuid5(NAMESPACE_URL, f"claimiq:{pool_id}:{review_digest}"),
                currency_code="INR",
                cutoff=source.cutoff,
                review_digest=review_digest,
                basis=f"Owner reviewed {source.attachment} "
                "synthetic history through cutoff.",
                confirmed=True,
            ),
        )
        review = svc.coverage.review_history(pool_id, source.cutoff)
    return {
        "case": case,
        "policy_id": str(policy_id),
        "cutoff_version_id": str(version_id),
        "ledger_revision_id": str(revision_id),
        "proposed_movement": data.model_dump(mode="json"),
        "review": review.model_dump(mode="json"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handoff", type=Path, required=True)
    parser.add_argument("--case", choices=SOURCES, required=True)
    for name in ("policy-id", "version-id", "pool-id", "revision-id"):
        parser.add_argument(f"--{name}", type=UUID, required=True)
    parser.add_argument(
        "--action", choices=("review", "post", "attest"), default="review"
    )
    parser.add_argument("--owner-confirmed", action="store_true")
    parser.add_argument("--review-digest")
    args = parser.parse_args()
    with create_application(workspace(args.handoff)) as app:
        result = operate(
            app,
            args.case,
            args.policy_id,
            args.version_id,
            args.pool_id,
            args.revision_id,
            action=args.action,
            owner_confirmed=args.owner_confirmed,
            review_digest=args.review_digest,
        )
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

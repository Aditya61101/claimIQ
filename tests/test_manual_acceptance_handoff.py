"""Exercise the owner setup, not the held-out host reasoning cases."""

import hashlib
import json
from datetime import date
from uuid import uuid4

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode
from claimiq.core.migrations import MigrationManager
from claimiq.domain.enums import PolicyVersionType
from claimiq.domain.money import Money
from claimiq.mcp.workspace import designate_demo
from claimiq.services.common import DomainError
from claimiq.services.contracts import (
    DocumentInput,
    MemberInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)

from fixtures.phase6e.manual import handoff, ledger


def test_handoff_is_empty_workspace_and_only_case_sources(tmp_path):
    destination = handoff.stage(tmp_path / "isolated")
    assert not any((destination / "workspace").iterdir())
    manifest = json.loads((destination / "manifest.json").read_text())
    assert manifest["kind"] == handoff.KIND
    assert set(manifest["cases"]) == set(handoff.CASES)
    for case, names in handoff.CASES.items():
        folder = destination / case
        assert {p.name for p in (folder / "attachments").iterdir()} == set(names)
        assert set(manifest["cases"][case]) == set(names)
        for name in names:
            path = folder / "attachments" / name
            assert path.read_bytes() == (handoff.SOURCE / name).read_bytes()
            assert (
                manifest["cases"][case][name]
                == hashlib.sha256(path.read_bytes()).hexdigest()
            )
        assert (folder / ".agents/skills/claimiq/SKILL.md").read_bytes() == (
            handoff.SKILL / "SKILL.md"
        ).read_bytes()
        assert not (folder / "owner").exists()
    assert (
        "## Fresh conversation" not in (destination / "F-first/prompt.md").read_text()
    )
    assert (
        "## First conversation" not in (destination / "F-resume/prompt.md").read_text()
    )
    for case in ("B-managed", "D-transition"):
        content = (destination / case / "prompt.md").read_text()
        assert "pause before starting the evaluation" in content
        assert "Do not run owner setup commands yourself" in content
    assert (
        "Do not invent a utilization date"
        in (destination / "E-incomplete/prompt.md").read_text()
    )
    with pytest.raises(FileExistsError):
        handoff.stage(destination)
    with pytest.raises(ValueError, match="designate"):
        ledger.workspace(destination)


@pytest.mark.parametrize("case", ["B", "D"])
def test_source_bound_operator_only_ledger(case, tmp_path):
    destination = handoff.stage(tmp_path / "handoff")
    settings = Settings(data_dir=destination / "workspace")
    assert designate_demo(settings.data_dir)
    with pytest.raises(ValueError, match="Initialize"):
        ledger.workspace(destination)
    MigrationManager(settings).upgrade_to_head()
    source = ledger.SOURCES[case]
    with create_application(ledger.workspace(destination)) as app:
        svc = app.services
        person = svc.people.create(PersonInput(full_name=source.member))
        policy = svc.policies.register(
            PolicyInput(
                display_name=source.policy_number,
                insurer_name="Synthetic",
                policy_number=source.policy_number,
                period=PeriodInput(
                    start_date=date(2026, 1, 1),
                    end_date_exclusive=date(2027, 1, 1),
                    currency_code="INR",
                ),
            )
        )
        pool = svc.coverage.create_pool(
            policy.period.id,
            "Test pool",
            person_id=person.id if case == "B" else None,
        )
        version = policy.version.id
        svc.policies.set_entitlement(version, pool.id, Money(source.entitlement, "INR"))
        svc.policies.set_member(
            version,
            MemberInput(
                person_id=person.id,
                coverage_pool_id=pool.id,
                membership_number="A-290" if case == "B" else None,
            ),
        )
        document = svc.documents.import_policy(
            version,
            handoff.SOURCE / source.attachment,
            DocumentInput(display_name="Synthetic ledger", document_type="OTHER"),
        )
        svc.policies.publish(version)
        if case == "D":
            initial = version
            successor = svc.policies.create_version(
                policy.period.id,
                initial,
                PolicyVersionType.ENDORSEMENT,
                date(2026, 5, 8),
            )
            svc.policies.publish(successor.id)
            version = successor.id
            with pytest.raises(ValueError, match="cutoff version"):
                ledger.operate(
                    app, case, policy.policy.id, initial, pool.id, document.revision.id
                )
        args = (app, case, policy.policy.id, version, pool.id, document.revision.id)
        preview = ledger.operate(*args)
        assert preview["review"]["movement_count"] == 0
        with pytest.raises(ValueError, match="authorize"):
            ledger.operate(*args, action="post")
        with pytest.raises(ValueError, match="fixture movement"):
            ledger.operate(
                *args,
                action="attest",
                owner_confirmed=True,
                review_digest=preview["review"]["review_digest"],
            )
        posted = ledger.operate(*args, action="post", owner_confirmed=True)
        assert posted["review"]["movement_count"] == 1
        assert posted["review"]["active_attestation_id"] is None
        assert ledger.operate(*args, action="post", owner_confirmed=True) == posted
        with pytest.raises(ValueError, match="digest changed"):
            ledger.operate(
                *args, action="attest", owner_confirmed=True, review_digest="0" * 64
            )
        attested = ledger.operate(
            *args,
            action="attest",
            owner_confirmed=True,
            review_digest=posted["review"]["review_digest"],
        )
        assert attested["review"]["active_attestation_id"]
        assert attested["review"]["pool"]["history_status"] == "COMPLETE"
        assert (
            attested["review"]["pool"]["history_as_of_date"]
            == source.cutoff.isoformat()
        )
        assert ledger.operate(*args)["review"] == attested["review"]
        assert len(svc.coverage.movements(pool.id)) == 1
        with pytest.raises(ValueError, match="already exists"):
            ledger.operate(
                *args,
                action="attest",
                owner_confirmed=True,
                review_digest=posted["review"]["review_digest"],
            )
        with pytest.raises(DomainError) as failure:
            ledger.operate(
                app,
                case,
                policy.policy.id,
                version,
                pool.id,
                uuid4(),
                action="post",
                owner_confirmed=True,
            )
        assert failure.value.code == ErrorCode.NOT_FOUND
        assert len(svc.coverage.movements(pool.id)) == 1

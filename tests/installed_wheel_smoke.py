"""Run with the installed wheel's Python from outside the repository."""

import json
import sys
from datetime import date
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

import claimiq
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.database import Base
from claimiq.core.exceptions import IncompatibleSchemaError
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import DocumentType, PolicyVersionType
from claimiq.domain.money import Money
from claimiq.evaluation.contracts import StartManaged, StartQuick
from claimiq.evaluation.types import EvaluationStatus
from claimiq.extraction.ingestion import RawBatch, Segment, SourceUnit, StartExtraction
from claimiq.extraction.structured import (
    EvidenceAnchor,
    EvidenceInput,
    HospitalBill,
    StructuredSubmission,
)
from claimiq.extraction.types import (
    ContentMode,
    ExtractionState,
    Origin,
    UnitState,
    Verification,
)
from claimiq.services.contracts import (
    ClaimInput,
    DocumentInput,
    MemberInput,
    PeriodInput,
    PersonInput,
    PolicyInput,
)


def main() -> None:
    installed = Path(claimiq.__file__).resolve()
    assert installed.is_relative_to(Path(sys.prefix).resolve()), installed
    assert not installed.is_relative_to(Path(__file__).resolve().parents[1])
    snapshot = json.loads(
        files("claimiq.reference_data")
        .joinpath("iso4217_2026_09_17.json")
        .read_text(encoding="utf-8")
    )
    assert len(snapshot["currencies"]) == 155
    assert (
        files("claimiq.migrations.versions")
        .joinpath("r0004_document_extractions.sql")
        .is_file()
    )
    with TemporaryDirectory() as scratch:
        root = Path(scratch).resolve()
        settings = Settings(data_dir=root / "new")
        manager = MigrationManager(settings)
        assert not settings.database_path.exists()
        assert manager.inspect().status is SchemaStatus.UNINITIALIZED
        assert manager.upgrade_to_head().status is SchemaStatus.CURRENT
        with create_application(settings) as app:
            svc = app.services
            with app.database.engine.connect() as connection:
                assert not compare_metadata(
                    MigrationContext.configure(connection), Base.metadata
                )
                assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
            for code, precision in (("INR", 2), ("EUR", 2), ("JPY", 0), ("KWD", 3)):
                assert svc.currencies.get(code).minor_unit == precision
            person = svc.people.create(PersonInput(full_name="Synthetic policyholder"))
            start, mid, end = (date(year, 1, 1) for year in (2026, 2027, 2028))
            reg = svc.policies.register(
                PolicyInput(
                    display_name="Synthetic policy",
                    insurer_name="Synthetic insurer",
                    policyholder_id=person.id,
                    period=PeriodInput(
                        start_date=start, end_date_exclusive=end, currency_code="EUR"
                    ),
                )
            )
            pool = svc.coverage.create_pool(reg.period.id, "Synthetic pool")
            svc.policies.set_entitlement(reg.version.id, pool.id, Money(1000, "EUR"))
            svc.policies.set_member(
                reg.version.id,
                MemberInput(person_id=person.id, coverage_pool_id=pool.id),
            )
            source = root / "synthetic.txt"
            source.write_bytes(b"synthetic wording")
            wording = svc.documents.import_policy(
                reg.version.id,
                source,
                DocumentInput(
                    display_name="Wording", document_type=DocumentType.POLICY_WORDING
                ),
            )
            svc.policies.publish(reg.version.id)
            endorsement = svc.policies.create_version(
                reg.period.id, reg.version.id, PolicyVersionType.ENDORSEMENT, mid
            )
            svc.policies.publish(endorsement.id)
            claim = svc.claims.create(
                ClaimInput(person_id=person.id, claim_reference="WHEEL-SMOKE")
            )
            svc.claims.associate(claim.id, reg.period.id)
            bill = svc.documents.import_claim(
                claim.id,
                source,
                DocumentInput(
                    display_name="Bill", document_type=DocumentType.HOSPITAL_BILL
                ),
            )
            local = svc.extractions.start(wording.revision.id).extraction.id
            assert svc.extractions.run_local(local).coverage.all_units_available
            assert svc.extractions.finalize(local).coverage.indexing_ready
            assert svc.extractions.get_content(local).units[0].origin is Origin.LOCAL
            version = svc.extractions.start(
                bill.revision.id, StartExtraction(mode=ContentMode.EVIDENCE_ONLY)
            ).extraction.id
            raw = RawBatch(
                units=(
                    SourceUnit(
                        position=1,
                        key="document",
                        state=UnitState.EXTRACTED,
                        segments=(Segment(text="Synthetic bill: EUR 10.00"),),
                    ),
                )
            )
            svc.extractions.submit_raw(version, raw)
            quick = svc.evaluations.start(StartQuick(currency_code="EUR", evidence=()))
            managed = svc.evaluations.start(StartManaged(claim_id=claim.id))
        assert manager.upgrade_to_head().status is SchemaStatus.CURRENT
        with create_application(settings) as app:
            svc = app.services
            assert svc.policies.resolve(reg.policy.id, start).id == reg.version.id
            assert svc.policies.resolve(reg.policy.id, mid).id == endorsement.id
            assert svc.policies.version(reg.version.id).documents[
                0
            ].document_revision_id == (wording.revision.id)
            assert svc.claims.get(claim.id).policy_period_id == reg.period.id
            assert (
                svc.documents.lookup(bill.revision.id).read_bytes()
                == b"synthetic wording"
            )
            assert len(Base.metadata.tables) == 23
            assert (
                svc.extractions.submit_raw(version, raw).coverage.submitted_units == 1
            )
            (unit,) = svc.extractions.get_content(version).units
            facts = StructuredSubmission(
                facts=HospitalBill(
                    patient_name="Synthetic patient",
                    hospital_name="Synthetic hospital",
                    currency_code="EUR",
                    reported_billed_minor=1000,
                ),
                evidence=(
                    EvidenceInput(
                        anchor=EvidenceAnchor(
                            unit_id=unit.id, segment_id=unit.segments[0].id
                        ),
                        field_path="/reported_billed_minor",
                        quote="EUR 10.00",
                    ),
                ),
            )
            result = svc.extractions.submit_structured(version, facts)
            assert result.evidence[0].verification is Verification.MATCHED_HOST_CONTENT
            assert (
                svc.extractions.finalize(version).extraction.state
                is ExtractionState.FINALIZED
            )
            assert svc.extractions.get_structured(version) == result
            for run in (quick, managed):
                for kind in ("coverage_limit", "cost_sharing"):
                    task = svc.evaluations.get_pending_task(run.id)
                    assert task.task_type == kind
                    final = svc.evaluations.submit_response(
                        run.id,
                        task.task_id,
                        {"task_type": kind, "task_version": 1, "outcome": "UNKNOWN"},
                    )
                assert final.status is EvaluationStatus.COMPLETED
                assert (
                    svc.evaluations.get_result(run.id).purpose
                    == "workflow_demonstration"
                )

        empty = Settings(data_dir=root / "empty")
        with create_application(empty):
            assert empty.database_path.exists()
            assert (
                MigrationManager(empty).inspect().status is SchemaStatus.UNINITIALIZED
            )
        assert MigrationManager(empty).upgrade_to_head().status is SchemaStatus.CURRENT

        drifted = Settings(data_dir=root / "drifted")
        with create_application(drifted) as app:
            with app.database.engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE unsupported (id INTEGER)")
        incompatible = MigrationManager(drifted)
        assert incompatible.inspect().status is SchemaStatus.UNVERSIONED
        try:
            incompatible.upgrade_to_head()
        except IncompatibleSchemaError:
            pass
        else:
            raise AssertionError("Unversioned schema was accepted")
    print(f"Installed-wheel smoke passed from {installed}")


if __name__ == "__main__":
    main()

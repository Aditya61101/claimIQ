"""Represent supported financial operations without executing policy deductions."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from claimiq.domain.scalars import CalendarDate, Quantity
from claimiq.evaluation.contracts import Contract, MoneyValue

from .diagnostics import RuleViolation
from .values import EvidenceRefs, Key, Refs, Targets, stable_id


class Rate(Contract):
    numerator: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
    denominator: Annotated[int, Field(strict=True, gt=0, le=1_000_000)]

    @model_validator(mode="after")
    def fraction(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("Rates must be between zero and one.")
        return self


class Operation(Contract):
    id: Key
    obligation: Key
    event: Key
    start: CalendarDate | None = None
    end_exclusive: CalendarDate | None = None
    targets: Targets
    basis: Literal["CURRENT_ELIGIBLE", "RECONCILED_NET", "NAMED_OUTPUT"]
    basis_operation: Key | None = None
    depends_on: Refs = ()
    policy_evidence: EvidenceRefs
    claim_evidence: EvidenceRefs
    rounding: Literal[
        "FALLBACK_HALF_UP_V1", "CONTRACT_HALF_UP", "CONTRACT_DOWN", "UNRESOLVED"
    ] = "FALLBACK_HALF_UP_V1"
    allocation: Literal[
        "REPORTING_LARGEST_REMAINDER",
        "CONTRACT_PROPORTIONAL",
        "CONTRACT_LINE",
        "UNRESOLVED",
    ] = "REPORTING_LARGEST_REMAINDER"
    parameter_evidence: Refs = ()
    rounding_evidence: Refs = ()
    allocation_evidence: Refs = ()
    unresolved: Refs = ()
    rounding_scope: Literal["GROUP", "LINE"] = "GROUP"
    limit_to_current: bool = Field(default=False, strict=True)
    headroom_evidence: Refs = ()

    @model_validator(mode="after")
    def event_shape(self) -> Self:
        if (self.basis_operation is not None) != (self.basis == "NAMED_OUTPUT"):
            raise ValueError("A named output requires an operation.")
        if self.basis_operation and self.basis_operation not in self.depends_on:
            raise RuleViolation(
                "named_basis_dependency",
                "depends_on",
                "Include basis_operation in depends_on for a NAMED_OUTPUT basis.",
            )
        if (self.start is None) != (self.end_exclusive is None) or (
            self.start is not None and self.start >= self.end_exclusive
        ):
            raise ValueError("Supply a nonempty half-open interval or an event.")
        if len(set(self.targets)) != len(self.targets) or self.id in self.depends_on:
            raise ValueError("Duplicate targets or self dependency.")
        if self.rounding.startswith("CONTRACT_") and not self.rounding_evidence:
            raise ValueError("Contractual rounding requires evidence.")
        if self.allocation.startswith("CONTRACT_") and not self.allocation_evidence:
            raise ValueError("Contractual allocation requires evidence.")
        if self.rounding_scope == "LINE" and not self.rounding_evidence:
            raise ValueError("Contractual line rounding requires evidence.")
        if self.limit_to_current and not self.headroom_evidence:
            raise ValueError("Bounding earlier-basis deductions requires evidence.")
        return self

    def occurrence_key(self, episode: str) -> str:
        # Key the obligation independently of labels and target partitions.
        bucket = getattr(self, "bucket_date", None)
        return stable_id(
            "occurrence",
            episode,
            self.obligation,
            self.event,
            self.start.isoformat() if self.start else None,
            self.end_exclusive.isoformat() if self.end_exclusive else None,
            bucket.isoformat() if bucket else None,
        )


class Exclude(Operation):
    kind: Literal["EXCLUDE"] = "EXCLUDE"
    exception_evidence: EvidenceRefs


class MoneyLimit(Operation):
    kind: Literal["MONEY_LIMIT"] = "MONEY_LIMIT"
    amount: MoneyValue
    allowance_basis: Literal["OCCURRENCE", "REMAINING", "UNRESOLVED"] = "OCCURRENCE"


class UnitLimit(Operation):
    kind: Literal["UNIT_LIMIT"] = "UNIT_LIMIT"
    amount: MoneyValue
    unit: Literal["DAY", "NIGHT", "SERVICE"]
    quantity: Quantity
    bucket_date: CalendarDate | None = None

    @model_validator(mode="after")
    def bucket(self) -> Self:
        if self.unit in {"DAY", "NIGHT"} and (
            self.bucket_date is None or self.quantity != 1
        ):
            raise ValueError("A daily or nightly cap requires a single dated bucket.")
        if self.quantity <= 0:
            raise ValueError("A unit limit requires positive quantity.")
        return self


class Deductible(Operation):
    kind: Literal["DEDUCTIBLE"] = "DEDUCTIBLE"
    amount: MoneyValue
    occurrence: Literal["CLAIM", "EPISODE", "STATIC_REMAINING"]


class Copay(Operation):
    kind: Literal["COPAY"] = "COPAY"
    patient_share: Rate | None = None
    insurer_share: Rate | None = None

    @model_validator(mode="after")
    def share(self) -> Self:
        if (self.patient_share is None) == (self.insurer_share is None):
            raise ValueError("Supply exactly one patient or insurer share.")
        return self


class ProportionateReduction(Operation):
    kind: Literal["PROPORTIONATE_REDUCTION"] = "PROPORTIONATE_REDUCTION"
    room_expense: Key
    allowed_room_rate: MoneyValue
    billed_room_rate: MoneyValue
    unit: Literal["DAY", "NIGHT"]
    bucket_date: CalendarDate
    # Only the P0 related-charge room-rate template is representable.

    @model_validator(mode="after")
    def room_shortfall(self) -> Self:
        if (
            self.room_expense in self.targets
            or self.billed_room_rate.amount_minor <= 0
            or not 0
            <= self.allowed_room_rate.amount_minor
            <= self.billed_room_rate.amount_minor
        ):
            raise ValueError(
                "A related-charge reduction needs a supported room shortfall."
            )
        return self


class AvailableCoverageCap(Operation):
    kind: Literal["AVAILABLE_COVERAGE_CAP"] = "AVAILABLE_COVERAGE_CAP"
    accounting_id: Key
    cohort_complete: bool = Field(default=False, strict=True)
    cohort_evidence: Refs = ()

    @model_validator(mode="after")
    def cohort(self) -> Self:
        if self.cohort_complete and not self.cohort_evidence:
            raise ValueError("An independently complete pool cohort requires evidence.")
        return self


RuleProposal = Annotated[
    Exclude
    | MoneyLimit
    | UnitLimit
    | Deductible
    | Copay
    | ProportionateReduction
    | AvailableCoverageCap,
    Field(discriminator="kind"),
]

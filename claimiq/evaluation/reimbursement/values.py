"""Reconciled economic inputs shared by assessment and pure financial arithmetic."""

from collections.abc import Iterable
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from claimiq.core.serialization import canonical_bytes
from claimiq.domain.scalars import CalendarDate, ExpenseCategory, Quantity
from claimiq.evaluation.contracts import Contract, MoneyValue

Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.:/@-]{1,160}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
Refs = Annotated[tuple[Key, ...], Field(max_length=32)]
EvidenceRefs = Annotated[Refs, Field(min_length=1)]
Targets = Annotated[tuple[Key, ...], Field(min_length=1, max_length=1000)]


def expense_targets(targets: Iterable[str], expenses: set[str]) -> set[str]:
    """Resolve only the documented whole-claim aliases or exact expense IDs."""
    keys = set(targets)
    return expenses if keys & {"claim", "episode", "expenses"} else keys & expenses


def checksum(value: Contract) -> str:
    return sha256(canonical_bytes(value.model_dump(mode="json"))).hexdigest()


def stable_id(kind: str, *parts: object) -> str:
    return f"{kind}:{sha256(canonical_bytes(parts)).hexdigest()}"


class Issue(Contract):
    code: Key
    affects: Targets
    detail: Text | None = None
    evidence: Refs = ()
    clarification: Text | None = None
    material: bool = True
    financial_after: Refs = ()


class Expense(Contract):
    id: Key
    invoice_id: Key
    charge_ids: Refs = ()
    kind: Literal["LINE", "AGGREGATE", "RESIDUAL"]
    category: ExpenseCategory = ExpenseCategory.UNKNOWN
    gross: MoneyValue | None = None
    net: MoneyValue
    adjustments: Refs = ()
    service_date: CalendarDate | None = None
    quantity: Quantity | None = None
    unit: Literal["DAY", "NIGHT", "SERVICE"] | None = None
    evidence: EvidenceRefs


class ScenarioAssumption(Contract):
    id: Key
    condition: Text
    affects: EvidenceRefs
    authority: Literal["USER_ASSERTED", "AUTHORIZED_SCENARIO"]
    evidence: EvidenceRefs

"""Shared version, calendar, quantity and expense-classification types."""

import re
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field, StringConstraints

SchemaVersionOne = Annotated[
    int, Field(strict=True, ge=1, le=1, json_schema_extra={"const": 1})
]


def _calendar_date(value: object) -> object:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    raise ValueError("Use an ISO calendar date (YYYY-MM-DD).")


def _quantity(value: object) -> object:
    if type(value) in {int, Decimal} or (
        isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,6})?", value)
    ):
        return Decimal(value)
    raise ValueError("Use a decimal string or integer for quantities.")


CalendarDate = Annotated[date, BeforeValidator(_calendar_date)]
QuantityString = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{1,12}(\.[0-9]{1,6})?$")
]
Quantity = Annotated[
    Decimal,
    BeforeValidator(
        _quantity,
        json_schema_input_type=Annotated[int, Field(ge=0, le=999_999_999_999)]
        | QuantityString,
    ),
    Field(ge=0, max_digits=12, decimal_places=6),
]


class ExpenseCategory(StrEnum):
    ROOM_AND_BOARD = "ROOM_AND_BOARD"
    CLINICIAN = "CLINICIAN"
    PROCEDURE = "PROCEDURE"
    DIAGNOSTICS = "DIAGNOSTICS"
    MEDICATION = "MEDICATION"
    SUPPLIES = "SUPPLIES"
    ADMINISTRATION = "ADMINISTRATION"
    OTHER = "OTHER"
    UNKNOWN = "UNKNOWN"

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from functools import total_ordering
from types import NotImplementedType
from typing import Self

MIN_MINOR_AMOUNT = -(2**63)
MAX_MINOR_AMOUNT = 2**63 - 1
MAX_CURRENCY_PRECISION = 4


class CurrencyMismatchError(ValueError):
    """The operands use different currencies."""


def _validate_precision(precision: int) -> None:
    if type(precision) is not int or not 0 <= precision <= MAX_CURRENCY_PRECISION:
        raise ValueError(
            f"Currency precision must be an integer from 0 to {MAX_CURRENCY_PRECISION}"
        )


@total_ordering
@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int
    currency_code: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount_minor, int) or isinstance(
            self.amount_minor, bool
        ):
            raise TypeError("Minor units must be an integer")
        if not MIN_MINOR_AMOUNT <= self.amount_minor <= MAX_MINOR_AMOUNT:
            raise OverflowError("Minor units exceed signed 64-bit range")
        if not isinstance(self.currency_code, str) or not re.fullmatch(
            r"[A-Z]{3}", self.currency_code
        ):
            raise ValueError("Currency code must contain three uppercase ASCII letters")

    @classmethod
    def from_major(
        cls,
        amount: Decimal,
        currency_code: str,
        precision: int,
        *,
        rounding: str | None = None,
    ) -> Self:
        """Convert major units, requiring an explicit rounding mode to discard value."""
        _validate_precision(precision)
        if not isinstance(amount, Decimal):
            raise TypeError("Major units must be a Decimal")
        if not amount.is_finite():
            raise ValueError("Major units must be finite")

        sign, digits, exponent = amount.as_tuple()
        assert isinstance(exponent, int)

        # A private context makes conversion independent of the caller's precision.
        try:
            shifted = Decimal((sign, digits, exponent + precision))
            integral = shifted.quantize(
                Decimal(1),
                rounding=rounding,
                context=Context(prec=20, traps=[InvalidOperation]),
            )
        except InvalidOperation as exc:
            raise OverflowError("Minor units exceed signed 64-bit range") from exc
        if rounding is None and shifted != integral:
            raise ValueError("Amount has excess fractional precision")
        return cls(int(integral), currency_code)

    def to_major(self, precision: int) -> Decimal:
        """Convert minor units to an exact Decimal at the requested precision."""
        _validate_precision(precision)
        sign, digits, _ = Decimal(self.amount_minor).as_tuple()
        return Decimal((sign, digits, -precision))

    def _require_same_currency(self, other: Money) -> None:
        if self.currency_code != other.currency_code:
            raise CurrencyMismatchError("Money operands must use the same currency")

    def __add__(self, other: object) -> Money | NotImplementedType:
        if not isinstance(other, Money):
            return NotImplemented
        self._require_same_currency(other)
        return Money(self.amount_minor + other.amount_minor, self.currency_code)

    def __sub__(self, other: object) -> Money | NotImplementedType:
        if not isinstance(other, Money):
            return NotImplemented
        self._require_same_currency(other)
        return Money(self.amount_minor - other.amount_minor, self.currency_code)

    def __lt__(self, other: object) -> bool | NotImplementedType:
        if not isinstance(other, Money):
            return NotImplemented
        self._require_same_currency(other)
        return self.amount_minor < other.amount_minor

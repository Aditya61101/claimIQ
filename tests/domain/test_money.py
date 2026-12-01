from dataclasses import FrozenInstanceError
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from operator import add, ge, gt, le, lt, sub

import pytest
from claimiq.domain.money import (
    MAX_MINOR_AMOUNT,
    MIN_MINOR_AMOUNT,
    CurrencyMismatchError,
    Money,
)


@pytest.mark.parametrize(
    ("code", "precision", "major", "minor"),
    [
        ("INR", 2, "42.15", 4215),
        ("EUR", 2, "0.01", 1),
        ("USD", 2, "-9.10", -910),
        ("JPY", 0, "701", 701),
        ("KWD", 3, "12.345", 12345),
    ],
)
def test_money_converts_major_and_minor_exactly(code, precision, major, minor):
    with localcontext() as context:
        context.prec = 1
        money = Money.from_major(Decimal(major), code, precision)
        assert money == Money(minor, code)
        assert money.to_major(precision).as_tuple() == Decimal(major).as_tuple()


def test_fractional_precision_needs_explicit_rounding():
    with pytest.raises(ValueError, match="excess fractional precision"):
        Money.from_major(Decimal("1.225"), "USD", 2)
    rounded = Money.from_major(Decimal("1.225"), "USD", 2, rounding=ROUND_HALF_EVEN)
    assert rounded == Money(122, "USD")
    assert Money.from_major(Decimal("1.2200"), "USD", 2) == rounded


def test_arithmetic_ordering_and_immutability():
    larger = Money(10, "USD")
    smaller = Money(-2, "USD")
    assert larger + smaller == Money(8, "USD")
    assert smaller - larger == Money(-12, "USD")
    assert smaller < larger <= Money(10, "USD")
    assert larger >= smaller and larger > smaller
    assert larger != Money(10, "EUR")
    assert len({larger, Money(10, "USD")}) == 1
    with pytest.raises(FrozenInstanceError):
        larger.amount_minor = 20


def test_incompatible_currencies_raise_for_arithmetic_and_ordering():
    left, right = Money(10, "USD"), Money(10, "EUR")
    for operation in (add, sub, lt, le, gt, ge):
        with pytest.raises(CurrencyMismatchError):
            operation(left, right)


@pytest.mark.parametrize("value", [True, 1.0, Decimal("1")])
def test_minor_units_require_integer(value):
    with pytest.raises(TypeError):
        Money(value, "USD")


@pytest.mark.parametrize("code", ["usd", "US", "USDD", "US1", "ÛSD", "EUR\0"])
def test_invalid_currency_structure(code):
    with pytest.raises(ValueError, match="Currency code"):
        Money(1, code)


@pytest.mark.parametrize("precision", [-1, 5, True, 2.0])
def test_invalid_precision(precision):
    with pytest.raises(ValueError, match="precision"):
        Money.from_major(Decimal(1), "USD", precision)
    with pytest.raises(ValueError, match="precision"):
        Money(1, "USD").to_major(precision)


def test_major_units_are_decimal_and_finite():
    with pytest.raises(TypeError):
        Money.from_major(1.0, "USD", 2)
    with pytest.raises(ValueError, match="finite"):
        Money.from_major(Decimal("NaN"), "USD", 2)


def test_bounds_and_arithmetic_overflow():
    low, high = Money(MIN_MINOR_AMOUNT, "USD"), Money(MAX_MINOR_AMOUNT, "USD")
    for value in (low, high):
        assert Money.from_major(value.to_major(4), "USD", 4) == value
    for outside in (MIN_MINOR_AMOUNT - 1, MAX_MINOR_AMOUNT + 1):
        with pytest.raises(OverflowError):
            Money(outside, "USD")
        with pytest.raises(OverflowError):
            Money.from_major(Decimal(outside), "USD", 0)
    with pytest.raises(OverflowError):
        Money.from_major(Decimal("1e999999999"), "USD", 2)
    with pytest.raises(OverflowError):
        high + Money(1, "USD")
    with pytest.raises(OverflowError):
        low - Money(1, "USD")

"""FHIRPath arithmetic over numbers, quantities, strings, and dates.

Each operator answers None where FHIRPath answers the empty collection: a division by zero, two quantities
that measure different things, a pair of types the operator has no rule for.
"""

import operator
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..exceptions import CQLError, FHIRPathError
from ..points import PRECISIONS, add_duration, duration_unit, precision_of
from ..types import FHIRTime, Quantity
from .values import is_number, system_value, temporal_value

#: How many of one unit make the next coarser one, in the calendar FHIRPath counts a partial date by.
_MAKES_UP: dict[str, tuple[int, str]] = {
    "millisecond": (1000, "second"),
    "second": (60, "minute"),
    "minute": (60, "hour"),
    "hour": (24, "day"),
    "week": (7, "day"),
    "day": (30, "month"),
    "month": (12, "year"),
}


def _numbers(left: int | Decimal, right: int | Decimal, symbol: str) -> Any:
    """Apply an operator to two numbers.

    Two Integers give an Integer, and a Decimal on either side gives a Decimal. The operators that name
    their own result are `/`, always a Decimal, and `div`, always an Integer.
    """
    whole = isinstance(left, int) and isinstance(right, int)
    first, second = Decimal(left), Decimal(right)
    if symbol in ("/", "div", "mod"):
        if second == 0:
            return None
        if symbol == "/":
            return first / second
        if symbol == "div":
            return int(first // second)
        remainder = first % second
        return int(remainder) if whole else remainder
    operate: Callable[[Any, Any], Any] = {"*": operator.mul, "+": operator.add, "-": operator.sub}[symbol]
    return operate(left, right) if whole else operate(first, second)


def multiplied(left: Any, right: Any, symbol: str) -> Any:
    """Apply `*`, `/`, `div` or `mod` to two items."""
    first, second = system_value(left), system_value(right)
    if is_number(first) and is_number(second):
        return _numbers(first, second, symbol)
    if isinstance(first, Quantity) and is_number(second):
        if symbol == "*":
            return Quantity(value=first.value * second, unit=first.unit)
        return Quantity(value=first.value / second, unit=first.unit) if symbol == "/" and second else None
    if is_number(first) and isinstance(second, Quantity):
        return Quantity(value=first * second.value, unit=second.unit) if symbol == "*" else None
    if not isinstance(first, Quantity) or not isinstance(second, Quantity):
        return None
    alike = first.comparable_with(second)
    if symbol == "*":
        if alike is not None:
            return Quantity(value=alike[0] * alike[1], unit=first.unit if first.unit == "1" else f"{first.unit}2")
        return Quantity(value=first.value * second.value, unit=f"{first.unit}.{second.unit}")
    if symbol != "/" or second.value == 0:
        return None
    if alike is not None:
        return Quantity(value=alike[0] / alike[1], unit="1")
    return Quantity(value=first.value / second.value, unit=f"{first.unit}/{second.unit}")


def _counted_in(amount: Decimal, unit: str, precision: str) -> tuple[Decimal, str]:
    """Return a duration in the finest unit a partial date states, where its own unit is finer than that."""
    while unit == "week" or (unit != precision and PRECISIONS.index(unit) > PRECISIONS.index(precision)):
        if unit == "week" and precision in PRECISIONS[2:]:
            break
        size, unit = _MAKES_UP[unit]
        amount = amount * size if size == 7 else amount / size
    return amount, unit


def _moved(moment: Any, quantity: Quantity, sign: int) -> Any:
    """Return a date or time moved by a duration, or None for a quantity that is no duration.

    Only whole units count: a tenth of a second leaves a DateTime where it is.

    Raises:
        FHIRPathError: The result is a year no date can state, or a time of day is moved by days.
    """
    unit = duration_unit(quantity.unit)
    if unit is None:
        return None
    precision = PRECISIONS[precision_of(moment)]
    if isinstance(moment, FHIRTime) and unit in ("year", "month", "week", "day"):
        raise FHIRPathError(f"A time of day cannot be moved by {unit}s")
    amount, unit = _counted_in(quantity.value, unit, precision)
    try:
        return add_duration(moment, sign * int(amount), unit)
    except CQLError as error:
        raise FHIRPathError(str(error)) from error


def added(left: Any, right: Any, symbol: str) -> Any:
    """Apply `+` or `-` to two items.

    Raises:
        FHIRPathError: Two strings are subtracted, or a date is moved out of the years there are.
    """
    first, second = system_value(left), system_value(right)
    sign = -1 if symbol == "-" else 1
    if is_number(first) and is_number(second):
        return _numbers(first, second, symbol)
    if isinstance(second, Quantity):
        if isinstance(first, Quantity):
            return first.combined_with(second, sign)
        moment = temporal_value(left)
        return None if moment is None else _moved(moment, second, sign)
    if isinstance(first, str) and isinstance(second, str):
        if symbol == "-":
            raise FHIRPathError(f"{symbol} is not defined for two strings")
        return first + second
    return None

"""Comparison functions and operators."""

from collections.abc import Hashable
from decimal import Decimal
from typing import Any

from ...context import EvaluationContext
from ...distinct import equality_bucket
from ...functions import FunctionRegistry
from ...points import compare_points, components_of, is_temporal
from ...types import FHIRDateTime, FHIRTime, Quantity
from ..values import is_number, operand_pair, states_a_quantity, system_value, temporal_value

#: The UCUM unit each calendar duration is equivalent to, though not equal.
_EQUIVALENT_UNITS = {"year": "a", "years": "a", "month": "mo", "months": "mo"}


def _single(value: Any) -> Any:
    """Return the item of a collection of one, None for an empty one, and a list of several as it is."""
    if isinstance(value, list) and len(value) < 2:
        return value[0] if value else None
    return value


def _order_of_moments(left: Any, right: Any) -> int | None:
    """Compare two dates, dateTimes or times, or return None where what they state does not decide it.

    A DateTime that names its timezone and one that does not are not known to be in the same one. A Date
    has no timezone, and is compared with the day a DateTime is written with.
    """
    if isinstance(left, FHIRTime) != isinstance(right, FHIRTime):
        return None
    zones = [moment.tz_offset if isinstance(moment, FHIRDateTime) else None for moment in (left, right)]
    if bool(zones[0]) != bool(zones[1]):
        hours = [moment.hour if isinstance(moment, FHIRDateTime) else None for moment in (left, right)]
        if None not in hours:
            return None
        left, right = (
            moment.model_copy(update={"tz_offset": None}) if isinstance(moment, FHIRDateTime) else moment
            for moment in (left, right)
        )
    return compare_points(left, right, decimal_seconds=True)


def _same_element(left: Any, right: Any) -> bool:
    """Compare two elements of a document child by child, without reading what they stand for."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_element(child, right[name]) for name, child in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_element(*pair) for pair in zip(left, right, strict=True))
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return bool(left == right)


def _equal_items(left: Any, right: Any) -> bool | None:
    """Compare two items for equality: None where neither value decides it."""
    first, second = operand_pair(left, right)
    if is_temporal(first) and is_temporal(second):
        if isinstance(first, FHIRTime) != isinstance(second, FHIRTime):
            return False
        order = _order_of_moments(first, second)
        return None if order is None else order == 0
    if isinstance(first, Quantity) and isinstance(second, Quantity):
        magnitudes = first.comparable_with(second)
        return None if magnitudes is None else magnitudes[0] == magnitudes[1]
    if isinstance(first, Quantity) != isinstance(second, Quantity):
        # What is left a document element while the other is an amount states a bound, `<5 mg`
        return None if states_a_quantity(first) or states_a_quantity(second) else False
    return _same_element(first, second)


def equals(left: Any, right: Any) -> bool | None:
    """Compare two items or collections with `=`: in order, and None where it is unknown.

    Collections of different sizes are not equal, and an empty one makes the answer empty.
    """
    left, right = _single(left), _single(right)
    if left is None or right is None:
        return None
    if not isinstance(left, list) and not isinstance(right, list):
        return _equal_items(left, right)
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        return False
    answers = [_equal_items(*pair) for pair in zip(left, right, strict=True)]
    if False in answers:
        return False
    return None if None in answers else True


def same_item(left: Any, right: Any) -> bool:
    """Whether two items are one for `in`, `|`, `distinct()` and the functions beside them."""
    return _equal_items(left, right) is True


def equality_key(item: Any) -> Hashable:
    """Return an item in the form its equals share, so that de-duplication compares only what can be equal."""
    moment = temporal_value(item)
    if moment is not None:
        *stated, millisecond = components_of(moment)
        return ("moment", *stated, millisecond or 0)
    return equality_bucket(system_value(item))


def equivalent(left: Any, right: Any) -> bool:
    """Compare two items or collections with `~`: in any order, and never unknown.

    Strings compare without case and with every whitespace character alike, and numbers at the precision of
    the less precise.
    """
    left, right = _single(left), _single(right)
    if left is None or right is None:
        return left is right
    if isinstance(left, list) or isinstance(right, list):
        if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
            return False
        unmatched = list(right)
        for item in left:
            match = next((index for index, other in enumerate(unmatched) if equivalent(item, other)), None)
            if match is None:
                return False
            del unmatched[match]
        return True
    first, second = operand_pair(left, right)
    if is_temporal(first) and is_temporal(second):
        return _order_of_moments(first, second) == 0
    if isinstance(first, str) and isinstance(second, str):
        return _plain_text(first) == _plain_text(second)
    if is_number(first) and is_number(second):
        return _equivalent_numbers(Decimal(first), Decimal(second), Decimal(first), Decimal(second))
    if isinstance(first, Quantity) and isinstance(second, Quantity):
        return _equivalent_quantities(first, second)
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(equivalent(child, second[name]) for name, child in first.items())
    return _same_element(first, second)


def _plain_text(text: str) -> str:
    """Return a string as equivalence reads it: without case, and with one kind of whitespace."""
    return "".join(" " if character.isspace() else character for character in text).lower()


def _decimal_places(value: Decimal) -> int:
    """Return how many decimal places a number is written with."""
    exponent = value.as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _equivalent_numbers(left: Decimal, right: Decimal, left_written: Decimal, right_written: Decimal) -> bool:
    """Compare two numbers at the precision of the one written with fewer decimal places."""
    places = min(_decimal_places(left_written), _decimal_places(right_written))
    return abs(left - right) <= Decimal("0.5") * Decimal(10) ** -places


def _equivalent_quantities(left: Quantity, right: Quantity) -> bool:
    """Compare two quantities in one unit, where a calendar year is as good as a UCUM one."""
    first, second = (
        Quantity(value=quantity.value, unit=_EQUIVALENT_UNITS.get(quantity.unit, quantity.unit))
        for quantity in (left, right)
    )
    magnitudes = first.comparable_with(second)
    return magnitudes is not None and _equivalent_numbers(*magnitudes, left.value, right.value)


def compare(left: Any, right: Any) -> int | None:
    """Order two items: -1, 0 or 1, and None for a pair neither value decides or no order is defined for."""
    left, right = _single(left), _single(right)
    if left is None or right is None:
        return None
    first, second = operand_pair(left, right)
    if is_temporal(first) and is_temporal(second):
        return _order_of_moments(first, second)
    alike = any(
        both(first) and both(second)
        for both in (is_number, lambda value: isinstance(value, str), lambda value: isinstance(value, Quantity))
    )
    return compare_points(first, second) if alike else None


@FunctionRegistry.register("=")
def fn_equals(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Equality operator."""
    result = equals(left, right)
    if result is None:
        return []
    return [result]


@FunctionRegistry.register("!=")
def fn_not_equals(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Inequality operator."""
    result = equals(left, right)
    if result is None:
        return []
    return [not result]


@FunctionRegistry.register("~")
def fn_equivalent(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Equivalence operator."""
    return [equivalent(left, right)]


@FunctionRegistry.register("!~")
def fn_not_equivalent(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Not equivalent operator."""
    return [not equivalent(left, right)]


@FunctionRegistry.register("<")
def fn_less_than(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Less than operator."""
    result = compare(left, right)
    if result is None:
        return []
    return [result < 0]


@FunctionRegistry.register(">")
def fn_greater_than(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Greater than operator."""
    result = compare(left, right)
    if result is None:
        return []
    return [result > 0]


@FunctionRegistry.register("<=")
def fn_less_or_equal(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Less than or equal operator."""
    result = compare(left, right)
    if result is None:
        return []
    return [result <= 0]


@FunctionRegistry.register(">=")
def fn_greater_or_equal(ctx: EvaluationContext, left: list[Any], right: list[Any]) -> list[bool]:
    """Greater than or equal operator."""
    result = compare(left, right)
    if result is None:
        return []
    return [result >= 0]


@FunctionRegistry.register("comparable")
def fn_comparable(ctx: EvaluationContext, collection: list[Any], other: Any) -> list[bool]:
    """Returns whether two quantities measure the same thing, so that one can be converted to the other."""
    left, right = system_value(_single(collection)), system_value(_single(other))
    if not isinstance(left, Quantity) or not isinstance(right, Quantity):
        return []
    return [left.comparable_with(right) is not None]

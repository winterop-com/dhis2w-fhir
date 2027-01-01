"""Aggregate functions: sum, min, max, avg.

FHIRPath section 7 (Aggregates) defines `aggregate()` and, beside it, four named short-cuts for the
aggregations people actually write. `aggregate()` lives in the visitor because it evaluates an
expression per item; these four read the collection they are handed and so belong here.

Section 7 states three rules for all four, and each one is implemented literally:

- an empty input collection answers with the empty collection,
- every item is the same type, or an exception is thrown,
- `avg()` answers in Decimal, converting Integer and Long on the way in.

The one place the code reads the type rule more widely than the letter of the spec is the numeric
family: Integer, Long and Decimal count as one type here, because FHIRPath converts Integer to
Decimal implicitly everywhere else and `avg()` names that conversion outright. Mixing a number with
a String, a Boolean, a Quantity, or a date is what the rule refuses.
"""

from decimal import Decimal
from typing import Any

from ...context import EvaluationContext
from ...exceptions import FHIRPathError
from ...functions import FunctionRegistry
from ...points import is_temporal
from ...types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from ..values import system_value, temporal_value
from .comparison import compare

_NUMBER = "number"
_QUANTITY = "Quantity"

_ADDABLE_KINDS = frozenset({_NUMBER, _QUANTITY})
"""What `sum()` and `avg()` take: the numeric family and Quantity."""

_ORDERED_KINDS = frozenset({_NUMBER, _QUANTITY, "String", "Date", "DateTime", "Time"})
"""What `min()` and `max()` take: everything section 7 lists comparison semantics for."""


def _kind_of(value: Any) -> str:
    """Name the type family an aggregate groups a value under.

    Booleans are tested before the numeric family because `bool` is a subclass of `int` in Python
    and `(true | false).sum()` is not an aggregation any of these four accept.
    """
    if isinstance(value, bool):
        return "Boolean"
    if isinstance(value, (int, float, Decimal)):
        return _NUMBER
    if isinstance(value, Quantity):
        return _QUANTITY
    if isinstance(value, str):
        return "String"
    if isinstance(value, FHIRDate):
        return "Date"
    if isinstance(value, FHIRDateTime):
        return "DateTime"
    if isinstance(value, FHIRTime):
        return "Time"
    return type(value).__name__


def _checked_values(function_name: str, collection: list[Any], accepted_kinds: frozenset[str]) -> list[Any]:
    """Read a non-empty collection, and refuse a mixed one or one of a type this aggregate has no rule for."""
    values = [system_value(item) for item in collection]
    if any(is_temporal(value) for value in values):
        values = [temporal_value(item) or value for item, value in zip(collection, values, strict=True)]
    kinds = sorted({_kind_of(value) for value in values})
    if len(kinds) > 1:
        raise FHIRPathError(f"{function_name}() takes one type across the collection, and this one mixes {kinds}")
    if kinds[0] not in accepted_kinds:
        raise FHIRPathError(f"{function_name}() has no rule for {kinds[0]}; it takes {sorted(accepted_kinds)}")
    return values


def _quantity_total(function_name: str, quantities: list[Quantity]) -> Quantity:
    """Add quantities as `+` does, in the finest unit among them, and refuse ones that measure different things."""
    total = quantities[0]
    for quantity in quantities[1:]:
        combined = total.combined_with(quantity)
        if combined is None:
            raise FHIRPathError(f"{function_name}() cannot add '{quantity.unit}' to '{total.unit}'")
        total = combined
    return total


def _decimal_total(values: list[Any]) -> Decimal:
    """Add a numeric collection in Decimal, which is the type `avg()` answers in."""
    return sum((Decimal(str(value)) for value in values), Decimal(0))


@FunctionRegistry.register("sum")
def fn_sum(ctx: EvaluationContext, collection: list[Any]) -> list[Any]:
    """Returns the sum of a numeric or Quantity collection, and the empty collection for an empty one."""
    if not collection:
        return []
    values = _checked_values("sum", collection, _ADDABLE_KINDS)
    if isinstance(values[0], Quantity):
        return [_quantity_total("sum", values)]
    return [sum(values) if all(isinstance(value, int) for value in values) else _decimal_total(values)]


@FunctionRegistry.register("avg")
def fn_avg(ctx: EvaluationContext, collection: list[Any]) -> list[Any]:
    """Returns the average of a numeric or Quantity collection in Decimal, and empty for an empty one."""
    if not collection:
        return []
    values = _checked_values("avg", collection, _ADDABLE_KINDS)
    count = Decimal(len(values))
    if isinstance(values[0], Quantity):
        total = _quantity_total("avg", values)
        return [Quantity(value=total.value / count, unit=total.unit)]
    return [_decimal_total(values) / count]


def _extreme(function_name: str, collection: list[Any], direction: int) -> list[Any]:
    """Return the item no other is beyond in one direction.

    Raises:
        FHIRPathError: Two of the items have no order between them
    """
    if not collection:
        return []
    values = _checked_values(function_name, collection, _ORDERED_KINDS)
    furthest = 0
    for index in range(1, len(collection)):
        order = compare(collection[index], collection[furthest])
        if order is None and isinstance(values[index], str):
            order = compare(values[index], values[furthest])
        if order is None:
            raise FHIRPathError(
                f"{function_name}() cannot order this collection: {values[index]} and {values[furthest]} do not compare"
            )
        if order * direction > 0:
            furthest = index
    return [values[furthest]]


@FunctionRegistry.register("min")
def fn_min(ctx: EvaluationContext, collection: list[Any]) -> list[Any]:
    """Returns the smallest item under the comparison rules for its type, and empty for an empty collection."""
    return _extreme("min", collection, -1)


@FunctionRegistry.register("max")
def fn_max(ctx: EvaluationContext, collection: list[Any]) -> list[Any]:
    """Returns the largest item under the comparison rules for its type, and empty for an empty collection."""
    return _extreme("max", collection, 1)

"""Boolean and logic functions."""

import re
from decimal import Decimal
from typing import Any

from ...context import EvaluationContext
from ...functions import FunctionRegistry
from ...types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from ..values import (
    CALENDAR_WORDS,
    calendar_quantity,
    singleton_boolean,
    system_value,
    temporal_value,
    underlying_value,
)


@FunctionRegistry.register("not")
def fn_not(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns the boolean negation of the input, reading the input under the singleton evaluation rule."""
    condition = singleton_boolean(collection)
    if condition is None:
        return []
    return [not condition]


@FunctionRegistry.register("iif")
def fn_iif(
    ctx: EvaluationContext,
    collection: list[Any],
    true_result: Any = None,
    otherwise_result: Any = None,
) -> list[Any]:
    """If-then-else function.

    Note: This is handled specially by the visitor because the branches
    should only be evaluated based on the condition.
    """
    # Simple implementation - visitor may override for lazy evaluation
    if not collection:
        if otherwise_result is not None:
            return [otherwise_result] if not isinstance(otherwise_result, list) else otherwise_result
        return []

    condition = collection[0]
    if isinstance(condition, bool) and condition:
        if true_result is not None:
            return [true_result] if not isinstance(true_result, list) else true_result
        return []
    else:
        if otherwise_result is not None:
            return [otherwise_result] if not isinstance(otherwise_result, list) else otherwise_result
        return []


@FunctionRegistry.register("trace")
def fn_trace(ctx: EvaluationContext, collection: list[Any], name: str = "", *args: Any) -> list[Any]:
    """Logs the collection for debugging and returns it unchanged.

    In production, this is typically a no-op.
    """
    # In debug mode, this could log to a handler
    return collection


@FunctionRegistry.register("toBoolean")
def fn_to_boolean(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Converts the input to a boolean."""
    if not collection:
        return []

    value = system_value(collection[0])

    if isinstance(value, bool):
        return [value]

    if isinstance(value, str):
        lower = value.lower()
        if lower in ("true", "t", "yes", "y", "1", "1.0"):
            return [True]
        if lower in ("false", "f", "no", "n", "0", "0.0"):
            return [False]
        return []

    if isinstance(value, int):
        if value == 1:
            return [True]
        if value == 0:
            return [False]
        return []

    if isinstance(value, (float, Decimal)):
        if value == 1 or value == Decimal("1") or value == Decimal("1.0"):
            return [True]
        if value == 0 or value == Decimal("0") or value == Decimal("0.0"):
            return [False]
        return []

    return []


@FunctionRegistry.register("convertsToBoolean")
def fn_converts_to_boolean(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a boolean."""
    result = fn_to_boolean(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toInteger")
def fn_to_integer(ctx: EvaluationContext, collection: list[Any]) -> list[int]:
    """Converts the input to an integer."""
    if not collection:
        return []

    value = system_value(collection[0])

    if isinstance(value, bool):
        return [1 if value else 0]

    if isinstance(value, int):
        return [value]

    if isinstance(value, Decimal):
        int_val = int(value)
        if value == Decimal(int_val):
            return [int_val]
        return []

    if isinstance(value, float):
        int_val = int(value)
        if value == float(int_val):
            return [int_val]
        return []

    if isinstance(value, str):
        return [int(value)] if re.fullmatch(r"[+-]?[0-9]+", value) else []

    return []


@FunctionRegistry.register("convertsToInteger")
def fn_converts_to_integer(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to an integer."""
    result = fn_to_integer(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toDecimal")
def fn_to_decimal(ctx: EvaluationContext, collection: list[Any]) -> list[Decimal]:
    """Converts the input to a decimal.

    Returns Decimal to preserve precision for lowBoundary/highBoundary.
    """
    if not collection:
        return []

    value = system_value(collection[0])

    if isinstance(value, bool):
        return [Decimal(1 if value else 0)]

    if isinstance(value, Decimal):
        return [value]

    if isinstance(value, int):
        # Preserve integer precision (no decimal places)
        return [Decimal(value)]

    if isinstance(value, float):
        # Convert float, keeping its precision
        return [Decimal(str(value))]

    if isinstance(value, str):
        return [Decimal(value)] if re.fullmatch(r"[+-]?[0-9]+(\.[0-9]+)?", value) else []

    return []


@FunctionRegistry.register("convertsToDecimal")
def fn_converts_to_decimal(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a decimal."""
    result = fn_to_decimal(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toString")
def fn_to_string(ctx: EvaluationContext, collection: list[Any]) -> list[str]:
    """Converts the input to a string."""
    if not collection:
        return []

    value = system_value(collection[0])

    if isinstance(value, bool):
        return ["true" if value else "false"]

    if isinstance(value, int):
        return [str(value)]

    if isinstance(value, (float, Decimal)):
        # Format decimal: FHIRPath requires preserving trailing zeros
        return [str(value)]

    if isinstance(value, str):
        return [value]

    if isinstance(value, Quantity):
        # Format value preserving precision
        val_str = str(value.value)
        # Use original_unit for calendar durations (e.g., "week" instead of "wk")
        if value.original_unit:
            return [f"{val_str} {value.original_unit}"]
        unit = value.unit
        if unit == "1":
            return [val_str]
        return [f"{val_str} '{unit}'"]

    if isinstance(value, FHIRDateTime):
        return [str(value)]

    if isinstance(value, FHIRDate):
        return [str(value)]

    if isinstance(value, FHIRTime):
        return [str(value)]

    return []


@FunctionRegistry.register("convertsToString")
def fn_converts_to_string(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a string."""
    result = fn_to_string(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toDate")
def fn_to_date(ctx: EvaluationContext, collection: list[Any]) -> list[FHIRDate]:
    """Converts the input to a Date, which of a DateTime is the day it is written with."""
    value = temporal_value(collection[0]) if collection else None
    if isinstance(value, FHIRDateTime):
        return [FHIRDate(year=value.year, month=value.month, day=value.day)]
    return [value] if isinstance(value, FHIRDate) else []


@FunctionRegistry.register("convertsToDate")
def fn_converts_to_date(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a date."""
    result = fn_to_date(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toDateTime")
def fn_to_datetime(ctx: EvaluationContext, collection: list[Any]) -> list[FHIRDateTime]:
    """Converts the input to a DateTime, which of a Date states no time."""
    value = temporal_value(collection[0]) if collection else None
    if isinstance(value, FHIRDate):
        return [FHIRDateTime(year=value.year, month=value.month, day=value.day)]
    return [value] if isinstance(value, FHIRDateTime) else []


@FunctionRegistry.register("convertsToDateTime")
def fn_converts_to_datetime(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a datetime."""
    result = fn_to_datetime(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toTime")
def fn_to_time(ctx: EvaluationContext, collection: list[Any]) -> list[FHIRTime]:
    """Converts the input to a Time, which a string may write with a leading T."""
    if not collection:
        return []
    item = underlying_value(collection[0])
    value = temporal_value(item.removeprefix("T") if isinstance(item, str) else item)
    if value is None and isinstance(item, str) and re.fullmatch("T?[0-9]{2}", item):
        value = temporal_value(FHIRTime(hour=int(item[-2:]))) if int(item[-2:]) < 24 else None
    return [value] if isinstance(value, FHIRTime) else []


@FunctionRegistry.register("convertsToTime")
def fn_converts_to_time(ctx: EvaluationContext, collection: list[Any]) -> list[bool]:
    """Returns true if the input can be converted to a time."""
    result = fn_to_time(ctx, collection)
    return [len(result) > 0]


@FunctionRegistry.register("toQuantity")
def fn_to_quantity(ctx: EvaluationContext, collection: list[Any], unit: str | None = None) -> list[Any]:
    """Converts the input to a quantity."""
    if not collection:
        return []

    value = system_value(collection[0])

    if isinstance(value, Quantity):
        return [value]

    # Handle boolean first (before int check since bool is subclass of int)
    if isinstance(value, bool):
        return [Quantity(value=Decimal(1 if value else 0), unit=unit or "1")]

    if isinstance(value, (int, float, Decimal)):
        return [Quantity(value=Decimal(str(value)), unit=unit or "1")]

    if isinstance(value, str):
        match = re.fullmatch(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*(?:'([^']+)'|([a-z]+))?", value.strip())
        if match is None:
            return []
        number, code, calendar_word = match.groups()
        if calendar_word is not None:
            return [] if calendar_word not in CALENDAR_WORDS else [calendar_quantity(Decimal(number), calendar_word)]
        return [Quantity(value=Decimal(number), unit=code or unit or "1")]
    return []


@FunctionRegistry.register("convertsToQuantity")
def fn_converts_to_quantity(ctx: EvaluationContext, collection: list[Any], unit: str | None = None) -> list[bool]:
    """Returns true if the input can be converted to a quantity."""
    result = fn_to_quantity(ctx, collection, unit)
    return [len(result) > 0]

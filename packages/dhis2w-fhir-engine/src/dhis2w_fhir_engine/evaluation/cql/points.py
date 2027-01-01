"""Points: the values an interval is made of, and the three-valued arithmetic CQL defines over them.

A point is an Integer, a Decimal, a Quantity, a Date, a DateTime, or a Time. Two of them compare as before,
the same, after, or unknown, and unknown is an answer: `@2024-01` against `@2024-01-15` is decided by
neither value. Every ordering in the CQL and ELM evaluators - `<`, `before`, `during`, `same day as`, an
interval's bounds - asks `compare_points`, so they cannot disagree about one pair of values.
"""

import calendar
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from dhis2w_fhir_engine.evaluation.exceptions import CQLError

from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity

#: The precisions a temporal point is stated to, coarsest first.
PRECISIONS: tuple[str, ...] = ("year", "month", "day", "hour", "minute", "second", "millisecond")

#: Every spelling of a duration unit CQL accepts, calendar and UCUM, under the precision it counts.
_DURATION_UNITS: dict[str, str] = {
    "a": "year",
    "mo": "month",
    "wk": "week",
    "d": "day",
    "h": "hour",
    "min": "minute",
    "s": "second",
    "ms": "millisecond",
} | {spelling: unit for unit in (*PRECISIONS, "week") for spelling in (unit, f"{unit}s")}

_DECIMAL_STEP = Decimal("0.00000001")

#: The units that are always the same length.
_LENGTHS: dict[str, timedelta] = {
    "week": timedelta(weeks=1),
    "day": timedelta(days=1),
    "hour": timedelta(hours=1),
    "minute": timedelta(minutes=1),
    "second": timedelta(seconds=1),
    "millisecond": timedelta(milliseconds=1),
}


class Edge(Enum):
    """The bound of an interval that runs to the end of its type: a closed `null`."""

    BEGINNING = "beginning"
    END = "end"


def is_temporal(value: Any) -> bool:
    """Report whether a value is a Date, a DateTime, or a Time."""
    return isinstance(value, FHIRDate | FHIRDateTime | FHIRTime | date | datetime | time)


def duration_unit(unit: str) -> str | None:
    """Return the precision a duration unit counts, `week` included, or None for a unit of something else."""
    return _DURATION_UNITS.get(unit)


def as_fhir_temporal(value: Any) -> Any:
    """Return a Python date, datetime or time as the engine's own type, and anything else as it is."""
    if isinstance(value, datetime):
        offset = value.utcoffset()
        return FHIRDateTime(
            year=value.year,
            month=value.month,
            day=value.day,
            hour=value.hour,
            minute=value.minute,
            second=value.second,
            millisecond=value.microsecond // 1000,
            tz_offset=None if offset is None else _offset_text(offset),
        )
    if isinstance(value, date):
        return FHIRDate(year=value.year, month=value.month, day=value.day)
    if isinstance(value, time):
        return FHIRTime(
            hour=value.hour, minute=value.minute, second=value.second, millisecond=value.microsecond // 1000
        )
    return value


def components_of(value: Any) -> list[int | None]:
    """Return what a temporal point states, year to millisecond, with None for what it leaves out.

    A DateTime carrying an offset is read in UTC, which is the offset an evaluation runs in, and keeps
    the precision it was written to.
    """
    value = as_fhir_temporal(value)
    if isinstance(value, FHIRTime):
        return [None, None, None, value.hour, value.minute, value.second, value.millisecond]
    if isinstance(value, FHIRDate):
        return [value.year, value.month, value.day, None, None, None, None]
    stated: list[int | None] = [
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.millisecond,
    ]
    if not value.tz_offset or value.hour is None:
        return stated
    shifted = value._to_utc_tuple()
    return [shifted[index] if stated[index] is not None else None for index in range(len(stated))]


def precision_of(value: Any) -> int:
    """Return the index in `PRECISIONS` of the finest component a temporal point states."""
    return max(index for index, component in enumerate(components_of(value)) if component is not None)


def _week_ordinal(components: list[int | None]) -> int | None:
    """Return the number of the week a date falls in, counting weeks from Sunday."""
    year, month, day = components[:3]
    if year is None or month is None or day is None:
        return None
    return date(year, month, day).toordinal() // 7


def _compare_temporals(left: Any, right: Any, precision: str | None, decimal_seconds: bool) -> int | None:
    """Compare two temporal points component by component, stopping where either says nothing."""
    left_is_time = isinstance(left, FHIRTime | time)
    if left_is_time != isinstance(right, FHIRTime | time):
        raise CQLError(f"Cannot compare {left} to {right}: one is a time of day and the other is not")
    left_stated, right_stated = components_of(left), components_of(right)
    if precision == "week":
        left_week, right_week = _week_ordinal(left_stated), _week_ordinal(right_stated)
        if left_week is None or right_week is None:
            return None
        return _sign(left_week - right_week)
    first = 3 if left_is_time else 0
    last = PRECISIONS.index(precision or "millisecond")
    if last < first:
        raise CQLError(f"Cannot compare times of day to the {precision}")
    if decimal_seconds and left_stated[5] is not None and right_stated[5] is not None:
        left_stated[6], right_stated[6] = left_stated[6] or 0, right_stated[6] or 0
    for index in range(first, last + 1):
        left_component, right_component = left_stated[index], right_stated[index]
        if left_component is None or right_component is None:
            # Where neither states any more, the two say the same thing
            return 0 if left_component is right_component and precision is None else None
        if left_component != right_component:
            return _sign(left_component - right_component)
    return 0


def _sign(difference: Any) -> int:
    """Return -1, 0 or 1 for a difference."""
    return int(difference > 0) - int(difference < 0)


def compare_points(left: Any, right: Any, precision: str | None = None, decimal_seconds: bool = False) -> int | None:
    """Compare two points: negative when the first is before, 0 when they are the same, positive when after.

    None means neither value decides it: one is null, one states less than the comparison needs, or two
    quantities measure different things.

    Args:
        left: The first point, or the `Edge` its interval runs to.
        right: The second point, or the `Edge` its interval runs to.
        precision: The component a temporal comparison stops at, `week` included; None compares all there is.
        decimal_seconds: Read seconds and milliseconds as one decimal number, so `10:00:00` is `10:00:00.000`.
            `=` and `<` and their like do; an interval or a list treats milliseconds nobody stated as unknown.

    Raises:
        CQLError: The two are not values of one kind, so there is no order between them.
    """
    if left is None or right is None:
        return None
    if isinstance(left, Edge) or isinstance(right, Edge):
        if left is right:
            return 0
        return -1 if left is Edge.BEGINNING or right is Edge.END else 1
    if is_temporal(left) and is_temporal(right):
        return _compare_temporals(left, right, precision, decimal_seconds)
    if isinstance(left, Quantity) and isinstance(right, Quantity):
        magnitudes = left.comparable_with(right)
        return None if magnitudes is None else _sign(magnitudes[0] - magnitudes[1])
    try:
        return int(left > right) - int(left < right)
    except TypeError as error:
        raise CQLError(f"Cannot compare {left!r} to {right!r}: they are not values of one kind") from error


def _offset_text(offset: timedelta) -> str:
    """Write a UTC offset the way a DateTime states it."""
    minutes = int(offset.total_seconds() // 60)
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}" if minutes else "Z"


def _in_range(year: int) -> int:
    """Return a year CQL can state, and refuse one it cannot."""
    if not 1 <= year <= 9999:
        raise CQLError(f"DateTime arithmetic result year {year} out of range (1-9999)")
    return year


def truncated_to(point: Any, precision: str | None) -> Any:
    """Return a temporal value read to a precision, or None when it does not state that much."""
    if precision is None:
        return None
    kept = PRECISIONS[: PRECISIONS.index(precision) + 1]
    fields = {name: getattr(point, name) for name in PRECISIONS if name in type(point).model_fields}
    if fields.get(precision) is None:
        return None
    return point.model_copy(update={name: None for name in fields if name not in kept})


def sort_order(left: Any, right: Any) -> int:
    """Return how two sort keys are ordered: as they compare, and the less precise first where they do not.

    Raises:
        CQLError: The two are of types with no order between them.
    """
    order = compare_points(left, right, decimal_seconds=True)
    if order is not None:
        return order
    if is_temporal(left) and is_temporal(right):
        return sum(part is not None for part in components_of(left)) - sum(
            part is not None for part in components_of(right)
        )
    return 0


def add_duration(value: Any, amount: int | Decimal, unit: str) -> Any:
    """Add a duration to a temporal point, keeping the precision the point is stated to.

    What the point leaves out is counted from its beginning, so `@2014 + 25 months` is `@2016` and
    `@2014 - 25 months` is `@2011`. A month or a year lands on the last day of its month when the day does
    not exist there, and a time of day runs past midnight.

    Raises:
        CQLError: The unit is not a duration, or the result is outside the years CQL can state.
    """
    counted = duration_unit(unit)
    if counted is None:
        raise CQLError(f"Cannot add a quantity in '{unit}' to a date or time: it is not a duration")
    value = as_fhir_temporal(value)
    is_time = isinstance(value, FHIRTime)
    if is_time and counted in ("year", "month", "week", "day"):
        raise CQLError(f"Cannot add {counted}s to a time of day")
    finest = precision_of(value)
    if counted == "second" and amount != int(amount):
        counted, amount = "millisecond", amount * 1000
        finest = 6 if finest == 5 else finest
    whole = int(amount)

    stated = [value.hour, value.minute, value.second, value.millisecond] if not isinstance(value, FHIRDate) else []
    # A time of day is counted in the middle of a span of years, so it runs past midnight both ways
    day = [2000, 1, 1] if is_time else [value.year, value.month or 1, value.day or 1]
    parts = day + [component or 0 for component in stated] + [0] * (4 - len(stated))
    if counted in ("year", "month"):
        months = parts[0] * 12 + parts[1] - 1 + (whole * 12 if counted == "year" else whole)
        parts[0], parts[1] = _in_range(months // 12), months % 12 + 1
        parts[2] = min(parts[2], calendar.monthrange(parts[0], parts[1])[1])
    else:
        try:
            year, month, day_of_month, hour, minute, second, millisecond = parts
            start = datetime(year, month, day_of_month, hour, minute, second, millisecond * 1000)
            moved = start + whole * _LENGTHS[counted]
        except (OverflowError, ValueError) as error:
            raise CQLError("DateTime arithmetic result out of range (1-9999)") from error
        parts = [*moved.timetuple()[:6], moved.microsecond // 1000]
    kept = [part if index <= finest else None for index, part in enumerate(parts)]
    if isinstance(value, FHIRTime):
        return FHIRTime(hour=parts[3], minute=kept[4], second=kept[5], millisecond=kept[6])
    if isinstance(value, FHIRDate):
        return FHIRDate(year=parts[0], month=kept[1], day=kept[2])
    return FHIRDateTime(
        year=parts[0],
        month=kept[1],
        day=kept[2],
        hour=kept[3],
        minute=kept[4],
        second=kept[5],
        millisecond=kept[6],
        tz_offset=value.tz_offset,
    )


def _step(value: Any, direction: int) -> Any:
    """Return the next point in one direction, or None for a value whose type has no order."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value + direction
    if isinstance(value, Decimal):
        return value + direction * _DECIMAL_STEP
    if isinstance(value, Quantity):
        return Quantity(value=value.value + direction * _DECIMAL_STEP, unit=value.unit)
    if is_temporal(value):
        value = as_fhir_temporal(value)
        moved = add_duration(value, direction, PRECISIONS[precision_of(value)])
        comparison = compare_points(moved, value)
        if comparison is not None and comparison * direction < 0:
            edge = "successor of maximum" if direction > 0 else "predecessor of minimum"
            raise CQLError(f"{edge} time value would {'overflow' if direction > 0 else 'underflow'}")
        return moved
    return None


def successor(value: Any) -> Any:
    """Return the next value of a point's type, at the precision it is stated to.

    Raises:
        CQLError: The value is the last of its type.
    """
    return None if value is None else _step(value, 1)


def predecessor(value: Any) -> Any:
    """Return the value before a point, at the precision it is stated to.

    Raises:
        CQLError: The value is the first of its type.
    """
    return None if value is None else _step(value, -1)


def type_limit(alongside: Any, edge: Edge) -> Any:
    """Return the first or last value of the type another bound has, or None when the type is not known.

    `start of` and `end of` answer a closed `null` bound with it: `end of Interval[1, null]` is the largest
    Integer.
    """
    last = edge is Edge.END
    alongside = as_fhir_temporal(alongside)
    if isinstance(alongside, FHIRDate):
        return FHIRDate(year=9999, month=12, day=31) if last else FHIRDate(year=1, month=1, day=1)
    if isinstance(alongside, FHIRDateTime):
        return as_fhir_temporal(datetime.max if last else datetime.min)
    if isinstance(alongside, FHIRTime):
        return as_fhir_temporal(time.max if last else time.min)
    if isinstance(alongside, int):
        return 2**31 - 1 if last else -(2**31)
    largest = Decimal("99999999999999999999.99999999")
    if isinstance(alongside, Decimal):
        return largest if last else largest.copy_negate()
    if isinstance(alongside, Quantity):
        return Quantity(value=largest if last else largest.copy_negate(), unit=alongside.unit)
    return None


def _instant(value: Any) -> datetime:
    """Return a date or time as a moment in UTC, reading what it leaves out as the first there is."""
    stated = components_of(value)
    year, month, day, hour, minute, second, millisecond = (
        component if component is not None else default
        for component, default in zip(stated, (1, 1, 1, 0, 0, 0, 0), strict=True)
    )
    return datetime(year, month, day, hour, minute, second, millisecond * 1000, tzinfo=UTC)


def boundaries_crossed(start: Any, end: Any, unit: str) -> int:
    """Count the boundaries of a unit between two points, which is what `difference in` asks.

    One minute either side of midnight on New Year's Eve is one year, one month, one day and one hour. A week
    has no boundary of its own: it is counted in whole weeks.
    """
    first, last = _instant(start), _instant(end)
    if unit == "year":
        return last.year - first.year
    if unit == "month":
        return (last.year - first.year) * 12 + last.month - first.month
    if unit == "week":
        return units_between(start, end, unit)
    epoch = datetime(1, 1, 1, tzinfo=UTC)
    return (last - epoch) // _LENGTHS[unit] - (first - epoch) // _LENGTHS[unit]


def units_between(start: Any, end: Any, unit: str) -> int:
    """Count the whole units that fit between two points, which is what `years between` asks.

    A month is whole once the day of the month and the time of day have come round again. Counting back
    from a later point to an earlier one gives the same number, negative.
    """
    first, last = _instant(start), _instant(end)
    if last < first:
        return -units_between(end, start, unit)
    if unit in ("year", "month"):
        months = (last.year - first.year) * 12 + last.month - first.month
        if (last.day, last.time()) < (first.day, first.time()):
            months -= 1
        return months // 12 if unit == "year" else months
    return (last - first) // _LENGTHS[unit]


def truncated_quotient(dividend: int | Decimal, divisor: int | Decimal) -> int:
    """Divide two numbers and drop the fraction, rounding toward zero."""
    quotient = int(Decimal(dividend).copy_abs() // Decimal(divisor).copy_abs())
    return int(-quotient if (dividend < 0) != (divisor < 0) else quotient)

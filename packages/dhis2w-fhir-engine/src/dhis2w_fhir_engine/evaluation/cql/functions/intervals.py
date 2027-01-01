"""Collapsing intervals that touch, and expanding one into steps."""

from decimal import Decimal
from functools import cmp_to_key
from typing import Any

from dhis2w_fhir_engine.evaluation.exceptions import CQLError

from ...points import (
    PRECISIONS,
    add_duration,
    compare_points,
    duration_unit,
    is_temporal,
    precision_of,
    predecessor,
    truncated_to,
)
from ...types import Quantity
from ..types import CQLInterval


def collapse_intervals(intervals: list[Any]) -> list[CQLInterval[Any]] | None:
    """Return the fewest intervals that hold the same points, in order.

    Intervals that overlap or meet become one. A null in the list is left out, and an interval whose start
    or end nobody knows is returned as it is, because what it touches is not known either. A list of nothing
    but nulls is null.
    """
    if intervals and all(interval is None for interval in intervals):
        return None
    known: list[CQLInterval[Any]] = []
    unknown: list[CQLInterval[Any]] = []
    for interval in intervals:
        if interval is None:
            continue
        stated = interval.first_point() is not None and interval.last_point() is not None
        (known if stated else unknown).append(interval)
    known.sort(key=cmp_to_key(lambda left, right: compare_points(left.first_point(), right.first_point()) or 0))
    collapsed: list[CQLInterval[Any]] = []
    for interval in known:
        joined = collapsed[-1].union(interval) if collapsed else None
        if joined is None:
            collapsed.append(interval)
        else:
            collapsed[-1] = joined
    return collapsed + unknown


#: More steps than any report needs, and fewer than it takes to run out of memory.
_MOST_STEPS = 1_000_000


def expand_interval(interval: CQLInterval[Any], per: Any) -> list[CQLInterval[Any]]:
    """Return the steps of an interval, each as wide as `per`, as intervals.

    Without `per` a step is one unit of the precision the bounds state. Bounds more precise than `per` are
    read to its precision, and bounds less precise than it have no steps of it.

    Raises:
        CQLError: The interval has more steps than can be listed.
    """
    first, last = interval.first_point(), interval.last_point()
    if interval.low is None or interval.high is None or first is None or last is None:
        return []
    if not is_temporal(first) and not isinstance(first, int | Decimal | Quantity):
        raise CQLError(f"expand has no steps between {first!r} and {last!r}")
    amount = per.value if isinstance(per, Quantity) else Decimal(1 if per is None else per)
    if amount <= 0:
        return []
    steps: list[CQLInterval[Any]] = []
    if is_temporal(first):
        unit = duration_unit(per.unit) if isinstance(per, Quantity) else PRECISIONS[precision_of(first)]
        read_to = "day" if unit == "week" else unit
        low, high = truncated_to(first, read_to), truncated_to(last, read_to)
        if unit is None or low is None or high is None:
            return []
        step_unit = unit

        def after(point: Any) -> Any:
            """Return where the next step starts."""
            return add_duration(point, amount, step_unit)
    else:
        low, high = first, last
        whole = isinstance(first, int) and isinstance(last, int) and amount == int(amount)
        if isinstance(first, int) and not whole:
            # An integer read to tenths holds every tenth until the next integer
            low, high = Decimal(first), Decimal(last) + 1 - amount
        elif isinstance(first, Decimal):
            exponent = min(0, int(amount.normalize().as_tuple().exponent))
            low = first.quantize(Decimal(1).scaleb(exponent), rounding="ROUND_FLOOR")

        def after(point: Any) -> Any:
            """Return where the next step starts."""
            if isinstance(point, Quantity):
                return Quantity(value=point.value + amount, unit=point.unit)
            return point + (int(amount) if whole else amount)

    while True:
        following = after(low)
        end = low if not is_temporal(low) and not isinstance(low, int) else predecessor(following)
        beyond = compare_points(end, high)
        if beyond is None or beyond > 0:
            return steps
        if len(steps) == _MOST_STEPS:
            raise CQLError(f"expand gives more than {_MOST_STEPS} steps")
        steps.append(CQLInterval(low=low, high=end))
        if (compare_points(following, low) or 0) <= 0:
            return steps
        low = following

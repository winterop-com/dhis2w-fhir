"""Lists of intervals: collapsing the ones that touch."""

from functools import cmp_to_key
from typing import TYPE_CHECKING, Any

from ..points import compare_points

if TYPE_CHECKING:
    from ..types import CQLInterval


def collapse_intervals(intervals: list[Any]) -> list["CQLInterval[Any]"] | None:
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

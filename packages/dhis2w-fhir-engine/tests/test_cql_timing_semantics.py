"""What the specification says of timing phrases, interval bounds and temporal comparison, case by case.

The official suite barely covers `starts`/`ends` with a relation, offsets, or a point that states less than
the interval it is compared to. Every expectation here is read off the specification, never off the engine.
"""

from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.cql import CQLEvaluator
from dhis2w_fhir_engine.evaluation.exceptions import CQLError

EARLY = "Interval[@2018-01-01, @2018-01-05]"
LATE = "Interval[@2018-01-03, @2018-01-10]"
YEAR = "Interval[@2020-01-01T00:00:00.000, @2021-01-01T00:00:00.000)"


def holds(expression: str) -> Any:
    """Evaluate one expression."""
    return CQLEvaluator().evaluate_expression(expression)


BOUNDARIES: list[tuple[str, bool | None]] = [
    (f"{EARLY} starts before start {LATE}", True),
    (f"{EARLY} starts before {LATE}", True),
    (f"{EARLY} starts before @2018-01-03", True),
    (f"{EARLY} starts after start {LATE}", False),
    (f"{EARLY} ends after start {LATE}", True),
    (f"{EARLY} ends before end {LATE}", True),
    (f"{EARLY} ends before start {LATE}", False),
    (f"{LATE} ends after end {EARLY}", True),
    (f"Interval[@2018-01-04, @2018-01-05] starts during {LATE}", True),
    (f"{EARLY} starts during {LATE}", False),
    (f"{EARLY} ends during {LATE}", True),
    (f"{EARLY} ends included in {LATE}", True),
    (f"{EARLY} occurs during {LATE}", False),
    (f"{EARLY} starts same day as start {EARLY}", True),
    (f"{EARLY} starts same day as start {LATE}", False),
    (f"{EARLY} ends same month as end {LATE}", True),
    (f"{EARLY} starts on or before start {LATE}", True),
    (f"{EARLY} starts on or before start {EARLY}", True),
    (f"{EARLY} starts same day or after start {LATE}", False),
    (f"{LATE} includes start {EARLY}", False),
    (f"{LATE} includes end {EARLY}", True),
    (f"{EARLY} before {LATE}", False),
    (f"{EARLY} before Interval[@2018-01-06, @2018-01-10]", True),
]

OFFSETS: list[tuple[str, bool | None]] = [
    ("@2018-01-13 3 days after @2018-01-10", True),
    ("@2018-01-12 3 days after @2018-01-10", False),
    ("@2018-01-07 3 days before @2018-01-10", True),
    ("@2018-01-08 more than 2 days before @2018-01-10", False),
    ("@2018-01-07 more than 2 days before @2018-01-10", True),
    ("@2018-01-08 2 days or more before @2018-01-10", True),
    ("@2018-01-09 2 days or more before @2018-01-10", False),
    ("@2018-01-09 2 days or less before @2018-01-10", True),
    ("@2018-01-08 2 days or less before @2018-01-10", True),
    ("@2018-01-07 2 days or less before @2018-01-10", False),
    ("@2018-01-10 2 days or less before @2018-01-10", False),
    ("@2018-01-10 2 days or less on or before @2018-01-10", True),
    ("@2018-01-08 less than 2 days before @2018-01-10", False),
    ("@2018-01-09 less than 2 days before @2018-01-10", True),
    ("@2018-01-13 2 days or less after @2018-01-10", False),
    ("@2018-01-08 2 days or less after @2018-01-10", False),
    ("@2018-01-08 within 2 days of @2018-01-10", True),
    ("@2018-01-12 within 2 days of @2018-01-10", True),
    ("@2018-01-13 within 2 days of @2018-01-10", False),
    ("@2018-01-12 properly within 2 days of @2018-01-10", False),
    ("Interval[@2018-01-01, @2018-01-05] ends 1 day after end Interval[@2018-01-01, @2018-01-04]", True),
    ("Interval[@2018-01-01, @2018-01-05] starts within 2 days of start Interval[@2018-01-03, @2018-01-04]", True),
    ("@2018-02-28 1 month after @2018-01-31", True),
    ("@2018-01-10T12:00:00.000 36 hours or less after @2018-01-09T00:00:00.000", True),
    ("@2018-01-10T12:00:00.001 36 hours or less after @2018-01-09T00:00:00.000", False),
    ("5 1 '1' or more before 7", True),
]

PRECISION: list[tuple[str, bool | None]] = [
    (f"@2020-06-01T10:00:00Z during {YEAR}", True),
    (f"@2020-06-01T10:00:00Z in {YEAR}", True),
    (f"@2020-06-01 during {YEAR}", True),
    (f"@2020 during {YEAR}", None),
    (f"@2020-12-31 during {YEAR}", True),
    (f"@2021-01-01 during {YEAR}", False),
    (f"{YEAR} includes @2020-06-01T10:00:00Z", True),
    (f"Interval[@2020-02-01, @2020-12-31] during {YEAR}", True),
    (f"Interval[@2019-12-31, @2020-12-31] during {YEAR}", False),
    (f"{YEAR} includes Interval[@2020-02-01T08:00:00+02:00, @2020-02-01T09:00:00+02:00]", True),
    ("@2018-01-31T10:00:00 in day of Interval[@2018-01-01T00:00:00, @2018-01-31T00:00:00]", True),
    ("@2018-01-31T10:00:00 in Interval[@2018-01-01T00:00:00, @2018-01-31T00:00:00]", False),
    ("@2018-01-31T10:00:00 during day of Interval[@2018-01-01T00:00:00, @2018-01-31T00:00:00]", True),
    ("Interval[@2018-01-01T00:00:00, @2018-01-31T00:00:00] includes day of @2018-01-31T10:00:00", True),
    ("Interval[@2018-01-01T00:00:00, @2018-01-31T00:00:00] contains day of @2018-01-31T10:00:00", True),
    ("@2018-01-15 on or after @2018-01-15", True),
    ("@2018-01-15 on or before @2018-01-15", True),
    ("@2018-01-15 same or after @2018-01-15", True),
    ("@2018-01-15 same month as @2018-01-20", True),
    ("@2018-01 same day as @2018-01-20", None),
    ("@2018-01 same day as @2018-02-20", False),
    ("@2018-01-07 same week as @2018-01-13", True),
    ("@2018-01-06 same week as @2018-01-07", False),
    ("@2018-01-15 before @2018-01", None),
    ("@2018-01-15 before @2018-02", True),
    ("@2018-01-15 before month of @2018-02-01", True),
    ("@2018-01-15 before month of @2018-01-20", False),
]

EQUALITY: list[tuple[str, bool | None]] = [
    ("@2020-01-01T10:00:00Z = @2020-01-01T12:00:00+02:00", True),
    ("@2020-01-01T10:00:00Z ~ @2020-01-01T12:00:00+02:00", True),
    ("{ @2020-01-01T10:00:00Z } contains @2020-01-01T12:00:00+02:00", True),
    ("@2020-01-01T10:00:00 = @2020-01-01T10:00:00.000", True),
    ("@2020-01 = @2020-01-15", None),
    ("@2020-01 != @2020-01-15", None),
    ("@2020-01 = @2020-02-15", False),
    ("@2020-01 ~ @2020-01-15", False),
    ("@T10:00 = @T10:00:00", None),
    ("1 week = 7 days", True),
    ("1 'd' = 1 day", True),
    ("2 weeks > 13 days", True),
    ("1 hour < 61 minutes", True),
    ("1 year = 12 months", True),
    ("1 'kg' > 1 'm'", None),
    ("1 'kg' = 1000 'g'", True),
    ("'a' ~ 'A'", True),
    ("'a' = 'A'", False),
    ("5 properly between 5 and 10", False),
    ("6 properly between 5 and 10", True),
    ("5 between 5 and 10", True),
]

BOUNDS: list[tuple[str, str]] = [
    ("end of Interval[1, 5)", "4"),
    ("start of Interval(1, 5]", "2"),
    ("end of Interval[1, null]", "2147483647"),
    ("end of Interval[@2018-01-01T00:00:00.000, @2019-01-01T00:00:00.000)", "@2018-12-31T23:59:59.999"),
    ("end of Interval[@2018-01-01, @2019-01-01)", "@2018-12-31"),
    ("width of Interval[1, 5)", "3"),
    ("duration in days of Interval[@2020-01-01, @2020-01-31)", "29"),
    ("point from Interval[1, 2)", "1"),
    ("Interval[1, 5] union Interval[6, 10]", "Interval[1, 10]"),
    (
        "Interval[@2018-01-01, @2018-01-31] union Interval[@2018-02-01, @2018-02-28]",
        "Interval[@2018-01-01, @2018-02-28]",
    ),
    ("Interval[1, 10] except Interval[1, 3]", "Interval[4, 10]"),
    ("Interval[1, 5]", "Interval[1, 6)"),
    ("-10 mod 3", "-1"),
    ("10 mod -3", "1"),
    ("-10 div 3", "-3"),
    ("3 days + 1 day", "4 days"),
    ("1 'kg' + 500 'g'", "1500 'g'"),
    ("1 week + 1 day", "8 days"),
    ("@2012-01-01 + 1 'd'", "@2012-01-02"),
    ("@2012-01-31 + 1 month", "@2012-02-29"),
    ("@T23:00 + 2 hours", "@T01:00"),
    ("difference in months between @2020-01-31 and @2020-02-01", "1"),
    ("difference in years between @2019-12-31 and @2020-01-01", "1"),
    ("difference in hours between @2020-01-01T10:59:00 and @2020-01-01T11:01:00", "1"),
    ("months between @2020-01-31 and @2020-02-29", "0"),
    ("years between @2000-06-15 and @2020-06-14", "19"),
]

UNKNOWN: list[str] = [
    "3 in Interval[1, null)",
    "end of Interval[1, null)",
    "Interval[1, null) overlaps Interval[3, 4]",
]


@pytest.mark.parametrize(("expression", "expected"), [*BOUNDARIES, *OFFSETS, *PRECISION, *EQUALITY])
def test_what_an_expression_says(expression: str, expected: bool | None) -> None:
    """A comparison answers what the specification says, null included."""
    assert holds(expression) is expected


@pytest.mark.parametrize(("expression", "expected"), BOUNDS)
def test_what_an_expression_is_worth(expression: str, expected: str) -> None:
    """A value is the one the specification gives."""
    assert holds(f"({expression}) = ({expected})") is True


@pytest.mark.parametrize("expression", UNKNOWN)
def test_an_open_null_bound_is_unknown(expression: str) -> None:
    """An open null bound is one nobody knows, and what depends on it is null."""
    assert holds(expression) is None


def test_a_point_below_an_interval_with_an_unknown_end_is_not_in_it() -> None:
    """What the known bound decides does not wait for the unknown one."""
    assert holds("0 in Interval[1, null)") is False


@pytest.mark.parametrize("expression", ["@T10:00 before @2020-01-01", "'a' before 1", "@2020-01-01 + 1 'mg'"])
def test_values_of_two_kinds_are_refused(expression: str) -> None:
    """Values there is no order between are an error of the engine's own, never a Python one."""
    with pytest.raises(CQLError):
        holds(expression)

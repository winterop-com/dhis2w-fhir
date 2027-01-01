"""CQL-specific types.

This module defines the CQL type system including:
- CQLCode: Represents a coded value with system, code, and display
- CQLConcept: A concept represented by multiple codes
- CQLInterval: An interval with low/high bounds (open or closed)
- CQLTuple: A structured type with named elements
- CQLRatio: A ratio of two quantities
"""

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from dhis2w_fhir_engine.evaluation.exceptions import CQLError

from ..points import Edge, compare_points, predecessor, successor, type_limit
from ..types import FHIRDate, FHIRDateTime, Quantity


class CQLCode(BaseModel):
    """CQL Code type representing a coded value.

    A Code consists of:
    - code: The code value
    - system: The code system URI
    - display: Optional human-readable display name
    - version: Optional code system version
    """

    model_config = ConfigDict(frozen=True)

    code: str
    system: str
    display: str | None = None
    version: str | None = None

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CQLCode):
            # Equivalence in CQL compares code and system
            return self.code == other.code and self.system == other.system
        return False

    def __hash__(self) -> int:
        return hash((self.code, self.system))

    def __str__(self) -> str:
        if self.display:
            return f"Code '{self.code}' from {self.system} display '{self.display}'"
        return f"Code '{self.code}' from {self.system}"

    def equivalent(self, other: "CQLCode") -> bool:
        """CQL equivalence (~) - compares code and system only."""
        return self.code == other.code and self.system == other.system


class CQLConcept(BaseModel):
    """CQL Concept type representing a concept with multiple codes.

    A Concept consists of:
    - codes: One or more codes representing the concept
    - display: Optional human-readable display name
    """

    model_config = ConfigDict(frozen=True)

    codes: tuple[CQLCode, ...] = ()
    display: str | None = None

    @field_validator("codes", mode="before")
    @classmethod
    def convert_codes_to_tuple(cls, value: Any) -> tuple[CQLCode, ...]:
        if isinstance(value, list):
            return tuple(value)
        codes: tuple[CQLCode, ...] = value
        return codes

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CQLConcept):
            return set(self.codes) == set(other.codes)
        return False

    def __hash__(self) -> int:
        return hash(self.codes)

    def __str__(self) -> str:
        codes_str = ", ".join(str(c) for c in self.codes)
        if self.display:
            return f"Concept {{ {codes_str} }} display '{self.display}'"
        return f"Concept {{ {codes_str} }}"


def all_of(*answers: bool | None) -> bool | None:
    """Return the three-valued `and` of several answers: false beats unknown, and unknown beats true."""
    if any(answer is False for answer in answers):
        return False
    return None if any(answer is None for answer in answers) else True


def any_of(*answers: bool | None) -> bool | None:
    """Return the three-valued `or` of several answers: true beats unknown, and unknown beats false."""
    if any(answer is True for answer in answers):
        return True
    return None if any(answer is None for answer in answers) else False


def _before(left: Any, right: Any, precision: str | None = None) -> bool | None:
    """Report whether one point is before another."""
    compared = compare_points(left, right, precision)
    return None if compared is None else compared < 0


def _at_or_before(left: Any, right: Any, precision: str | None = None) -> bool | None:
    """Report whether one point is before another or the same."""
    compared = compare_points(left, right, precision)
    return None if compared is None else compared <= 0


def _same(left: Any, right: Any, precision: str | None = None) -> bool | None:
    """Report whether two points are the same."""
    compared = compare_points(left, right, precision)
    return None if compared is None else compared == 0


class CQLInterval[T](BaseModel):
    """CQL Interval type representing a range of values.

    An Interval consists of:
    - low: The lower bound
    - high: The upper bound
    - low_closed: Whether the low bound is included (default True)
    - high_closed: Whether the high bound is included (default True)

    A null bound is two different statements. Closed, it runs to the end of the type: `Interval[1, null]`
    holds every Integer from 1. Open, it is a bound nobody knows: whether `Interval[1, null)` holds 5 is null.

    The relations answer true, false, or None for what the bounds do not decide, and take the precision a
    temporal comparison stops at. Supports intervals of Integer, Decimal, Date, DateTime, Time, and Quantity.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    low: Any | None = None
    high: Any | None = None
    low_closed: bool = True
    high_closed: bool = True

    def first_point(self) -> Any:
        """Return the first point in the interval: a value, the `Edge` it runs to, or None when unknown."""
        if self.low is None:
            return Edge.BEGINNING if self.low_closed else None
        return self.low if self.low_closed else successor(self.low)

    def last_point(self) -> Any:
        """Return the last point in the interval: a value, the `Edge` it runs to, or None when unknown."""
        if self.high is None:
            return Edge.END if self.high_closed else None
        return self.high if self.high_closed else predecessor(self.high)

    def start(self) -> Any | None:
        """Return `start of`: the first value in the interval, which for an open bound is the one after it."""
        first = self.first_point()
        return type_limit(self.high, first) if isinstance(first, Edge) else first

    def end(self) -> Any | None:
        """Return `end of`: the last value in the interval, which for an open bound is the one before it."""
        last = self.last_point()
        return type_limit(self.low, last) if isinstance(last, Edge) else last

    def width(self) -> Any | None:
        """Return the distance from the first value in the interval to the last."""
        first, last = self.start(), self.end()
        return None if first is None or last is None else last - first

    def _holds_from_below(self, value: Any, precision: str | None) -> bool | None:
        """Report whether a point is at or after the start.

        Where the first point does not decide it an open bound is compared as written: a date is before an
        open bound at midnight of the next day although it states no time.
        """
        from_first = _at_or_before(self.first_point(), value, precision)
        if from_first is not None or self.low is None or self.low_closed or precision is not None:
            return from_first
        return _before(self.low, value)

    def _holds_from_above(self, value: Any, precision: str | None) -> bool | None:
        """Report whether a point is at or before the end."""
        to_last = _at_or_before(value, self.last_point(), precision)
        if to_last is not None or self.high is None or self.high_closed or precision is not None:
            return to_last
        return _before(value, self.high)

    def __contains__(self, value: Any) -> bool:
        """Report whether a value is known to be in the interval."""
        return self.contains(value) is True

    def contains(self, value: Any, precision: str | None = None) -> bool | None:
        """Report whether a point is in the interval."""
        if value is None:
            return None
        return all_of(self._holds_from_below(value, precision), self._holds_from_above(value, precision))

    def properly_contains(self, value: Any, precision: str | None = None) -> bool | None:
        """Report whether a point is in the interval and is neither its first point nor its last."""
        if value is None:
            return None
        return all_of(
            _before(self.first_point(), value, precision),
            _before(value, self.last_point(), precision),
        )

    def includes(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether every point of another interval is in this one."""
        return all_of(
            self._holds_from_below(other.first_point(), precision),
            self._holds_from_above(other.last_point(), precision),
        )

    def properly_includes(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval includes another and is larger than it."""
        return all_of(
            self.includes(other, precision),
            any_of(
                _before(self.first_point(), other.first_point(), precision),
                _before(other.last_point(), self.last_point(), precision),
            ),
        )

    def same_as(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether two intervals start at the same point and end at the same point."""
        return all_of(
            _same(self.first_point(), other.first_point(), precision),
            _same(self.last_point(), other.last_point(), precision),
        )

    def overlaps(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether two intervals have a point in common."""
        return all_of(
            _at_or_before(self.first_point(), other.last_point(), precision),
            _at_or_before(other.first_point(), self.last_point(), precision),
        )

    def overlaps_before(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval overlaps another and starts before it."""
        return all_of(_before(self.first_point(), other.first_point(), precision), self.overlaps(other, precision))

    def overlaps_after(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval overlaps another and ends after it."""
        return all_of(_before(other.last_point(), self.last_point(), precision), self.overlaps(other, precision))

    def meets(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether one interval ends right before the other starts."""
        return any_of(self.meets_before(other, precision), self.meets_after(other, precision))

    def meets_before(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval ends right before another starts."""
        last, first = self.last_point(), other.first_point()
        if isinstance(last, Edge) or isinstance(first, Edge):
            return False
        try:
            return _same(successor(last), first, precision)
        except CQLError:
            return False

    def meets_after(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval starts right after another ends."""
        return other.meets_before(self, precision)

    def starts(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval starts where another does and ends no later."""
        return all_of(
            _same(self.first_point(), other.first_point(), precision),
            _at_or_before(self.last_point(), other.last_point(), precision),
        )

    def ends(self, other: "CQLInterval[Any]", precision: str | None = None) -> bool | None:
        """Report whether this interval ends where another does and starts no earlier."""
        return all_of(
            _at_or_before(other.first_point(), self.first_point(), precision),
            _same(self.last_point(), other.last_point(), precision),
        )

    def _from(self, low: "CQLInterval[Any]", high: "CQLInterval[Any]") -> "CQLInterval[Any]":
        """Return the interval from one interval's low bound to another's high bound, as they are written."""
        return CQLInterval(low=low.low, low_closed=low.low_closed, high=high.high, high_closed=high.high_closed)

    def union(self, other: "CQLInterval[Any]") -> "CQLInterval[Any] | None":
        """Return the interval holding the points of both, or None when they neither overlap nor meet."""
        if any_of(self.overlaps(other), self.meets(other)) is not True:
            return None
        low, high = (
            _at_or_before(self.first_point(), other.first_point()),
            _at_or_before(other.last_point(), self.last_point()),
        )
        if low is None or high is None:
            return None
        return self._from(self if low else other, self if high else other)

    def intersect(self, other: "CQLInterval[Any]") -> "CQLInterval[Any] | None":
        """Return the points both intervals hold, or None when there are none."""
        if self.overlaps(other) is not True:
            return None
        low, high = (
            _at_or_before(other.first_point(), self.first_point()),
            _at_or_before(self.last_point(), other.last_point()),
        )
        if low is None or high is None:
            return None
        return self._from(self if low else other, self if high else other)

    def except_(self, other: "CQLInterval[Any]") -> "CQLInterval[Any] | None":
        """Return the points of this interval the other does not hold.

        None when nothing is left, and when what is left is two intervals.
        """
        overlapping = self.overlaps(other)
        if overlapping is None:
            return None
        if not overlapping:
            return self.model_copy()
        starts_before = _before(self.first_point(), other.first_point())
        ends_after = _before(other.last_point(), self.last_point())
        if starts_before is None or ends_after is None or starts_before == ends_after:
            return None
        if starts_before:
            return CQLInterval(
                low=self.low, low_closed=self.low_closed, high=other.low, high_closed=not other.low_closed
            )
        return CQLInterval(
            low=other.high, low_closed=not other.high_closed, high=self.high, high_closed=self.high_closed
        )

    def __eq__(self, other: object) -> bool:
        """Report whether two intervals are written the same or hold the same points."""
        if not isinstance(other, CQLInterval):
            return False
        mine = (self.low, self.high, self.low_closed, self.high_closed)
        if mine == (other.low, other.high, other.low_closed, other.high_closed):
            return True
        try:
            return self.same_as(other) is True
        except CQLError:
            return False

    def __hash__(self) -> int:
        """Hash the points the interval runs between, so equal intervals hash alike however they are written."""
        try:
            return hash((self.first_point(), self.last_point()))
        except CQLError:
            return hash((self.low, self.high))

    def __str__(self) -> str:
        low_bracket = "[" if self.low_closed else "("
        high_bracket = "]" if self.high_closed else ")"
        low_str = str(self.low) if self.low is not None else ""
        high_str = str(self.high) if self.high is not None else ""
        return f"Interval{low_bracket}{low_str}, {high_str}{high_bracket}"


class CQLTuple(BaseModel):
    """CQL Tuple type representing a structured value with named elements.

    A Tuple is essentially a dictionary with string keys and any values.
    Used for query results and structured data.
    """

    model_config = ConfigDict(extra="allow")

    elements: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        if name in ("elements", "model_fields", "model_config", "__dict__", "__pydantic_fields_set__"):
            return super().__getattribute__(name)
        try:
            elements = super().__getattribute__("elements")
            if name in elements:
                return elements[name]
        except AttributeError:
            pass
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __getitem__(self, key: str) -> Any:
        return self.elements.get(key)

    def __setitem__(self, key: str, value: Any) -> None:
        self.elements[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self.elements

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CQLTuple):
            return self.elements == other.elements
        if isinstance(other, dict):
            return self.elements == other
        return False

    def __hash__(self) -> int:
        return hash(tuple(sorted(self.elements.items())))

    def __str__(self) -> str:
        items = ", ".join(f"{k}: {v}" for k, v in self.elements.items())
        return f"Tuple {{ {items} }}"

    def keys(self) -> list[str]:
        """Get all element names."""
        return list(self.elements.keys())

    def values(self) -> list[Any]:
        """Get all element values."""
        return list(self.elements.values())

    def items(self) -> list[tuple[str, Any]]:
        """Get all (name, value) pairs."""
        return list(self.elements.items())


class CQLRatio(BaseModel):
    """CQL Ratio type representing a ratio of two quantities.

    A Ratio consists of:
    - numerator: The numerator quantity
    - denominator: The denominator quantity
    """

    model_config = ConfigDict(frozen=True)

    numerator: Quantity
    denominator: Quantity

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CQLRatio):
            # Ratios are equal if their decimal equivalents are equal
            # (when units are compatible)
            return self.numerator == other.numerator and self.denominator == other.denominator
        return False

    def __hash__(self) -> int:
        return hash((self.numerator, self.denominator))

    def __str__(self) -> str:
        return f"{self.numerator} : {self.denominator}"

    def to_decimal(self) -> Decimal | None:
        """Convert ratio to decimal value (if units cancel)."""
        if self.numerator.unit == self.denominator.unit:
            if self.denominator.value == 0:
                return None
            return self.numerator.value / self.denominator.value
        return None


# Type aliases for CQL
CQLBoolean = bool
CQLInteger = int
CQLDecimal = Decimal
CQLString = str
CQLDate = FHIRDate
CQLDateTime = FHIRDateTime
CQLQuantity = Quantity
CQLList = list


def is_cql_type(value: Any) -> bool:
    """Check if a value is a recognized CQL type."""
    return isinstance(
        value,
        (
            bool,
            int,
            float,
            Decimal,
            str,
            FHIRDate,
            FHIRDateTime,
            Quantity,
            CQLCode,
            CQLConcept,
            CQLInterval,
            CQLTuple,
            CQLRatio,
            list,
            type(None),
        ),
    )


def cql_type_name(value: Any) -> str:
    """Get the CQL type name for a value."""
    if value is None:
        return "Null"
    if isinstance(value, bool):
        return "Boolean"
    if isinstance(value, int):
        return "Integer"
    if isinstance(value, Decimal | float):
        return "Decimal"
    if isinstance(value, str):
        return "String"
    if isinstance(value, FHIRDate):
        return "Date"
    if isinstance(value, FHIRDateTime):
        return "DateTime"
    if isinstance(value, Quantity):
        return "Quantity"
    if isinstance(value, CQLCode):
        return "Code"
    if isinstance(value, CQLConcept):
        return "Concept"
    if isinstance(value, CQLInterval):
        return "Interval"
    if isinstance(value, CQLTuple):
        return "Tuple"
    if isinstance(value, CQLRatio):
        return "Ratio"
    if isinstance(value, list):
        return "List"
    if isinstance(value, dict):
        return "Tuple"  # FHIR resources are treated as tuples
    return "Unknown"

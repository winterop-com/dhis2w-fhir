"""The operators of CQL over evaluated operands.

The CQL evaluator reaches them from a parse tree and the ELM evaluator from an expression node, so an operator
means the same thing in both.
"""

import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import cmp_to_key
from typing import Any

from ..distinct import distinct_values
from ..exceptions import CQLError
from ..points import (
    add_duration,
    as_fhir_temporal,
    boundaries_crossed,
    compare_points,
    duration_unit,
    is_temporal,
    sort_order,
    truncated_quotient,
    units_between,
)
from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from .fhir_values import point_value, system_value, temporal_from_text
from .functions import get_registry
from .functions.intervals import collapse_intervals, expand_interval
from .timing import TimingPhrase, TimingRelation, evaluate_timing
from .types import CQLCode, CQLConcept, CQLInterval, CQLRatio, all_of, any_of

#: The types whose values a document holds as text, by name.
_TEMPORAL_TYPES: dict[str, type | tuple[type, ...]] = {
    "date": FHIRDate,
    "datetime": FHIRDateTime,
    "instant": FHIRDateTime,
    "time": FHIRTime,
}

#: The types `is` can tell a value of from a value of another.
_NAMED_TYPES: frozenset[str] = frozenset(
    {"integer", "decimal", "string", "boolean", "quantity", "code", "concept", "ratio", "any", "period", "coding"}
    | {"codeableconcept", *_TEMPORAL_TYPES}
)


def point_from(interval: CQLInterval[Any]) -> Any:
    """Return the only point an interval holds.

    Raises:
        CQLError: The interval holds more than one, or it is not known what it holds.
    """
    if compare_points(interval.first_point(), interval.last_point()) != 0:
        raise CQLError(f"point from requires a unit interval, one that holds a single point: {interval}")
    return interval.start()


def temporal_shape_of(value: Any) -> Any:
    """Return the temporal value a comparison should read its partner as, or None when there is none.

    An interval answers with whichever endpoint carries a temporal value, so `during Interval[@2020-01-01,
    @2025-01-01]` reads its point the same way `< @2020-01-01` reads its right-hand side.
    """
    candidates = (value.low, value.high) if isinstance(value, CQLInterval) else (value,)
    return next((candidate for candidate in candidates if is_temporal(candidate)), None)


def read_as_temporal(text: str, alongside: Any) -> FHIRDate | FHIRDateTime | FHIRTime | None:
    """Read a FHIR date, dateTime, or time string as the temporal kind the value beside it is.

    Returns None when the string is not shaped like one of the three, which is what tells the caller to
    refuse the comparison instead of guessing at it.
    """
    if isinstance(alongside, FHIRTime):
        return FHIRTime.parse(text)
    if "T" in text or ":" in text:
        return FHIRDateTime.parse(text)
    if isinstance(alongside, FHIRDateTime):
        return FHIRDateTime.parse(text)
    return FHIRDate.parse(text)


def temporal_refusal(text: str, alongside: Any, operator_text: str) -> str:
    """Spell why a string could not stand opposite a temporal value in a comparison."""
    return (
        f"Cannot compare the string {text!r} to a {type(alongside).__name__} with '{operator_text}': "
        "it is not a date, dateTime, or time"
    )


def coerce_temporal_operands(left: Any, right: Any, operator_text: str, refuse: bool = True) -> tuple[Any, Any]:
    """Read a date-shaped string operand as its temporal value when the operand it meets is temporal.

    This is CQL's implicit conversion posture applied at the comparison sites rather than as a blanket
    string-to-date guess. A FHIR `date`, `dateTime`, or `instant` element arrives from the wire as a JSON
    string, so `P.birthDate < @1980-01-01` and `O.effective during Interval[...]` put a string on one side
    of a temporal comparison; the string is read as the same temporal kind as the other side, exactly as
    an explicit `ToDate` would read it.

    A FHIR element - a Period, a Quantity, a CodeableConcept - is read as the CQL value it stands for, and two
    strings that both state a full date are read as dates.

    What is coerced: a string that parses as a FHIR date, dateTime, or time, and only when the operand
    facing it is a temporal point or an interval of temporal points. Other strings are left alone, a string
    facing a number is left alone, and a string facing a temporal that does not parse as one - `P.id <
    @1980-01-01` - refuses with a CQLError naming the string, because answering false there would report
    an ordering the data never stated.

    Args:
        left: Left operand.
        right: Right operand.
        operator_text: The operator as written, for the refusal message.
        refuse: Raise on a non-temporal string facing a temporal; when False, hand the operands back
            unchanged so an operator with its own defined answer for a type mismatch keeps it.
    """
    left, right = system_value(left), system_value(right)
    if isinstance(left, str) and isinstance(right, str):
        dates = temporal_from_text(left), temporal_from_text(right)
        full = min(len(left), len(right)) >= len("2020-01-01") and None not in dates
        return dates if full else (left, right)
    left_shape = temporal_shape_of(right) if isinstance(left, str) else None
    right_shape = temporal_shape_of(left) if isinstance(right, str) else None

    if left_shape is not None:
        read = read_as_temporal(left, left_shape)
        if read is None:
            if refuse:
                raise CQLError(temporal_refusal(left, left_shape, operator_text))
            return left, right
        left = read

    if right_shape is not None:
        read = read_as_temporal(right, right_shape)
        if read is None:
            if refuse:
                raise CQLError(temporal_refusal(right, right_shape, operator_text))
            return left, right
        right = read

    return left, right


def _is_resource(value: Any) -> bool:
    """Report whether a value is a resource of a document."""
    return isinstance(value, dict) and "resourceType" in value


def _keyed_order(left: tuple[Any, Any], right: tuple[Any, Any]) -> int:
    """Order two results by the key each is paired with."""
    return sort_order(left[0], right[0])


def ordered_by(results: list[Any], keys: list[Any], descending: bool) -> list[Any]:
    """Order results by a key for each, keeping nulls last. Keys nothing decides between keep their order.

    Raises:
        CQLError: Two of the keys have no order between them, so neither has the result.
    """
    keyed = [(point_value(key), item) for key, item in zip(keys, results, strict=True)]
    ranked = [pair for pair in keyed if pair[0] is not None]
    unranked = [item for key, item in keyed if key is None]
    ranked.sort(key=cmp_to_key(_keyed_order), reverse=descending)
    return [item for _, item in ranked] + unranked


class CQLOperators:
    """What each operator answers for the operands it is given. It holds no state."""

    @staticmethod
    def interval(low: Any, high: Any, low_closed: bool, high_closed: bool) -> CQLInterval[Any] | None:
        """Return the interval between two bounds, and null for one with no bound stated.

        Raises:
            CQLError: The interval ends before it starts.
        """
        low, high = point_value(low), point_value(high)
        if low is None and high is None:
            return None
        if low is not None and high is not None:
            low, high = coerce_temporal_operands(low, high, "Interval")
        interval: CQLInterval[Any] = CQLInterval(low=low, high=high, low_closed=low_closed, high_closed=high_closed)
        compared = compare_points(interval.first_point(), interval.last_point())
        if compared is not None and compared > 0:
            raise CQLError(
                f"Invalid Interval - the ending boundary must be greater than or equal to the starting boundary: "
                f"{interval}"
            )
        return interval

    @staticmethod
    def boundary(value: Any, boundary: str) -> Any:
        """Return the start or the end of an interval."""
        value = system_value(value)
        if not isinstance(value, CQLInterval):
            return None
        return value.start() if boundary == "start" else value.end()

    @staticmethod
    def width(value: Any) -> Any:
        """Return how far apart the ends of an interval are."""
        value = system_value(value)
        return value.width() if isinstance(value, CQLInterval) else None

    @classmethod
    def size(cls, value: Any) -> Any:
        """Return how many points an interval of integers holds, and how wide any other is."""
        width = cls.width(value)
        return width + 1 if isinstance(width, int) else width

    @staticmethod
    def point(value: Any) -> Any:
        """Return the one point of an interval that holds one."""
        value = system_value(value)
        return point_from(value) if isinstance(value, CQLInterval) else None

    @staticmethod
    def instance(type_name: str, elements: dict[str, Any]) -> Any:
        """Return an instance of a type: CQL's own value for a type of its own, and a document for a FHIR type."""
        if type_name.startswith("FHIR."):
            return {"resourceType": type_name.removeprefix("FHIR."), **elements}
        system_type = type_name.removeprefix("System.")
        if system_type == "Quantity":
            return system_value(elements) if elements.get("value") is not None else None
        if system_type == "Code":
            return system_value(elements) if elements.get("code") is not None else None
        if system_type == "Concept":
            codes = [system_value(code) for code in elements.get("codes") or [] if code is not None]
            return CQLConcept(codes=tuple(codes), display=elements.get("display"))
        return {"resourceType": type_name, **elements}

    @staticmethod
    def item(source: Any, index: Any) -> Any:
        """Return the item of a list, or the character of a string, at an index from zero."""
        if source is None or index is None or not 0 <= index < len(source):
            return None
        return source[index]

    def equality(self, left: Any, right: Any, operator_text: str) -> bool | None:
        """Evaluate `=`, `!=`, `~` and `!~`. Equivalence always has an answer; equality with a null has none."""
        # Two elements of a document compare as they are written; one opposite a CQL value is read as one
        if not (isinstance(left, dict) and isinstance(right, dict)):
            left, right = self.alike(left, right)
        if operator_text in ("~", "!~"):
            alike = self.equivalent(left, right)
            return alike if alike is None or operator_text == "~" else not alike
        if left is None or right is None:
            return None
        # A type mismatch is already false, so a string that states no date is left to that answer
        if not isinstance(left, dict) and not isinstance(right, dict):
            left, right = coerce_temporal_operands(left, right, operator_text, refuse=False)
        equal = self.equals(left, right)
        return equal if equal is None or operator_text == "=" else not equal

    def inequality(self, left: Any, right: Any, operator_text: str) -> bool | None:
        """Evaluate `<`, `<=`, `>` and `>=`, where an interval is a value known only to be in it."""
        if left is None or right is None:
            return None
        left, right = coerce_temporal_operands(left, right, operator_text)
        if isinstance(left, CQLInterval) and not isinstance(right, CQLInterval):
            return self.compare_interval_to_scalar(left, right, operator_text)
        if isinstance(right, CQLInterval) and not isinstance(left, CQLInterval):
            flipped = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[operator_text]
            return self.compare_interval_to_scalar(right, left, flipped)
        compared = compare_points(left, right, decimal_seconds=True)
        if compared is None:
            return None
        return {"<": compared < 0, "<=": compared <= 0, ">": compared > 0, ">=": compared >= 0}[operator_text]

    def membership(self, element: Any, container: Any, precision: str | None = None) -> bool | None:
        """Evaluate `in` and `contains`, with the precision dates are compared to.

        A null element gives null and a null container false. A null in a list does not match an element
        that is not null.
        """
        container = system_value(container)
        if element is None:
            return None
        if container is None:
            return False
        if isinstance(container, list):
            return self.is_member(element, container)
        if isinstance(container, CQLInterval):
            element, _ = coerce_temporal_operands(element, container, "in")
            return container.contains(element, precision)
        return None

    def timing(self, phrase: TimingPhrase, left: Any, right: Any, operator_text: str) -> bool | None:
        """Evaluate a timing phrase between points, intervals or lists."""
        if left is not None and right is not None:
            left, right = coerce_temporal_operands(left, right, operator_text)
        # A null container holds nothing; anything else said about null is null
        if phrase.relation is TimingRelation.INCLUDES and left is None:
            return False
        if phrase.relation is TimingRelation.INCLUDED_IN and right is None:
            return False
        if isinstance(left, list) or isinstance(right, list):
            return self.list_timing(phrase, left, right)
        return evaluate_timing(phrase, left, right)

    def combined(self, left: Any, right: Any, operator_text: str) -> Any:
        """Evaluate `union`, `intersect` and `except` between two intervals or two lists."""
        left, right = system_value(left), system_value(right)
        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            return {"union": left.union, "intersect": left.intersect, "except": left.except_}[operator_text](right)
        if isinstance(left, CQLInterval) or isinstance(right, CQLInterval):
            if left is None or right is None:
                return None
            raise CQLError(f"Cannot evaluate {operator_text} between an interval and a list")
        if left is None and right is None:
            return None
        if left is None:
            return right if operator_text == "union" else None
        if right is None:
            return None if operator_text == "intersect" else left
        left = left if isinstance(left, list) else [left]
        right = right if isinstance(right, list) else [right]
        if operator_text == "union":
            # The official suite keeps an equal value from each side. A resource both sides reach is one thing.
            reached = {(item.get("resourceType"), item.get("id")) for item in left if _is_resource(item)}
            return left + [
                item
                for item in right
                if not (_is_resource(item) and (item.get("resourceType"), item.get("id")) in reached and item in left)
            ]
        return [
            item
            for item in left
            if any(self.same_value(item, other) for other in right) == (operator_text == "intersect")
        ]

    @staticmethod
    def negated(value: Any) -> Any:
        """Return a number or quantity with the other sign, every digit kept."""
        value = system_value(value)
        if isinstance(value, Quantity):
            return Quantity(value=value.value.copy_negate(), unit=value.unit)
        if isinstance(value, Decimal):
            return value.copy_negate()
        return None if value is None else -value

    @staticmethod
    def power(base: Any, exponent: Any) -> Any:
        """Raise a number to a power."""
        if base is None or exponent is None:
            return None
        if exponent == 0:
            return Decimal(1)
        try:
            return Decimal(base) ** Decimal(exponent)
        except ArithmeticError:
            # A root of a negative number, zero to a negative power, or more than a Decimal holds
            return None

    def duration(self, start: Any, end: Any, unit: str) -> Any:
        """Return how many whole units lie between two points."""
        start, end = point_value(start), point_value(end)
        return None if start is None or end is None else self.distance(start, end, unit, units_between)

    def difference(self, start: Any, end: Any, unit: str) -> Any:
        """Return how many boundaries of a unit are crossed between two points."""
        start, end = point_value(start), point_value(end)
        return None if start is None or end is None else self.distance(start, end, unit, boundaries_crossed)

    def age(self, born: Any, at: Any, unit: str) -> Any:
        """Return the age a birth date gives at a date, counted in whole units."""
        born, at = point_value(born), as_fhir_temporal(point_value(at))
        if born is None or at is None:
            return None
        if isinstance(as_fhir_temporal(born), FHIRDate) and isinstance(at, FHIRDateTime):
            at = FHIRDate(year=at.year, month=at.month, day=at.day)
        return self.distance(born, at, unit, units_between)

    @staticmethod
    def component(value: Any, unit: str) -> Any:
        """Return one component of a date or time, or the whole of its `date` or `time`."""
        value = point_value(value)
        unit = unit.lower()
        if unit == "date":
            return FHIRDate(year=value.year, month=value.month, day=value.day) if hasattr(value, "year") else None
        if unit == "time":
            if getattr(value, "hour", None) is None:
                return None
            return FHIRTime(hour=value.hour, minute=value.minute, second=value.second, millisecond=value.millisecond)
        if unit in ("timezone", "timezoneoffset"):
            return get_registry().call("timezoneoffset", [value])
        name = duration_unit(unit)
        return None if name is None else getattr(value, name, None)

    @staticmethod
    def collapsed(value: Any) -> Any:
        """Return the fewest intervals that hold the points of a list of intervals."""
        value = system_value(value)
        if isinstance(value, CQLInterval):
            return [value]
        if not isinstance(value, list):
            return []
        intervals = [system_value(item) for item in value]
        if any(item is not None and not isinstance(item, CQLInterval) for item in intervals):
            raise CQLError("collapse requires a list of intervals")
        return collapse_intervals(intervals)

    @staticmethod
    def expanded(value: Any, per: Any) -> list[Any]:
        """Expand an interval into the points a step apart in it, or a list of intervals into steps.

        Each step is an interval as wide as `per`, and one that does not fit whole is left out.
        """
        value = system_value(value)
        if isinstance(value, CQLInterval):
            return [step.low for step in expand_interval(value, per)]
        if not isinstance(value, list):
            return []
        intervals = [system_value(item) for item in value]
        return [step for item in intervals if isinstance(item, CQLInterval) for step in expand_interval(item, per)]

    def distinct(self, value: Any) -> Any:
        """Return a list with each value once and its nulls left out."""
        if not isinstance(value, list):
            return value
        return self.distinct_values([item for item in value if item is not None])

    @staticmethod
    def flattened(value: Any) -> Any:
        """Return a list of lists as one list."""
        if not isinstance(value, list):
            return value
        return [inner for item in value for inner in (item if isinstance(item, list) else [item])]

    @staticmethod
    def singleton(value: Any) -> Any:
        """Return the one element of a list, or null when it is empty."""
        if not isinstance(value, list):
            return value
        if len(value) > 1:
            raise CQLError("singleton from requires a list with at most one element")
        return value[0] if value else None

    @staticmethod
    def converted_to_unit(value: Any, unit: str) -> Any:
        """Return a quantity in another unit, or a number as a quantity in it."""
        value = system_value(value)
        if isinstance(value, Quantity):
            return value.converted_to(unit)
        return Quantity(value=Decimal(str(value)), unit=unit) if isinstance(value, int | float | Decimal) else value

    @staticmethod
    def alike(left: Any, right: Any) -> tuple[Any, Any]:
        """Read a FHIR element as a CQL value where the other operand is one, a Code as a Concept beside one."""
        kinds = (Quantity, CQLInterval, CQLCode, CQLConcept)
        if isinstance(left, kinds):
            right = system_value(right)
        elif isinstance(right, kinds):
            left = system_value(left)
        if isinstance(left, CQLConcept) and isinstance(right, CQLCode):
            right = CQLConcept(codes=(right,))
        elif isinstance(right, CQLConcept) and isinstance(left, CQLCode):
            left = CQLConcept(codes=(left,))
        return left, right

    @staticmethod
    def compare_interval_to_scalar(interval: CQLInterval[Any], scalar: Any, op: str) -> bool | None:
        """Compare a value known only to be in an interval with one that is known.

        True where every value of the interval satisfies the comparison, False where none does, and null where
        it depends on which one it is. A bound that is not stated limits nothing.
        """
        low = None if interval.low is None else compare_points(interval.low, scalar, decimal_seconds=True)
        high = None if interval.high is None else compare_points(interval.high, scalar, decimal_seconds=True)
        above = low is not None and (low > 0 or (low == 0 and not interval.low_closed))
        below = high is not None and (high < 0 or (high == 0 and not interval.high_closed))
        at_least, at_most = low is not None and low >= 0, high is not None and high <= 0
        holds, fails = {
            ">": (above, at_most),
            ">=": (at_least, below),
            "<": (below, at_least),
            "<=": (at_most, above),
        }[op]
        return True if holds else False if fails else None

    def distinct_values(self, values: list[Any]) -> list[Any]:
        """Drop duplicates using CQL equality, counting nulls equal to one another."""
        return distinct_values(values, self.same_value)

    def same_value(self, left: Any, right: Any) -> bool:
        """Answer whether two values are the same value for de-duplication.

        CQL equality answers null when either side is null, but `distinct` treats nulls as equal so a
        list of nulls collapses to one. Boolean is its own type, so `true` never collapses onto `1`.
        """
        if left is None or right is None:
            return left is None and right is None
        if isinstance(left, bool) != isinstance(right, bool):
            return False
        return self.equals(left, right) is True

    def list_timing(self, phrase: TimingPhrase, left: Any, right: Any) -> bool | None:
        """Evaluate `includes` and `included in` between lists, or between a list and one element.

        A list says whether it holds null; whether null is in a list is null.
        """
        if phrase.relation is TimingRelation.INCLUDES:
            container, held = left, right
        elif phrase.relation is TimingRelation.INCLUDED_IN:
            container, held = right, left
        else:
            return None
        if not isinstance(container, list):
            return None
        if isinstance(held, list):
            return self.list_includes(container, held, phrase.proper)
        return self.list_contains_element(container, held, phrase.proper, check_container_membership=phrase.proper)

    def list_includes(self, container: list[Any], contained: list[Any], proper: bool) -> bool | None:
        """Report whether a list holds every element of another, and for `proper` something more."""
        answer = all_of(*(self.is_member(element, container) for element in contained))
        return all_of(answer, len(container) > len(contained)) if proper else answer

    def is_member(self, element: Any, container: list[Any]) -> bool | None:
        """Report whether a list holds an element equal to this one. Null is a member where the list holds null."""
        if element is None:
            return any(item is None for item in container)
        return any_of(*(self.equals(item, element, False) for item in container if item is not None))

    def list_contains_element(
        self, container: list, element: Any, proper: bool, check_container_membership: bool = True
    ) -> bool | None:
        """Check if container list contains a single element.

        Args:
            container: The list to check
            element: The element to find
            proper: If True, container must have at least one additional element
            check_container_membership: If True, checking "does list have null?" (returns false)
                                        If False, checking "is null in list?" (returns null)

        Per CQL spec:
        - list includes null -> false (we know the list's contents)
        - null included in list -> null (unknown value, can't determine)
        """
        if element is None:
            # Check if list contains null explicitly
            if any(x is None for x in container):
                if proper:
                    return len(container) > 1
                return True
            # List doesn't contain null
            if check_container_membership:
                # "list includes null" - we know the list, null is not in it
                return False
            else:
                # "null included in list" - unknown value, can't determine
                return None

        found = self.is_member(element, container)
        return all_of(found, len(container) > 1) if proper else found

    def add(self, left: Any, right: Any) -> Any:
        """Add two values."""
        if left is None or right is None:
            return None
        left, right = system_value(left), system_value(right)
        if isinstance(right, Quantity):
            left = point_value(left)
        # Uncertainty interval arithmetic: Interval[a, b] + Interval[c, d] = Interval[a+c, b+d]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left.low + right.low, high=left.high + right.high)
        # Interval[a, b] + x = Interval[a + x, b + x]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            return CQLInterval(low=left.low + right, high=left.high + right)
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left + right.low, high=left + right.high)

        # Quantity + Quantity
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left.combined_with(right)

        # Date/DateTime + Quantity (duration)
        if is_temporal(left) and isinstance(right, Quantity):
            return add_duration(left, right.value, right.unit)

        # Quantity + Date/DateTime
        if is_temporal(right) and isinstance(left, Quantity):
            return add_duration(right, left.value, left.unit)

        # The isinstance chain above leaves a union the checker will not add, because an interval with
        # an open bound falls through to here; addition is left to the values themselves.
        return left + right  # pyright: ignore[reportOperatorIssue]

    def subtract(self, left: Any, right: Any) -> Any:
        """Subtract two values."""
        if left is None or right is None:
            return None
        left, right = system_value(left), system_value(right)
        if isinstance(right, Quantity):
            left = point_value(left)
        # Uncertainty interval arithmetic: Interval[a, b] - Interval[c, d] = Interval[a-d, b-c]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left.low - right.high, high=left.high - right.low)
        # Interval[a, b] - x = Interval[a - x, b - x]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            return CQLInterval(low=left.low - right, high=left.high - right)
        # x - Interval[a, b] = Interval[x - b, x - a] (reversed order)
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left - right.high, high=left - right.low)

        # Quantity - Quantity
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left.combined_with(right, -1)

        # Date/DateTime - Quantity (duration)
        if is_temporal(left) and isinstance(right, Quantity):
            return add_duration(left, -right.value, right.unit)

        # Date/DateTime - Date/DateTime (calculate days between)
        if isinstance(left, (FHIRDate, FHIRDateTime, date, datetime)) and isinstance(
            right, (FHIRDate, FHIRDateTime, date, datetime)
        ):
            left_date = self.to_date(left)
            right_date = self.to_date(right)
            if left_date and right_date:
                delta = left_date - right_date
                return delta.days

        # The isinstance chain above leaves a union the checker will not subtract, because an interval
        # with an open bound falls through to here; subtraction is left to the values themselves.
        return left - right  # pyright: ignore[reportOperatorIssue]

    def multiply(self, left: Any, right: Any) -> Any:
        """Multiply two values."""
        if left is None or right is None:
            return None
        left, right = system_value(left), system_value(right)
        # Uncertainty interval arithmetic: Interval[a,b] * Interval[c,d] = Interval[min(ac,ad,bc,bd), max(...)]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            products = [
                left.low * right.low,
                left.low * right.high,
                left.high * right.low,
                left.high * right.high,
            ]
            return CQLInterval(low=min(products), high=max(products))
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            products = [left.low * right, left.high * right]
            return CQLInterval(low=min(products), high=max(products))
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            products = [left * right.low, left * right.high]
            return CQLInterval(low=min(products), high=max(products))

        if isinstance(left, Quantity) and isinstance(right, (int, float, Decimal)):
            return Quantity(value=left.value * Decimal(str(right)), unit=left.unit)
        if isinstance(right, Quantity) and isinstance(left, (int, float, Decimal)):
            return Quantity(value=right.value * Decimal(str(left)), unit=right.unit)
        # The isinstance chain above leaves a union the checker will not multiply, because an interval
        # with an open bound falls through to here; multiplication is left to the values themselves.
        return left * right  # pyright: ignore[reportOperatorIssue]

    def divide(self, left: Any, right: Any) -> Any:
        """Divide two values.

        Per CQL spec: Division is limited to 8 decimal places.
        """
        if left is None or right is None:
            return None
        left, right = system_value(left), system_value(right)
        if right == 0:
            return None
        if isinstance(left, Quantity) and isinstance(right, (int, float, Decimal)):
            result = left.value / Decimal(str(right))
            # Limit to 8 decimal places
            result = result.quantize(Decimal("0.00000001"))
            return Quantity(value=result, unit=left.unit)
        if isinstance(left, (int, float, Decimal)) and isinstance(right, (int, float, Decimal)):
            result = Decimal(str(left)) / Decimal(str(right))
            # Limit to 8 decimal places per CQL spec
            result = result.quantize(Decimal("0.00000001"))
            return result
        return left / right

    def truncated_divide(self, left: Any, right: Any) -> Any:
        """Truncated division (div).

        Per CQL spec: Performs integer division truncated toward zero.
        """
        if left is None or right is None:
            return None
        from dhis2w_fhir_engine.evaluation.types import Quantity

        # Handle Quantity division
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left // right

        if right == 0:
            return None
        # A Quantity by a plain number is not a pair `div` is defined for
        if isinstance(left, Quantity) or isinstance(right, Quantity):
            return None
        return truncated_quotient(left, right)

    def modulo(self, left: Any, right: Any) -> Any:
        """Return the remainder of a truncated division, which has the sign of the dividend."""
        if left is None or right is None:
            return None
        if right == 0:
            return None
        if isinstance(left, Quantity):
            return left % right
        return left - right * truncated_quotient(left, right)

    def three_valued_and(self, left: Any, right: Any) -> bool | None:
        """Three-valued AND logic."""
        if left is False or right is False:
            return False
        if left is None or right is None:
            return None
        return bool(left) and bool(right)

    def three_valued_or(self, left: Any, right: Any) -> bool | None:
        """Three-valued OR logic."""
        if left is True or right is True:
            return True
        if left is None or right is None:
            return None
        return bool(left) or bool(right)

    def three_valued_xor(self, left: Any, right: Any) -> bool | None:
        """Three-valued XOR logic."""
        if left is None or right is None:
            return None
        return bool(left) != bool(right)

    def three_valued_implies(self, left: Any, right: Any) -> bool | None:
        """Three-valued IMPLIES logic (left implies right).

        Per CQL spec: A implies B is equivalent to (not A) or B.
        """
        # false implies anything = true
        if left is False:
            return True
        # anything implies true = true
        if right is True:
            return True
        # true implies false = false
        if left is True and right is False:
            return False
        # All other cases (involving null) = null
        return None

    def equals(self, left: Any, right: Any, decimal_seconds: bool = True) -> bool | None:
        """Check equality with CQL semantics, reading seconds as a decimal unless told otherwise."""
        if left is None or right is None:
            return None

        # Handle lists
        if isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return False
            # Compare element by element, track null results
            has_null = False
            for left_item, right_item in zip(left, right, strict=True):
                result = self.equals(left_item, right_item, decimal_seconds)
                if result is False:
                    return False
                if result is None:
                    has_null = True
            # If any element comparison was null, return null
            return None if has_null else True

        # Handle Quantity with unit conversion
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            compared = compare_points(left, right)
            return None if compared is None else compared == 0

        if is_temporal(left) and is_temporal(right):
            if isinstance(left, FHIRTime | time) != isinstance(right, FHIRTime | time):
                return False
            compared = compare_points(left, right, decimal_seconds=decimal_seconds)
            return None if compared is None else compared == 0

        # Handle Interval
        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            return left.same_as(right)

        if isinstance(left, CQLConcept) and isinstance(right, CQLConcept) and 1 in (len(left.codes), len(right.codes)):
            return any(mine == theirs for mine in left.codes for theirs in right.codes)

        # Handle Code
        if isinstance(left, CQLCode) and isinstance(right, CQLCode):
            return left.equivalent(right)

        # Handle CodeableConcept (dict with 'coding') vs CQLCode
        # This allows comparing FHIR CodeableConcept to CQL Code definitions
        if isinstance(left, dict) and "coding" in left and isinstance(right, CQLCode):
            codings = left.get("coding", [])
            return any(c.get("system") == right.system and c.get("code") == right.code for c in codings)
        if isinstance(right, dict) and "coding" in right and isinstance(left, CQLCode):
            codings = right.get("coding", [])
            return any(c.get("system") == left.system and c.get("code") == left.code for c in codings)

        values_are_equal: bool = left == right
        return values_are_equal

    def equivalent(self, left: Any, right: Any) -> bool | None:
        """Check equivalence with CQL semantics (null ~ null = true)."""
        # null ~ null = true, null ~ x = false
        if left is None and right is None:
            return True
        if left is None or right is None:
            return False

        # Handle lists - compare element-wise with equivalence semantics
        if isinstance(left, list) and isinstance(right, list):
            # If lists have different lengths and either has nulls, result is null
            if len(left) != len(right):
                if any(item is None for item in left) or any(item is None for item in right):
                    return None
                return False
            # Compare element-wise - null ~ null = true
            return all(
                self.equivalent(left_item, right_item) for left_item, right_item in zip(left, right, strict=True)
            )

        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            return self.equivalent(left.start(), right.start()) and self.equivalent(left.end(), right.end())

        if isinstance(left, str) and isinstance(right, str):
            return " ".join(left.lower().split()) == " ".join(right.lower().split())

        if isinstance(left, Quantity) or is_temporal(left):
            return self.equals(left, right) is True

        if isinstance(left, CQLConcept) and isinstance(right, CQLConcept):
            return any(mine == theirs for mine in left.codes for theirs in right.codes)

        # Handle Code
        if isinstance(left, CQLCode) and isinstance(right, CQLCode):
            return left.equivalent(right)

        # Handle CodeableConcept (dict with 'coding') vs CQLCode
        if isinstance(left, dict) and "coding" in left and isinstance(right, CQLCode):
            codings = left.get("coding", [])
            return any(c.get("system") == right.system and c.get("code") == right.code for c in codings)
        if isinstance(right, dict) and "coding" in right and isinstance(left, CQLCode):
            codings = right.get("coding", [])
            return any(c.get("system") == left.system and c.get("code") == left.code for c in codings)

        values_are_equivalent: bool = left == right
        return values_are_equivalent

    def check_type(self, value: Any, type_name: str) -> bool:
        """Report whether a value is of a type, a FHIR element being of the type it stands for."""
        if value is None:
            return False
        full_name = type_name.replace('"', "")
        name = full_name.lower().removeprefix("system.").removeprefix("fhir.")
        generic = re.fullmatch(r"(list|interval)<(.+)>", name)
        if generic is not None:
            kind, of = generic.groups()
            value = system_value(value)
            if kind == "list":
                return isinstance(value, list) and all(item is None or self.check_type(item, of) for item in value)
            return isinstance(value, CQLInterval) and all(
                bound is None or self.check_type(bound, of) for bound in (value.low, value.high)
            )
        if isinstance(value, dict):
            resource_type = value.get("resourceType")
            if resource_type is not None and str(resource_type).lower().removeprefix("fhir.") == name:
                return True
            compared = "comparator" in value
            value = system_value(value)
            if name == "period":
                return isinstance(value, CQLInterval) and is_temporal(temporal_shape_of(value))
            if name == "range":
                return isinstance(value, CQLInterval) and not compared and temporal_shape_of(value) is None
            if name == "quantity" and compared:
                return True
            if name in ("coding", "codeableconcept"):
                return isinstance(value, CQLCode if name == "coding" else CQLConcept)
        # Text in a document that states a date is one to a date type, and a string to a string type
        read = temporal_from_text(value) if isinstance(value, str) and name in _TEMPORAL_TYPES else value
        kinds: dict[str, type | tuple[type, ...]] = {
            **_TEMPORAL_TYPES,
            "integer": int,
            "decimal": (Decimal, float),
            "string": str,
            "boolean": bool,
            "quantity": Quantity,
            "code": CQLCode,
            "concept": CQLConcept,
            "ratio": CQLRatio,
            "any": object,
        }
        expected = kinds.get(name)
        if expected is None or (isinstance(read, bool) and name not in ("boolean", "any")):
            return False
        return isinstance(read, expected)

    def cast_type(self, value: Any, type_name: str, strict: bool = False) -> Any:
        """Return a value as a type it is of: `as` tests a type and never converts to it.

        A value of another type is null, or with `cast` an error. An element whose type a document does not
        say, such as a Reference, is returned as it is.
        """
        if value is None:
            return None
        name = type_name.replace('"', "").lower().removeprefix("system.").removeprefix("fhir.")
        if self.check_type(value, type_name):
            if isinstance(value, str) and name in _TEMPORAL_TYPES:
                return temporal_from_text(value)
            return system_value(value) if name in ("quantity", "code", "concept") else value
        if name == "decimal" and isinstance(value, int) and not isinstance(value, bool):
            return Decimal(value)
        known = name in _NAMED_TYPES or name.startswith(("list<", "interval<"))
        if not known and not (isinstance(value, dict) and "resourceType" in value):
            return value
        if isinstance(value, dict) and name in ("resource", "domainresource", "element"):
            return value
        if strict:
            raise CQLError(f"cast: the value is not of type {type_name}")
        return None

    def to_date(self, value: Any) -> date | None:
        """Convert a value to a Python date."""
        if value is None:
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, FHIRDate):
            return value.to_date()
        if isinstance(value, FHIRDateTime):
            dt = value.to_datetime()
            return dt.date() if dt else None
        return None

    def to_datetime(self, value: Any) -> datetime | None:
        """Convert a value to a Python datetime."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime.combine(value, time(0, 0, 0))
        if isinstance(value, FHIRDateTime):
            return value.to_datetime()
        if isinstance(value, FHIRDate):
            d = value.to_date()
            return datetime.combine(d, time(0, 0, 0)) if d else None
        return None

    def to_time(self, value: Any) -> time | None:
        """Convert a value to a Python time."""
        if value is None:
            return None
        if isinstance(value, time):
            return value
        if isinstance(value, FHIRTime):
            return value.to_time()
        return None

    def distance(
        self, start: Any, end: Any, unit: str, count: Callable[[Any, Any, str], int]
    ) -> int | CQLInterval[Any] | None:
        """Return how many of a unit lie between two points, as `count` counts them.

        A point that does not state the unit gives the interval of the distances there can be.
        """
        counted = duration_unit(unit.lower())
        if counted is None or not is_temporal(start) or not is_temporal(end):
            return None
        if self.has_precision_uncertainty(start, end, counted):
            return self.date_diff_uncertain(start, end, counted)
        return count(start, end, counted)

    def has_precision_uncertainty(self, start: Any, end: Any, precision: str) -> bool:
        """Check if there's precision uncertainty for the given calculation.

        Returns True if either operand lacks the precision required for an
        exact calculation at the specified precision level.
        """
        precision_lower = precision.lower().rstrip("s")  # Normalize: "days" -> "day"

        # Map precision to required attribute
        precision_attrs = {
            "year": [],  # year is always present
            "month": ["month"],
            "day": ["month", "day"],
            "hour": ["month", "day", "hour"],
            "minute": ["month", "day", "hour", "minute"],
            "second": ["month", "day", "hour", "minute", "second"],
            "millisecond": ["month", "day", "hour", "minute", "second", "millisecond"],
        }

        required_attrs = precision_attrs.get(precision_lower, [])
        if not required_attrs:
            return False

        for value in [start, end]:
            if isinstance(value, (FHIRDate, FHIRDateTime)):
                for attr in required_attrs:
                    if getattr(value, attr, None) is None:
                        return True
            # Python date/datetime always have full precision
        return False

    def date_diff_uncertain(self, start: Any, end: Any, precision: str) -> CQLInterval | None:
        """Calculate duration with uncertainty, returning an interval.

        When operands have imprecise components, calculates the minimum and
        maximum possible values and returns them as an interval.
        """
        precision_lower = precision.lower().rstrip("s")

        # Get the min/max datetime for each operand
        start_min, start_max = self.datetime_bounds(start)
        end_min, end_max = self.datetime_bounds(end)

        if start_min is None or start_max is None or end_min is None or end_max is None:
            return None

        # Calculate min and max differences
        # For "X days between A and B":
        # - Minimum: calculate with start at its max and end at its min
        # - Maximum: calculate with start at its min and end at its max
        min_diff = self.diff_between_datetimes(start_max, end_min, precision_lower)
        max_diff = self.diff_between_datetimes(start_min, end_max, precision_lower)

        if min_diff is None or max_diff is None:
            return None

        # Ensure min <= max
        if min_diff > max_diff:
            min_diff, max_diff = max_diff, min_diff

        return CQLInterval(low=min_diff, high=max_diff)

    def datetime_bounds(self, value: Any) -> tuple[datetime | None, datetime | None]:
        """Get the minimum and maximum possible datetime for a value with uncertain components."""
        import calendar

        if isinstance(value, datetime):
            return (value, value)
        if isinstance(value, date):
            dt = datetime.combine(value, time())
            return (dt, dt)

        if isinstance(value, FHIRDateTime):
            year = value.year
            month = value.month
            day = value.day
            hour = value.hour
            minute = value.minute
            second = value.second
            ms = value.millisecond

            # Calculate min datetime (use earliest possible values for None)
            min_month = month if month is not None else 1
            min_day = day if day is not None else 1
            min_hour = hour if hour is not None else 0
            min_minute = minute if minute is not None else 0
            min_second = second if second is not None else 0
            min_ms = ms if ms is not None else 0

            min_dt = datetime(year, min_month, min_day, min_hour, min_minute, min_second, min_ms * 1000)

            # Calculate max datetime (use latest possible values for None)
            max_month = month if month is not None else 12
            if day is not None:
                max_day = day
            else:
                # Last day of the month
                _, last_day = calendar.monthrange(year, max_month)
                max_day = last_day
            max_hour = hour if hour is not None else 23
            max_minute = minute if minute is not None else 59
            max_second = second if second is not None else 59
            max_ms = ms if ms is not None else 999

            max_dt = datetime(year, max_month, max_day, max_hour, max_minute, max_second, max_ms * 1000)

            return (min_dt, max_dt)

        if isinstance(value, FHIRDate):
            year = value.year
            month = value.month
            day = value.day

            min_month = month if month is not None else 1
            min_day = day if day is not None else 1
            min_dt = datetime(year, min_month, min_day)

            max_month = month if month is not None else 12
            if day is not None:
                max_day = day
            else:
                _, last_day = calendar.monthrange(year, max_month)
                max_day = last_day
            max_dt = datetime(year, max_month, max_day, 23, 59, 59, 999000)

            return (min_dt, max_dt)

        return (None, None)

    def diff_between_datetimes(self, start: datetime, end: datetime, precision: str) -> int | None:
        """Calculate the difference between two exact datetimes at the given precision.

        For uncertainty calculations, this counts calendar boundaries rather than
        complete periods. For example, "months between Dec and May" = 5 months.
        """
        if precision == "year":
            # Count calendar year boundaries
            return end.year - start.year

        if precision == "month":
            # Count calendar month boundaries
            return (end.year - start.year) * 12 + (end.month - start.month)

        if precision == "day":
            delta = end.date() - start.date()
            return delta.days

        if precision == "hour":
            delta = end - start
            return int(delta.total_seconds() // 3600)

        if precision == "minute":
            delta = end - start
            return int(delta.total_seconds() // 60)

        if precision == "second":
            delta = end - start
            return int(delta.total_seconds())

        if precision == "millisecond":
            delta = end - start
            return int(delta.total_seconds() * 1000)

        return None

    def parse_tz_offset(self, tz_offset: str) -> int | None:
        """Parse timezone offset string to minutes from UTC.

        Examples: "Z" -> 0, "+05:00" -> 300, "-06.0" -> -360
        """
        if tz_offset == "Z":
            return 0
        # Handle formats like "+05:00", "-08:00", "-6.0"
        import re

        # Match +/-HH:MM or +/-H.H format
        match = re.match(r"^([+-])(\d{1,2})(?::(\d{2})|\.(\d+))?$", tz_offset)
        if match:
            sign = 1 if match.group(1) == "+" else -1
            hours = int(match.group(2))
            if match.group(3):  # :MM format
                minutes = int(match.group(3))
            elif match.group(4):  # .H format (fractional hours)
                minutes = int(float("0." + match.group(4)) * 60)
            else:
                minutes = 0
            return sign * (hours * 60 + minutes)
        return None

    def add_to_date(self, d: date, value: int, unit: str) -> date | None:
        """Add duration to a date."""
        if unit == "year":
            new_year = d.year + value
            # Validate year range (1-9999 per CQL spec)
            if new_year < 1 or new_year > 9999:
                raise CQLError(f"DateTime arithmetic result year {new_year} out of range (1-9999)")
            try:
                return d.replace(year=new_year)
            except ValueError:
                # Handle Feb 29 -> Feb 28 for non-leap years
                return d.replace(year=new_year, day=28)
        elif unit == "month":
            month = d.month + value
            year = d.year + (month - 1) // 12
            month = ((month - 1) % 12) + 1
            # Validate year range (1-9999 per CQL spec)
            if year < 1 or year > 9999:
                raise CQLError(f"DateTime arithmetic result year {year} out of range (1-9999)")
            try:
                return d.replace(year=year, month=month)
            except ValueError:
                # Handle day overflow (e.g., Jan 31 + 1 month)
                import calendar

                max_day = calendar.monthrange(year, month)[1]
                return d.replace(year=year, month=month, day=min(d.day, max_day))
        elif unit == "week":
            result = d + timedelta(weeks=value)
            if result.year < 1 or result.year > 9999:
                raise CQLError(f"DateTime arithmetic result year {result.year} out of range (1-9999)")
            return result
        elif unit == "day":
            result = d + timedelta(days=value)
            if result.year < 1 or result.year > 9999:
                raise CQLError(f"DateTime arithmetic result year {result.year} out of range (1-9999)")
            return result
        return None

    def convert_to_type(self, value: Any, type_name: str) -> Any:
        """Convert a value to the specified type.

        Note: CQL 'convert' raises errors for invalid conversions,
        unlike ToX functions which return null.
        """
        from dhis2w_fhir_engine.evaluation.exceptions import CQLError

        type_lower = type_name.lower()

        if type_lower == "string":
            return str(value) if value is not None else None

        if type_lower == "integer":
            try:
                # Check if string is a valid integer format
                if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
                    raise CQLError(f"Cannot convert '{value}' to Integer")
                return int(value)
            except (ValueError, TypeError) as e:
                raise CQLError(f"Cannot convert '{value}' to Integer") from e

        if type_lower == "decimal":
            try:
                return Decimal(str(value))
            except (ValueError, TypeError, InvalidOperation) as e:
                raise CQLError(f"Cannot convert '{value}' to Decimal") from e

        if type_lower == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lower = value.lower()
                if lower in ("true", "t", "yes", "y", "1"):
                    return True
                if lower in ("false", "f", "no", "n", "0"):
                    return False
                raise CQLError(f"Cannot convert '{value}' to Boolean")
            raise CQLError("Cannot convert value to Boolean")

        if type_lower == "date":
            date_result = self.to_fhir_date(value)
            if date_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to Date")
            return date_result

        if type_lower == "datetime":
            datetime_result = self.to_fhir_datetime(value)
            if datetime_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to DateTime")
            return datetime_result

        if type_lower == "time":
            time_result = self.to_fhir_time(value)
            if time_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to Time")
            return time_result

        if type_lower == "quantity":
            if isinstance(value, Quantity):
                return value
            if isinstance(value, (int, float, Decimal)):
                return Quantity(value=Decimal(str(value)), unit="1")
            raise CQLError(f"Cannot convert '{value}' to Quantity")

        return value

    def to_fhir_date(self, value: Any) -> FHIRDate | None:
        """Convert value to FHIRDate."""
        if isinstance(value, FHIRDate):
            return value
        if isinstance(value, date):
            return FHIRDate(year=value.year, month=value.month, day=value.day)
        if isinstance(value, str):
            # Use FHIRDate.parse which validates format
            return FHIRDate.parse(value)
        return None

    def to_fhir_datetime(self, value: Any) -> FHIRDateTime | None:
        """Convert value to FHIRDateTime."""
        if isinstance(value, FHIRDateTime):
            return value
        if isinstance(value, datetime):
            return FHIRDateTime(
                year=value.year,
                month=value.month,
                day=value.day,
                hour=value.hour,
                minute=value.minute,
                second=value.second,
                millisecond=value.microsecond // 1000,
            )
        if isinstance(value, str):
            # Use FHIRDateTime.parse which validates format and raises errors for malformed input
            return FHIRDateTime.parse(value)
        return None

    def to_fhir_time(self, value: Any) -> FHIRTime | None:
        """Convert value to FHIRTime."""
        if isinstance(value, FHIRTime):
            return value
        if isinstance(value, time):
            return FHIRTime(
                hour=value.hour,
                minute=value.minute,
                second=value.second,
                millisecond=value.microsecond // 1000,
            )
        if isinstance(value, str):
            # Use FHIRTime.parse which validates format and raises errors for malformed input
            return FHIRTime.parse(value)
        return None

    def type_minimum(self, type_name: str) -> Any:
        """Get the minimum value for a type."""
        if type_name == "integer":
            return -(2**31)  # CQL Integer is 32-bit
        elif type_name == "long":
            return -(2**63)  # CQL Long is 64-bit
        elif type_name == "decimal":
            # CQL Decimal: -(10^28 - 10^-8) = -9999999999999999999999999999.99999999
            return Decimal("-9999999999999999999999999999.99999999")
        elif type_name == "date":
            return FHIRDate(year=1, month=1, day=1)
        elif type_name == "datetime":
            return FHIRDateTime(year=1, month=1, day=1, hour=0, minute=0, second=0, millisecond=0)
        elif type_name == "time":
            return FHIRTime(hour=0, minute=0, second=0, millisecond=0)
        elif type_name == "quantity":
            return Quantity(value=Decimal("-9999999999999999999999999999.99999999"), unit="1")
        return None

    def type_maximum(self, type_name: str) -> Any:
        """Get the maximum value for a type."""
        if type_name == "integer":
            return 2**31 - 1  # CQL Integer is 32-bit
        elif type_name == "long":
            return 2**63 - 1  # CQL Long is 64-bit
        elif type_name == "decimal":
            # CQL Decimal: (10^28 - 10^-8) = 9999999999999999999999999999.99999999
            return Decimal("9999999999999999999999999999.99999999")
        elif type_name == "date":
            return FHIRDate(year=9999, month=12, day=31)
        elif type_name == "datetime":
            return FHIRDateTime(year=9999, month=12, day=31, hour=23, minute=59, second=59, millisecond=999)
        elif type_name == "time":
            return FHIRTime(hour=23, minute=59, second=59, millisecond=999)
        elif type_name == "quantity":
            return Quantity(value=Decimal("9999999999999999999999999999.99999999"), unit="1")
        return None

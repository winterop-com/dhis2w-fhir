"""Timing phrases: what `starts 3 days or less before start` says, and whether two values stand in it.

A phrase is read off the parse tree into a `TimingPhrase`, and the phrase is evaluated, so the two halves of
each operand - which boundary, which offset, which precision - are named values and not text to search. The
ELM serializer reads the same phrase.

What a phrase with an offset means is the specification's own rewriting of it:

    A 3 days before B             end of A same day as start of B - 3 days
    A 3 days or more before B     end of A <= start of B - 3 days
    A more than 3 days before B   end of A < start of B - 3 days
    A 3 days or less before B     end of A in [start of B - 3 days, start of B)
    A less than 3 days before B   end of A in (start of B - 3 days, start of B)
    A within 3 days of B          A in [start of B - 3 days, end of B + 3 days]
"""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from dhis2w_fhir_engine.evaluation.exceptions import CQLError
from dhis2w_fhir_engine.generated.cql.cqlParser import cqlParser

from ..points import Edge, add_duration, compare_points, duration_unit, is_temporal
from ..types import Quantity
from .types import CQLInterval, all_of


class TimingRelation(StrEnum):
    """What a timing phrase says of its two operands."""

    SAME = "same"
    SAME_OR_BEFORE = "same or before"
    SAME_OR_AFTER = "same or after"
    INCLUDES = "includes"
    INCLUDED_IN = "included in"
    BEFORE = "before"
    AFTER = "after"
    WITHIN = "within"
    MEETS = "meets"
    MEETS_BEFORE = "meets before"
    MEETS_AFTER = "meets after"
    OVERLAPS = "overlaps"
    OVERLAPS_BEFORE = "overlaps before"
    OVERLAPS_AFTER = "overlaps after"
    STARTS = "starts"
    ENDS = "ends"


class TimingPhrase(BaseModel):
    """One interval operator phrase, in parts."""

    model_config = ConfigDict(frozen=True)

    relation: TimingRelation
    #: `start` or `end` where the phrase speaks of a boundary of the operand rather than the whole of it
    left_boundary: str | None = None
    right_boundary: str | None = None
    precision: str | None = None
    proper: bool = False
    #: `on or before`, `after or on`: the two may also be the same point
    inclusive: bool = False
    offset: Quantity | None = None
    #: `or more`, `or less`, `more than`, `less than`, or None for exactly the offset
    offset_qualifier: str | None = None


def _words(ctx: Any) -> list[str]:
    """Return the words of a phrase that are its own, one for each keyword the grammar names."""
    return [child.getText().lower() for child in ctx.getChildren() if not hasattr(child, "getRuleIndex")]


def _text(ctx: Any) -> str:
    """Return the text of a phrase, its words run together."""
    return str(ctx.getText().lower())


def _precision_in(ctx: Any) -> str | None:
    """Return the precision a phrase names, as `day` in `same day as` or `before day of`."""
    specifier = ctx.dateTimePrecisionSpecifier() if hasattr(ctx, "dateTimePrecisionSpecifier") else None
    precision = (specifier or ctx).dateTimePrecision() if specifier or hasattr(ctx, "dateTimePrecision") else None
    return None if precision is None else str(precision.getText().lower())


def read_timing_phrase(ctx: Any, offset: Quantity | None) -> TimingPhrase:
    """Read an interval operator phrase into its parts.

    Args:
        ctx: The `intervalOperatorPhrase` context.
        offset: The quantity `quantity_of_phrase` found in it, evaluated.
    """
    words = _words(ctx)
    left = {"starts": "start", "ends": "end"}.get(words[0]) if words else None
    right = words[-1] if words and words[-1] in ("start", "end") else None
    precision = _precision_in(ctx)
    proper = "properly" in words
    if isinstance(ctx, cqlParser.ConcurrentWithIntervalOperatorPhraseContext):
        qualifier = ctx.relativeQualifier()
        text = "" if qualifier is None else qualifier.getText().lower()
        relation = TimingRelation.SAME
        if text:
            relation = TimingRelation.SAME_OR_BEFORE if "before" in text else TimingRelation.SAME_OR_AFTER
        return TimingPhrase(relation=relation, left_boundary=left, right_boundary=right, precision=precision)
    if isinstance(ctx, cqlParser.IncludesIntervalOperatorPhraseContext):
        return TimingPhrase(relation=TimingRelation.INCLUDES, right_boundary=right, precision=precision, proper=proper)
    if isinstance(ctx, cqlParser.IncludedInIntervalOperatorPhraseContext):
        return TimingPhrase(relation=TimingRelation.INCLUDED_IN, left_boundary=left, precision=precision, proper=proper)
    if isinstance(ctx, cqlParser.WithinIntervalOperatorPhraseContext):
        return TimingPhrase(
            relation=TimingRelation.WITHIN, left_boundary=left, right_boundary=right, proper=proper, offset=offset
        )
    if isinstance(ctx, cqlParser.BeforeOrAfterIntervalOperatorPhraseContext):
        relationship = _text(ctx.temporalRelationship())
        return TimingPhrase(
            relation=TimingRelation.BEFORE if "before" in relationship else TimingRelation.AFTER,
            left_boundary=left,
            right_boundary=right,
            precision=precision,
            inclusive=relationship not in ("before", "after"),
            offset=offset,
            offset_qualifier=_offset_qualifier(ctx.quantityOffset()),
        )
    for context_class, name in (
        (cqlParser.MeetsIntervalOperatorPhraseContext, "meets"),
        (cqlParser.OverlapsIntervalOperatorPhraseContext, "overlaps"),
    ):
        if isinstance(ctx, context_class):
            direction = next((word for word in words if word in ("before", "after")), None)
            return TimingPhrase(
                relation=TimingRelation(f"{name} {direction}" if direction else name), precision=precision
            )
    relation = (
        TimingRelation.STARTS if isinstance(ctx, cqlParser.StartsIntervalOperatorPhraseContext) else TimingRelation.ENDS
    )
    return TimingPhrase(relation=relation, precision=precision)


def _offset_qualifier(ctx: Any) -> str | None:
    """Return how an offset bounds the distance, or None when it states it exactly."""
    if ctx is None:
        return None
    qualifier = ctx.offsetRelativeQualifier() or ctx.exclusiveRelativeQualifier()
    return None if qualifier is None else str(qualifier.getText().lower())


def quantity_of_phrase(ctx: Any) -> Any:
    """Return the parse context of the quantity a phrase states, or None when it states none."""
    if isinstance(ctx, cqlParser.WithinIntervalOperatorPhraseContext):
        return ctx.quantity()
    if isinstance(ctx, cqlParser.BeforeOrAfterIntervalOperatorPhraseContext):
        offset = ctx.quantityOffset()
        return None if offset is None else offset.quantity()
    return None


def _boundary(value: Any, boundary: str | None) -> Any:
    """Return the boundary of an operand a phrase speaks of, or the operand where it speaks of all of it."""
    if boundary is None or not isinstance(value, CQLInterval):
        return value
    return value.first_point() if boundary == "start" else value.last_point()


def _first(value: Any) -> Any:
    """Return the first point of an operand, which a point is itself."""
    return value.first_point() if isinstance(value, CQLInterval) else value


def _last(value: Any) -> Any:
    """Return the last point of an operand, which a point is itself."""
    return value.last_point() if isinstance(value, CQLInterval) else value


def _as_interval(value: Any) -> Any:
    """Return an operand as an interval: a point is the interval that holds it alone."""
    if isinstance(value, CQLInterval) or value is None:
        return value
    if isinstance(value, Edge):
        return CQLInterval(low=None, high=None, low_closed=True, high_closed=True)
    return CQLInterval(low=value, high=value)


def _ordered(left: Any, right: Any, inclusive: bool, precision: str | None) -> bool | None:
    """Report whether one point is before another, or where `inclusive` the same."""
    compared = compare_points(left, right, precision)
    if compared is None:
        return None
    return compared <= 0 if inclusive else compared < 0


def _shifted(point: Any, offset: Quantity, sign: int) -> Any:
    """Move a point by an offset. The edge of a type does not move."""
    if point is None or isinstance(point, Edge):
        return point
    if is_temporal(point):
        return add_duration(point, sign * offset.value, offset.unit)
    if isinstance(point, Quantity):
        return point + Quantity(value=sign * offset.value, unit=offset.unit)
    if offset.unit != "1":
        raise CQLError(f"Cannot move {point} by {offset}: they measure different things")
    return point + sign * (int(offset.value) if isinstance(point, int) else offset.value)


def _before_or_after(phrase: TimingPhrase, left: Any, right: Any) -> bool | None:
    """Evaluate `before` and `after`, with the distance between the two where the phrase states one."""
    before = phrase.relation is TimingRelation.BEFORE
    point, anchor = (_last(left), _first(right)) if before else (_first(left), _last(right))
    precision = phrase.precision

    def toward(near: Any, far: Any, inclusive: bool) -> bool | None:
        """Report whether the first point is on the phrase's side of the second."""
        return _ordered(near, far, inclusive, precision) if before else _ordered(far, near, inclusive, precision)

    if phrase.offset is None:
        return toward(point, anchor, phrase.inclusive)
    limit = _shifted(anchor, phrase.offset, -1 if before else 1)
    if phrase.offset_qualifier is None:
        compared = compare_points(point, limit, precision or duration_unit(phrase.offset.unit))
        return None if compared is None else compared == 0
    if phrase.offset_qualifier in ("or more", "more than"):
        return toward(point, limit, phrase.offset_qualifier == "or more")
    return all_of(
        toward(limit, point, phrase.offset_qualifier == "or less"),
        toward(point, anchor, phrase.inclusive),
    )


def evaluate_timing(phrase: TimingPhrase, left: Any, right: Any) -> bool | None:
    """Report whether two values, each a point or an interval, stand in the relation a phrase names.

    Raises:
        CQLError: The two are not values of one kind, or the offset is not a distance between such values.
    """
    left, right = _boundary(left, phrase.left_boundary), _boundary(right, phrase.right_boundary)
    if left is None or right is None:
        return None
    relation, precision = phrase.relation, phrase.precision
    if relation in (TimingRelation.BEFORE, TimingRelation.AFTER):
        return _before_or_after(phrase, left, right)
    if relation is TimingRelation.SAME_OR_BEFORE:
        return _ordered(_last(left), _first(right), True, precision)
    if relation is TimingRelation.SAME_OR_AFTER:
        return _ordered(_last(right), _first(left), True, precision)
    if relation is TimingRelation.WITHIN:
        if phrase.offset is None:
            raise CQLError("within states no distance")
        low, high = _shifted(_first(right), phrase.offset, -1), _shifted(_last(right), phrase.offset, 1)
        return all_of(
            _ordered(low, _first(left), not phrase.proper, None),
            _ordered(_last(left), high, not phrase.proper, None),
        )
    if relation is TimingRelation.SAME and not isinstance(left, CQLInterval) and not isinstance(right, CQLInterval):
        compared = compare_points(left, right, precision)
        return None if compared is None else compared == 0
    if relation in (TimingRelation.INCLUDES, TimingRelation.INCLUDED_IN):
        container, held = (left, right) if relation is TimingRelation.INCLUDES else (right, left)
        if not isinstance(container, CQLInterval):
            raise CQLError(f"{container} is a point, and a point includes nothing")
        if isinstance(held, CQLInterval):
            return (container.properly_includes if phrase.proper else container.includes)(held, precision)
        return (container.properly_contains if phrase.proper else container.contains)(held, precision)
    return interval_relation(relation, _as_interval(left), _as_interval(right), precision)


def interval_relation(
    relation: TimingRelation, left: CQLInterval[Any], right: CQLInterval[Any], precision: str | None
) -> bool | None:
    """Report whether two intervals stand in a relation only intervals have."""
    relations = {
        TimingRelation.SAME: left.same_as,
        TimingRelation.MEETS: left.meets,
        TimingRelation.MEETS_BEFORE: left.meets_before,
        TimingRelation.MEETS_AFTER: left.meets_after,
        TimingRelation.OVERLAPS: left.overlaps,
        TimingRelation.OVERLAPS_BEFORE: left.overlaps_before,
        TimingRelation.OVERLAPS_AFTER: left.overlaps_after,
        TimingRelation.STARTS: left.starts,
        TimingRelation.ENDS: left.ends,
    }
    return relations[relation](right, precision)

"""De-duplication that compares a value only with the values it could be equal to."""

from collections.abc import Callable, Hashable
from decimal import Decimal
from typing import Any


def equality_bucket(value: Any) -> Hashable:
    """Return a key two equal values share, which two unequal ones may share too.

    Equality is looser than sameness - `1` equals `1.0`, one instant is written in many time zones, an amount
    in many units - so a value whose equals look different is keyed by its kind alone.
    """
    if value is None or isinstance(value, bool | str):
        return type(value).__name__, value
    if isinstance(value, int | float | Decimal):
        return "number", Decimal(str(value)) if isinstance(value, float) else value
    if isinstance(value, dict):
        identity = value.get("id")
        kind = value.get("resourceType")
        return "element", frozenset(value), *(part if isinstance(part, str) else None for part in (kind, identity))
    if isinstance(value, list):
        return "list", len(value)
    return type(value).__name__


def distinct_values(
    values: list[Any],
    same: Callable[[Any, Any], bool],
    key: Callable[[Any], Hashable] = equality_bucket,
) -> list[Any]:
    """Return the values in order, each one only the first time it is met.

    Args:
        values: The values to go through.
        same: Whether two of them are one.
        key: What two values that are one share, so that only those with one key are compared.
    """
    kept: list[Any] = []
    buckets: dict[Hashable, list[Any]] = {}
    for value in values:
        bucket = buckets.setdefault(key(value), [])
        if not any(same(value, seen) for seen in bucket):
            bucket.append(value)
            kept.append(value)
    return kept

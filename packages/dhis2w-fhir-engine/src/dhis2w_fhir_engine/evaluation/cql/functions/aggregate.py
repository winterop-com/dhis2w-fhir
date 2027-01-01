"""CQL Aggregate Functions.

Implements: Count, Sum, Avg, Min, Max, AllTrue, AnyTrue, AllFalse, AnyFalse,
Product, GeometricMean, PopulationVariance, Variance, PopulationStdDev, StdDev, Median, Mode
"""

import math
from collections import Counter
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from dhis2w_fhir_engine.evaluation.exceptions import CQLError

from ...points import compare_points
from ...types import Quantity
from ..fhir_values import point_value, system_value

if TYPE_CHECKING:
    from .registry import FunctionRegistry


def _numbers(args: list[Any]) -> tuple[list[Any], str | None] | None:
    """Return the values of a list that are not null, quantities as their magnitudes in the first one's unit.

    None when there is nothing to aggregate.

    Raises:
        CQLError: Two of the quantities measure different things.
    """
    if not args or not isinstance(args[0], list):
        return None
    values = [system_value(value) for value in args[0] if value is not None]
    if not values:
        return None
    first = values[0]
    if not isinstance(first, Quantity):
        return values, None
    magnitudes = [value.converted_to(first.unit) if isinstance(value, Quantity) else None for value in values]
    if any(magnitude is None for magnitude in magnitudes):
        raise CQLError("Cannot aggregate quantities that measure different things")
    return [magnitude.value for magnitude in magnitudes if magnitude is not None], first.unit


def _to_scale(number: Decimal) -> Decimal:
    """Return a computed number with no more decimals than a CQL Decimal holds, which is eight."""
    return round(number, 8) if int(number.as_tuple().exponent) < -8 else number


def _in_unit(number: Any, unit: str | None) -> Any:
    """Return an aggregate as the quantity its values were, or as the number it is."""
    return number if unit is None or number is None else Quantity(value=Decimal(str(number)), unit=unit)


def _extreme(args: list[Any], direction: int) -> Any:
    """Return the value nothing in the list is beyond, in one direction."""
    if not args or not isinstance(args[0], list):
        return None
    found = None
    for value in (point_value(item) for item in args[0] if item is not None):
        if found is None or (compare_points(value, found, decimal_seconds=True) or 0) * direction > 0:
            found = value
    return found


def _count(args: list[Any]) -> int:
    """Count non-null elements in a list.

    Per CQL spec: Count returns the number of non-null elements in the list.
    """
    if args and isinstance(args[0], list):
        return sum(1 for v in args[0] if v is not None)
    return 0


def _sum(args: list[Any]) -> Any:
    """Sum numbers or quantities in a list."""
    read = _numbers(args)
    return None if read is None else _in_unit(sum(read[0]), read[1])


def _avg(args: list[Any]) -> Any:
    """Average of numbers or quantities in a list."""
    read = _numbers(args)
    if read is None:
        return None
    total = sum(read[0])
    return _in_unit(_to_scale(Decimal(str(total)) / len(read[0])), read[1])


def _min(args: list[Any]) -> Any:
    """Minimum value in a list."""
    return _extreme(args, -1)


def _max(args: list[Any]) -> Any:
    """Maximum value in a list."""
    return _extreme(args, 1)


def _all_true(args: list[Any]) -> bool:
    """Check if all values in list are true."""
    if not args or not isinstance(args[0], list):
        return True
    values = args[0]
    if not values:
        return True
    return all(v is True for v in values if v is not None)


def _any_true(args: list[Any]) -> bool:
    """Check if any value in list is true."""
    if not args or not isinstance(args[0], list):
        return False
    values = args[0]
    return any(v is True for v in values if v is not None)


def _all_false(args: list[Any]) -> bool:
    """Check if all values in list are false."""
    if not args or not isinstance(args[0], list):
        return True
    values = args[0]
    if not values:
        return True
    return all(v is False for v in values if v is not None)


def _any_false(args: list[Any]) -> bool:
    """Check if any value in list is false."""
    if not args or not isinstance(args[0], list):
        return False
    values = args[0]
    return any(v is False for v in values if v is not None)


def _product(args: list[Any]) -> Any:
    """Product of numeric values in a list."""
    if not args or not isinstance(args[0], list):
        return None
    values = [v for v in args[0] if v is not None]
    if not values:
        return None
    result = values[0]
    for v in values[1:]:
        result = result * v
    return result


def _geometric_mean(args: list[Any]) -> Decimal | None:
    """Geometric mean of numeric values."""
    if not args or not isinstance(args[0], list):
        return None
    values = [float(v) for v in args[0] if v is not None and v > 0]
    if not values:
        return None
    log_sum = sum(math.log(v) for v in values)
    return _to_scale(Decimal(str(math.exp(log_sum / len(values)))))


def _population_variance(args: list[Any]) -> Decimal | None:
    """Population variance of numeric values."""
    if not args or not isinstance(args[0], list):
        return None
    values = [float(v) for v in args[0] if v is not None]
    if len(values) < 1:
        return None
    mean = sum(values) / len(values)
    return _to_scale(Decimal(str(sum((v - mean) ** 2 for v in values) / len(values))))


def _variance(args: list[Any]) -> Decimal | None:
    """Sample variance of numeric values."""
    if not args or not isinstance(args[0], list):
        return None
    values = [float(v) for v in args[0] if v is not None]
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    return _to_scale(Decimal(str(sum((v - mean) ** 2 for v in values) / (len(values) - 1))))


def _population_stddev(args: list[Any]) -> Decimal | None:
    """Population standard deviation."""
    var = _population_variance(args)
    return _to_scale(var.sqrt()) if var is not None else None


def _stddev(args: list[Any]) -> Decimal | None:
    """Sample standard deviation."""
    var = _variance(args)
    return _to_scale(var.sqrt()) if var is not None else None


def _median(args: list[Any]) -> Any:
    """Median of numeric values."""
    if not args or not isinstance(args[0], list):
        return None
    values = sorted(v for v in args[0] if v is not None)
    if not values:
        return None
    n = len(values)
    mid = n // 2
    if n % 2 == 0:
        return (values[mid - 1] + values[mid]) / 2
    return values[mid]


def _mode(args: list[Any]) -> Any:
    """Mode (most frequent value) in a list, the first met of several that are as frequent."""
    if not args or not isinstance(args[0], list):
        return None
    values = [v for v in args[0] if v is not None]
    if not values:
        return None
    counter = Counter(values)
    max_count = counter.most_common(1)[0][1]
    modes = [v for v, count in counter.items() if count == max_count]
    return modes[0]


def register(registry: "FunctionRegistry") -> None:
    """Register all aggregate functions."""
    registry.register("Count", _count, category="aggregate", min_args=1, max_args=1)
    registry.register("Sum", _sum, category="aggregate", min_args=1, max_args=1)
    registry.register("Avg", _avg, aliases=["Average"], category="aggregate", min_args=1, max_args=1)
    registry.register("Min", _min, category="aggregate", min_args=1, max_args=1)
    registry.register("Max", _max, category="aggregate", min_args=1, max_args=1)
    registry.register("AllTrue", _all_true, category="aggregate", min_args=1, max_args=1)
    registry.register("AnyTrue", _any_true, category="aggregate", min_args=1, max_args=1)
    registry.register("AllFalse", _all_false, category="aggregate", min_args=1, max_args=1)
    registry.register("AnyFalse", _any_false, category="aggregate", min_args=1, max_args=1)
    registry.register("Product", _product, category="aggregate", min_args=1, max_args=1)
    registry.register("GeometricMean", _geometric_mean, category="aggregate", min_args=1, max_args=1)
    registry.register("PopulationVariance", _population_variance, category="aggregate", min_args=1, max_args=1)
    registry.register("Variance", _variance, category="aggregate", min_args=1, max_args=1)
    registry.register("PopulationStdDev", _population_stddev, category="aggregate", min_args=1, max_args=1)
    registry.register("StdDev", _stddev, category="aggregate", min_args=1, max_args=1)
    registry.register("Median", _median, category="aggregate", min_args=1, max_args=1)
    registry.register("Mode", _mode, category="aggregate", min_args=1, max_args=1)

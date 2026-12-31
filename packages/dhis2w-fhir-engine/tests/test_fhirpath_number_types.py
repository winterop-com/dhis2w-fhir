"""Tests for the type FHIRPath arithmetic answers with: Integer from Integers, Decimal once one operand is."""

from decimal import Decimal
from typing import Any

import pytest

from dhis2w_fhir_engine import FHIRPathEvaluator


def _evaluate(expression: str) -> list[Any]:
    """Evaluate one expression that needs no resource."""
    return FHIRPathEvaluator().evaluate(expression, {})


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("1 + 1", 2),
        ("2 - 1", 1),
        ("1 - 3", -2),
        ("2 * 3", 6),
        ("7 mod 2", 1),
        ("-7 mod 2", -1),
        ("7 mod -2", 1),
        ("-7 div 2", -3),
        ("7.5 div 2", 3),
        ("-(1 + 1)", -2),
    ],
)
def test_integers_answer_an_integer(expression: str, expected: int) -> None:
    """The operators keep the operands' type, and `div` always answers an Integer."""
    result = _evaluate(expression)
    assert result == [expected]
    assert type(result[0]) is int
    assert _evaluate(f"({expression}) is Integer") == [True]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("1 + 1.0", Decimal(2)),
        ("2.5 - 1", Decimal("1.5")),
        ("2 * 1.5", Decimal(3)),
        ("7.5 mod 2", Decimal("1.5")),
        ("4 / 2", Decimal(2)),
        ("1 / 4", Decimal("0.25")),
    ],
)
def test_a_decimal_operand_or_a_division_answers_a_decimal(expression: str, expected: Decimal) -> None:
    """An Integer beside a Decimal converts to it, and `/` answers a Decimal over two Integers too."""
    result = _evaluate(expression)
    assert result == [expected]
    assert type(result[0]) is Decimal
    assert _evaluate(f"({expression}) is Decimal") == [True]


@pytest.mark.parametrize("expression", ["1 / 0", "1 div 0", "1 mod 0", "1.5 mod 0"])
def test_dividing_by_zero_is_empty(expression: str) -> None:
    """A division with no answer answers the empty collection."""
    assert _evaluate(expression) == []


@pytest.mark.parametrize("expression", ["true + 1", "1 - false", "true * 2", "2 mod true"])
def test_a_boolean_is_no_number(expression: str) -> None:
    """Arithmetic on a Boolean is empty, as it is on any other operand that is not a number."""
    assert _evaluate(expression) == []

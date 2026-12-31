"""Tests that FHIRPath refuses several items where one is read, and reads the sign of a quantity."""

from decimal import Decimal
from typing import Any

import pytest

from dhis2w_fhir_engine import FHIRPathEvaluator, unwrap_primitives
from dhis2w_fhir_engine.evaluation.exceptions import FHIRPathError
from dhis2w_fhir_engine.evaluation.types import Quantity

_PATIENT = {
    "resourceType": "Patient",
    "active": True,
    "name": [{"family": "Kamara", "given": ["Aminata", "Fatu"]}, {"family": "Bah", "given": ["Mina"]}],
}


def _evaluate(expression: str) -> list[Any]:
    """Evaluate one expression over the patient."""
    answer: list[Any] = unwrap_primitives(FHIRPathEvaluator().evaluate(expression, _PATIENT))
    return answer


@pytest.mark.parametrize(
    ("expression", "reader"),
    [
        ("name.family.upper()", "upper()"),
        ("name.given.startsWith('A')", "startsWith()"),
        ("'Aminata'.startsWith(name.given)", "An argument of startsWith()"),
        ("name.family + '!'", "+"),
        ("'!' & name.family", "&"),
        ("(1 | 2) * 2", "*"),
        ("(1 | 2) > 1", ">"),
        ("-(1 | 2)", "-"),
        ("name.family.not()", "A condition"),
        ("active and name.family", "A condition"),
        ("name.where(given)", "A condition"),
        ("iif(name.family, 1, 2)", "A condition"),
        ("name.iif(true, 1, 2)", "iif()"),
    ],
)
def test_several_items_are_refused_where_one_is_read(expression: str, reader: str) -> None:
    """Answering from the first would drop the others without a word."""
    with pytest.raises(FHIRPathError) as refused:
        _evaluate(expression)
    assert str(refused.value).startswith(f"{reader} takes a single item and was given ")


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("name.family.select($this.upper())", ["KAMARA", "BAH"]),
        ("name.family.first().upper()", ["KAMARA"]),
        ("name.given.join(' ')", ["Aminata Fatu Mina"]),
        ("name.where(given.exists()).count()", [2]),
        ("name.family = 'Kamara'", [False]),
        ("nothing.upper()", []),
        ("nothing + 'a'", []),
    ],
)
def test_the_ways_to_read_several_items(expression: str, expected: list[Any]) -> None:
    """Saying which item, or doing it to each, still answers; so do no items at all."""
    assert _evaluate(expression) == expected


def test_the_sign_of_a_quantity_is_read() -> None:
    """A quantity below zero is below zero."""
    assert _evaluate("-5 'mg'") == [Quantity(value=Decimal("-5"), unit="mg")]
    assert _evaluate("-5 'mg' < 0 'mg'") == [True]
    assert _evaluate("+5 'mg'") == [Quantity(value=Decimal("5"), unit="mg")]


@pytest.mark.parametrize("expression", ["-'a'", "-true", "'a' - 'b'"])
def test_an_operator_that_is_not_defined_for_its_operands_is_an_error(expression: str) -> None:
    """A sign needs a number, and one string is not taken away from another."""
    with pytest.raises(FHIRPathError):
        _evaluate(expression)

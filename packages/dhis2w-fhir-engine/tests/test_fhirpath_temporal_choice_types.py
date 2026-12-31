"""Tests for type checks on the dates and times a FHIR document holds, which JSON writes as strings."""

from typing import Any

import pytest

from dhis2w_fhir_engine import FHIRPathEvaluator, unwrap_primitives

OBSERVATION: dict[str, Any] = {
    "resourceType": "Observation",
    "effectiveDateTime": "2024-05-01T10:00:00Z",
    "valueTime": "08:30:00",
    "issued": "2024-05-01T10:00:00Z",
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("effective as dateTime", ["2024-05-01T10:00:00Z"]),
        ("effective.ofType(dateTime)", ["2024-05-01T10:00:00Z"]),
        ("effective is dateTime", [True]),
        ("effective is date", [False]),
        ("effective.ofType(Period)", []),
        ("effective.ofType(string)", []),
        ("(effective as dateTime).toString().length() >= 8", [True]),
        ("value.ofType(time)", ["08:30:00"]),
        ("value.ofType(dateTime)", []),
    ],
)
def test_a_choice_element_has_the_type_its_key_names(expression: str, expected: list[Any]) -> None:
    """`effectiveDateTime` is a dateTime, and nothing else."""
    assert unwrap_primitives(FHIRPathEvaluator().evaluate(expression, OBSERVATION)) == expected


def test_a_plain_element_named_like_a_type_is_not_taken_for_one() -> None:
    """`Composition.date` is a dateTime whose key happens to be `date`, and the evaluator claims no type for it."""
    composition = {"resourceType": "Composition", "date": "2024-05-01"}
    assert FHIRPathEvaluator().evaluate("date.ofType(date)", composition) == []


def test_a_birth_date_is_a_date() -> None:
    """The elements the evaluator does know the type of answer by it."""
    patient = {"resourceType": "Patient", "birthDate": "2024-05-01"}
    assert FHIRPathEvaluator().evaluate("birthDate is date", patient) == [True]

"""What FHIRPath operators and functions make of one value, wherever it comes from.

A value written in the expression and the same value read out of a document answer alike, and a Boolean, a
number, a date, and a quantity are never taken for one another.
"""

from decimal import Decimal
from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.exceptions import FHIRPathError
from dhis2w_fhir_engine.evaluation.fhirpath import evaluate, unwrap_primitives

PATIENT: dict[str, Any] = {
    "resourceType": "Patient",
    "birthDate": "1974-12-25",
    "_birthDate": {"id": "born", "extension": [{"url": "http://example.org/time", "valueString": "early"}]},
    "active": True,
}

OBSERVATION: dict[str, Any] = {
    "resourceType": "Observation",
    "effectiveDateTime": "2024-01-31T10:00:00+02:00",
    "issued": "2024-01-31T08:00:00Z",
    "valueQuantity": {"value": 185.5, "unit": "lbs", "code": "[lb_av]", "system": "http://unitsofmeasure.org"},
    "component": [
        {"valueQuantity": {"value": 1, "unit": "kg"}},
        {"valueQuantity": {"value": 500, "unit": "g"}},
    ],
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("@2012-01-31 + 1 month", "@2012-02-29"),
        ("@2012-02-29 + 1 year", "@2013-02-28"),
        ("@2012-12-31 - 1 month", "@2012-11-30"),
        ("@2012-04-15 + 2 weeks", "@2012-04-29"),
        ("@T23:00 + 2 hours", "@T01:00"),
        ("@T10 + 59 minutes", "@T10"),
        ("@2014 + 23 months", "@2015"),
        ("@2014 - 25 months", "@2012"),
        ("@2016 + 365 days", "@2017"),
        ("@2012-04 + 30 days", "@2012-05"),
        ("@2012-04-15 + 23 hours", "@2012-04-15"),
        ("@2012-04-15 + 1.9 days", "@2012-04-16"),
        ("'2012-01-01'.toDate() + 1 day", "@2012-01-02"),
        ("1 'kg' + 500 'g'", "1500 'g'"),
        ("1 week + 1 day", "8 days"),
        ("1 year + 1 month", "13 months"),
        ("1 'kg' / 500 'g'", "2 '1'"),
        ("2.5.round()", "3.0"),
        ("2.55.round(1)", "2.6"),
        ("2.power(3)", "8"),
        ("2.5.power(2)", "6.25"),
        ("'10:00'.toTime()", "@T10:00"),
        ("@2012-01-01T10:00.toDate()", "@2012-01-01"),
        ("@2012-01-01.toDateTime()", "@2012-01-01T"),
        ("'1 year'.toQuantity()", "1 year"),
        ("@2012.highBoundary()", "@2012-12-31"),
    ],
)
def test_an_expression_answers_with_the_value(expression: str, expected: str) -> None:
    """Arithmetic and conversion give a value of the type FHIRPath names, which equals its own literal."""
    answer = evaluate(expression)
    assert answer == evaluate(expected)
    assert [type(item) for item in answer] == [type(item) for item in evaluate(expected)]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("1 = true", [False]),
        ("1 ~ true", [False]),
        ("true in (1 | 2)", [False]),
        ("(1 | true).count()", [2]),
        ("{} in (1 | 2)", []),
        ("1 in {}", [False]),
        ("(1 | 2) contains {}", []),
        ("1 year = 1 'a'", []),
        ("1 year ~ 1 'a'", [True]),
        ("'a\\tB' ~ 'A b'", [True]),
        ("'a  b' ~ 'a b'", [False]),
        ("'2012' < '2012-01'", [True]),
        ("@2012-04-15T10:00 = @2012-04-15", []),
        ("@T10:30 ~ @T10:30:00", [False]),
        ("'2012-13-45'.convertsToDate()", [False]),
        ("'2012'.toDate() is Date", [True]),
        ("'99:00'.convertsToTime()", [False]),
        ("'1_000'.convertsToInteger()", [False]),
        ("'NaN'.convertsToDecimal()", [False]),
        ("1000.exp()", []),
        ("(3 | 1 | 2).sort(-$this)", [3, 2, 1]),
        ("(1 | 'a').type().name", ["Integer", "String"]),
    ],
)
def test_values_of_different_kinds_stay_apart(expression: str, expected: list[Any]) -> None:
    """A comparison is true, false or empty by what the two values are."""
    assert unwrap_primitives(evaluate(expression)) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "(1 | 2) in (1 | 2 | 3)",
        "(1 | 2) contains (1 | 2)",
        "@2012-13-01",
        "@2012-02-30",
        "@2012-02-30T10:00",
        "@T25:00",
        "@T10:00 + 1 day",
        "@9999-12-31 + 1 day",
        "2.5.round(-1)",
        "+".join("1" * 900),
    ],
)
def test_what_has_no_answer_is_an_error(expression: str) -> None:
    """An expression that cannot be evaluated says so as a FHIRPathError."""
    with pytest.raises(FHIRPathError):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("Patient.birthDate + 1 month", "@1975-01-25"),
        ("Patient.birthDate in (@1974-12-25 | @2000)", "true"),
        ("(Patient.birthDate | @1974-12-25).count()", "1"),
        ("(Patient.birthDate | @2000-01-01).max()", "@2000-01-01"),
        ("Patient.birthDate.lowBoundary()", "@1974-12-25"),
        ("Patient.birthDate.extension.value", "'early'"),
        ("Patient.birthDate.id", "'born'"),
        ("Patient.birthDate.type().name", "'date'"),
        ("Patient.active.allTrue()", "true"),
        ("Patient.active.anyFalse()", "false"),
        ("Patient is DomainResource", "true"),
    ],
)
def test_a_patient_reads_as_what_it_states(expression: str, expected: str) -> None:
    """An element of a document works as the value it states."""
    assert unwrap_primitives(evaluate(expression, PATIENT)) == evaluate(expected)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("Observation.effective + 1 month", "@2024-02-29T10:00:00+02:00"),
        ("Observation.issued - 1 hour", "@2024-01-31T07:00:00Z"),
        ("(Observation.effective | Observation.issued).count()", "1"),
        ("Observation.value + 1 '[lb_av]'", "186.5 '[lb_av]'"),
        ("-Observation.value", "-185.5 '[lb_av]'"),
        ("Observation.value.toString()", "'185.5 \\'[lb_av]\\''"),
        ("Observation.value.type().name", "'Quantity'"),
        ("Observation.component.value.sum()", "1500 'g'"),
        ("Observation.component.value.max()", "1 'kg'"),
    ],
)
def test_an_observation_reads_as_what_it_states(expression: str, expected: str) -> None:
    """A Quantity and a dateTime of a document take part in arithmetic."""
    assert unwrap_primitives(evaluate(expression, OBSERVATION)) == evaluate(expected)


def test_a_bound_is_no_amount() -> None:
    """A Quantity of `<5 mg` neither equals 5 mg nor is known to differ from it."""
    observation = {"resourceType": "Observation", "valueQuantity": {"value": 5, "comparator": "<", "unit": "mg"}}
    assert evaluate("Observation.value = 5 'mg'", observation) == []
    assert evaluate("Observation.value > 4 'mg'", observation) == []


def test_evaluation_leaves_the_document_as_it_is() -> None:
    """Reading a choice element writes nothing into the document it is read from."""
    observation = {"resourceType": "Observation", "valueQuantity": {"value": 5, "unit": "mg"}}
    assert evaluate("Observation.value", observation) == [{"value": 5, "unit": "mg"}]
    assert observation == {"resourceType": "Observation", "valueQuantity": {"value": 5, "unit": "mg"}}


def test_a_decimal_of_a_document_stays_a_decimal() -> None:
    """A number JSON holds as a float is the Decimal it was written as."""
    assert evaluate("Observation.value.value + 0.1", OBSERVATION) == [Decimal("185.6")]

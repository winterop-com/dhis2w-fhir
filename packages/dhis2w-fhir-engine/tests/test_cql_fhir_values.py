"""CQL over the elements of a FHIR document: each one is the CQL value it stands for where an operator meets it."""

from decimal import Decimal
from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.cql import CQLEvaluator
from dhis2w_fhir_engine.evaluation.exceptions import CQLError
from dhis2w_fhir_engine.evaluation.types import Quantity
from dhis2w_fhir_engine.r4.datasource import BundleDataSource

LOINC = "http://loinc.org"
SNOMED = "http://snomed.info/sct"


def _bundle(*resources: dict[str, Any]) -> dict[str, Any]:
    """Wrap resources in a collection Bundle."""
    return {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": item} for item in resources]}


PATIENT = {"resourceType": "Patient", "id": "p1", "birthDate": "2000-02-29", "gender": "female"}
SUBJECT = {"reference": "Patient/p1"}
WEIGHT = {
    "resourceType": "Observation",
    "id": "weight",
    "status": "final",
    "subject": SUBJECT,
    "code": {"coding": [{"system": LOINC, "code": "29463-7"}, {"system": SNOMED, "code": "27113001"}]},
    "effectiveDateTime": "2024-03-10T08:30:00Z",
    "valueQuantity": {"value": 72.5, "unit": "kilogram", "system": "http://unitsofmeasure.org", "code": "kg"},
}
DETECTION_LIMIT = {
    "resourceType": "Observation",
    "id": "limit",
    "status": "final",
    "subject": SUBJECT,
    "code": {"coding": [{"system": LOINC, "code": "2345-7"}]},
    "effectivePeriod": {"start": "2024-01-01", "end": "2024-01-31"},
    "valueQuantity": {"value": 5, "comparator": "<", "code": "mg/dL"},
}
ENCOUNTER = {
    "resourceType": "Encounter",
    "id": "stay",
    "status": "finished",
    "subject": SUBJECT,
    "type": [{"coding": [{"system": SNOMED, "code": "32485007"}]}],
    "period": {"start": "2024-03-01T10:00:00Z", "end": "2024-03-12T09:00:00Z"},
}
ONGOING = {**ENCOUNTER, "id": "ongoing", "period": {"start": "2024-06-01T10:00:00Z"}}
PRESCRIPTION = {
    "resourceType": "MedicationRequest",
    "id": "rx",
    "status": "active",
    "intent": "order",
    "subject": SUBJECT,
    "medicationCodeableConcept": {"coding": [{"system": SNOMED, "code": "387207008"}]},
}
OTHER_PATIENT = {**PATIENT, "id": "p2"}

LIBRARY = f"""
library Values version '1.0.0'
using FHIR version '4.0.1'
include FHIRHelpers version '4.0.1' called FHIRHelpers
codesystem "LOINC": '{LOINC}'
codesystem "SNOMED": '{SNOMED}'
code "Weight": '29463-7' from "LOINC"
code "Glucose": '2345-7' from "LOINC"
code "Inpatient": '32485007' from "SNOMED"
code "Ibuprofen": '387207008' from "SNOMED"
code "Aspirin": '387458008' from "SNOMED"
context Patient
define "W": First([Observation: "Weight"])
define "G": First([Observation: "Glucose"])
define "E": First([Encounter] X where X.id = 'stay')
define "O": First([Encounter] X where X.id = 'ongoing')
"""


@pytest.fixture(scope="module")
def evaluator() -> CQLEvaluator:
    """Return an evaluator over the bundle, with the library compiled."""
    resources = (PATIENT, OTHER_PATIENT, WEIGHT, DETECTION_LIMIT, ENCOUNTER, ONGOING, PRESCRIPTION)
    evaluator = CQLEvaluator(data_source=BundleDataSource(_bundle(*resources)))
    evaluator.compile(LIBRARY)
    return evaluator


CASES: list[tuple[str, Any]] = [
    # A Period is an interval
    ("W.effective during E.period", True),
    ("E.period starts before W.effective", True),
    ("E.period includes W.effective", True),
    ("E.period overlaps Interval[@2024-03-10, @2024-04-01]", True),
    # A day and a time on it: which comes first depends on what the day leaves out
    ("E.period overlaps Interval[@2024-03-12, @2024-04-01]", None),
    ("E.period during Interval[@2024-01-01, @2024-12-31]", True),
    ("E.period during Interval[@2024-04-01, @2024-12-31]", False),
    ("duration in days of E.period", 10),
    ("(start of E.period) = @2024-03-01T10:00:00Z", True),
    ("date from end of E.period", "2024-03-12"),
    ("FHIRHelpers.ToInterval(E.period) = E.period", True),
    ("G.effective overlaps Interval[@2024-01-15, @2024-02-15]", True),
    # An end that is not stated has not come yet
    ("O.period overlaps Interval[@2030-01-01, @2030-12-31]", True),
    ("O.period overlaps Interval[@2024-01-01, @2024-03-31]", False),
    # A Quantity
    ("W.value > 70 'kg'", True),
    ("W.value = 72500 'g'", True),
    ("W.value + 500 'g'", Quantity(value=Decimal("73000.0"), unit="g")),
    ("FHIRHelpers.ToQuantity(W.value) = 72.5 'kg'", True),
    ("Sum({ W.value, 1 'kg' })", Quantity(value=Decimal("73.5"), unit="kg")),
    ("Max({ 70 'kg', W.value })", Quantity(value=Decimal("72.5"), unit="kg")),
    # One with a comparator is every value it may be
    ("G.value < 10 'mg/dL'", True),
    ("G.value > 10 'mg/dL'", False),
    ("G.value < 3 'mg/dL'", None),
    ("G.value < 5 'mg/dL'", True),
    ("FHIRHelpers.ToInterval(G.value) contains 3 'mg/dL'", True),
    # A CodeableConcept
    ('W.code ~ "Weight"', True),
    ('W.code ~ "Glucose"', False),
    ('"Weight" ~ W.code', True),
    ('exists (E.type T where T ~ "Inpatient")', True),
    # Dates held as text
    ("Patient.birthDate + 18 years", "2018-02-28"),
    ("year from Patient.birthDate", 2000),
    ("years between Patient.birthDate and @2024-02-28", 23),
    ("Patient.birthDate before @2001-01-01", True),
    ("AgeInYearsAt(@2024-02-29)", 24),
    ("CalculateAgeInYearsAt(Patient.birthDate, @2024-02-28)", 23),
    # Types
    ("W.value is Quantity", True),
    ("W.value is FHIR.Quantity", True),
    ("W.value is String", False),
    ("W.effective is FHIR.dateTime", True),
    ("W.effective is FHIR.Period", False),
    ("G.effective is FHIR.Period", True),
    ("W is Observation", True),
    ("W is Encounter", False),
    ("(W as Encounter) is null", True),
    ("(W.value as Quantity) >= 72.5 'kg'", True),
    ("(W.effective as FHIR.dateTime) after @2024-01-01", True),
    ("{1, 2} is List<Integer>", True),
    ("{1, 2} is List<String>", False),
    ("Interval[1, 2] is Interval<Integer>", True),
    # What a selector makes is a value of the type
    ("Quantity { value: 5, unit: 'mg' } = 5 'mg'", True),
    (f"Code {{ code: '29463-7', system: '{LOINC}' }} ~ \"Weight\"", True),
    # Retrieves
    ("Count([Patient])", 1),
    ('Count([MedicationRequest: "Ibuprofen"])', 1),
    ('Count([MedicationRequest: "Aspirin"])', 0),
    ('Count([Encounter: "Inpatient"])', 2),
    ("Count([Encounter] union [Encounter])", 2),
    # Sorting, latest last
    ("Last([Encounter] X sort by start of period).id", "ongoing"),
    ("First([Encounter] X sort by (start of period) desc).id", "ongoing"),
    ("Last([Observation] X where X.value is not null sort by id).id", "weight"),
    # Units and limits
    ("convert 1 'kg' to 'g'", Quantity(value=Decimal(1000), unit="g")),
    ("ConvertQuantity(1 'kg', 'mL')", None),
    ("1 'kg' > 1 'm'", None),
    ("Avg({1 'g', 3 'g'})", Quantity(value=Decimal(2), unit="g")),
    ("minimum Decimal = -maximum Decimal", True),
    ("(expand { Interval[1, 4] } per 2) = { Interval[1, 2], Interval[3, 4] }", True),
]


@pytest.mark.parametrize(("expression", "expected"), CASES, ids=[case[0] for case in CASES])
def test_expression(evaluator: CQLEvaluator, expression: str, expected: Any) -> None:
    """Every operator reads an element of the document as its CQL value."""
    result = evaluator.evaluate_expression(expression, resource=PATIENT)
    assert (str(result) if isinstance(expected, str) else result) == expected
    assert (result is None) == (expected is None)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ('[Binary: "Weight"]', "no element that is filtered by default"),
        ("Sum({1 'kg', 1 'mL'})", "measure different things"),
        ("FHIRHelpers.ToQuantity(G.value)", "ComparatorQuantityNotSupported"),
        ("Ln(0)", ""),
        ("Exp(1000)", ""),
        ("cast W as Encounter", "not of type Encounter"),
    ],
)
def test_what_cannot_be_answered_is_an_error(evaluator: CQLEvaluator, expression: str, message: str) -> None:
    """An expression with no right answer says so instead of answering something else."""
    with pytest.raises(CQLError, match=message):
        evaluator.evaluate_expression(expression, resource=PATIENT)

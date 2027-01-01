"""A library answers the same as CQL and as the ELM it is exported to.

The official suite is one expression at a time. What it leaves out is here: references to what a library
declares, included libraries, overloaded functions, retrieves, and queries over documents.
"""

from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.cql.evaluator import CQLEvaluator
from dhis2w_fhir_engine.evaluation.elm.evaluator import ELMEvaluator
from dhis2w_fhir_engine.evaluation.exceptions import CQLError
from dhis2w_fhir_engine.r4.datasource import BundleDataSource

PATIENT: dict[str, Any] = {
    "resourceType": "Patient",
    "id": "p",
    "gender": "female",
    "birthDate": "1990-05-05",
    "name": [{"given": ["A", "B"], "family": "C"}],
}


def _observation(identifier: str, code: str, day: str, value: float) -> dict[str, Any]:
    """Return an observation of the patient in grams per decilitre."""
    return {
        "resourceType": "Observation",
        "id": identifier,
        "status": "final",
        "subject": {"reference": "Patient/p"},
        "code": {"coding": [{"system": "http://loinc.org", "code": code}]},
        "effectiveDateTime": day,
        "valueQuantity": {"value": value, "unit": "g/dL", "code": "g/dL", "system": "http://unitsofmeasure.org"},
    }


BUNDLE: dict[str, Any] = {
    "resourceType": "Bundle",
    "type": "collection",
    "entry": [
        {"resource": resource}
        for resource in (
            PATIENT,
            _observation("o1", "718-7", "2024-03-01", 9.5),
            _observation("o2", "other", "2024-02-01", 12),
            {
                "resourceType": "Encounter",
                "id": "e1",
                "status": "finished",
                "class": {"code": "AMB"},
                "subject": {"reference": "Patient/p"},
                "period": {"start": "2024-01-10T08:00:00Z", "end": "2024-01-12T08:00:00Z"},
            },
            {
                "resourceType": "Condition",
                "id": "c1",
                "subject": {"reference": "Patient/p"},
                "code": {"coding": [{"system": "http://snomed.info/sct", "code": "1"}]},
                "onsetDateTime": "2024-01-05",
            },
        )
    ],
}

LIBRARY = """library Agreement version '1'
using FHIR version '4.0.1'
include FHIRHelpers version '4.0.1' called FHIRHelpers
codesystem "LOINC": 'http://loinc.org'
code "Hb": '718-7' from "LOINC"
concept "HbC": { "Hb" } display 'Hb'
parameter "MP" Interval<DateTime> default Interval[@2024-01-01T00:00:00.0, @2025-01-01T00:00:00.0)
parameter N Integer default 3
context Patient
define Obs: [Observation]
define function Twice(x Integer): x * 2
define function Twice(x String): x + x
define Answer: """

EXPRESSIONS = [
    '[Observation: "Hb"]',
    '[Observation: code in {"Hb"}]',
    "Count([Observation])",
    '[Encounter] E where E.period during "MP"',
    '[Encounter] E where E.period starts during "MP" return E.id',
    "[Observation] O sort by (effective as FHIR.dateTime) desc",
    "(Obs O return O.id) X sort desc",
    "Obs O return Tuple{i: O.id, v: O.value} sort by i desc",
    "Patient.birthDate",
    "AgeInYearsAt(@2024-06-01)",
    "Patient.name.given",
    "Twice(4)",
    "Twice('a')",
    "N + 1",
    "Obs O where FHIRHelpers.ToQuantity(O.value) < 10 'g/dL' return O.id",
    "Obs O where O.value as Quantity > 10 'g/dL' return O.id",
    "[Encounter] E with [Condition] C such that C.onset before E.period return E.id",
    "[Encounter] E without [Condition] C such that C.onset after E.period return E.id",
    "Obs O let q: O.value return q",
    "First(Obs O sort by id desc)",
    "Obs O aggregate R starting 0: R + 1",
    "exists([Condition])",
    '"HbC"',
    '"Hb"',
    '"Hb" ~ First([Observation: "Hb"]).code',
    "Patient.gender = 'female'",
    "if Patient.gender = 'female' then 1 else 2",
    "case when N > 2 then 'a' else 'b' end",
    "case N when 3 then 't' else 'f' end",
    "duration in days of (First([Encounter]).period)",
    "start of First([Encounter]).period",
    "days between @2024-01-01 and @2024-02-01",
    'First([Encounter]).period overlaps "MP"',
    'First([Encounter]).period included in day of "MP"',
    "@2024-01-01 3 days or more before @2024-01-05",
    "@2024-01-04 within 3 days of @2024-01-05",
    "Interval[@2024-01-01,@2024-01-03] ends 2 days before start of Interval[@2024-01-05,@2024-01-08]",
    "Interval[1,3] union Interval[4,6]",
    "flatten {{1},{2}}",
    "distinct {1,1}",
    "Skip({1,2,3},1)",
    "Take({1,2,3},2)",
    "Tail({1,2,3})",
    "Sum({1,2})",
    "Max(Obs O return O.value)",
    "convert 1 to String",
    "convert 5 'mg' to 'g'",
    '"MP"',
    'date from start of "MP"',
    "singleton from ([Patient])",
    "Coalesce(null, 2)",
    "Obs O return all 1",
    "Obs O return O.status",
    'ToConcept("Hb")',
    '[Observation] O where O.code ~ "Hb" return O.id',
    "Quantity{value: 1, unit: 'mg'}",
    "Code{code: 'x'}",
    "Length('abc')",
    "Round(1.255, 2)",
    "Lower('AB')",
    "{1,2} = {1,2}",
    "not true",
    "null is null",
    "5 between 1 and 9",
    "5 properly between 5 and 10",
    '[Observation] O where O.effective in "MP" return O.id',
    "Obs.id",
    "Message(1, false, 'a', 'Error', 'b')",
    "from Obs A, Obs B return A.id + B.id",
    "Obs O return distinct O.status",
    "Patient P where P.gender = 'female' return P.id",
    "Patient P return P.id",
    "ConvertsToInteger('1')",
    "HighBoundary(@2014, 6)",
    "expand { Interval[@2024-01-01T10, @2024-01-01T12] } per hour",
    "expand Interval[@2024-01-01, @2024-01-03]",
    "years between @2000 and @2010",
    "'A' ~ 'a'",
    "5 'mg' + 1 'g'",
    "First(Obs).value.unit",
    "Obs O where O.id in {'o1'} return O.id",
    "Obs O where exists(O.code.coding C where C.code = '718-7') return O.id",
    "Now() > @2020-01-01T00:00:00.0",
    "Today() after @2020-01-01",
]


def _by_cql(expression: str) -> Any:
    """Return what the library answers as CQL."""
    evaluator = CQLEvaluator(data_source=BundleDataSource(BUNDLE))
    evaluator.compile(LIBRARY + expression)
    return evaluator.evaluate_definition("Answer", resource=PATIENT)


def _by_elm(expression: str) -> Any:
    """Return what the library answers as the ELM it is exported to."""
    evaluator = ELMEvaluator(data_source=BundleDataSource(BUNDLE))
    evaluator.load(CQLEvaluator().to_elm_dict(LIBRARY + expression))
    return evaluator.evaluate_definition("Answer", resource=PATIENT)


@pytest.mark.parametrize("expression", EXPRESSIONS)
def test_cql_and_its_elm_answer_the_same(expression: str) -> None:
    """Neither way of evaluating a library reads it otherwise than the other."""
    assert _by_elm(expression) == _by_cql(expression)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('[Observation: "Hb"] O return O.id', ["o1"]),
        ('[Observation: code in { "Hb" }] O return O.id', ["o1"]),
        ("Twice('a')", "aa"),
        ("Twice(4)", 8),
        ("N + 1", 4),
        ("Patient P return P.id", "p"),
        ("Patient P where P.gender = 'male' return P.id", None),
        ("Patient.name.given", ["A", "B"]),
        ("Obs O where FHIRHelpers.ToQuantity(O.value) < 10 'g/dL' return O.id", ["o1"]),
        ("[Encounter] E with [Condition] C such that C.onset before E.period return E.id", ["e1"]),
        ("[Encounter] E without [Condition] C such that C.onset before E.period return E.id", []),
        ("AgeInYearsAt(@2024-06-01)", 34),
    ],
)
def test_both_answer_what_the_documents_say(expression: str, expected: Any) -> None:
    """The two agree on the right answer, and not only with each other."""
    assert _by_cql(expression) == expected
    assert _by_elm(expression) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "[Encounter] E with [Condition] C such that C.onset 1 week or less before start of E.period return E.id",
        '[Observation: FHIRHelpers."Codes"]',
    ],
)
def test_what_has_no_elm_is_refused_by_name(expression: str) -> None:
    """An export that could not say what the source does is an error, and never ELM with something missing."""
    with pytest.raises(CQLError, match="No ELM is written for"):
        CQLEvaluator().to_elm_dict(LIBRARY + expression)

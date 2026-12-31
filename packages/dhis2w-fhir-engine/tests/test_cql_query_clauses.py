"""Tests for the CQL query clauses a measure is written with: `let`, `with`, `without` and `aggregate`."""

from typing import Any

import pytest

from dhis2w_fhir_engine import CQLEvaluator
from dhis2w_fhir_engine.r4.datasource import BundleDataSource


def _encounter(identity: str, status: str) -> dict[str, Any]:
    """One encounter of the patient."""
    return {"resourceType": "Encounter", "id": identity, "status": status, "subject": {"reference": "Patient/a"}}


_PATIENT = {"resourceType": "Patient", "id": "a"}
_RESOURCES = [
    _PATIENT,
    _encounter("e1", "finished"),
    _encounter("e2", "planned"),
    _encounter("e3", "finished"),
    {
        "resourceType": "Condition",
        "id": "c1",
        "subject": {"reference": "Patient/a"},
        "encounter": {"reference": "Encounter/e1"},
    },
]
_DIAGNOSED = "[Condition] C such that C.encounter.reference = 'Encounter/' + E.id"


def _evaluate(query: str) -> Any:
    """Evaluate one query over the patient's record, answering with ids where it answers with resources."""
    evaluator = CQLEvaluator(
        data_source=BundleDataSource(
            {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": held} for held in _RESOURCES]}
        )
    )
    evaluator.compile(
        f"library Clauses version '1'\nusing FHIR version '4.0.1'\ncontext Patient\ndefine Answer: {query}"
    )
    answer = evaluator.evaluate_definition("Answer", resource=_PATIENT)
    if not isinstance(answer, list):
        return answer
    return [item["id"] if isinstance(item, dict) and "resourceType" in item else item for item in answer]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("({3, 1, 2}) N let D: N + 1", [3, 1, 2]),
        ("({3, 1, 2}) N let D: N + 1 where D > 2", [3, 2]),
        ("({3, 1, 2}) N let D: N + 1 sort asc", [1, 2, 3]),
        ("({3, 1, 2}) N let D: N + 1, F: D * 2 return F", [8, 4, 6]),
        ("({1, 2}) N let D: N + 1 with ({3}) M such that M = D", [2]),
        ("[Encounter] E let S: E.status where S = 'finished'", ["e1", "e3"]),
        ("[Encounter] E let S: E.status where S = 'cancelled'", []),
        ("from ({1}) A, ({2}) B let D: A + B", [{"A": 1, "B": 2, "D": 3}]),
    ],
)
def test_let_is_for_the_query_to_use(query: str, expected: list[Any]) -> None:
    """A query over one source answers with its items, whatever `let` binds beside them."""
    assert _evaluate(query) == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (f"[Encounter] E with {_DIAGNOSED}", ["e1"]),
        (f"[Encounter] E without {_DIAGNOSED}", ["e2", "e3"]),
        (f"[Encounter] E without {_DIAGNOSED} where E.status = 'finished'", ["e3"]),
        (f"[Encounter] E with {_DIAGNOSED} return E.status", ["finished"]),
        (f"[Encounter] E with {_DIAGNOSED} with [Encounter] F such that F.status = 'planned'", ["e1"]),
        ("[Encounter] E with [Observation] O such that true", []),
        ("[Encounter] E without [Observation] O such that true", ["e1", "e2", "e3"]),
        ("[Encounter] E with [Condition] C such that C.recorder = 'x'", []),
    ],
)
def test_with_and_without_keep_items_by_a_related_one(query: str, expected: list[Any]) -> None:
    """`with` keeps an item some related resource answers for, and `without` keeps the others."""
    assert _evaluate(query) == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("({1, 2, 3, 4}) N aggregate R starting 0: R + N", 10),
        ("({1, 2, 3, 4}) N aggregate R starting 1: R * N", 24),
        ("[Encounter] E aggregate R starting 0: R + 1", 3),
        ("({1, 2, 2, 3}) N aggregate distinct R starting 0: R + N", 6),
        ("({1, 2, 2, 3}) N aggregate all R starting 0: R + N", 8),
        ("({1, 2, 3, 4}) N where N > 2 aggregate R starting 0: R + N", 7),
        ("({1, 2, 3}) N let D: N * 2 aggregate R starting 0: R + D", 12),
        ("({1, 2, 3}) N aggregate R: Coalesce(R, 10) + N", 16),
        ("(List<Integer>{}) N aggregate R starting 5: R + N", 5),
        ("from ({1, 2}) A, ({10, 20}) B aggregate R starting 0: R + A * B", 90),
    ],
)
def test_aggregate_folds_the_rows_into_one_value(query: str, expected: int) -> None:
    """The accumulator starts where it is told to and takes in every row that is left."""
    assert _evaluate(query) == expected

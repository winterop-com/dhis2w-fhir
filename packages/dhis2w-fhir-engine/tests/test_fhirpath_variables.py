"""Tests for what `%name` and `$this` read in a FHIRPath expression."""

from typing import Any

import pytest

from dhis2w_fhir_engine import EvaluationContext, FHIRPathEvaluator, unwrap_primitives
from dhis2w_fhir_engine.evaluation.exceptions import FHIRPathError

PATIENT: dict[str, Any] = {"resourceType": "Patient", "id": "p1", "gender": "female"}
CITIES: list[dict[str, Any]] = [{"name": "oslo"}, {"name": "bergen"}]


def _evaluate(expression: str, value: Any, context: EvaluationContext | None = None) -> list[Any]:
    """Evaluate one expression and unwrap what it answers."""
    unwrapped: list[Any] = unwrap_primitives(FHIRPathEvaluator().evaluate(expression, value, context))
    return unwrapped


class TestEnvironmentVariables:
    """A name nobody defined is an error, and a defined one with no value is empty."""

    @pytest.mark.parametrize("expression", ["%undefined", "gender = %undefined", "%undefined.exists()", "%`undefined`"])
    def test_an_undefined_variable_is_an_error_naming_it(self, expression: str) -> None:
        """A misspelled name fails where it is read instead of matching nothing."""
        context = EvaluationContext(resource=PATIENT)
        with pytest.raises(FHIRPathError, match="Undefined environment variable: %undefined"):
            _evaluate(expression, PATIENT, context)

    def test_a_defined_variable_answers_its_value(self) -> None:
        """A single value reads as one item and a list as its items."""
        context = EvaluationContext(resource=PATIENT)
        context.set_constant("one", "female")
        context.set_constant("many", [1, 2])
        assert _evaluate("%one", PATIENT, context) == ["female"]
        assert _evaluate("gender = %one", PATIENT, context) == [True]
        assert _evaluate("%many.count()", PATIENT, context) == [2]

    def test_a_defined_variable_without_a_value_is_empty(self) -> None:
        """Set to None, or built in over no resource, a name is defined and reads as empty."""
        context = EvaluationContext()
        context.set_constant("unset", None)
        assert _evaluate("%unset", None, context) == []
        assert _evaluate("%unset.exists()", None, context) == [False]
        for name in ("resource", "rootResource", "context"):
            assert _evaluate(f"%{name}", None, context) == []

    def test_the_names_fhir_defines_need_no_setup(self) -> None:
        """The code systems are fixed names, and `vs-` and `ext-` build HL7 canonical URLs."""
        assert _evaluate("%ucum", PATIENT) == ["http://unitsofmeasure.org"]
        assert _evaluate("%`vs-observation-status`", PATIENT) == ["http://hl7.org/fhir/ValueSet/observation-status"]
        assert _evaluate("%'ext-patient-birthTime'", PATIENT) == [
            "http://hl7.org/fhir/StructureDefinition/patient-birthTime"
        ]
        with pytest.raises(FHIRPathError, match="%vs-"):
            _evaluate("%`vs-`", PATIENT)

    def test_a_caller_may_redefine_a_canonical_name(self) -> None:
        """A name set on the context wins over the one FHIR would build."""
        context = EvaluationContext(resource=PATIENT)
        context.set_constant("vs-mine", "http://example.org/ValueSet/mine")
        assert _evaluate("%`vs-mine`", PATIENT, context) == ["http://example.org/ValueSet/mine"]


class TestThis:
    """At the top level `$this` is the input collection's items, as it is the item inside `select()`."""

    @pytest.mark.parametrize(
        ("expression", "value", "expected"),
        [
            ("$this.name", CITIES, ["oslo", "bergen"]),
            ("$this.name", CITIES[0], ["oslo"]),
            ("$this.count()", CITIES, [2]),
            ("$this", [[1, 2], [3]], [[1, 2], [3]]),
            ("$this.where(name = 'oslo').name", CITIES, ["oslo"]),
            ("select($this.name)", CITIES, ["oslo", "bergen"]),
            ("name.where($this = 'oslo')", CITIES, ["oslo"]),
            ("$this", 5, [5]),
            ("$this", [], []),
        ],
    )
    def test_this_reads_as_the_items(self, expression: str, value: Any, expected: list[Any]) -> None:
        """A path after `$this` answers what the bare path answers."""
        assert _evaluate(expression, value) == expected

    def test_a_reused_context_keeps_nothing_of_the_evaluation_before(self) -> None:
        """`$this` over an empty input is empty, whatever the context evaluated last, and after a failure."""
        context = EvaluationContext()
        assert _evaluate("$this.count()", CITIES, context) == [2]
        with pytest.raises(FHIRPathError):
            _evaluate("%undefined", CITIES, context)
        assert context.this is None
        assert _evaluate("$this", [], context) == []

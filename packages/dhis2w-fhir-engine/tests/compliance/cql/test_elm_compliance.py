"""The official CQL suite by way of ELM: every case is exported, and what the ELM evaluates to is compared.

An operator the exporter leaves out or writes wrongly, and one the ELM evaluator reads otherwise than the CQL
evaluator does, are both a case that fails here.
"""

import pytest

from dhis2w_fhir_engine.evaluation.cql.evaluator import CQLEvaluator
from dhis2w_fhir_engine.evaluation.elm.evaluator import ELMEvaluator
from tests.compliance.cql.test_cql_compliance import (
    ALL_CQL_TESTS,
    CLOCK_READ_OUTPUT,
    clock_reads_agree,
    compare_results,
)
from tests.compliance.test_runner import ComplianceTestCase

CASES = [
    case
    for case in ALL_CQL_TESTS
    if not case.expects_error
    and len(case.outputs) == 1
    and case.outputs[0].value != "TODO"
    and not case.expression.strip().startswith("define ")
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.test_id)
def test_the_exported_expression_evaluates_to_what_the_suite_expects(case: ComplianceTestCase) -> None:
    """A case answers the same through ELM as the suite says it does."""
    library = CQLEvaluator().to_elm_dict(f"library Case version '1'\ndefine Answer: {case.expression}\n")
    evaluator = ELMEvaluator()
    evaluator.load(library)
    answer = evaluator.evaluate_definition("Answer")
    expected = case.outputs[0].parse_value()
    if case.outputs[0].value == CLOCK_READ_OUTPUT:
        assert clock_reads_agree(answer, expected), case.expression
        return
    assert compare_results(answer, expected), f"{case.expression} gives {answer}, not {expected}"

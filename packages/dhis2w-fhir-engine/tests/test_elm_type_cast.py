"""Tests for ELM type casting (As expression)."""

from decimal import Decimal

import pytest

from dhis2w_fhir_engine.evaluation.cql.context import CQLContext
from dhis2w_fhir_engine.evaluation.elm.exceptions import ELMExecutionError
from dhis2w_fhir_engine.evaluation.elm.visitor import ELMExpressionVisitor


class TestAsExpression:
    """Test As (type cast) expression."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.context = CQLContext()
        self.visitor = ELMExpressionVisitor(self.context)

    def test_cast_integer_to_integer(self) -> None:
        """Test casting integer to integer (identity)."""
        node = {
            "type": "As",
            "asType": "Integer",
            "operand": {"type": "Literal", "valueType": "Integer", "value": "42"},
        }
        result = self.visitor.evaluate(node)
        assert result == 42

    @pytest.mark.parametrize(
        ("value_type", "value", "target"),
        [
            ("Decimal", "3.7", "Integer"),
            ("String", "123", "Integer"),
            ("String", "abc", "Integer"),
            ("Integer", "42", "String"),
            ("Boolean", "true", "String"),
            ("String", "true", "Boolean"),
            ("Integer", "1", "Boolean"),
            ("DateTime", "2024-06-15T10:30:00", "Date"),
            ("Date", "2024-06-15", "DateTime"),
            ("Integer", "42", "List<Integer>"),
        ],
    )
    def test_cast_to_another_type_is_null(self, value_type: str, value: str, target: str) -> None:
        """Test casting a value to a type it is not of, which converts nothing."""
        operand = {"type": "Literal", "valueType": value_type, "value": value}
        assert self.visitor.evaluate({"type": "As", "asType": target, "operand": operand}) is None

    def test_cast_integer_to_decimal(self) -> None:
        """Test casting an integer to a decimal, which every integer is."""
        operand = {"type": "Literal", "valueType": "Integer", "value": "42"}
        assert self.visitor.evaluate({"type": "As", "asType": "Decimal", "operand": operand}) == Decimal("42")

    def test_cast_null_returns_null(self) -> None:
        """Test casting null returns null."""
        node = {
            "type": "As",
            "asType": "Integer",
            "operand": {"type": "Null"},
        }
        result = self.visitor.evaluate(node)
        assert result is None

    def test_cast_strict_mode_error(self) -> None:
        """Test strict mode raises error on invalid cast."""
        node = {
            "type": "As",
            "asType": "Integer",
            "strict": True,
            "operand": {"type": "Literal", "valueType": "String", "value": "invalid"},
        }
        with pytest.raises(ELMExecutionError):
            self.visitor.evaluate(node)

    def test_cast_with_type_specifier(self) -> None:
        """Test casting using asTypeSpecifier instead of asType."""
        node = {
            "type": "As",
            "asTypeSpecifier": {"type": "NamedTypeSpecifier", "name": "Integer"},
            "operand": {"type": "Literal", "valueType": "Integer", "value": "42"},
        }
        result = self.visitor.evaluate(node)
        assert result == 42

    def test_cast_with_namespace_prefix(self) -> None:
        """Test casting with namespace prefix in type name."""
        node = {
            "type": "As",
            "asType": "{urn:hl7-org:elm-types:r1}Integer",
            "operand": {"type": "Literal", "valueType": "Integer", "value": "3"},
        }
        result = self.visitor.evaluate(node)
        assert result == 3

    def test_cast_resource_type(self) -> None:
        """Test casting FHIR resource types."""
        patient = {"resourceType": "Patient", "id": "123"}
        self.context.set_alias("$this", patient)

        node = {
            "type": "As",
            "asType": "patient",
            "operand": {
                "type": "AliasRef",
                "name": "$this",
            },
        }
        result = self.visitor.evaluate(node)
        assert result == patient

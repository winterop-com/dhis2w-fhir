"""ELM expression visitor for evaluation.

This module implements a type-based dispatch pattern for evaluating ELM expressions.
Each expression type is handled by a registered handler method.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from dhis2w_fhir_engine.evaluation.cql.context import CQLContext
from dhis2w_fhir_engine.evaluation.cql.fhir_values import member_of
from dhis2w_fhir_engine.evaluation.cql.functions import get_registry
from dhis2w_fhir_engine.evaluation.cql.functions.datetime_funcs import iso_offset
from dhis2w_fhir_engine.evaluation.cql.operators import CQLOperators, ordered_by
from dhis2w_fhir_engine.evaluation.cql.points import predecessor, successor
from dhis2w_fhir_engine.evaluation.cql.timing import TimingPhrase, TimingRelation
from dhis2w_fhir_engine.evaluation.cql.types import CQLCode, CQLConcept, CQLInterval, CQLRatio, CQLTuple
from dhis2w_fhir_engine.evaluation.elm.exceptions import ELMExecutionError, ELMReferenceError
from dhis2w_fhir_engine.evaluation.types import FHIRDate, FHIRDateTime, FHIRTime, Quantity

if TYPE_CHECKING:
    from dhis2w_fhir_engine.evaluation.elm.models.library import ELMFunctionDef, ELMInclude, ELMLibrary, ELMOperandDef

# Logger for CQL Message expressions
cql_logger = logging.getLogger("dhis2w_fhir_engine.cql.message")


#: What applies an operator: the operators, the evaluated operands, and the node for what else it states.
Apply = Callable[[CQLOperators, list[Any], dict[str, Any]], Any]


def _unit(node: dict[str, Any], default: str = "day") -> str:
    """Return the precision a node names as the unit of a duration."""
    return str(node.get("precision") or default).lower()


def _precision(node: dict[str, Any]) -> str | None:
    """Return the precision a node compares at, or None when it names none."""
    precision = node.get("precision")
    return None if precision is None else str(precision).lower()


def _member(node: dict[str, Any], element: Any, container: Any, proper: bool, apply: CQLOperators) -> bool | None:
    """Report whether a container holds an element, and for `proper` something more."""
    if proper:
        phrase = TimingPhrase(relation=TimingRelation.INCLUDES, proper=True, precision=_precision(node))
        return apply.timing(phrase, container, element, "in")
    return apply.membership(element, container, _precision(node))


#: The operators by node type, each with the operands it takes; 0 for one that folds over any number.
_OPERATORS: dict[str, tuple[int, Apply]] = {
    "Add": (2, lambda apply, of, node: apply.add(of[0], of[1])),
    "Subtract": (2, lambda apply, of, node: apply.subtract(of[0], of[1])),
    "Multiply": (2, lambda apply, of, node: apply.multiply(of[0], of[1])),
    "Divide": (2, lambda apply, of, node: apply.divide(of[0], of[1])),
    "TruncatedDivide": (2, lambda apply, of, node: None if None in of else apply.truncated_divide(of[0], of[1])),
    "Modulo": (2, lambda apply, of, node: None if None in of else apply.modulo(of[0], of[1])),
    "Power": (2, lambda apply, of, node: apply.power(of[0], of[1])),
    "Negate": (1, lambda apply, of, node: apply.negated(of[0])),
    "Successor": (1, lambda apply, of, node: successor(of[0])),
    "Predecessor": (1, lambda apply, of, node: predecessor(of[0])),
    "Equal": (2, lambda apply, of, node: apply.equality(of[0], of[1], "=")),
    "NotEqual": (2, lambda apply, of, node: apply.equality(of[0], of[1], "!=")),
    "Equivalent": (2, lambda apply, of, node: apply.equality(of[0], of[1], "~")),
    "Less": (2, lambda apply, of, node: apply.inequality(of[0], of[1], "<")),
    "LessOrEqual": (2, lambda apply, of, node: apply.inequality(of[0], of[1], "<=")),
    "Greater": (2, lambda apply, of, node: apply.inequality(of[0], of[1], ">")),
    "GreaterOrEqual": (2, lambda apply, of, node: apply.inequality(of[0], of[1], ">=")),
    "And": (2, lambda apply, of, node: apply.three_valued_and(of[0], of[1])),
    "Or": (2, lambda apply, of, node: apply.three_valued_or(of[0], of[1])),
    "Xor": (2, lambda apply, of, node: apply.three_valued_xor(of[0], of[1])),
    "Implies": (2, lambda apply, of, node: apply.three_valued_implies(of[0], of[1])),
    "Union": (0, lambda apply, of, node: apply.combined(of[0], of[1], "union")),
    "Intersect": (0, lambda apply, of, node: apply.combined(of[0], of[1], "intersect")),
    "Except": (0, lambda apply, of, node: apply.combined(of[0], of[1], "except")),
    "In": (2, lambda apply, of, node: _member(node, of[0], of[1], False, apply)),
    "Contains": (2, lambda apply, of, node: _member(node, of[1], of[0], False, apply)),
    "ProperIn": (2, lambda apply, of, node: _member(node, of[0], of[1], True, apply)),
    "ProperContains": (2, lambda apply, of, node: _member(node, of[1], of[0], True, apply)),
    "Indexer": (2, lambda apply, of, node: apply.item(of[0], of[1])),
    "Distinct": (1, lambda apply, of, node: apply.distinct(of[0])),
    "Flatten": (1, lambda apply, of, node: apply.flattened(of[0])),
    "SingletonFrom": (1, lambda apply, of, node: apply.singleton(of[0])),
    "DurationBetween": (2, lambda apply, of, node: apply.duration(of[0], of[1], _unit(node))),
    "DifferenceBetween": (2, lambda apply, of, node: apply.difference(of[0], of[1], _unit(node))),
    "DateFrom": (1, lambda apply, of, node: apply.component(of[0], "date")),
    "TimeFrom": (1, lambda apply, of, node: apply.component(of[0], "time")),
    "TimezoneOffsetFrom": (1, lambda apply, of, node: apply.component(of[0], "timezoneoffset")),
    "DateTimeComponentFrom": (1, lambda apply, of, node: apply.component(of[0], _unit(node))),
    "Start": (1, lambda apply, of, node: apply.boundary(of[0], "start")),
    "End": (1, lambda apply, of, node: apply.boundary(of[0], "end")),
    "Width": (1, lambda apply, of, node: apply.width(of[0])),
    "Size": (1, lambda apply, of, node: apply.size(of[0])),
    "PointFrom": (1, lambda apply, of, node: apply.point(of[0])),
    "Collapse": (2, lambda apply, of, node: apply.collapsed(of[0])),
    "Expand": (2, lambda apply, of, node: apply.expanded(of[0], of[1])),
    "CalculateAgeAt": (2, lambda apply, of, node: apply.age(of[0], of[1], _unit(node, "year"))),
}

#: The relations by node type, each with whether it is the proper form.
_TIMING: dict[str, tuple[TimingRelation, bool]] = {
    "Before": (TimingRelation.BEFORE, False),
    "After": (TimingRelation.AFTER, False),
    "SameAs": (TimingRelation.SAME, False),
    "SameOrBefore": (TimingRelation.SAME_OR_BEFORE, False),
    "SameOrAfter": (TimingRelation.SAME_OR_AFTER, False),
    "Includes": (TimingRelation.INCLUDES, False),
    "IncludedIn": (TimingRelation.INCLUDED_IN, False),
    "ProperIncludes": (TimingRelation.INCLUDES, True),
    "ProperIncludedIn": (TimingRelation.INCLUDED_IN, True),
    "Overlaps": (TimingRelation.OVERLAPS, False),
    "OverlapsBefore": (TimingRelation.OVERLAPS_BEFORE, False),
    "OverlapsAfter": (TimingRelation.OVERLAPS_AFTER, False),
    "Meets": (TimingRelation.MEETS, False),
    "MeetsBefore": (TimingRelation.MEETS_BEFORE, False),
    "MeetsAfter": (TimingRelation.MEETS_AFTER, False),
    "Starts": (TimingRelation.STARTS, False),
    "Ends": (TimingRelation.ENDS, False),
}

#: The expressions that are a function of CQL over their operands, by node type.
_FUNCTIONS: dict[str, str] = {
    **{
        name: name
        for name in (
            "Abs",
            "Ceiling",
            "Floor",
            "Truncate",
            "Round",
            "Ln",
            "Log",
            "Exp",
            "Precision",
            "LowBoundary",
            "HighBoundary",
            "Length",
            "Upper",
            "Lower",
            "Exists",
            "ToBoolean",
            "ToInteger",
            "ToDecimal",
            "ToString",
            "ToDate",
            "ToDateTime",
            "ToTime",
            "ToQuantity",
            "ToConcept",
            "ToChars",
            "ConvertsToBoolean",
            "ConvertsToInteger",
            "ConvertsToDecimal",
            "ConvertsToString",
            "ConvertsToDate",
            "ConvertsToDateTime",
            "ConvertsToTime",
            "ConvertsToQuantity",
            "ConvertQuantity",
            "CanConvertQuantity",
            "Coalesce",
            "Concatenate",
            "StartsWith",
            "EndsWith",
            "Matches",
            "ReplaceMatches",
            "Substring",
            "Combine",
            "Split",
            "PositionOf",
            "LastPositionOf",
            "IndexOf",
            "First",
            "Last",
        )
    },
    "ToLong": "ToInteger",
    "ConvertsToLong": "ConvertsToInteger",
}

#: The names of their operands, in the order of the function's arguments, for the nodes that name them.
_NAMED_OPERANDS: dict[str, tuple[str, ...]] = {
    "Substring": ("stringToSub", "startIndex", "length"),
    "Combine": ("source", "separator"),
    "Split": ("stringToSplit", "separator"),
    "PositionOf": ("pattern", "string"),
    "LastPositionOf": ("pattern", "string"),
    "IndexOf": ("source", "element"),
    "First": ("source",),
    "Last": ("source",),
}

#: The aggregates, whose node type is the CQL function.
_AGGREGATES = (
    "Count",
    "Sum",
    "Avg",
    "Min",
    "Max",
    "Median",
    "Mode",
    "Variance",
    "PopulationVariance",
    "StdDev",
    "PopulationStdDev",
    "AllTrue",
    "AnyTrue",
    "Product",
    "GeometricMean",
)


def _type_names(specifier: Any) -> list[str]:
    """Return a type as CQL writes it, and a choice as each of its types."""
    if specifier is None:
        return []
    if isinstance(specifier, str):
        return [specifier.rpartition("}")[2].removeprefix("FHIR.").removeprefix("System.")]
    kind = specifier.get("type")
    if kind == "ListTypeSpecifier":
        return [f"List<{name}>" for name in _type_names(specifier.get("elementType"))]
    if kind == "IntervalTypeSpecifier":
        return [f"Interval<{name}>" for name in _type_names(specifier.get("pointType"))]
    if kind == "ChoiceTypeSpecifier":
        return [name for choice in specifier.get("choice") or [] for name in _type_names(choice)]
    return _type_names(specifier.get("name"))


class ELMExpressionVisitor:
    """Evaluates ELM expression nodes using type-based dispatch."""

    def __init__(self, context: CQLContext):
        """Initialize the visitor.

        Args:
            context: CQL context for execution state.
        """
        self.context = context
        self._library: ELMLibrary | None = None

        # Storage for included libraries (alias -> ELMLibrary)
        self._included_libraries: dict[str, ELMLibrary] = {}
        self._find_library: Callable[[ELMInclude], ELMLibrary | None] | None = None

        #: What an operator means is what it means in CQL
        self._operators = CQLOperators()

        # Register type handlers
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            # Literals
            "Literal": self._eval_literal,
            "Null": self._eval_null,
            "Interval": self._eval_interval,
            "List": self._eval_list,
            "Tuple": self._eval_tuple,
            "Instance": self._eval_instance,
            "Quantity": self._eval_quantity,
            "Ratio": self._eval_ratio,
            "Code": self._eval_code,
            "Concept": self._eval_concept,
            # Arithmetic
            # Comparison
            # Boolean
            "Not": self._eval_not,
            "IsTrue": self._eval_is_true,
            "IsFalse": self._eval_is_false,
            "IsNull": self._eval_is_null,
            # Conditional
            "If": self._eval_if,
            "Case": self._eval_case,
            # String
            # Collections
            "ToList": self._eval_to_list,
            # Aggregates
            # Set operations
            # References
            "ExpressionRef": self._eval_expression_ref,
            "FunctionRef": self._eval_function_ref,
            "ParameterRef": self._eval_parameter_ref,
            "OperandRef": self._eval_operand_ref,
            "AliasRef": self._eval_alias_ref,
            "QueryLetRef": self._eval_query_let_ref,
            "IdentifierRef": self._eval_identifier_ref,
            # Query
            "Query": self._eval_query,
            "ForEach": self._eval_for_each,
            "Repeat": self._eval_repeat,
            "Filter": self._eval_filter,
            "Times": self._eval_times,
            # Type operations
            # Date/Time
            "Date": self._eval_date_constructor,
            "DateTime": self._eval_datetime_constructor,
            "Time": self._eval_time_constructor,
            # Interval operations
            # Clinical
            "CodeRef": self._eval_code_ref,
            "CodeSystemRef": self._eval_codesystem_ref,
            "ValueSetRef": self._eval_valueset_ref,
            "ConceptRef": self._eval_concept_ref,
            "InValueSet": self._eval_in_valueset,
            "InCodeSystem": self._eval_in_codesystem,
            # Message
            "Message": self._eval_message,
            # Operators
            "Slice": self._eval_slice,
            "Retrieve": self._eval_retrieve,
            "Property": self._eval_property,
            "As": self._eval_as,
            "Is": self._eval_is,
            "CanConvert": self._eval_can_convert,
            "Convert": self._eval_convert,
            "CalculateAge": self._eval_calculate_age,
            "MinValue": self._eval_min_value,
            "MaxValue": self._eval_max_value,
            "Today": self._eval_today,
            "Now": self._eval_now,
            "TimeOfDay": self._eval_time_of_day,
            **dict.fromkeys(_OPERATORS, self._eval_operator),
            **dict.fromkeys(_TIMING, self._eval_timing),
            **dict.fromkeys(_FUNCTIONS, self._eval_function),
            **dict.fromkeys(_AGGREGATES, self._eval_aggregate),
        }

    def evaluate(self, node: Any) -> Any:
        """Evaluate an ELM expression node.

        Args:
            node: ELM expression node (dict or Pydantic model).

        Returns:
            Evaluation result.

        Raises:
            ELMExecutionError: If evaluation fails.
        """
        if node is None:
            return None

        # Convert Pydantic model to dict if needed
        if hasattr(node, "model_dump"):
            node = node.model_dump(by_alias=True, exclude_none=True)

        if not isinstance(node, dict):
            return node  # Return primitive values as-is

        node_type = node.get("type")
        if not node_type:
            raise ELMExecutionError(f"Missing 'type' field in expression: {node}")

        handler = self._handlers.get(node_type)
        if not handler:
            raise ELMExecutionError(f"Unsupported expression type: {node_type}")

        try:
            return handler(node)
        except ELMExecutionError:
            raise
        except Exception as e:
            locator = node.get("locator")
            raise ELMExecutionError(f"Error evaluating {node_type}: {e}", locator) from e

    def set_library(
        self, library: ELMLibrary, find_library: Callable[[ELMInclude], ELMLibrary | None] | None = None
    ) -> None:
        """Set the ELM library for expression reference resolution.

        Args:
            library: The ELM library containing definitions.
            find_library: What finds a library an include names, in this library or in one it includes.
        """
        self._library = library
        self._find_library = find_library

    def add_included_library(self, alias: str, library: ELMLibrary) -> None:
        """Register an included library by its alias.

        Args:
            alias: The local identifier (alias) used in the include statement.
            library: The ELM library that was included.
        """
        self._included_libraries[alias] = library

    def get_included_library(self, alias: str) -> ELMLibrary | None:
        """Get an included library by alias.

        Args:
            alias: The local identifier (alias) from the include statement.

        Returns:
            The included ELM library, or None if not found.
        """
        if alias in self._included_libraries:
            return self._included_libraries[alias]
        if self._library is None or self._find_library is None:
            return None
        include = next((include for include in self._library.includes if include.localIdentifier == alias), None)
        return None if include is None else self._find_library(include)

    def clear_included_libraries(self) -> None:
        """Clear all registered included libraries."""
        self._included_libraries.clear()

    # =========================================================================
    # Literal Handlers
    # =========================================================================

    def _eval_literal(self, node: dict[str, Any]) -> Any:
        """Evaluate a literal expression."""
        value_type = node.get("valueType", "")
        value = node.get("value")

        if value is None:
            return None

        # Parse value based on type
        if "Boolean" in value_type:
            return value.lower() == "true" if isinstance(value, str) else bool(value)
        elif "Integer" in value_type or "Long" in value_type:
            return int(value)
        elif "Decimal" in value_type:
            return Decimal(str(value))
        elif "String" in value_type:
            return str(value)
        elif "Date" in value_type and "DateTime" not in value_type:
            return FHIRDate.parse(value)
        elif "DateTime" in value_type:
            return FHIRDateTime.parse(value)
        elif "Time" in value_type:
            return FHIRTime.parse(value)
        elif "Quantity" in value_type:
            return self._parse_quantity(value)

        return value

    def _eval_null(self, node: dict[str, Any]) -> None:
        """Evaluate null literal."""
        return None

    def _eval_interval(self, node: dict[str, Any]) -> CQLInterval | None:
        """Evaluate interval expression."""
        low = self.evaluate(node.get("low"))
        high = self.evaluate(node.get("high"))

        # Handle dynamic closed flags
        low_closed = node.get("lowClosed", True)
        high_closed = node.get("highClosed", True)

        if "lowClosedExpression" in node:
            low_closed = self.evaluate(node["lowClosedExpression"])
        if "highClosedExpression" in node:
            high_closed = self.evaluate(node["highClosedExpression"])

        return self._operators.interval(
            low,
            high,
            low_closed=bool(low_closed),
            high_closed=bool(high_closed),
        )

    def _eval_list(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate list expression."""
        elements = node.get("element", [])
        return [self.evaluate(e) for e in elements]

    def _eval_tuple(self, node: dict[str, Any]) -> CQLTuple:
        """Evaluate tuple expression."""
        elements = {}
        for elem in node.get("element", []):
            name = elem.get("name")
            value = self.evaluate(elem.get("value"))
            elements[name] = value
        return CQLTuple(elements=elements)

    def _eval_instance(self, node: dict[str, Any]) -> Any:
        """Evaluate an instance of a FHIR type or of one of CQL's own."""
        result: dict[str, Any] = {}
        model, _, type_name = str(node.get("classType", "")).rpartition("}")
        if model.endswith("fhir"):
            type_name = f"FHIR.{type_name}"

        for elem in node.get("element", []):
            name = elem.get("name")
            value = self.evaluate(elem.get("value"))
            result[name] = value

        return self._operators.instance(type_name, result)

    def _eval_quantity(self, node: dict[str, Any]) -> Quantity | None:
        """Evaluate quantity expression."""
        value = node.get("value")
        unit = node.get("unit", "1")

        if value is None:
            return None

        return Quantity(value=Decimal(str(value)), unit=unit)

    def _eval_ratio(self, node: dict[str, Any]) -> CQLRatio:
        """Evaluate ratio expression."""
        numerator = self.evaluate(node.get("numerator"))
        denominator = self.evaluate(node.get("denominator"))
        return CQLRatio(numerator=numerator, denominator=denominator)

    def _eval_code(self, node: dict[str, Any]) -> CQLCode:
        """Evaluate inline code."""
        code = node.get("code", "")
        system = node.get("system")
        if isinstance(system, dict):
            system = self.evaluate(system)
        display = node.get("display")
        version = node.get("version")

        return CQLCode(code=code, system=system or "", display=display, version=version)

    def _eval_concept(self, node: dict[str, Any]) -> CQLConcept:
        """Evaluate inline concept."""
        codes = tuple(self.evaluate(c) for c in node.get("code", []))
        display = node.get("display")
        return CQLConcept(codes=codes, display=display)

    # =========================================================================
    # Arithmetic Handlers
    # =========================================================================

    def _operands(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate the operands of an expression, of which a unary one writes its own without a list."""
        operand = node.get("operand")
        return [self.evaluate(item) for item in (operand if isinstance(operand, list) else [operand])]

    def _eval_operator(self, node: dict[str, Any]) -> Any:
        """Evaluate an expression that is one of the operators of CQL.

        Raises:
            ELMExecutionError: The expression has another number of operands than the operator takes.
        """
        operands = self._operands(node)
        count, apply = _OPERATORS[node["type"]]
        if node["type"] in ("Collapse", "Expand") and len(operands) == 1:
            operands.append(self.evaluate(node.get("per")))
        if count == 0:
            result = operands[0]
            for operand in operands[1:]:
                result = apply(self._operators, [result, operand], node)
            return result
        if len(operands) != count:
            raise ELMExecutionError(f"{node['type']} requires {count} operands, got {len(operands)}")
        return apply(self._operators, operands, node)

    def _eval_timing(self, node: dict[str, Any]) -> bool | None:
        """Evaluate a relation between points, intervals or lists, at the precision it names."""
        left, right = self._pair(node)
        relation, proper = _TIMING[node["type"]]
        phrase = TimingPhrase(relation=relation, proper=proper, precision=_precision(node))
        return self._operators.timing(phrase, left, right, relation.value)

    def _pair(self, node: dict[str, Any]) -> tuple[Any, Any]:
        """Evaluate the two operands of a binary expression."""
        operands = self._operands(node)
        if len(operands) != 2:
            raise ELMExecutionError(f"{node['type']} requires 2 operands, got {len(operands)}")
        return operands[0], operands[1]

    def _eval_function(self, node: dict[str, Any]) -> Any:
        """Evaluate an expression that is a function of CQL of the same name."""
        names = _NAMED_OPERANDS.get(node["type"])
        if names is None or "operand" in node:
            arguments = self._operands(node)
        else:
            arguments = [self.evaluate(node[name]) for name in names if node.get(name) is not None]
        if node.get("precision") is not None:
            arguments.append(self.evaluate(node["precision"]))
        return get_registry().call(_FUNCTIONS[node["type"]], arguments)

    def _eval_aggregate(self, node: dict[str, Any]) -> Any:
        """Evaluate an aggregate, whose list ELM names `source`, over the element its path names."""
        source = self.evaluate(node.get("source"))
        values = source if isinstance(source, list) else [] if source is None else [source]
        if node.get("path"):
            values = [self._member(value, node["path"]) for value in values]
        return get_registry().call(node["type"], [values])

    def _get_unary_operand(self, node: dict[str, Any]) -> Any:
        """Get operand from a unary expression."""
        operand = node.get("operand")
        return self.evaluate(operand)

    # =========================================================================
    # Comparison Handlers
    # =========================================================================

    # =========================================================================
    # Boolean Handlers
    # =========================================================================

    def _eval_not(self, node: dict[str, Any]) -> bool | None:
        """Evaluate logical NOT."""
        operand = self._get_unary_operand(node)
        if operand is None:
            return None
        return not operand

    def _eval_is_true(self, node: dict[str, Any]) -> bool:
        """Check if value is true."""
        operand = self._get_unary_operand(node)
        return operand is True

    def _eval_is_false(self, node: dict[str, Any]) -> bool:
        """Check if value is false."""
        operand = self._get_unary_operand(node)
        return operand is False

    def _eval_is_null(self, node: dict[str, Any]) -> bool:
        """Check if value is null."""
        operand = self._get_unary_operand(node)
        return operand is None

    # =========================================================================
    # Conditional Handlers
    # =========================================================================

    def _eval_if(self, node: dict[str, Any]) -> Any:
        """Evaluate if-then-else."""
        condition = self.evaluate(node.get("condition"))
        if condition is True:
            return self.evaluate(node.get("then"))
        else:
            else_expr = node.get("else")
            if else_expr:
                return self.evaluate(else_expr)
            return None

    def _eval_case(self, node: dict[str, Any]) -> Any:
        """Evaluate case expression."""
        # Which form this is comes from whether a comparand was written, not from what it evaluates
        # to: a comparand that evaluates to null is still a comparand, and its whens are values to
        # compare against rather than conditions to test.
        comparand = node.get("comparand")
        comparand_value = self.evaluate(comparand) if comparand is not None else None

        for item in node.get("caseItem", []):
            when_expr = item.get("when")
            when_value = self.evaluate(when_expr)

            if comparand is not None:
                # With comparand: compare values
                if self._operators.equality(comparand_value, when_value, "=") is True:
                    return self.evaluate(item.get("then"))
            else:
                # Without comparand: evaluate as boolean
                if when_value is True:
                    return self.evaluate(item.get("then"))

        # Return else value if no match
        else_expr = node.get("else")
        if else_expr:
            return self.evaluate(else_expr)
        return None

    # =========================================================================
    # String Handlers
    # =========================================================================

    # =========================================================================
    # Collection Handlers
    # =========================================================================

    def _eval_slice(self, node: dict[str, Any]) -> list[Any] | None:
        """Return the items of a list from one index up to another, or to its end where none is stated."""
        source = self.evaluate(node.get("source"))
        start, end = self.evaluate(node.get("startIndex")), self.evaluate(node.get("endIndex"))
        if not isinstance(source, list):
            return None
        return source[max(start or 0, 0) : None if end is None else max(end, 0)]

    def _eval_to_list(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate to list."""
        operand = self._get_unary_operand(node)
        if operand is None:
            return []
        if isinstance(operand, list):
            return operand
        return [operand]

    # =========================================================================
    # Aggregate Handlers
    # =========================================================================

    # =========================================================================
    # Set Operation Handlers
    # =========================================================================

    # =========================================================================
    # Reference Handlers
    # =========================================================================

    def _eval_expression_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate expression reference.

        Supports both local and external (included) library references.
        When libraryName is specified, looks up the definition in that
        included library.
        """
        name = node.get("name")
        library_name = node.get("libraryName")

        if not name:
            raise ELMReferenceError("Expression reference missing name")

        # Find definition in library
        library = self._library
        if library_name:
            # Resolve included library
            library = self.get_included_library(library_name)
            if not library:
                raise ELMReferenceError(
                    f"Included library '{library_name}' not found. Make sure the library is loaded and registered."
                )

        if not library:
            raise ELMReferenceError(f"No library context for expression reference: {name}")

        resource = self.context.resource
        if resource is not None and resource.get("resourceType") == name:
            return resource
        definition = library.get_definition(name)
        if not definition:
            raise ELMReferenceError(f"Definition not found: {name}")

        # Two libraries can each define the name, and can each know the other library by another alias
        cache_key = f"{library.identifier.id}|{library.identifier.version or ''}|{name}"
        found, cached = self.context.get_cached_definition(cache_key)
        if found:
            return cached

        # Get expression and convert to dict if needed
        expression = definition.expression
        if hasattr(expression, "model_dump"):
            expression = expression.model_dump(by_alias=True, exclude_none=True)

        # For external library references, temporarily switch library context
        original_library = self._library
        if library_name:
            self._library = library

        try:
            # Evaluate and cache
            result = self.evaluate(expression)
            self.context.cache_definition(cache_key, result)
            return result
        finally:
            # Restore original library context
            if library_name:
                self._library = original_library

    def _eval_function_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate function reference.

        Supports both local and external (included) library references.
        When libraryName is specified, looks up the function in that
        included library.
        """
        name = node.get("name")
        library_name = node.get("libraryName")
        operands = node.get("operand", [])

        if not name:
            raise ELMReferenceError("Function reference missing name")

        # Evaluate operands
        args = [self.evaluate(op) for op in operands]

        # Find function in library
        library = self._library
        if library_name:
            # Resolve included library
            library = self.get_included_library(library_name)
            if not library:
                raise ELMReferenceError(
                    f"Included library '{library_name}' not found. Make sure the library is loaded and registered."
                )

        if not library:
            if get_registry().has(name):
                return get_registry().call(name, args)
            raise ELMReferenceError(f"No library context for function reference: {name}")

        func_def = self._overload(library, name, args)
        if not func_def:
            if not library_name and get_registry().has(name):
                return get_registry().call(name, args)
            raise ELMReferenceError(f"Function not found: {name}")
        if func_def.external:
            raise ELMReferenceError(f"External function not implemented: {name}")

        # For external library references, temporarily switch library context
        original_library = self._library
        if library_name:
            self._library = library

        # Create new scope for function execution
        self.context.push_alias_scope()
        try:
            # Bind parameters
            for i, param in enumerate(func_def.operand):
                if i < len(args):
                    self.context.set_alias(param.name, args[i])

            # Evaluate function body
            return self.evaluate(func_def.expression)
        finally:
            self.context.pop_alias_scope()
            # Restore original library context
            if library_name:
                self._library = original_library

    def _overload(self, library: ELMLibrary, name: str, args: list[Any]) -> ELMFunctionDef | None:
        """Return the function of a library a call means: the one that takes these types, or the first of its arity.

        Raises:
            ELMReferenceError: The library defines the function, and no definition takes this many operands.
        """
        defined = [function for function in library.get_functions() if function.name == name]
        fitting = [function for function in defined if len(function.operand) == len(args)]
        if defined and not fitting:
            counts = " or ".join(str(len(function.operand)) for function in defined)
            raise ELMReferenceError(f"The function {name} takes {counts} operands, not {len(args)}")
        for function in fitting:
            if all(self._takes(operand, arg) for operand, arg in zip(function.operand, args, strict=True)):
                return function
        return fitting[0] if fitting else None

    def _takes(self, operand: ELMOperandDef, value: Any) -> bool:
        """Report whether an operand of a function is declared with a type a value is of."""
        specifier = operand.operandTypeSpecifier
        declared = operand.operandType if specifier is None else specifier.model_dump(by_alias=True, exclude_none=True)
        names = _type_names(declared)
        return value is None or not names or any(self._operators.check_type(value, name) for name in names)

    def _eval_parameter_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate parameter reference."""
        name = node.get("name")
        if not name:
            raise ELMReferenceError("Parameter reference missing name")

        # Check context parameters
        value = self.context.get_parameter(name)
        if value is not None:
            return value

        # Check library default
        if self._library:
            param = self._library.get_parameter(name)
            if param and param.default is not None:
                return self.evaluate(param.default)

        return None

    def _eval_operand_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate operand reference (function parameter).

        OperandRef is used within function bodies to reference function parameters.
        The parameter values are bound as aliases when the function is called.
        """
        name = node.get("name")
        if not name:
            raise ELMReferenceError("Operand reference missing name")

        # Parameters are bound as aliases in the context
        return self.context.get_alias(name)

    def _eval_alias_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate alias reference."""
        name = node.get("name")
        if not name:
            raise ELMReferenceError("Alias reference missing name")
        return self.context.get_alias(name)

    def _eval_query_let_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate query let reference."""
        name = node.get("name")
        if not name:
            raise ELMReferenceError("Query let reference missing name")
        return self.context.get_alias(name)

    def _eval_identifier_ref(self, node: dict[str, Any]) -> Any:
        """Evaluate generic identifier reference."""
        name = node.get("name")
        if not name:
            raise ELMReferenceError("Identifier reference missing name")

        # Try alias first (checking has_alias to handle None values)
        if self.context.has_alias(name):
            return self.context.get_alias(name)

        # Try parameter
        if self.context.has_parameter(name):
            return self.context.get_parameter(name)

        # Try definition
        if self._library:
            definition = self._library.get_definition(name)
            if definition:
                return self.evaluate(definition.expression)

        raise ELMReferenceError(f"Identifier not found: {name}")

    # =========================================================================
    # Query Handlers
    # =========================================================================

    def _eval_query(self, node: dict[str, Any]) -> Any:
        """Evaluate a query, yielding its result list or the accumulator when it aggregates."""
        sources = node.get("source", [])
        let_clauses = node.get("let", [])
        relationships = node.get("relationship", [])
        where = node.get("where")
        return_clause = node.get("return")
        aggregate = node.get("aggregate")
        sort = node.get("sort")

        # Process sources
        if not sources:
            return []

        is_list = False
        # Evaluate all sources and get their data
        source_data_list: list[tuple[str, list[Any]]] = []
        for source in sources:
            alias = source.get("alias")
            source_expr = source.get("expression")
            source_data = self.evaluate(source_expr)
            is_list = is_list or source_data is None or isinstance(source_data, list)

            if source_data is None:
                source_data = []
            if not isinstance(source_data, list):
                source_data = [source_data]

            source_data_list.append((alias, source_data))

        # If any source is empty, result is empty (but still process aggregate)
        if any(len(data) == 0 for _, data in source_data_list):
            # Still need to process aggregate with empty results
            if aggregate:
                first_alias = source_data_list[0][0] if source_data_list else None
                return self._apply_aggregate([], aggregate, first_alias)
            return []

        # Generate cross product of all sources
        source_combinations = self._generate_cross_product(source_data_list)

        results = []
        first_alias = source_data_list[0][0] if source_data_list else None

        for combination in source_combinations:
            self.context.push_alias_scope()
            try:
                # Set aliases for all sources in this combination
                for alias, item in combination:
                    self.context.set_alias(alias, item)

                # Process let clauses
                for let_clause in let_clauses or []:
                    let_id = let_clause.get("identifier")
                    let_expr = let_clause.get("expression")
                    let_value = self.evaluate(let_expr)
                    self.context.set_alias(let_id, let_value)

                # Process relationships (with/without)
                include = True
                for rel in relationships or []:
                    # The relationship's own type decides the join: `Without` is the anti-join of
                    # `With`, and both carry a `suchThat` condition, so the condition cannot decide it.
                    rel_type = rel.get("type", "With")
                    rel_alias = rel.get("alias")
                    rel_expr = rel.get("expression")
                    such_that = rel.get("suchThat")

                    rel_data = self.evaluate(rel_expr)
                    if rel_data is None:
                        rel_data = []
                    if not isinstance(rel_data, list):
                        rel_data = [rel_data]

                    found = False
                    for rel_item in rel_data:
                        self.context.set_alias(rel_alias, rel_item)
                        if such_that:
                            if self.evaluate(such_that) is True:
                                found = True
                                break
                        else:
                            found = True
                            break

                    if rel_type == "With" and not found:
                        include = False
                        break
                    if rel_type == "Without" and found:
                        include = False
                        break

                if not include:
                    continue

                # Process where clause
                if where:
                    where_result = self.evaluate(where)
                    if where_result is not True:
                        continue

                # Process return clause
                if return_clause:
                    return_expr = return_clause.get("expression")
                    result = self.evaluate(return_expr)
                else:
                    # Without a return clause a query over several sources answers with a tuple of them
                    result = combination[0][1] if len(combination) == 1 else CQLTuple(elements=dict(combination))

                results.append(result)

            finally:
                self.context.pop_alias_scope()

        # Handle distinct
        if return_clause and return_clause.get("distinct", True):
            results = self._operators.distinct_values(results)

        # Process aggregate
        if aggregate:
            return self._apply_aggregate(results, aggregate, first_alias)

        if not is_list:
            return results[0] if results else None

        # Process sort
        if sort:
            results = self._sorted(results, sort)

        return results

    def _generate_cross_product(self, source_data_list: list[tuple[str, list[Any]]]) -> list[list[tuple[str, Any]]]:
        """Generate cross product of multiple source lists.

        Args:
            source_data_list: List of (alias, data_list) tuples

        Returns:
            List of combinations, where each combination is a list of (alias, item) tuples
        """
        if not source_data_list:
            return []

        if len(source_data_list) == 1:
            alias, data = source_data_list[0]
            return [[(alias, item)] for item in data]

        # Recursive: combine first source with cross product of rest
        first_alias, first_data = source_data_list[0]
        rest_product = self._generate_cross_product(source_data_list[1:])

        result = []
        for item in first_data:
            for rest_combo in rest_product:
                result.append([(first_alias, item)] + rest_combo)

        return result

    def _apply_aggregate(self, results: list[Any], aggregate: dict[str, Any], source_alias: str | None) -> Any:
        """Apply aggregate clause to accumulate a value across results.

        Aggregate clause syntax: aggregate [distinct] identifier starting value : expression

        Args:
            results: The query results to aggregate over
            aggregate: The aggregate clause definition
            source_alias: The source alias name for the query

        Returns:
            The accumulated result value
        """
        # Get the accumulator identifier
        identifier = aggregate.get("identifier")
        if not identifier:
            return results

        # Get starting value
        starting = aggregate.get("starting")
        accumulator = self.evaluate(starting) if starting else None

        # Check for distinct modifier
        is_distinct = aggregate.get("distinct", False)

        # Apply distinct if specified
        if is_distinct:
            results = self._operators.distinct_values(results)

        # Get the aggregation expression
        agg_expression = aggregate.get("expression")
        if not agg_expression:
            return accumulator

        # Iterate through results, accumulating value
        for item in results:
            self.context.push_alias_scope()
            try:
                # Set the source item alias
                if source_alias:
                    self.context.set_alias(source_alias, item)
                self.context.set_alias("$this", item)

                # Set the accumulator variable
                self.context.set_alias(identifier, accumulator)

                # Evaluate the aggregation expression
                accumulator = self.evaluate(agg_expression)
            finally:
                self.context.pop_alias_scope()

        return accumulator

    def _eval_for_each(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate for each expression."""
        source = self.evaluate(node.get("source"))
        element = node.get("element")
        scope = node.get("scope", "$this")

        if source is None:
            return []
        if not isinstance(source, list):
            source = [source]

        results = []
        for item in source:
            self.context.push_alias_scope()
            try:
                self.context.set_alias(scope, item)
                result = self.evaluate(element) if element else item
                results.append(result)
            finally:
                self.context.pop_alias_scope()

        return results

    def _eval_repeat(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate repeat expression."""
        # Similar to for each but recursive
        return self._eval_for_each(node)

    def _eval_filter(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate filter expression."""
        source = self.evaluate(node.get("source"))
        condition = node.get("condition")
        scope = node.get("scope", "$this")

        if source is None:
            return []
        if not isinstance(source, list):
            source = [source]

        results = []
        for item in source:
            self.context.push_alias_scope()
            try:
                self.context.set_alias(scope, item)
                if self.evaluate(condition) is True:
                    results.append(item)
            finally:
                self.context.pop_alias_scope()

        return results

    def _eval_as(self, node: dict[str, Any]) -> Any:
        """Return a value as the type it is of, null for one of another type, or an error where `strict`."""
        value = self.evaluate(node.get("operand"))
        names = _type_names(node.get("asTypeSpecifier") or node.get("asType"))
        strict = node.get("strict") is True
        for name in names[:-1]:
            found = self._operators.cast_type(value, name)
            if found is not None:
                return found
        return self._operators.cast_type(value, names[-1], strict=strict) if names else value

    def _eval_is(self, node: dict[str, Any]) -> bool:
        """Report whether a value is of a type."""
        value = self.evaluate(node.get("operand"))
        names = _type_names(node.get("isTypeSpecifier") or node.get("isType"))
        return any(self._operators.check_type(value, name) for name in names)

    def _eval_convert(self, node: dict[str, Any]) -> Any:
        """Convert a value to a type."""
        value = self.evaluate(node.get("operand"))
        names = _type_names(node.get("toTypeSpecifier") or node.get("toType"))
        return None if value is None else self._operators.convert_to_type(value, names[0])

    def _eval_can_convert(self, node: dict[str, Any]) -> bool | None:
        """Report whether a value can be converted to a type."""
        names = _type_names(node.get("toTypeSpecifier") or node.get("toType"))
        converted: bool | None = get_registry().call(f"ConvertsTo{names[0]}", [self.evaluate(node.get("operand"))])
        return converted

    def _eval_min_value(self, node: dict[str, Any]) -> Any:
        """Return the least value of a type."""
        return self._operators.type_minimum(_type_names(node.get("valueType"))[0].lower())

    def _eval_max_value(self, node: dict[str, Any]) -> Any:
        """Return the greatest value of a type."""
        return self._operators.type_maximum(_type_names(node.get("valueType"))[0].lower())

    def _eval_now(self, node: dict[str, Any]) -> FHIRDateTime:
        """Return the moment of the evaluation."""
        now = self.context.evaluated_at
        return FHIRDateTime(
            year=now.year,
            month=now.month,
            day=now.day,
            hour=now.hour,
            minute=now.minute,
            second=now.second,
            millisecond=now.microsecond // 1000,
        )

    def _eval_today(self, node: dict[str, Any]) -> Any:
        """Return the day of the evaluation."""
        return self._operators.component(self._eval_now(node), "date")

    def _eval_time_of_day(self, node: dict[str, Any]) -> Any:
        """Return the time of day of the evaluation."""
        return self._operators.component(self._eval_now(node), "time")

    def _eval_property(self, node: dict[str, Any]) -> Any:
        """Return an element of a value, of an alias, or of the context resource."""
        if node.get("source"):
            value = self.evaluate(node["source"])
        elif node.get("scope"):
            value = self.context.get_alias(node["scope"])
        else:
            value = self.context.resource
        return None if node.get("path") is None else self._member(value, node["path"])

    def _member(self, value: Any, path: str) -> Any:
        """Walk a path from a value, over every item of the lists on it."""
        for name in path.split("."):
            if isinstance(value, list):
                found = [self._member(item, name) for item in value]
                value = self._operators.flattened([item for item in found if item is not None])
            else:
                value = member_of(value, name)
            if value is None:
                return None
        return value

    def _sorted(self, items: list[Any], sort: dict[str, Any]) -> list[Any]:
        """Order the results of a query by what its sort clause names, the last key first."""
        for by in reversed(sort.get("by") or []):
            keys = [self._sort_key(by, item) for item in items]
            items = ordered_by(items, keys, descending=str(by.get("direction", "asc")).lower().startswith("desc"))
        return items

    def _sort_key(self, by: dict[str, Any], item: Any) -> Any:
        """Return what one sort item orders a result by: an element, an expression over it, or itself."""
        if by.get("path"):
            return self._member(item, by["path"])
        if by.get("expression") is None:
            return item
        self.context.push_alias_scope()
        try:
            self.context.set_alias("$this", item)
            return self.evaluate(by["expression"])
        finally:
            self.context.pop_alias_scope()

    def _eval_retrieve(self, node: dict[str, Any]) -> list[Any]:
        """Return the resources of a type, narrowed to the codes and dates the retrieve names.

        Raises:
            ELMExecutionError: The retrieve filters on codes, and nothing says which element holds them.
        """
        resource_type = _type_names(node.get("dataType"))[0]
        codes: list[Any] | None = None
        valueset: str | None = None
        code_path = node.get("codeProperty")
        filtered = node.get("codes")
        if filtered is not None:
            code_path = code_path or self.context.fhir_binding.primary_code_paths.get(resource_type)
            if code_path is None:
                raise ELMExecutionError(f"The retrieve of {resource_type} names no codeProperty to filter on")
            if filtered.get("type") == "ExpandValueSet":
                filtered = filtered.get("operand")
            wanted = self.evaluate(filtered)
            if filtered.get("type") == "ValueSetRef":
                valueset = wanted
            else:
                codes = wanted if isinstance(wanted, list) else [] if wanted is None else [wanted]
            if not codes and valueset is None:
                return []
        if self.context.data_source is None:
            return []
        return self.context.data_source.retrieve(
            resource_type=resource_type,
            context=self.context,
            code_path=code_path,
            codes=codes,
            valueset=valueset,
            date_path=node.get("dateProperty"),
            date_range=self.evaluate(node.get("dateRange")),
        )

    def _eval_times(self, node: dict[str, Any]) -> list[Any]:
        """Evaluate cartesian product."""
        import itertools

        operands = node.get("operand", [])
        if not operands:
            return []

        lists = []
        for op in operands:
            value = self.evaluate(op)
            if value is None:
                return []
            if not isinstance(value, list):
                value = [value]
            lists.append(value)

        return [list(combo) for combo in itertools.product(*lists)]

    # =========================================================================
    # Type Operation Handlers
    # =========================================================================

    # =========================================================================
    # Date/Time Handlers
    # =========================================================================

    def _component(self, node: dict[str, Any], name: str) -> int | None:
        """One date or time component of an ELM node, as an integer, or None when it is unstated.

        Zero is a component like any other: midnight has hour 0 and the top of a minute has second 0,
        so the presence of a component is read from None and never from truthiness.
        """
        value = self.evaluate(node.get(name))
        return None if value is None else int(value)

    def _eval_date_constructor(self, node: dict[str, Any]) -> FHIRDate | None:
        """Evaluate Date constructor."""
        year = self._component(node, "year")
        if year is None:
            return None

        return FHIRDate(year=year, month=self._component(node, "month"), day=self._component(node, "day"))

    def _eval_datetime_constructor(self, node: dict[str, Any]) -> FHIRDateTime | None:
        """Evaluate DateTime constructor."""
        year = self._component(node, "year")
        if year is None:
            return None

        offset = self.evaluate(node.get("timezoneOffset"))
        return FHIRDateTime(
            year=year,
            month=self._component(node, "month"),
            day=self._component(node, "day"),
            hour=self._component(node, "hour"),
            minute=self._component(node, "minute"),
            second=self._component(node, "second"),
            millisecond=self._component(node, "millisecond"),
            tz_offset=None if offset is None else iso_offset(offset),
        )

    def _eval_time_constructor(self, node: dict[str, Any]) -> FHIRTime | None:
        """Evaluate Time constructor."""
        hour = self._component(node, "hour")
        if hour is None:
            return None

        return FHIRTime(
            hour=hour,
            minute=self._component(node, "minute"),
            second=self._component(node, "second"),
            millisecond=self._component(node, "millisecond"),
        )

    # =========================================================================
    # Interval Operation Handlers
    # =========================================================================

    # =========================================================================
    # Clinical Handlers
    # =========================================================================

    def _eval_code_ref(self, node: dict[str, Any]) -> CQLCode | None:
        """Evaluate code reference."""
        name = node.get("name")
        if not name or not self._library:
            return None

        code_def = self._library.get_code(name)
        if not code_def:
            return None

        # Get code system
        system = ""
        if code_def.codeSystem:
            cs = self._library.get_codesystem(code_def.codeSystem.name)
            if cs:
                system = cs.id

        return CQLCode(code=code_def.id, system=system, display=code_def.display)

    def _eval_codesystem_ref(self, node: dict[str, Any]) -> str | None:
        """Evaluate code system reference."""
        name = node.get("name")
        if not name or not self._library:
            return None

        cs = self._library.get_codesystem(name)
        return cs.id if cs else None

    def _eval_valueset_ref(self, node: dict[str, Any]) -> str | None:
        """Evaluate value set reference."""
        name = node.get("name")
        if not name or not self._library:
            return None

        vs = self._library.get_valueset(name)
        return vs.id if vs else None

    def _eval_concept_ref(self, node: dict[str, Any]) -> CQLConcept | None:
        """Evaluate concept reference."""
        name = node.get("name")
        if not name or not self._library:
            return None

        concept_def = self._library.get_concept(name)
        if not concept_def:
            return None

        codes = []
        for code_ref in concept_def.code:
            code = self._eval_code_ref({"name": code_ref.name, "type": "CodeRef"})
            if code:
                codes.append(code)

        return CQLConcept(codes=tuple(codes), display=concept_def.display)

    def _eval_in_valueset(self, node: dict[str, Any]) -> bool | None:
        """Evaluate in valueset."""
        code = self.evaluate(node.get("code"))
        if code is None:
            return None

        # Get valueset URL
        valueset_ref = node.get("valuesetRef")
        valueset_url = None
        if valueset_ref:
            valueset_url = self._eval_valueset_ref(valueset_ref)
        else:
            valueset = self.evaluate(node.get("valueset"))
            if valueset:
                valueset_url = valueset

        if not valueset_url:
            return None

        # Check data source; membership testing is an optional capability, not part of the protocol.
        data_source: Any = self.context._data_source
        if data_source and hasattr(data_source, "in_valueset"):
            in_valueset: bool | None = data_source.in_valueset(code, valueset_url)
            return in_valueset

        return None

    def _eval_in_codesystem(self, node: dict[str, Any]) -> bool | None:
        """Evaluate in code system."""
        code = self.evaluate(node.get("code"))
        if code is None:
            return None

        # Get codesystem URL
        cs_ref = node.get("codesystemRef")
        cs_url = None
        if cs_ref:
            cs_url = self._eval_codesystem_ref(cs_ref)
        else:
            cs = self.evaluate(node.get("codesystem"))
            if cs:
                cs_url = cs

        if not cs_url:
            return None

        # Check if code system matches
        if isinstance(code, CQLCode):
            return code.system == cs_url

        return None

    # =========================================================================
    # Message Handler
    # =========================================================================

    def _eval_calculate_age(self, node: dict[str, Any]) -> Any:
        """Return the age a birth date gives at the time of the evaluation."""
        return self._operators.age(self._get_unary_operand(node), self.context.evaluated_at, _unit(node, "year"))

    def _eval_message(self, node: dict[str, Any]) -> Any:
        """Evaluate CQL Message expression.

        The Message expression logs a message and returns the source value.

        CQL Spec:
            Message(source T, condition Boolean, code String, severity String, message String) T

        Severity levels (mapped to Python logging):
            - Trace -> DEBUG
            - Message -> INFO
            - Warning -> WARNING
            - Error -> ERROR, and the evaluation stops
        """
        source = self.evaluate(node.get("source"))
        condition = self.evaluate(node["condition"]) if node.get("condition") is not None else True

        if condition is True:
            message = self.evaluate(node.get("message"))
            severity = self.evaluate(node.get("severity"))
            code = self.evaluate(node.get("code"))

            # Build log message with optional code
            log_msg = str(message) if message else ""
            if code:
                log_msg = f"[{code}] {log_msg}"

            # Map CQL severity to Python log level
            severity_str = str(severity).lower() if severity else "message"
            if severity_str == "trace":
                cql_logger.debug(log_msg)
            elif severity_str == "warning":
                cql_logger.warning(log_msg)
            elif severity_str == "error":
                cql_logger.error(log_msg)
                raise ELMExecutionError(f"CQL Error {log_msg}".strip())
            else:  # "message" or default
                cql_logger.info(log_msg)

        return source

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _parse_quantity(self, value: str) -> Quantity:
        """Parse a quantity string."""
        parts = value.split()
        if len(parts) == 2:
            return Quantity(value=Decimal(parts[0]), unit=parts[1])
        return Quantity(value=Decimal(value), unit="1")

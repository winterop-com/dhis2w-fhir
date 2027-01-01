"""CQL Evaluator Visitor.

This module implements the ANTLR visitor pattern for CQL evaluation.
It walks the parse tree and evaluates expressions.
"""

# Every visit method here overrides one on the generated ANTLR base class, whose methods carry no
# annotations and therefore read as returning `None`. A checker sees each typed override as widening
# that return type. The rule is switched off for the whole module because the mismatch is inherent to
# the generated base class; every other diagnostic stays on.
# pyright: reportIncompatibleMethodOverride=false

import contextlib
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import cmp_to_key
from typing import TYPE_CHECKING, Any

from ...generated.cql.cqlParser import cqlParser
from ...generated.cql.cqlVisitor import cqlVisitor
from ..distinct import distinct_values
from ..exceptions import CQLError
from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from .context import CQLContext
from .fhir_values import declared_value, point_value, system_value, temporal_from_text
from .functions import get_registry
from .functions.intervals import collapse_intervals
from .library import (
    CodeDefinition,
    CodeSystemDefinition,
    ConceptDefinition,
    CQLLibrary,
    ExpressionDefinition,
    FunctionDefinition,
    IncludeDefinition,
    ParameterDefinition,
    UsingDefinition,
    ValueSetDefinition,
)
from .points import (
    add_duration,
    as_fhir_temporal,
    boundaries_crossed,
    compare_points,
    duration_unit,
    is_temporal,
    predecessor,
    sort_order,
    successor,
    truncated_quotient,
    units_between,
)
from .timing import TimingPhrase, TimingRelation, evaluate_timing, quantity_of_phrase, read_timing_phrase
from .types import CQLCode, CQLConcept, CQLInterval, CQLRatio, CQLTuple, all_of, any_of


def _source_text(ctx: Any) -> str:
    """Return a phrase as it is written, with the spaces between its words."""
    return " ".join(_source_text(child) if child.getChildCount() else child.getText() for child in ctx.getChildren())


def _point_from(interval: CQLInterval[Any]) -> Any:
    """Return the only point an interval holds.

    Raises:
        CQLError: The interval holds more than one, or it is not known what it holds.
    """
    if compare_points(interval.first_point(), interval.last_point()) != 0:
        raise CQLError(f"point from requires a unit interval, one that holds a single point: {interval}")
    return interval.start()


def _node_text(node: Any) -> str:
    """Return the source text of a parse-tree node.

    Every ANTLR node exposes `getText()`, but the generated tree says nothing about the types its
    accessors hand back, so this wrapper is where that contract is written down once.
    """
    text: str = node.getText()
    return text


def _rule_contexts(accessor_result: Any) -> list[Any]:
    """Return the contexts a repeated-sub-rule accessor produced, as a list.

    An ANTLR accessor called without an index returns every matching sub-rule context; the generated
    tree carries no annotation saying so, so this wrapper states it once.
    """
    contexts: list[Any] = accessor_result
    return contexts


# The R4 choice elements a CQL author names without its type. Held as a list rather than derived from a
# prefix rule because a prefix rule cannot tell `Observation.value[x]` from `QuestionnaireResponse.linkId`
# or `Observation.referenceRange`, and answering one of those for a choice would be worse than answering
# nothing. A choice element this list has not heard of is reachable under its concrete name.
_CHOICE_ELEMENT_NAMES: frozenset[str] = frozenset(
    {
        "abatement",
        "asNeeded",
        "born",
        "collected",
        "deceased",
        "effective",
        "medication",
        "multipleBirth",
        "occurrence",
        "onset",
        "performed",
        "scheduled",
        "serviced",
        "timing",
        "value",
    }
)


def _member_of(resource: dict[str, Any], name: str) -> Any:
    """Read a member of a FHIR resource dict, resolving a choice element to the type it was written as.

    FHIR writes a choice element under its concrete type - `Observation.effective[x]` reaches the wire as
    `effectiveDateTime` or `effectivePeriod` - and a CQL author names the choice, not the type. When the
    plain name holds nothing, the one key that continues it with a capitalised type name answers instead.
    """
    value = resource.get(name)
    if value is not None:
        return value
    if name not in _CHOICE_ELEMENT_NAMES:
        return None
    for key, choice_value in resource.items():
        if key.startswith(name) and len(key) > len(name) and key[len(name)].isupper():
            return choice_value
    return None


def _temporal_shape_of(value: Any) -> Any:
    """Return the temporal value a comparison should read its partner as, or None when there is none.

    An interval answers with whichever endpoint carries a temporal value, so `during Interval[@2020-01-01,
    @2025-01-01]` reads its point the same way `< @2020-01-01` reads its right-hand side.
    """
    candidates = (value.low, value.high) if isinstance(value, CQLInterval) else (value,)
    return next((candidate for candidate in candidates if is_temporal(candidate)), None)


def _read_as_temporal(text: str, alongside: Any) -> FHIRDate | FHIRDateTime | FHIRTime | None:
    """Read a FHIR date, dateTime, or time string as the temporal kind the value beside it is.

    Returns None when the string is not shaped like one of the three, which is what tells the caller to
    refuse the comparison instead of guessing at it.
    """
    if isinstance(alongside, FHIRTime):
        return FHIRTime.parse(text)
    if "T" in text or ":" in text:
        return FHIRDateTime.parse(text)
    if isinstance(alongside, FHIRDateTime):
        return FHIRDateTime.parse(text)
    return FHIRDate.parse(text)


def _temporal_refusal(text: str, alongside: Any, operator_text: str) -> str:
    """Spell why a string could not stand opposite a temporal value in a comparison."""
    return (
        f"Cannot compare the string {text!r} to a {type(alongside).__name__} with '{operator_text}': "
        "it is not a date, dateTime, or time"
    )


def _coerce_temporal_operands(left: Any, right: Any, operator_text: str, refuse: bool = True) -> tuple[Any, Any]:
    """Read a date-shaped string operand as its temporal value when the operand it meets is temporal.

    This is CQL's implicit conversion posture applied at the comparison sites rather than as a blanket
    string-to-date guess. A FHIR `date`, `dateTime`, or `instant` element arrives from the wire as a JSON
    string, so `P.birthDate < @1980-01-01` and `O.effective during Interval[...]` put a string on one side
    of a temporal comparison; the string is read as the same temporal kind as the other side, exactly as
    an explicit `ToDate` would read it.

    A FHIR element - a Period, a Quantity, a CodeableConcept - is read as the CQL value it stands for, and two
    strings that both state a full date are read as dates.

    What is coerced: a string that parses as a FHIR date, dateTime, or time, and only when the operand
    facing it is a temporal point or an interval of temporal points. Other strings are left alone, a string
    facing a number is left alone, and a string facing a temporal that does not parse as one - `P.id <
    @1980-01-01` - refuses with a CQLError naming the string, because answering false there would report
    an ordering the data never stated.

    Args:
        left: Left operand.
        right: Right operand.
        operator_text: The operator as written, for the refusal message.
        refuse: Raise on a non-temporal string facing a temporal; when False, hand the operands back
            unchanged so an operator with its own defined answer for a type mismatch keeps it.
    """
    left, right = system_value(left), system_value(right)
    if isinstance(left, str) and isinstance(right, str):
        read = temporal_from_text(left), temporal_from_text(right)
        full = min(len(left), len(right)) >= len("2020-01-01") and None not in read
        return read if full else (left, right)
    left_shape = _temporal_shape_of(right) if isinstance(left, str) else None
    right_shape = _temporal_shape_of(left) if isinstance(right, str) else None

    if left_shape is not None:
        read = _read_as_temporal(left, left_shape)
        if read is None:
            if refuse:
                raise CQLError(_temporal_refusal(left, left_shape, operator_text))
            return left, right
        left = read

    if right_shape is not None:
        read = _read_as_temporal(right, right_shape)
        if read is None:
            if refuse:
                raise CQLError(_temporal_refusal(right, right_shape, operator_text))
            return left, right
        right = read

    return left, right


#: The types whose values a document holds as text, by name.
_TEMPORAL_TYPES: dict[str, type | tuple[type, ...]] = {
    "date": FHIRDate,
    "datetime": FHIRDateTime,
    "instant": FHIRDateTime,
    "time": FHIRTime,
}

#: The types `is` can tell a value of from a value of another.
_NAMED_TYPES: frozenset[str] = frozenset(
    {"integer", "decimal", "string", "boolean", "quantity", "code", "concept", "ratio", "any", "period", "coding"}
    | {"codeableconcept", *_TEMPORAL_TYPES}
)


class CQLEvaluatorVisitor(cqlVisitor):
    """Visitor that evaluates CQL expressions.

    This visitor implements the evaluation logic for CQL by walking
    the ANTLR parse tree and computing values.
    """

    def __init__(self, context: CQLContext | None = None):
        """Initialize the visitor.

        Args:
            context: CQL evaluation context
        """
        self.context = context or CQLContext()
        self._library: CQLLibrary | None = None
        self._in_negation: bool = False  # Flag for handling -2147483648
        self._cached_now: datetime | None = None  # Cached Now() value for consistency

    def _get_now(self) -> datetime:
        """Get the current datetime, caching for consistency within evaluation.

        CQL requires that Now() returns the same value throughout a single
        evaluation context. This ensures expressions like 'Now() = Now()'
        return true.
        """
        if self._cached_now is not None:
            return self._cached_now
        if self.context.now is not None:
            self._cached_now = self.context.now
        else:
            self._cached_now = datetime.now()
        return self._cached_now

    @property
    def library(self) -> CQLLibrary | None:
        """Get the current library."""
        return self._library

    if TYPE_CHECKING:
        # The generated ANTLR base class carries no annotations, so a checker infers
        # `visit` as returning `None`. Declare its real signature for type-checking
        # only; at runtime the inherited implementation is used unchanged.
        def visit(self, tree: Any) -> Any:
            """Visit a parse tree node and return the evaluated value."""
            ...

    def evaluate(self, tree: Any) -> Any:
        """Evaluate a parse tree and return the result."""
        result: Any = self.visit(tree)
        return result

    # =========================================================================
    # Library Structure
    # =========================================================================

    def visitLibrary(self, ctx: cqlParser.LibraryContext) -> CQLLibrary:
        """Visit a library and build CQLLibrary structure."""
        # Get library definition
        lib_def = ctx.libraryDefinition()
        if lib_def:
            name, version = self.visit(lib_def)
        else:
            name, version = "Anonymous", None

        self._library = CQLLibrary(name=name, version=version)

        # Process all definitions in the library
        for child in ctx.children or []:
            if isinstance(child, cqlParser.LibraryDefinitionContext):
                continue  # Already processed
            result = self.visit(child)
            if result is not None:
                self._process_library_element(result)

        return self._library

    def _process_library_element(self, element: Any) -> None:
        """Process a library element and add it to the library."""
        if self._library is None:
            return

        if isinstance(element, UsingDefinition):
            self._library.using.append(element)
        elif isinstance(element, IncludeDefinition):
            self._library.includes.append(element)
        elif isinstance(element, CodeSystemDefinition):
            self._library.codesystems[element.name] = element
        elif isinstance(element, ValueSetDefinition):
            self._library.valuesets[element.name] = element
        elif isinstance(element, CodeDefinition):
            self._library.codes[element.name] = element
        elif isinstance(element, ConceptDefinition):
            self._library.concepts[element.name] = element
        elif isinstance(element, ParameterDefinition):
            self._library.parameters[element.name] = element
        elif isinstance(element, ExpressionDefinition):
            self._library.definitions[element.name] = element
        elif isinstance(element, FunctionDefinition):
            self._library.add_function(element)
        elif isinstance(element, str) and element.startswith("context:"):
            # Context definition
            ctx_name = element[8:]
            if ctx_name not in self._library.contexts:
                self._library.contexts.append(ctx_name)
            self._library.current_context = ctx_name

    def visitLibraryDefinition(self, ctx: cqlParser.LibraryDefinitionContext) -> tuple[str, str | None]:
        """Visit library definition and extract name and version."""
        name_ctx = ctx.qualifiedIdentifier()
        name = self._get_identifier_text(name_ctx)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = self._unquote_string(version_ctx.getText())

        return name, version

    def visitUsingDefinition(self, ctx: cqlParser.UsingDefinitionContext) -> UsingDefinition:
        """Visit using definition."""
        # UsingDefinition uses qualifiedIdentifier for the model name
        model_id = ctx.qualifiedIdentifier()
        model = self._get_identifier_text(model_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = self._unquote_string(version_ctx.getText())

        return UsingDefinition(model=model, version=version)

    def visitIncludeDefinition(self, ctx: cqlParser.IncludeDefinitionContext) -> IncludeDefinition:
        """Visit include definition."""
        lib_id = ctx.qualifiedIdentifier()
        library = self._get_identifier_text(lib_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = self._unquote_string(version_ctx.getText())

        alias = None
        local_id = ctx.localIdentifier()
        if local_id:
            alias = self._get_identifier_text(local_id)

        return IncludeDefinition(library=library, version=version, alias=alias)

    def visitParameterDefinition(self, ctx: cqlParser.ParameterDefinitionContext) -> ParameterDefinition:
        """Visit parameter definition."""
        name = self._get_identifier_text(ctx.identifier())

        type_spec = None
        type_ctx = ctx.typeSpecifier()
        if type_ctx:
            type_spec = type_ctx.getText()

        default_value = None
        expr = ctx.expression()
        if expr:
            default_value = self.visit(expr)

        return ParameterDefinition(name=name, type_specifier=type_spec, default_value=default_value)

    def visitCodesystemDefinition(self, ctx: cqlParser.CodesystemDefinitionContext) -> CodeSystemDefinition:
        """Visit codesystem definition."""
        name = self._get_identifier_text(ctx.identifier())
        cs_id = self._unquote_string(_node_text(ctx.codesystemId()))

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = self._unquote_string(version_ctx.getText())

        return CodeSystemDefinition(name=name, id=cs_id, version=version)

    def visitValuesetDefinition(self, ctx: cqlParser.ValuesetDefinitionContext) -> ValueSetDefinition:
        """Visit valueset definition."""
        name = self._get_identifier_text(ctx.identifier())
        vs_id = self._unquote_string(_node_text(ctx.valuesetId()))

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = self._unquote_string(version_ctx.getText())

        codesystems: list[str] = []
        cs_ctx = ctx.codesystems()
        if cs_ctx:
            for cs_id in _rule_contexts(cs_ctx.codesystemIdentifier()):
                codesystems.append(self._get_identifier_text(cs_id))

        return ValueSetDefinition(name=name, id=vs_id, version=version, codesystems=codesystems)

    def visitCodeDefinition(self, ctx: cqlParser.CodeDefinitionContext) -> CodeDefinition:
        """Visit code definition."""
        name = self._get_identifier_text(ctx.identifier())
        code = self._unquote_string(_node_text(ctx.codeId()))
        codesystem = self._get_identifier_text(ctx.codesystemIdentifier())

        display = None
        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            display = self._unquote_string(_node_text(display_ctx.STRING()))

        return CodeDefinition(name=name, code=code, codesystem=codesystem, display=display)

    def visitConceptDefinition(self, ctx: cqlParser.ConceptDefinitionContext) -> ConceptDefinition:
        """Visit concept definition."""
        name = self._get_identifier_text(ctx.identifier())

        codes = []
        for code_id in _rule_contexts(ctx.codeIdentifier()):
            codes.append(self._get_identifier_text(code_id))

        display = None
        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            display = self._unquote_string(_node_text(display_ctx.STRING()))

        return ConceptDefinition(name=name, codes=codes, display=display)

    def visitContextDefinition(self, ctx: cqlParser.ContextDefinitionContext) -> str:
        """Visit context definition."""
        context_name = self._get_identifier_text(ctx.identifier())
        return f"context:{context_name}"

    def visitExpressionDefinition(self, ctx: cqlParser.ExpressionDefinitionContext) -> ExpressionDefinition:
        """Visit expression definition (define statement)."""
        name = self._get_identifier_text(ctx.identifier())

        access_modifier = None
        access_ctx = ctx.accessModifier()
        if access_ctx:
            access_modifier = access_ctx.getText()

        # Store the expression tree for later evaluation
        expr = ctx.expression()

        return ExpressionDefinition(
            name=name,
            access_modifier=access_modifier,
            expression_tree=expr,
            context=self._library.current_context if self._library else None,
        )

    def visitFunctionDefinition(self, ctx: cqlParser.FunctionDefinitionContext) -> FunctionDefinition:
        """Visit function definition."""
        name = self._get_identifier_text(ctx.identifierOrFunctionIdentifier())

        parameters = []
        for operand in _rule_contexts(ctx.operandDefinition()):
            param_name = self._get_identifier_text(operand.referentialIdentifier())
            param_type = operand.typeSpecifier().getText() if operand.typeSpecifier() else "Any"
            parameters.append((param_name, param_type))

        return_type = None
        return_ctx = ctx.typeSpecifier()
        if return_ctx:
            return_type = return_ctx.getText()

        fluent = ctx.fluentModifier() is not None
        external = ctx.functionBody() is None or "external" in ctx.getText()

        body = ctx.functionBody()
        body_tree = body.expression() if body else None

        return FunctionDefinition(
            name=name,
            parameters=parameters,
            return_type=return_type,
            body_tree=body_tree,
            fluent=fluent,
            external=external,
        )

    # =========================================================================
    # Literals
    # =========================================================================

    def visitLiteralTerm(self, ctx: cqlParser.LiteralTermContext) -> Any:
        """Visit a literal term."""
        return self.visit(ctx.literal())

    def visitBooleanLiteral(self, ctx: cqlParser.BooleanLiteralContext) -> bool:
        """Visit a boolean literal."""
        text: str = ctx.getText()
        return text.lower() == "true"

    def visitNullLiteral(self, ctx: cqlParser.NullLiteralContext) -> None:
        """Visit a null literal."""
        return None

    def visitStringLiteral(self, ctx: cqlParser.StringLiteralContext) -> str:
        """Visit a string literal."""
        return self._unquote_string(ctx.getText())

    def visitSimpleStringLiteral(self, ctx: cqlParser.SimpleStringLiteralContext) -> str:
        """Visit a simple string literal (used in starting clause)."""
        return self._unquote_string(ctx.getText())

    def visitSimpleNumberLiteral(self, ctx: cqlParser.SimpleNumberLiteralContext) -> int | Decimal:
        """Visit a simple number literal (used in starting clause)."""
        text = ctx.getText()
        if "." in text:
            dec_value = Decimal(text)
            # CQL decimal range: -(10^28-1) to (10^28-1), 10^28 is out of range
            max_decimal = Decimal("1" + "0" * 28)
            if dec_value >= max_decimal or dec_value <= -max_decimal:
                raise CQLError(f"Decimal value {dec_value} out of range")
            # CQL decimals have max 8 decimal places precision
            decimal_part = text.split(".")[1]
            if len(decimal_part) > 8:
                raise CQLError(f"Decimal value {dec_value} exceeds maximum precision of 8 decimal places")
            return dec_value
        int_value = int(text)
        # CQL integer range: -2^31 to 2^31-1 (-2147483648 to 2147483647)
        # Allow 2147483648 only if we're inside a negation (for -2147483648)
        max_allowed = 2147483648 if self._in_negation else 2147483647
        if int_value > max_allowed or int_value < -2147483648:
            raise CQLError(f"Integer value {int_value} out of range (-2147483648 to 2147483647)")
        return int_value

    def visitNumberLiteral(self, ctx: cqlParser.NumberLiteralContext) -> int | Decimal:
        """Visit a number literal."""
        text = ctx.getText()
        if "." in text:
            dec_value = Decimal(text)
            # CQL decimal range: -(10^28-1) to (10^28-1), 10^28 is out of range
            max_decimal = Decimal("1" + "0" * 28)
            if dec_value >= max_decimal or dec_value <= -max_decimal:
                raise CQLError(f"Decimal value {dec_value} out of range")
            # CQL decimals have max 8 decimal places precision
            decimal_part = text.split(".")[1]
            if len(decimal_part) > 8:
                raise CQLError(f"Decimal value {dec_value} exceeds maximum precision of 8 decimal places")
            return dec_value
        int_value = int(text)
        # CQL integer range: -2^31 to 2^31-1 (-2147483648 to 2147483647)
        # Allow 2147483648 only if we're inside a negation (for -2147483648)
        max_allowed = 2147483648 if self._in_negation else 2147483647
        if int_value > max_allowed or int_value < -2147483648:
            raise CQLError(f"Integer value {int_value} out of range (-2147483648 to 2147483647)")
        return int_value

    def visitLongNumberLiteral(self, ctx: cqlParser.LongNumberLiteralContext) -> int:
        """Visit a long number literal."""
        text = ctx.getText()
        # Remove 'L' suffix if present
        if text.endswith("L"):
            text = text[:-1]
        return int(text)

    def visitDateTimeLiteral(self, ctx: cqlParser.DateTimeLiteralContext) -> FHIRDateTime | None:
        """Visit a datetime literal (@YYYY-MM-DDThh:mm:ss)."""
        text = ctx.getText()
        return FHIRDateTime.parse(text)

    def visitDateLiteral(self, ctx: cqlParser.DateLiteralContext) -> FHIRDate | None:
        """Visit a date literal (@YYYY-MM-DD)."""
        text = ctx.getText()
        # Remove @ prefix
        if text.startswith("@"):
            text = text[1:]
        return FHIRDate.parse(text)

    def visitTimeLiteral(self, ctx: cqlParser.TimeLiteralContext) -> FHIRTime | None:
        """Visit a time literal (@Thh:mm:ss)."""
        text = ctx.getText()
        # Remove @T prefix
        if text.startswith("@T"):
            text = text[2:]
        elif text.startswith("@"):
            text = text[1:]
        return FHIRTime.parse(text)

    def visitQuantityLiteral(self, ctx: cqlParser.QuantityLiteralContext) -> Quantity:
        """Visit a quantity literal (e.g., 10 'mg')."""
        quantity_ctx = ctx.quantity()
        if quantity_ctx is None:
            raise CQLError("the grammar gives every quantity literal a quantity")
        return self.visitQuantity(quantity_ctx)

    def visitQuantity(self, ctx: cqlParser.QuantityContext) -> Quantity:
        """Visit a quantity value."""
        number_text = _node_text(ctx.NUMBER())
        value = Decimal(number_text) if "." in number_text else Decimal(int(number_text))

        unit = "1"  # Default unit
        unit_ctx = ctx.unit()
        if unit_ctx:
            unit = self._unquote_string(unit_ctx.getText())

        return Quantity(value=value, unit=unit)

    def visitRatioLiteral(self, ctx: cqlParser.RatioLiteralContext) -> CQLRatio:
        """Visit a ratio literal (e.g., 1:10)."""
        ratio_ctx = ctx.ratio()
        if ratio_ctx is None:
            raise CQLError("the grammar gives every ratio literal a ratio")
        return self.visitRatio(ratio_ctx)

    def visitRatio(self, ctx: cqlParser.RatioContext) -> CQLRatio:
        """Visit a ratio value."""
        quantities = _rule_contexts(ctx.quantity())
        numerator = self.visitQuantity(quantities[0])
        denominator = self.visitQuantity(quantities[1])
        return CQLRatio(numerator=numerator, denominator=denominator)

    # =========================================================================
    # Selectors (Constructors)
    # =========================================================================

    def visitIntervalSelectorTerm(self, ctx: cqlParser.IntervalSelectorTermContext) -> CQLInterval[Any] | None:
        """Visit interval selector term."""
        interval: CQLInterval[Any] | None = self.visit(ctx.intervalSelector())
        return interval

    def visitIntervalSelector(self, ctx: cqlParser.IntervalSelectorContext) -> CQLInterval[Any] | None:
        """Visit interval selector (Interval[low, high])."""
        # Determine if bounds are open or closed
        text = ctx.getText()
        low_closed = text.startswith("Interval[")
        high_closed = text.endswith("]")

        # Get the expressions
        expressions = _rule_contexts(ctx.expression())
        low = self.visit(expressions[0]) if len(expressions) > 0 else None
        high = self.visit(expressions[1]) if len(expressions) > 1 else None

        low, high = point_value(low), point_value(high)

        # In CQL, Interval[null, null] evaluates to null
        if low is None and high is None:
            return None

        # Validate interval: ending boundary must be >= starting boundary
        if low is not None and high is not None:
            low, high = _coerce_temporal_operands(low, high, "Interval")

        interval: CQLInterval[Any] = CQLInterval(low=low, high=high, low_closed=low_closed, high_closed=high_closed)
        compared = compare_points(interval.first_point(), interval.last_point())
        if compared is not None and compared > 0:
            raise CQLError(
                f"Invalid Interval - the ending boundary must be greater than or equal to the starting boundary: "
                f"{interval}"
            )
        return interval

    def visitListSelectorTerm(self, ctx: cqlParser.ListSelectorTermContext) -> list[Any]:
        """Visit list selector term."""
        items: list[Any] = self.visit(ctx.listSelector())
        return items

    def visitListSelector(self, ctx: cqlParser.ListSelectorContext) -> list[Any]:
        """Visit list selector ({ item1, item2, ... })."""
        result = []
        for expr in _rule_contexts(ctx.expression()):
            result.append(self.visit(expr))
        return result

    def visitTupleSelectorTerm(self, ctx: cqlParser.TupleSelectorTermContext) -> CQLTuple:
        """Visit tuple selector term."""
        tuple_value: CQLTuple = self.visit(ctx.tupleSelector())
        return tuple_value

    def visitTupleSelector(self, ctx: cqlParser.TupleSelectorContext) -> CQLTuple:
        """Visit tuple selector (Tuple { element1: value1, ... })."""
        elements: dict[str, Any] = {}
        for element in _rule_contexts(ctx.tupleElementSelector()):
            name = self._get_identifier_text(element.referentialIdentifier())
            value = self.visit(element.expression())
            elements[name] = value
        return CQLTuple(elements=elements)

    def visitInstanceSelectorTerm(self, ctx: cqlParser.InstanceSelectorTermContext) -> Any:
        """Visit instance selector term."""
        return self.visit(ctx.instanceSelector())

    def visitInstanceSelector(self, ctx: cqlParser.InstanceSelectorContext) -> Any:
        """Visit instance selector (TypeName { field1: value1, ... }).

        Creates a dictionary representing a FHIR resource or other typed instance, and CQL's own value for a
        type of its own.
        The type name is stored in 'resourceType' for FHIR resources.
        """
        # Get the type name
        type_spec = ctx.namedTypeSpecifier()
        type_name = type_spec.getText() if type_spec else "Unknown"

        # Build the instance as a dictionary
        instance: dict[str, Any] = {"resourceType": type_name}

        # Process element selectors (if any)
        elements = _rule_contexts(ctx.instanceElementSelector())
        if elements:
            for element in elements:
                name = self._get_identifier_text(element.referentialIdentifier())
                value = self.visit(element.expression())
                instance[name] = value

        # `Quantity`, `Code` and `Concept` without a model name are CQL's own types
        system_type = type_name.removeprefix("System.").strip('"')
        if system_type == "Quantity":
            return system_value(instance) if instance.get("value") is not None else None
        if system_type == "Code":
            return system_value(instance) if instance.get("code") is not None else None
        if system_type == "Concept":
            codes = [system_value(code) for code in instance.get("codes") or [] if code is not None]
            return CQLConcept(codes=tuple(codes), display=instance.get("display"))
        return instance

    def visitCodeSelectorTerm(self, ctx: cqlParser.CodeSelectorTermContext) -> CQLCode:
        """Visit code selector term."""
        code_value: CQLCode = self.visit(ctx.codeSelector())
        return code_value

    def visitCodeSelector(self, ctx: cqlParser.CodeSelectorContext) -> CQLCode:
        """Visit code selector (Code 'code' from "system")."""
        code = self._unquote_string(_node_text(ctx.STRING()))
        system_ctx = ctx.codesystemIdentifier()

        # Resolve codesystem
        if self._library and system_ctx:
            cs_name = self._get_identifier_text(system_ctx)
            cs_def = self._library.codesystems.get(cs_name)
            system = cs_def.id if cs_def else cs_name
        else:
            system = ""

        display = None
        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            display = self._unquote_string(_node_text(display_ctx.STRING()))

        return CQLCode(code=code, system=system, display=display)

    def visitConceptSelectorTerm(self, ctx: cqlParser.ConceptSelectorTermContext) -> CQLConcept:
        """Visit concept selector term."""
        concept: CQLConcept = self.visit(ctx.conceptSelector())
        return concept

    def visitConceptSelector(self, ctx: cqlParser.ConceptSelectorContext) -> CQLConcept:
        """Visit concept selector (Concept { code1, code2 })."""
        codes = []
        for code_selector in _rule_contexts(ctx.codeSelector()):
            codes.append(self.visit(code_selector))

        display = None
        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            display = self._unquote_string(_node_text(display_ctx.STRING()))

        return CQLConcept(codes=tuple(codes), display=display)

    # =========================================================================
    # Expression Terms
    # =========================================================================

    def visitTermExpression(self, ctx: cqlParser.TermExpressionContext) -> Any:
        """Visit a term expression."""
        return self.visit(ctx.expressionTerm())

    def visitTermExpressionTerm(self, ctx: cqlParser.TermExpressionTermContext) -> Any:
        """Visit a term expression term."""
        return self.visit(ctx.term())

    def visitParenthesizedTerm(self, ctx: cqlParser.ParenthesizedTermContext) -> Any:
        """Visit a parenthesized term."""
        return self.visit(ctx.expression())

    def visitExternalConstantTerm(self, ctx: cqlParser.ExternalConstantTermContext) -> Any:
        """Visit external constant (%name)."""
        return self.visit(ctx.externalConstant())

    def visitExternalConstant(self, ctx: cqlParser.ExternalConstantContext) -> Any:
        """Visit external constant."""
        name = ctx.getText()[1:]  # Remove % prefix
        return self.context.get_constant(name)

    # =========================================================================
    # Arithmetic Operations
    # =========================================================================

    def visitAdditionExpressionTerm(self, ctx: cqlParser.AdditionExpressionTermContext) -> Any:
        """Visit addition/subtraction expression."""
        left = self.visit(ctx.expressionTerm(0))
        right = self.visit(ctx.expressionTerm(1))
        op = _node_text(ctx.getChild(1))

        # String concatenation handles null specially
        if op == "&":
            # In CQL, null is treated as empty string in string concatenation
            left_str = str(left) if left is not None else ""
            right_str = str(right) if right is not None else ""
            return left_str + right_str

        if left is None or right is None:
            return None

        if op == "+":
            return self._add(left, right)
        elif op == "-":
            return self._subtract(left, right)

        return None

    def visitMultiplicationExpressionTerm(self, ctx: cqlParser.MultiplicationExpressionTermContext) -> Any:
        """Visit multiplication/division expression."""
        left = self.visit(ctx.expressionTerm(0))
        right = self.visit(ctx.expressionTerm(1))
        op = _node_text(ctx.getChild(1))

        if left is None or right is None:
            return None

        if op == "*":
            return self._multiply(left, right)
        elif op == "/":
            return self._divide(left, right)
        elif op == "div":
            return self._truncated_divide(left, right)
        elif op == "mod":
            return self._modulo(left, right)

        return None

    def visitPowerExpressionTerm(self, ctx: cqlParser.PowerExpressionTermContext) -> Any:
        """Visit power expression (x ^ y)."""
        base = self.visit(ctx.expressionTerm(0))
        exponent = self.visit(ctx.expressionTerm(1))

        if base is None or exponent is None:
            return None

        return Decimal(base) ** Decimal(exponent)

    def visitPolarityExpressionTerm(self, ctx: cqlParser.PolarityExpressionTermContext) -> Any:
        """Visit polarity expression (+x or -x)."""
        op = _node_text(ctx.getChild(0))

        # Set negation flag before visiting child (allows 2147483648 for -2147483648 case)
        old_in_negation = self._in_negation
        if op == "-":
            self._in_negation = True
        try:
            value = system_value(self.visit(ctx.expressionTerm()))
        finally:
            self._in_negation = old_in_negation

        if value is None:
            return None

        if op == "-":
            if isinstance(value, Quantity):
                return Quantity(value=value.value.copy_negate(), unit=value.unit)
            if isinstance(value, Decimal):
                return value.copy_negate()
            return -value
        return value

    # =========================================================================
    # Boolean Operations
    # =========================================================================

    def visitAndExpression(self, ctx: cqlParser.AndExpressionContext) -> bool | None:
        """Visit AND expression with three-valued logic."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        return self._three_valued_and(left, right)

    def visitOrExpression(self, ctx: cqlParser.OrExpressionContext) -> bool | None:
        """Visit OR/XOR expression with three-valued logic."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1)).lower()

        if op == "or":
            return self._three_valued_or(left, right)
        elif op == "xor":
            return self._three_valued_xor(left, right)

        return None

    def visitNotExpression(self, ctx: cqlParser.NotExpressionContext) -> bool | None:
        """Visit NOT expression."""
        value = self.visit(ctx.expression())
        if value is None:
            return None
        return not value

    def visitImpliesExpression(self, ctx: cqlParser.ImpliesExpressionContext) -> bool | None:
        """Visit IMPLIES expression."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        return self._three_valued_implies(left, right)

    def visitBooleanExpression(self, ctx: cqlParser.BooleanExpressionContext) -> bool | None:
        """Visit boolean IS/IS NOT expression."""
        value = self.visit(ctx.expression())
        text = ctx.getText().lower()

        # Check IS NOT patterns first (longer match)
        if "isnotnull" in text:
            return value is not None
        elif "isnull" in text:
            return value is None
        elif "isnottrue" in text:
            return value is not True
        elif "istrue" in text:
            return value is True
        elif "isnotfalse" in text:
            return value is not False
        elif "isfalse" in text:
            return value is False

        return None

    # =========================================================================
    # Comparison Operations
    # =========================================================================

    def visitEqualityExpression(self, ctx: cqlParser.EqualityExpressionContext) -> bool | None:
        """Visit equality expression (=, ~, !=, !~)."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1))

        # Two elements of a document compare as they are written; one opposite a CQL value is read as one
        if not (isinstance(left, dict) and isinstance(right, dict)):
            left, right = self._alike(left, right)

        # Equivalent operator (~) handles nulls specially
        if op == "~":
            # Use _equivalent which handles null ~ null = true in lists
            return self._equivalent(left, right)
        elif op == "!~":
            # Not equivalent
            return not self._equivalent(left, right)

        # Equality operator (=) propagates nulls
        if left is None or right is None:
            return None

        # Equality already answers false for a type mismatch, so a string that is not a temporal keeps
        # that answer rather than becoming a refusal; only a date-shaped string is read as a temporal.
        if not isinstance(left, dict) and not isinstance(right, dict):
            left, right = _coerce_temporal_operands(left, right, op, refuse=False)

        if op == "=":
            return self._equals(left, right)
        elif op == "!=":
            result = self._equals(left, right)
            return not result if result is not None else None

        return None

    @staticmethod
    def _alike(left: Any, right: Any) -> tuple[Any, Any]:
        """Read a FHIR element as a CQL value where the other operand is one, a Code as a Concept beside one."""
        kinds = (Quantity, CQLInterval, CQLCode, CQLConcept)
        if isinstance(left, kinds):
            right = system_value(right)
        elif isinstance(right, kinds):
            left = system_value(left)
        if isinstance(left, CQLConcept) and isinstance(right, CQLCode):
            right = CQLConcept(codes=(right,))
        elif isinstance(right, CQLConcept) and isinstance(left, CQLCode):
            left = CQLConcept(codes=(left,))
        return left, right

    def visitInequalityExpression(self, ctx: cqlParser.InequalityExpressionContext) -> bool | None:
        """Visit inequality expression (<, <=, >, >=)."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1))

        if left is None or right is None:
            return None

        left, right = _coerce_temporal_operands(left, right, op)

        # Handle interval comparisons with scalars (uncertainty intervals)
        # E.g., Interval[7, 18] > 5 -> True (all values > 5)
        if isinstance(left, CQLInterval) and not isinstance(right, CQLInterval):
            return self._compare_interval_to_scalar(left, right, op)
        if isinstance(right, CQLInterval) and not isinstance(left, CQLInterval):
            # Flip the comparison: x > Interval is Interval < x
            flip_map: dict[str, str] = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}
            flipped_op: str = flip_map.get(op) or op
            return self._compare_interval_to_scalar(right, left, flipped_op)

        compared = compare_points(left, right, decimal_seconds=True)
        if compared is None:
            return None
        return {"<": compared < 0, "<=": compared <= 0, ">": compared > 0, ">=": compared >= 0}[op]

    @staticmethod
    def _compare_interval_to_scalar(interval: CQLInterval[Any], scalar: Any, op: str) -> bool | None:
        """Compare a value known only to be in an interval with one that is known.

        True where every value of the interval satisfies the comparison, False where none does, and null where
        it depends on which one it is. A bound that is not stated limits nothing.
        """
        low = None if interval.low is None else compare_points(interval.low, scalar, decimal_seconds=True)
        high = None if interval.high is None else compare_points(interval.high, scalar, decimal_seconds=True)
        above = low is not None and (low > 0 or (low == 0 and not interval.low_closed))
        below = high is not None and (high < 0 or (high == 0 and not interval.high_closed))
        at_least, at_most = low is not None and low >= 0, high is not None and high <= 0
        holds, fails = {
            ">": (above, at_most),
            ">=": (at_least, below),
            "<": (below, at_least),
            "<=": (at_most, above),
        }[op]
        return True if holds else False if fails else None

    def visitIfThenElseExpressionTerm(self, ctx: cqlParser.IfThenElseExpressionTermContext) -> Any:
        """Visit if-then-else expression."""
        condition = self.visit(ctx.expression(0))

        if condition is True:
            return self.visit(ctx.expression(1))
        else:
            return self.visit(ctx.expression(2))

    def visitCaseExpressionTerm(self, ctx: cqlParser.CaseExpressionTermContext) -> Any:
        """Visit case expression."""
        # Get all expressions in the case statement
        # For simple case: expression(0) is comparand, expression(1) is else
        # For searched case: expression(0) is else (no comparand)
        expressions = ctx.expression()
        if not isinstance(expressions, list):
            expressions = [expressions] if expressions else []

        # Determine if this is a simple case (with comparand) or searched case
        comparand = None
        else_index = 0

        # Check for comparand by looking at the structure
        # Simple case has comparand before 'when', searched case starts with 'when'
        case_items = _rule_contexts(ctx.caseExpressionItem())
        if case_items and len(expressions) > 0:
            # If there are 2 expressions, first is comparand, second is else
            # If there is 1 expression, it's the else clause
            if len(expressions) >= 2:
                comparand = self.visit(expressions[0])
                else_index = 1
            elif len(expressions) == 1:
                # This is the else expression for a searched case
                else_index = 0

        for item in case_items:
            when_expr = item.expression(0)
            then_expr = item.expression(1)

            when_value = self.visit(when_expr)

            if comparand is not None:
                # Simple case: compare with comparand
                if self._equals(comparand, when_value):
                    return self.visit(then_expr)
            else:
                # Searched case: when_value should be boolean
                if when_value is True:
                    return self.visit(then_expr)

        # Return else clause if present
        if expressions and else_index < len(expressions):
            return self.visit(expressions[else_index])

        return None

    # =========================================================================
    # Invocations
    # =========================================================================

    def visitInvocationTerm(self, ctx: cqlParser.InvocationTermContext) -> Any:
        """Visit an invocation term."""
        return self.visit(ctx.invocation())

    def visitMemberInvocation(self, ctx: cqlParser.MemberInvocationContext) -> Any:
        """Visit member invocation (identifier access)."""
        return self._resolve_name(self._get_identifier_text(ctx.referentialIdentifier()))

    def _resolve_name(self, name: str) -> Any:
        """What one bare name refers to: the context resource, an alias, a parameter, a definition, or a library."""
        # Check if it's the current context type (e.g., "Patient" in Patient context)
        if self._library and name == self._library.current_context:
            return self.context.resource

        # Check if it's a query alias
        if self.context.has_alias(name):
            return self.context.get_alias(name)

        # Check if it's a parameter
        if self.context.has_parameter(name):
            return self.context.get_parameter(name)

        # Check if it's a definition
        if self._library and name in self._library.definitions:
            return self._evaluate_definition(name)

        # Check if it's a code reference
        if self._library and name in self._library.codes:
            return self._library.resolve_code(name)

        # Check if it's a concept reference
        if self._library and name in self._library.concepts:
            return self._library.resolve_concept(name)

        # Check if it's an included library alias
        included_lib = self.context.resolve_library(name)
        if included_lib:
            return included_lib

        return None

    def visitFunctionInvocation(self, ctx: cqlParser.FunctionInvocationContext) -> Any:
        """Visit function invocation."""
        func_ctx = ctx.function()
        if func_ctx is None:
            raise CQLError("the grammar gives every function invocation a function")
        name = self._get_identifier_text(func_ctx.referentialIdentifier())

        # Evaluate arguments
        args = []
        param_list = func_ctx.paramList()
        if param_list:
            for expr in _rule_contexts(param_list.expression()):
                args.append(self.visit(expr))

        return self._call_function(name, args)

    def visitInvocationExpressionTerm(self, ctx: cqlParser.InvocationExpressionTermContext) -> Any:
        """Visit invocation expression (method chaining)."""
        target = self.visit(ctx.expressionTerm())
        invocation = ctx.qualifiedInvocation()

        if isinstance(invocation, cqlParser.QualifiedMemberInvocationContext):
            # Property access on target
            return self._member_access(target, self._get_identifier_text(invocation.referentialIdentifier()))
        elif isinstance(invocation, cqlParser.QualifiedFunctionInvocationContext):
            # Method call on target
            func_ctx = invocation.qualifiedFunction()
            if func_ctx is None:
                raise CQLError("the grammar gives every qualified function invocation a function")
            name = self._get_identifier_text(func_ctx.identifierOrFunctionIdentifier())

            # Handle included library function calls
            if isinstance(target, CQLLibrary):
                args = []
                param_list = func_ctx.paramList()
                if param_list:
                    for expr in _rule_contexts(param_list.expression()):
                        args.append(self.visit(expr))
                return self._call_library_function(target, name, args)

            args = [target]
            param_list = func_ctx.paramList()
            if param_list:
                for expr in _rule_contexts(param_list.expression()):
                    args.append(self.visit(expr))

            return self._call_function(name, args)

        return target

    def _member_access(self, target: Any, name: str) -> Any:
        """One member of a value: a library's definition, a resource's or tuple's element, an interval's bound.

        A list answers the member of every item it holds, flattened, which is how a path walks a
        repeating element. A value of any other kind answers itself.
        """
        # Handle included library expression references
        if isinstance(target, CQLLibrary):
            return self._evaluate_library_definition(target, name)

        if isinstance(target, dict):
            return _member_of(target, name)
        elif isinstance(target, CQLTuple):
            return target.elements.get(name)
        elif isinstance(target, CQLInterval):
            # Handle interval property access: .low, .high, .lowClosed, .highClosed
            interval_properties: dict[str, Any] = {
                "low": target.low,
                "high": target.high,
                "lowClosed": target.low_closed,
                "highClosed": target.high_closed,
            }
            return interval_properties.get(name)
        elif isinstance(target, list):
            # Flatten property access on list, recursively handling nested lists
            results = []
            for item in target:
                if isinstance(item, dict):
                    results.append(_member_of(item, name))
                elif isinstance(item, list):
                    # Recursively access property on nested list items
                    for nested in item:
                        if isinstance(nested, dict):
                            results.append(_member_of(nested, name))
                        elif isinstance(nested, list):
                            # Deep nesting - flatten further
                            for deep in nested:
                                if isinstance(deep, dict):
                                    results.append(_member_of(deep, name))
                else:
                    results.append(getattr(item, name, None))
            return results
        return target

    def visitThisInvocation(self, ctx: cqlParser.ThisInvocationContext) -> Any:
        """Visit $this invocation."""
        return self.context.this

    def visitIndexInvocation(self, ctx: cqlParser.IndexInvocationContext) -> int | None:
        """Visit $index invocation."""
        return self.context.index

    def visitTotalInvocation(self, ctx: cqlParser.TotalInvocationContext) -> Any:
        """Visit $total invocation."""
        return self.context.total

    # =========================================================================
    # Existence/Membership
    # =========================================================================

    def visitExistenceExpression(self, ctx: cqlParser.ExistenceExpressionContext) -> bool:
        """Visit exists expression.

        Per CQL spec: Exists returns true if list has at least one non-null element.
        A list containing only null values returns false.
        """
        value = self.visit(ctx.expression())
        if isinstance(value, list):
            # Check if any non-null elements exist
            return any(x is not None for x in value)
        return value is not None

    def visitMembershipExpression(self, ctx: cqlParser.MembershipExpressionContext) -> bool | None:
        """Visit membership expression (in, contains), with the precision it compares dates to.

        A null element gives null and a null container false. A null in a list does not match an element
        that is not null.
        """
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1)).lower()
        element, container = (left, right) if op == "in" else (right, left)
        if element is None:
            return None
        if container is None:
            return False
        if isinstance(container, list):
            return self._is_member(element, container)
        if isinstance(container, CQLInterval):
            specifier = ctx.dateTimePrecisionSpecifier()
            precision = None if specifier is None else _node_text(specifier.dateTimePrecision()).lower()
            element, _ = _coerce_temporal_operands(element, container, op)
            return container.contains(element, precision)
        return None

    def visitBetweenExpression(self, ctx: cqlParser.BetweenExpressionContext) -> bool | None:
        """Visit between expression (x between y and z)."""
        value = self.visit(ctx.expression())
        expressions = _rule_contexts(ctx.expressionTerm())
        low = self.visit(expressions[0])
        high = self.visit(expressions[1])

        if value is None or low is None or high is None:
            return None

        value, _ = _coerce_temporal_operands(value, low, "between")
        between: CQLInterval[Any] = CQLInterval(low=low, high=high)
        words = [_node_text(child).lower() for child in _rule_contexts(ctx.getChildren())]
        return between.properly_contains(value) if "properly" in words else between.contains(value)

    # =========================================================================
    # Type Operations
    # =========================================================================

    def visitTypeExpression(self, ctx: cqlParser.TypeExpressionContext) -> Any:
        """Visit type expression (is, as)."""
        value = self.visit(ctx.expression())
        type_name = _node_text(ctx.typeSpecifier())
        op = _node_text(ctx.getChild(1)).lower()

        if op == "is":
            return self._check_type(value, type_name)
        elif op == "as":
            return self._cast_type(value, type_name)

        return value

    def visitCastExpression(self, ctx: cqlParser.CastExpressionContext) -> Any:
        """Visit cast expression."""
        value = self.visit(ctx.expression())
        type_name = _node_text(ctx.typeSpecifier())
        return self._cast_type(value, type_name, strict=True)

    # =========================================================================
    # Query Expressions
    # =========================================================================

    def visitQueryExpression(self, ctx: cqlParser.QueryExpressionContext) -> Any:
        """Visit query expression.

        A query carrying an aggregate clause evaluates to that clause's accumulator, so the result
        is a list only when the query has no aggregate clause.
        """
        return self.visit(ctx.query())

    def visitQuery(self, ctx: cqlParser.QueryContext) -> Any:
        """Visit a query and execute it.

        Returns the list of result rows, or the accumulated value when the query has an aggregate
        clause.
        """
        # Get source clause
        source_clause = ctx.sourceClause()
        if source_clause is None:
            raise CQLError("the grammar gives every query a source clause")
        results = self._process_query_sources(source_clause)

        # Apply let clauses
        let_clause = ctx.letClause()
        if let_clause:
            results = self._apply_let_clause(results, let_clause)

        # Apply query inclusion clauses (with/without)
        inclusion_clauses = _rule_contexts(ctx.queryInclusionClause())
        if inclusion_clauses:
            for inclusion in inclusion_clauses:
                results = self._apply_inclusion_clause(results, inclusion)

        # Apply where clause
        where_clause = ctx.whereClause()
        if where_clause:
            results = self._apply_where_clause(results, where_clause)

        # Apply aggregate clause OR return clause (mutually exclusive)
        aggregate_clause = ctx.aggregateClause()
        return_clause = ctx.returnClause()

        if aggregate_clause:
            return self._apply_aggregate_clause(results, aggregate_clause)
        elif return_clause:
            results = self._apply_return_clause(results, return_clause)
        else:
            # Without a return clause a query over one source answers with that source's own items. What
            # `let` binds is there for the query to use, and is no part of the answer.
            sources = _rule_contexts(source_clause.aliasedQuerySource())
            if len(sources) == 1:
                alias = self._get_identifier_text(sources[0].alias().identifier())
                results = [row[alias] for row in results]

        # Apply sort clause
        sort_clause = ctx.sortClause()
        if sort_clause:
            results = self._apply_sort_clause(results, sort_clause)

        return results

    def _process_query_sources(self, ctx: cqlParser.SourceClauseContext) -> list[Any]:
        """Process query source clause and return initial result set."""
        results: list[dict[str, Any]] | None = None

        for alias_def in _rule_contexts(ctx.aliasedQuerySource()):
            source = alias_def.querySource()
            alias = self._get_identifier_text(alias_def.alias().identifier())

            # Evaluate the source expression
            source_value = self._evaluate_query_source(source)

            # Convert to list if necessary
            if not isinstance(source_value, list):
                source_value = [source_value] if source_value is not None else []

            # Initialize result set with first source
            if results is None:
                results = [{alias: item} for item in source_value]
            else:
                # Cross join with additional source
                new_results = []
                for existing in results:
                    for item in source_value:
                        combined = dict(existing)
                        combined[alias] = item
                        new_results.append(combined)
                results = new_results

        return results if results is not None else []

    def _evaluate_query_source(self, ctx: cqlParser.QuerySourceContext) -> Any:
        """Evaluate a query source."""
        # Check if it's a retrieve
        retrieve = ctx.retrieve()
        if retrieve:
            return self.visit(retrieve)

        # Check if it's an expression
        expr = ctx.expression()
        if expr:
            return self.visit(expr)

        # A qualified identifier: a definition or an alias, or a path from one - `R.item`, `Lib.Def`
        qual_id = ctx.qualifiedIdentifierExpression()
        if qual_id:
            qualifiers = [
                self._get_identifier_text(qualifier.referentialIdentifier())
                for qualifier in _rule_contexts(qual_id.qualifierExpression())
            ]
            name = self._get_identifier_text(qual_id.referentialIdentifier())
            if not qualifiers:
                if self._library and name in self._library.definitions:
                    return self._evaluate_definition(name)
                return self.context.get_alias(name)
            # A path is read the way the same path in parentheses is: resolve its head, then walk it.
            target = self._resolve_name(qualifiers[0])
            for member in [*qualifiers[1:], name]:
                target = self._member_access(target, member)
            return target

        return None

    def _apply_let_clause(self, results: list[dict[str, Any]], ctx: cqlParser.LetClauseContext) -> list[dict[str, Any]]:
        """Apply let clause to bind additional variables."""
        for let_item in _rule_contexts(ctx.letClauseItem()):
            identifier = self._get_identifier_text(let_item.identifier())
            expr = let_item.expression()

            new_results = []
            for row in results:
                # Create context with current row aliases
                self.context.push_scope()
                for alias, value in row.items():
                    self.context.set_alias(alias, value)

                try:
                    let_value = self.visit(expr)
                    new_row = dict(row)
                    new_row[identifier] = let_value
                    new_results.append(new_row)
                finally:
                    self.context.pop_scope()

            results = new_results

        return results

    def _apply_where_clause(
        self, results: list[dict[str, Any]], ctx: cqlParser.WhereClauseContext
    ) -> list[dict[str, Any]]:
        """Apply where clause filter."""
        expr = ctx.expression()
        filtered = []

        for row in results:
            # Create context with current row aliases
            self.context.push_scope()
            for alias, value in row.items():
                self.context.set_alias(alias, value)

            try:
                condition = self.visit(expr)
                if condition is True:
                    filtered.append(row)
            finally:
                self.context.pop_scope()

        return filtered

    def _apply_return_clause(self, results: list[dict[str, Any]], ctx: cqlParser.ReturnClauseContext) -> list[Any]:
        """Apply return clause to shape output, de-duplicating unless the clause says `all`.

        CQL 1.5 makes `distinct` the default return qualifier, so `return X` and `return distinct X`
        answer the same de-duplicated list and only `return all X` keeps duplicates.
        """
        expr = ctx.expression()
        # `returnClause: 'return' ('all' | 'distinct')? expression` - the qualifier is the middle child.
        qualifier = _node_text(ctx.getChild(1)).lower() if ctx.getChildCount() > 2 else ""

        returned = []
        for row in results:
            # Create context with current row aliases
            self.context.push_scope()
            for alias, value in row.items():
                self.context.set_alias(alias, value)

            try:
                value = self.visit(expr)
                returned.append(value)
            finally:
                self.context.pop_scope()

        if qualifier == "all":
            return returned
        return self._distinct_values(returned)

    def _distinct_values(self, values: list[Any]) -> list[Any]:
        """Drop duplicates using CQL equality, counting nulls equal to one another."""
        return distinct_values(values, self._same_value)

    def _same_value(self, left: Any, right: Any) -> bool:
        """Answer whether two values are the same value for de-duplication.

        CQL equality answers null when either side is null, but `distinct` treats nulls as equal so a
        list of nulls collapses to one. Boolean is its own type, so `true` never collapses onto `1`.
        """
        if left is None or right is None:
            return left is None and right is None
        if isinstance(left, bool) != isinstance(right, bool):
            return False
        return self._equals(left, right) is True

    def _apply_sort_clause(self, results: list[Any], ctx: cqlParser.SortClauseContext) -> list[Any]:
        """Apply sort clause to order results.

        Raises:
            CQLError: Two of the keys have no order between them, so neither has the result.
        """
        sort_items = _rule_contexts(ctx.sortByItem())
        if not sort_items:
            return self._ordered(results, results, ctx.sortDirection())
        # Applied last item first, so an earlier item wins the tie
        for sort_item in reversed(sort_items):
            expr = sort_item.expressionTerm()
            keys = [self._sort_key_for(expr, item) for item in results] if expr else results
            results = self._ordered(results, keys, sort_item.sortDirection())
        return results

    @staticmethod
    def _ordered(results: list[Any], keys: list[Any], direction: Any) -> list[Any]:
        """Order results by a key for each, keeping nulls last. Keys nothing decides between keep their order."""
        descending = direction is not None and _node_text(direction).lower() in ("desc", "descending")
        keyed = [(point_value(key), item) for key, item in zip(keys, results, strict=True)]
        ranked = [pair for pair in keyed if pair[0] is not None]
        unranked = [item for key, item in keyed if key is None]
        ranked.sort(key=cmp_to_key(lambda left, right: sort_order(left[0], right[0])), reverse=descending)
        return [item for _, item in ranked] + unranked

    def _sort_key_for(self, expr: Any, item: Any) -> Any:
        """Evaluate one sort expression against one element of the result list.

        The element is bound as `$this` and its named parts are bound as aliases, so both
        `sort by $this` and `sort by <property>` name the element the clause is ordering.
        """
        self.context.push_scope()
        self.context.push_this(item)
        for name, value in self._sortable_parts(item).items():
            self.context.set_alias(name, value)
        try:
            return self.visit(expr)
        finally:
            self.context.pop_this()
            self.context.pop_scope()

    @staticmethod
    def _sortable_parts(item: Any) -> dict[str, Any]:
        """Name the parts of a result element that a sort expression may refer to bare."""
        if isinstance(item, CQLTuple):
            return dict(item.elements)
        if isinstance(item, dict):
            choices = {name: _member_of(item, name) for name in _CHOICE_ELEMENT_NAMES}
            return {name: value for name, value in choices.items() if value is not None} | {
                str(name): value for name, value in item.items()
            }
        return {}

    def _apply_inclusion_clause(
        self, results: list[dict[str, Any]], ctx: cqlParser.QueryInclusionClauseContext
    ) -> list[dict[str, Any]]:
        """Apply with/without clause to filter results based on related data."""
        # Check if it's a with or without clause
        with_clause = ctx.withClause()
        without_clause = ctx.withoutClause()

        if with_clause:
            return self._apply_with_clause(results, with_clause)
        elif without_clause:
            return self._apply_without_clause(results, without_clause)

        return results

    def _apply_with_clause(
        self, results: list[dict[str, Any]], ctx: cqlParser.WithClauseContext
    ) -> list[dict[str, Any]]:
        """Apply with clause - include rows that have matching related data."""
        # Get the aliased query source
        aliased_source = ctx.aliasedQuerySource()
        if aliased_source is None:
            raise CQLError("the grammar gives every with clause an aliased query source")
        source = aliased_source.querySource()
        if source is None:
            raise CQLError("the grammar gives every aliased query source a source")
        alias_ctx = aliased_source.alias()
        if alias_ctx is None:
            raise CQLError("the grammar gives every aliased query source an alias")
        alias = self._get_identifier_text(alias_ctx.identifier())

        # Get the 'such that' condition expression
        condition = ctx.expression()

        # Evaluate the source
        source_value = self._evaluate_query_source(source)
        if not isinstance(source_value, list):
            source_value = [source_value] if source_value is not None else []

        # Filter results based on whether any related item matches the condition
        filtered = []
        for row in results:
            has_match = False
            for related_item in source_value:
                # Create context with current row aliases and the related item
                self.context.push_scope()
                for row_alias, value in row.items():
                    self.context.set_alias(row_alias, value)
                self.context.set_alias(alias, related_item)

                try:
                    result = self.visit(condition)
                    if result is True:
                        has_match = True
                        break
                finally:
                    self.context.pop_scope()

            if has_match:
                filtered.append(row)

        return filtered

    def _apply_without_clause(
        self, results: list[dict[str, Any]], ctx: cqlParser.WithoutClauseContext
    ) -> list[dict[str, Any]]:
        """Apply without clause - include rows that have NO matching related data."""
        # Get the aliased query source
        aliased_source = ctx.aliasedQuerySource()
        if aliased_source is None:
            raise CQLError("the grammar gives every without clause an aliased query source")
        source = aliased_source.querySource()
        if source is None:
            raise CQLError("the grammar gives every aliased query source a source")
        alias_ctx = aliased_source.alias()
        if alias_ctx is None:
            raise CQLError("the grammar gives every aliased query source an alias")
        alias = self._get_identifier_text(alias_ctx.identifier())

        # Get the 'such that' condition expression
        condition = ctx.expression()

        # Evaluate the source
        source_value = self._evaluate_query_source(source)
        if not isinstance(source_value, list):
            source_value = [source_value] if source_value is not None else []

        # Filter results based on whether NO related item matches the condition
        filtered = []
        for row in results:
            has_match = False
            for related_item in source_value:
                # Create context with current row aliases and the related item
                self.context.push_scope()
                for row_alias, value in row.items():
                    self.context.set_alias(row_alias, value)
                self.context.set_alias(alias, related_item)

                try:
                    result = self.visit(condition)
                    if result is True:
                        has_match = True
                        break
                finally:
                    self.context.pop_scope()

            if not has_match:
                filtered.append(row)

        return filtered

    def _apply_aggregate_clause(self, results: list[dict[str, Any]], ctx: cqlParser.AggregateClauseContext) -> Any:
        """Apply aggregate clause to accumulate a value across results.

        Syntax: aggregate [all|distinct] identifier [starting value] : expression
        """
        # Get the accumulator identifier
        identifier = self._get_identifier_text(ctx.identifier())

        # Check for distinct modifier
        is_distinct = "distinct" in ctx.getText().lower().split("aggregate")[1].split(identifier)[0]

        # Get starting value
        starting_clause = ctx.startingClause()
        if starting_clause:
            # Check for different starting value formats
            simple_literal = starting_clause.simpleLiteral()
            quantity = starting_clause.quantity()
            paren_expr = starting_clause.expression()

            if simple_literal:
                accumulator = self.visit(simple_literal)
            elif quantity:
                accumulator = self.visit(quantity)
            elif paren_expr:
                accumulator = self.visit(paren_expr)
            else:
                accumulator = None
        else:
            accumulator = None

        # Get the aggregation expression
        agg_expression = ctx.expression()

        # Apply distinct if specified
        if is_distinct:
            seen: list[Any] = []
            unique_results = []
            for row in results:
                # Get a hashable representation
                row_key = tuple(sorted(row.items()))
                if row_key not in seen:
                    seen.append(row_key)
                    unique_results.append(row)
            results = unique_results

        # Iterate through results, accumulating value
        for row in results:
            self.context.push_scope()

            # Set row aliases
            for row_alias, value in row.items():
                self.context.set_alias(row_alias, value)

            # Set the accumulator
            self.context.set_alias(identifier, accumulator)

            try:
                accumulator = self.visit(agg_expression)
            finally:
                self.context.pop_scope()

        return accumulator

    def visitRetrieve(self, ctx: cqlParser.RetrieveContext) -> list[Any]:
        """Visit a retrieve expression: `[ResourceType: property in ValueSet]`.

        CQL retrieve syntax: `[ResourceType]`, `[ResourceType: codePath in valueset]`,
        `[ResourceType: codePath ~ code]`.
        """
        # Get resource type
        named_type = ctx.namedTypeSpecifier()
        if named_type:
            resource_type = self._get_identifier_text(named_type)
        else:
            # Parse from text: [Condition] -> "Condition"
            text = ctx.getText()
            resource_type = text.strip("[]").split(":")[0].strip()

        # Initialize retrieve parameters
        code_path: str | None = None
        codes: list[Any] | None = None
        valueset: str | None = None

        # Get code path if present
        code_path_ctx = ctx.codePath() if hasattr(ctx, "codePath") else None
        if code_path_ctx:
            code_path = self._get_identifier_text(code_path_ctx)
        else:
            code_path = self.context.fhir_binding.primary_code_paths.get(resource_type)

        # Get terminology filter if present
        terminology = ctx.terminology() if hasattr(ctx, "terminology") else None
        if terminology:
            # Parse terminology reference (valueset or code)
            term_expr = terminology.qualifiedIdentifierExpression()
            if term_expr:
                term_name = self._get_identifier_text(term_expr)
                valueset, codes = self._resolve_retrieve_terminology(term_name, resource_type)
            else:
                # Direct code expression
                code_expr = terminology.expression() if hasattr(terminology, "expression") else None
                if code_expr:
                    code_value = self.visit(code_expr)
                    if isinstance(code_value, str):
                        raise CQLError(
                            f"the retrieve [{resource_type}: '{code_value}'] filters on a string where a "
                            "terminology reference belongs - name a valueset, code, or concept the "
                            "library declares"
                        )
                    if code_value:
                        codes = code_value if isinstance(code_value, list) else [code_value]

        if terminology:
            if code_path is None:
                raise CQLError(
                    f"the retrieve [{resource_type}: ...] filters on a code, and {resource_type} has no element "
                    f"that is filtered by default - name one, as in [{resource_type}: code in ...]"
                )
            if valueset is None and not codes:
                # A terminology that names no code is one nothing matches
                return []

        # Use data source if available
        if self.context.data_source:
            return self.context.data_source.retrieve(
                resource_type=resource_type,
                context=self.context,
                code_path=code_path,
                codes=codes,
                valueset=valueset,
            )

        return []

    def _resolve_retrieve_terminology(self, term_name: str, resource_type: str) -> tuple[str | None, list[Any] | None]:
        """Resolve a retrieve's named terminology to a valueset URL or a list of codes.

        A name that resolves to nothing is refused rather than dropped: dropping it would widen the
        retrieve from the set the library named to every resource of that type, which is the loudest
        possible wrong answer delivered silently.
        """
        library = self._resolving_library(term_name)
        local_name = term_name.rsplit(".", 1)[-1] if library is not self._library else term_name
        if library is not None:
            if local_name in library.valuesets:
                return library.valuesets[local_name].id, None
            if local_name in library.codes:
                code = library.resolve_code(local_name)
                return None, [code] if code else None
            if local_name in library.concepts:
                return None, list(library.concepts[local_name].codes)
            if local_name in library.definitions:
                defined = (
                    self._evaluate_definition(local_name)
                    if library is self._library
                    else self._evaluate_library_definition(library, local_name)
                )
                if defined is None:
                    return None, None
                return None, defined if isinstance(defined, list) else [defined]
        raise CQLError(
            f'the retrieve [{resource_type}: "{term_name}"] names a terminology reference the library '
            f"does not declare - add `valueset \"{term_name}\": '<url>'`, or a code or concept "
            "declaration of that name"
        )

    def _resolving_library(self, term_name: str) -> CQLLibrary | None:
        """Name the library a terminology reference is declared in, following an include qualifier."""
        qualifier, separator, _ = term_name.rpartition(".")
        if separator:
            included = self.context.resolve_library(qualifier)
            if included is not None:
                return included
        return self._library

    # =========================================================================
    # Set Operations
    # =========================================================================

    def visitInFixSetExpression(self, ctx: cqlParser.InFixSetExpressionContext) -> Any:
        """Visit infix set expression (union, intersect, except)."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1)).lower()

        # Handle interval set operations
        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            if op == "union":
                return left.union(right)
            elif op == "intersect":
                return left.intersect(right)
            elif op == "except":
                return left.except_(right)
            return left

        # Handle interval operations with null (e.g., Interval[null, null] union Interval[1, 10])
        # If one operand is an interval and the other is null, return null
        if (isinstance(left, CQLInterval) or isinstance(right, CQLInterval)) and (left is None or right is None):
            return None

        # Handle null operands for lists
        if left is None and right is None:
            return None
        if left is None:
            if op == "union":
                return right if isinstance(right, list) else [right]
            return None  # intersect/except with null left returns null
        if right is None:
            if op == "union" or op == "except":
                return left if isinstance(left, list) else [left]
            return None  # intersect with null right returns null

        # Convert to lists for list operations
        if not isinstance(left, list):
            left = [left]
        if not isinstance(right, list):
            right = [right]

        if op == "union":
            # The official suite keeps an equal value from each side. A resource both sides reach is one thing.
            return list(left) + [
                item for item in right if not (isinstance(item, dict) and "resourceType" in item and item in left)
            ]
        elif op == "intersect":
            return [item for item in left if item in right]
        elif op == "except":
            return [item for item in left if item not in right]

        return left

    # =========================================================================
    # Interval Operations
    # =========================================================================

    def visitTimingExpression(self, ctx: cqlParser.TimingExpressionContext) -> bool | None:
        """Visit timing expression (before, after, during, same X as, etc.)."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        phrase_ctx = ctx.intervalOperatorPhrase()
        quantity_ctx = quantity_of_phrase(phrase_ctx)
        phrase = read_timing_phrase(phrase_ctx, None if quantity_ctx is None else self.visitQuantity(quantity_ctx))
        if left is not None and right is not None:
            left, right = _coerce_temporal_operands(left, right, _source_text(phrase_ctx))

        # A null container holds nothing; anything else said about null is null
        if phrase.relation is TimingRelation.INCLUDES and left is None:
            return False
        if phrase.relation is TimingRelation.INCLUDED_IN and right is None:
            return False
        if isinstance(left, list) or isinstance(right, list):
            return self._list_timing(phrase, left, right)
        return evaluate_timing(phrase, left, right)

    def _list_timing(self, phrase: TimingPhrase, left: Any, right: Any) -> bool | None:
        """Evaluate `includes` and `included in` between lists, or between a list and one element.

        A list says whether it holds null; whether null is in a list is null.
        """
        if phrase.relation is TimingRelation.INCLUDES:
            container, held = left, right
        elif phrase.relation is TimingRelation.INCLUDED_IN:
            container, held = right, left
        else:
            return None
        if not isinstance(container, list):
            return None
        if isinstance(held, list):
            return self._list_includes(container, held, phrase.proper)
        return self._list_contains_element(container, held, phrase.proper, check_container_membership=phrase.proper)

    def _list_includes(self, container: list[Any], contained: list[Any], proper: bool) -> bool | None:
        """Report whether a list holds every element of another, and for `proper` something more."""
        answer = all_of(*(self._is_member(element, container) for element in contained))
        return all_of(answer, len(container) > len(contained)) if proper else answer

    def _is_member(self, element: Any, container: list[Any]) -> bool | None:
        """Report whether a list holds an element equal to this one. Null is a member where the list holds null."""
        if element is None:
            return any(item is None for item in container)
        return any_of(*(self._equals(item, element, False) for item in container if item is not None))

    def _list_contains_element(
        self, container: list, element: Any, proper: bool, check_container_membership: bool = True
    ) -> bool | None:
        """Check if container list contains a single element.

        Args:
            container: The list to check
            element: The element to find
            proper: If True, container must have at least one additional element
            check_container_membership: If True, checking "does list have null?" (returns false)
                                        If False, checking "is null in list?" (returns null)

        Per CQL spec:
        - list includes null -> false (we know the list's contents)
        - null included in list -> null (unknown value, can't determine)
        """
        if element is None:
            # Check if list contains null explicitly
            if any(x is None for x in container):
                if proper:
                    return len(container) > 1
                return True
            # List doesn't contain null
            if check_container_membership:
                # "list includes null" - we know the list, null is not in it
                return False
            else:
                # "null included in list" - unknown value, can't determine
                return None

        found = self._is_member(element, container)
        return all_of(found, len(container) > 1) if proper else found

    # =========================================================================
    # Duration and Difference Expressions
    # =========================================================================

    def visitDurationBetweenExpression(
        self, ctx: cqlParser.DurationBetweenExpressionContext
    ) -> int | CQLInterval | None:
        """Visit duration between expression (years/months/days between X and Y).

        Returns an integer for exact results, or a CQLInterval when there's
        precision uncertainty in the operands.
        """
        # Get the precision (years, months, days, etc.)
        precision_ctx = ctx.pluralDateTimePrecision()
        precision = precision_ctx.getText().lower() if precision_ctx else "days"

        # Get the two expression terms
        terms = _rule_contexts(ctx.expressionTerm())
        if len(terms) < 2:
            return None

        start = point_value(self.visit(terms[0]))
        end = point_value(self.visit(terms[1]))

        if start is None or end is None:
            return None

        return self._distance(start, end, precision, units_between)

    def visitDifferenceBetweenExpression(
        self, ctx: cqlParser.DifferenceBetweenExpressionContext
    ) -> int | CQLInterval | None:
        """Visit difference between expression (difference in years between X and Y).

        Returns an integer for exact results, or a CQLInterval when there's
        precision uncertainty in the operands.
        """
        # Get the precision (years, months, days, etc.)
        precision_ctx = ctx.pluralDateTimePrecision()
        precision = precision_ctx.getText().lower() if precision_ctx else "days"

        # Get the two expression terms
        terms = _rule_contexts(ctx.expressionTerm())
        if len(terms) < 2:
            return None

        start = point_value(self.visit(terms[0]))
        end = point_value(self.visit(terms[1]))

        if start is None or end is None:
            return None

        return self._distance(start, end, precision, boundaries_crossed)

    def visitTimeUnitExpressionTerm(self, ctx: cqlParser.TimeUnitExpressionTermContext) -> Any:
        """Visit time unit expression (year from X, month from X, date from X, time from X, etc.)."""
        expr = ctx.expressionTerm()
        value = point_value(self.visit(expr))

        if value is None:
            return None

        # Get the time unit (year, month, day, hour, minute, second)
        unit_ctx = ctx.dateTimeComponent()
        if unit_ctx is None:
            return None

        unit = unit_ctx.getText().lower()

        # Extract the component
        if unit in ("year", "years"):
            return self._call_builtin_function("year", [value])
        elif unit in ("month", "months"):
            return self._call_builtin_function("month", [value])
        elif unit in ("day", "days"):
            return self._call_builtin_function("day", [value])
        elif unit in ("hour", "hours"):
            return self._call_builtin_function("hour", [value])
        elif unit in ("minute", "minutes"):
            return self._call_builtin_function("minute", [value])
        elif unit in ("second", "seconds"):
            return self._call_builtin_function("second", [value])
        elif unit in ("millisecond", "milliseconds"):
            # Handle millisecond extraction
            if isinstance(value, FHIRDateTime):
                return value.millisecond
            if isinstance(value, FHIRTime):
                return value.millisecond
            if isinstance(value, datetime):
                return value.microsecond // 1000
            if isinstance(value, time):
                return value.microsecond // 1000
        elif unit in ("timezone", "timezoneoffset"):
            return self._call_builtin_function("timezone", [value])
        elif unit == "date":
            # Extract date component from DateTime
            if isinstance(value, FHIRDateTime):
                return FHIRDate(year=value.year, month=value.month, day=value.day)
            if isinstance(value, datetime):
                return FHIRDate(year=value.year, month=value.month, day=value.day)
        elif unit == "time":
            # Extract time component from DateTime
            if isinstance(value, FHIRDateTime):
                return FHIRTime(
                    hour=value.hour or 0, minute=value.minute, second=value.second, millisecond=value.millisecond
                )
            if isinstance(value, datetime):
                return FHIRTime(
                    hour=value.hour, minute=value.minute, second=value.second, millisecond=value.microsecond // 1000
                )

        return None

    def visitWidthExpressionTerm(self, ctx: cqlParser.WidthExpressionTermContext) -> Any:
        """Visit width of expression (width of Interval)."""
        expr = ctx.expressionTerm()
        interval = system_value(self.visit(expr))

        if isinstance(interval, CQLInterval):
            return interval.width()
        return None

    def visitTimeBoundaryExpressionTerm(self, ctx: cqlParser.TimeBoundaryExpressionTermContext) -> Any:
        """Visit time boundary expression (start of / end of Interval)."""
        # Get the boundary type (first token: 'start' or 'end')
        boundary = _node_text(ctx.getChild(0)).lower()
        # Get the expression (the interval)
        expr = ctx.expressionTerm()
        value = system_value(self.visit(expr))

        if value is None:
            return None

        if isinstance(value, CQLInterval):
            if boundary == "start":
                return value.start()
            elif boundary == "end":
                return value.end()

        return None

    def visitSetAggregateExpressionTerm(self, ctx: cqlParser.SetAggregateExpressionTermContext) -> Any:
        """Visit set aggregate expression (expand / collapse)."""
        # Get the operation (first token: 'expand' or 'collapse')
        op = _node_text(ctx.getChild(0)).lower()
        # Get the expressions
        expressions = _rule_contexts(ctx.expression())

        if op == "collapse":
            if expressions:
                value = self.visit(expressions[0])
                if isinstance(value, list):
                    return collapse_intervals(value)
            return []

        elif op == "expand":
            if expressions:
                value = self.visit(expressions[0])

                # Get the per value if present
                per = None
                if len(expressions) > 1:
                    per = self.visit(expressions[1])
                else:
                    # Check for dateTimePrecision (e.g., "per day" without a number)
                    precision_ctx = ctx.dateTimePrecision()
                    if precision_ctx:
                        # Create a Quantity with value 1 and the precision as unit
                        precision = precision_ctx.getText().lower()
                        per = Quantity(value=Decimal("1"), unit=precision)

                # Handle list of intervals
                if isinstance(value, list):
                    result = []
                    for item in value:
                        if isinstance(item, CQLInterval):
                            result.extend(self._expand_to_intervals(item, per))
                    return result

                # Handle single interval
                if isinstance(value, CQLInterval):
                    return self._expand_interval(value, per)
            return []

        return None

    # =========================================================================
    # Indexing
    # =========================================================================

    def visitIndexedExpressionTerm(self, ctx: cqlParser.IndexedExpressionTermContext) -> Any:
        """Visit indexed expression (list[index])."""
        collection = self.visit(ctx.expressionTerm())
        index = self.visit(ctx.expression())

        if collection is None or index is None:
            return None

        if isinstance(collection, (list, str)) and isinstance(index, int) and 0 <= index < len(collection):
            return collection[index]

        return None

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _get_identifier_text(self, ctx: Any) -> str:
        """Extract identifier text from various context types."""
        if ctx is None:
            return ""

        text = _node_text(ctx)

        # Handle quoted identifiers
        if text.startswith('"') and text.endswith('"'):
            return text[1:-1]
        if text.startswith("`") and text.endswith("`"):
            return text[1:-1]

        return text

    def _unquote_string(self, text: str) -> str:
        """Remove quotes from a string literal."""
        import re

        if len(text) >= 2 and (
            (text.startswith("'") and text.endswith("'")) or (text.startswith('"') and text.endswith('"'))
        ):
            text = text[1:-1]

            # Handle Unicode escapes first (before other escapes consume backslashes)
            # Pattern: \uXXXX where X is a hex digit
            def replace_unicode(match: re.Match[str]) -> str:
                """Return the character named by a Unicode escape's hex digits."""
                hex_code = match.group(1)
                return chr(int(hex_code, 16))

            text = re.sub(r"\\u([0-9a-fA-F]{4})", replace_unicode, text)

            # Handle standard escape sequences
            text = text.replace("\\'", "'")
            text = text.replace('\\"', '"')
            text = text.replace("\\\\", "\\")
            text = text.replace("\\n", "\n")
            text = text.replace("\\r", "\r")
            text = text.replace("\\t", "\t")
        return text

    def _evaluate_definition(self, name: str) -> Any:
        """Evaluate a named definition."""
        if not self._library:
            return None

        # Check cache
        found, cached = self.context.get_cached_definition(name)
        if found:
            return cached

        # Check for recursion
        if not self.context.start_evaluation(name):
            raise CQLError(f"Recursive definition detected: {name}")

        try:
            definition = self._library.definitions.get(name)
            if not definition or not definition.expression_tree:
                return None

            result = self.visit(definition.expression_tree)
            self.context.cache_definition(name, result)
            return result
        finally:
            self.context.end_evaluation(name)

    def _evaluate_library_definition(self, library: CQLLibrary, name: str) -> Any:
        """Evaluate a named definition from an external library.

        Args:
            library: The external library to evaluate from
            name: Name of the definition to evaluate

        Returns:
            The evaluation result
        """
        # Use a unique cache key for external definitions
        cache_key = f"{library.name}:{library.version}:{name}"

        # Check cache
        found, cached = self.context.get_cached_definition(cache_key)
        if found:
            return cached

        # Check for recursion
        if not self.context.start_evaluation(cache_key):
            raise CQLError(f"Recursive definition detected: {library.name}.{name}")

        # Save current library and switch to external library
        old_library = self._library
        old_context_library = self.context.library
        self._library = library
        self.context.library = library

        try:
            definition = library.definitions.get(name)
            if not definition or not definition.expression_tree:
                return None

            result = self.visit(definition.expression_tree)
            self.context.cache_definition(cache_key, result)
            return result
        finally:
            self._library = old_library
            self.context.library = old_context_library
            self.context.end_evaluation(cache_key)

    def _overload(self, library: CQLLibrary, name: str, args: list[Any]) -> FunctionDefinition | None:
        """Return the function of a library a call means: the one that takes these types, or the first of its arity.

        Raises:
            CQLError: The library defines the function, and no definition takes this many arguments.
        """
        defined = library.functions.get(name)
        if not defined:
            return None
        fitting = [function for function in defined if len(function.parameters) == len(args)]
        if not fitting:
            counts = " or ".join(str(len(function.parameters)) for function in defined)
            raise CQLError(f"The function {name} takes {counts} arguments, not {len(args)}")
        for function in fitting:
            types = [type_name for _, type_name in function.parameters]
            if all(arg is None or self._check_type(arg, type_name) for arg, type_name in zip(args, types, strict=True)):
                return function
        return fitting[0]

    def _call_library_function(self, library: CQLLibrary, name: str, args: list[Any]) -> Any:
        """Call a function from an external library.

        Args:
            library: The external library containing the function
            name: Name of the function to call
            args: Function arguments

        Returns:
            The function result
        """
        # Check if the function exists in the external library
        func = self._overload(library, name, args)
        if func and func.body_tree:
            # Save current library and switch to external library
            old_library = self._library
            old_context_library = self.context.library
            self._library = library
            self.context.library = library

            try:
                return self._call_user_function(func, args)
            finally:
                self._library = old_library
                self.context.library = old_context_library

        # Fall back to built-in functions
        return self._call_builtin_function(name, args)

    def _call_function(self, name: str, args: list[Any]) -> Any:
        """Call a function by name with arguments.

        Resolution order:
        1. User-defined functions in current library (non-external)
        2. External functions via plugin registry
        3. Plugin functions from the registry
        4. Built-in functions
        """
        # Check for user-defined functions
        if self._library:
            func = self._overload(self._library, name, args)
            if func:
                if func.body_tree:
                    # Regular user-defined function with a body
                    return self._call_user_function(func, args)
                elif func.external:
                    # External function - must be implemented via plugin registry
                    plugin_registry = getattr(self.context, "plugin_registry", None)
                    if plugin_registry and plugin_registry.has(name):
                        return plugin_registry.call(name, *args)
                    raise CQLError(
                        f"External function '{name}' declared but no implementation found. "
                        f"Register it using the plugin registry."
                    )

        # Check for plugin functions
        plugin_registry = getattr(self.context, "plugin_registry", None)
        if plugin_registry and plugin_registry.has(name):
            return plugin_registry.call(name, *args)

        # Built-in functions - delegate to function registry
        return self._call_builtin_function(name, args)

    def _call_user_function(self, func: FunctionDefinition, args: list[Any]) -> Any:
        """Call a user-defined function."""
        # Create new context with parameters bound
        child_ctx = self.context.child()
        for (param_name, _), arg_value in zip(func.parameters, args, strict=False):
            child_ctx.set_alias(param_name, arg_value)

        # Save current context and switch
        old_ctx = self.context
        self.context = child_ctx

        try:
            return declared_value(self.visit(func.body_tree), func.return_type)
        finally:
            self.context = old_ctx

    def _call_builtin_function(self, name: str, args: list[Any]) -> Any:
        """Call a built-in function.

        This method checks the function registry first for pure functions,
        then handles context-dependent functions inline.
        """
        name_lower = name.lower()

        # Context-dependent time functions - handled before registry for consistency
        # CQL requires Now(), Today(), TimeOfDay() to return the same value within
        # a single evaluation context.
        if name_lower == "today":
            d = self._get_now().date()
            return FHIRDate(year=d.year, month=d.month, day=d.day)

        if name_lower == "now":
            now = self._get_now()
            return FHIRDateTime(
                year=now.year,
                month=now.month,
                day=now.day,
                hour=now.hour,
                minute=now.minute,
                second=now.second,
                millisecond=now.microsecond // 1000,
            )

        if name_lower == "timeofday":
            now = self._get_now()
            t = now.time()
            return FHIRTime(hour=t.hour, minute=t.minute, second=t.second, millisecond=t.microsecond // 1000)

        # Try the function registry for pure functions
        registry = get_registry()
        if registry.has(name_lower):
            return registry.call(name_lower, args)

        # Context-dependent functions that need self.context or other instance methods

        # Interval functions
        if name_lower in ("start", "startof"):
            if args and isinstance(args[0], CQLInterval):
                return args[0].start()
            return None

        if name_lower in ("end", "endof"):
            if args and isinstance(args[0], CQLInterval):
                return args[0].end()
            return None

        if name_lower in ("width", "widthof"):
            if args and isinstance(args[0], CQLInterval):
                return args[0].width()
            return None

        if name_lower in ("size", "sizeof"):
            if args and isinstance(args[0], CQLInterval):
                interval = args[0]
                width = interval.width()
                return width + 1 if isinstance(width, int) else width
            return None

        if name_lower == "pointfrom":
            if args and isinstance(args[0], CQLInterval):
                return _point_from(args[0])
            return args[0] if args else None

        if name_lower == "collapse":
            if args and isinstance(args[0], list):
                return collapse_intervals(args[0])
            return []

        if name_lower == "expand":
            if args and isinstance(args[0], CQLInterval):
                interval = args[0]
                per = args[1] if len(args) > 1 else None
                return self._expand_interval(interval, per)
            return []

        # Timezone extraction (needs FHIRDateTime type check)
        if name_lower in ("timezone", "timezonefrom", "timezoneoffsetfrom"):
            if args and args[0] is not None:
                val = args[0]
                if isinstance(val, FHIRDateTime) and val.tz_offset is not None:
                    tz_str = val.tz_offset
                    if tz_str == "Z":
                        return Decimal("0")
                    # Handle numeric offset from DateTime() constructor
                    with contextlib.suppress(InvalidOperation):
                        return Decimal(str(tz_str))
                    # Handle string offset format like "+01:00"
                    if tz_str.startswith(("+", "-")):
                        sign = 1 if tz_str[0] == "+" else -1
                        hours = int(tz_str[1:3])
                        minutes = int(tz_str[4:6]) if len(tz_str) > 4 else 0
                        return Decimal(str(sign * (hours + minutes / 60)))
                if isinstance(val, datetime) and val.tzinfo is not None:
                    utc_offset = val.utcoffset()
                    if utc_offset is not None:
                        return Decimal(str(utc_offset.total_seconds() / 3600))
            return None

        if name_lower == "datediff":
            if len(args) >= 2:
                return self._distance(args[0], args[1], "day", boundaries_crossed)
            return None

        # Clinical age functions (need context)
        if name_lower == "ageinyears":
            birthdate = self._get_patient_birthdate()
            if birthdate:
                return self._calculate_age_in_years(birthdate, self._get_now())
            return None

        if name_lower == "ageinmonths":
            birthdate = self._get_patient_birthdate()
            if birthdate:
                return self._calculate_age_in_months(birthdate, self._get_now())
            return None

        if name_lower == "ageinweeks":
            birthdate = self._get_patient_birthdate()
            if birthdate:
                return self._calculate_age_in_weeks(birthdate, self._get_now())
            return None

        if name_lower == "ageindays":
            birthdate = self._get_patient_birthdate()
            if birthdate:
                return self._calculate_age_in_days(birthdate, self._get_now())
            return None

        if name_lower == "ageinyearsat":
            if args:
                birthdate = self._get_patient_birthdate()
                as_of = args[0]
                if birthdate and as_of:
                    return self._calculate_age_in_years(birthdate, as_of)
            return None

        if name_lower == "ageinmonthsat":
            if args:
                birthdate = self._get_patient_birthdate()
                as_of = args[0]
                if birthdate and as_of:
                    return self._calculate_age_in_months(birthdate, as_of)
            return None

        if name_lower in ("calculateageinyears", "calculateageinyearsat"):
            return self._age(args, "years")

        if name_lower in ("calculateageinmonths", "calculateageinmonthsat"):
            return self._age(args, "months")

        if name_lower in ("calculateageinweeks", "calculateageinweeksat"):
            return self._age(args, "weeks")

        if name_lower in ("calculateageindays", "calculateageindaysat"):
            return self._age(args, "days")

        # Code/Terminology functions (need CQL type constructors)
        if name_lower == "tocode":
            if args and args[0] is not None:
                if isinstance(args[0], CQLCode):
                    return args[0]
                if isinstance(args[0], str):
                    return CQLCode(code=args[0], system="")
            return None

        if name_lower == "toconcept":
            if args:
                if isinstance(args[0], CQLConcept):
                    return args[0]
                if isinstance(args[0], CQLCode):
                    return CQLConcept(codes=(args[0],))
                if isinstance(args[0], list):
                    codes = tuple(c for c in args[0] if isinstance(c, CQLCode))
                    if codes:
                        return CQLConcept(codes=codes)
            return None

        if name_lower == "code":
            if len(args) >= 2:
                return CQLCode(
                    code=str(args[0]),
                    system=str(args[1]),
                    display=str(args[2]) if len(args) > 2 and args[2] else None,
                )
            return None

        # Function not found - try user-defined function
        return self._call_user_defined_function(name, args)

    def _call_user_defined_function(self, name: str, args: list[Any]) -> Any:
        """Call a user-defined function from the current library, raising when no such function exists."""
        if not self._library:
            raise CQLError(f"Unknown function: {name}()")

        # Look up function in library
        func_def = self._library.get_function(name)
        if not func_def:
            raise CQLError(f"Unknown function: {name}()")

        # Check argument count (all parameters are required - no defaults)
        if len(args) < len(func_def.parameters):
            raise CQLError(
                f"Function {name}() takes {len(func_def.parameters)} argument(s) and was called with {len(args)}"
            )

        # Create child context for function execution
        func_context = self.context.child()

        # Bind parameters - parameters are (name, type) tuples
        for i, (param_name, _param_type) in enumerate(func_def.parameters):
            if i < len(args):
                func_context.set_alias(param_name, args[i])

        # Create a new visitor with the function context
        func_visitor = CQLEvaluatorVisitor(func_context)
        func_visitor._library = self._library

        # Evaluate function body
        if func_def.body_tree:
            return func_visitor.visit(func_def.body_tree)

        return None

    # Arithmetic helpers
    def _add(self, left: Any, right: Any) -> Any:
        """Add two values."""
        left, right = system_value(left), system_value(right)
        if isinstance(right, Quantity):
            left = point_value(left)
        # Uncertainty interval arithmetic: Interval[a, b] + Interval[c, d] = Interval[a+c, b+d]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left.low + right.low, high=left.high + right.high)
        # Interval[a, b] + x = Interval[a + x, b + x]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            return CQLInterval(low=left.low + right, high=left.high + right)
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left + right.low, high=left + right.high)

        # Quantity + Quantity
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left.combined_with(right)

        # Date/DateTime + Quantity (duration)
        if is_temporal(left) and isinstance(right, Quantity):
            return add_duration(left, right.value, right.unit)

        # Quantity + Date/DateTime
        if is_temporal(right) and isinstance(left, Quantity):
            return add_duration(right, left.value, left.unit)

        # The isinstance chain above leaves a union the checker will not add, because an interval with
        # an open bound falls through to here; addition is left to the values themselves.
        return left + right  # pyright: ignore[reportOperatorIssue]

    def _subtract(self, left: Any, right: Any) -> Any:
        """Subtract two values."""
        left, right = system_value(left), system_value(right)
        if isinstance(right, Quantity):
            left = point_value(left)
        # Uncertainty interval arithmetic: Interval[a, b] - Interval[c, d] = Interval[a-d, b-c]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left.low - right.high, high=left.high - right.low)
        # Interval[a, b] - x = Interval[a - x, b - x]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            return CQLInterval(low=left.low - right, high=left.high - right)
        # x - Interval[a, b] = Interval[x - b, x - a] (reversed order)
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            return CQLInterval(low=left - right.high, high=left - right.low)

        # Quantity - Quantity
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left.combined_with(right, -1)

        # Date/DateTime - Quantity (duration)
        if is_temporal(left) and isinstance(right, Quantity):
            return add_duration(left, -right.value, right.unit)

        # Date/DateTime - Date/DateTime (calculate days between)
        if isinstance(left, (FHIRDate, FHIRDateTime, date, datetime)) and isinstance(
            right, (FHIRDate, FHIRDateTime, date, datetime)
        ):
            left_date = self._to_date(left)
            right_date = self._to_date(right)
            if left_date and right_date:
                delta = left_date - right_date
                return delta.days

        # The isinstance chain above leaves a union the checker will not subtract, because an interval
        # with an open bound falls through to here; subtraction is left to the values themselves.
        return left - right  # pyright: ignore[reportOperatorIssue]

    def _multiply(self, left: Any, right: Any) -> Any:
        """Multiply two values."""
        left, right = system_value(left), system_value(right)
        # Uncertainty interval arithmetic: Interval[a,b] * Interval[c,d] = Interval[min(ac,ad,bc,bd), max(...)]
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, CQLInterval)
            and left.low is not None
            and left.high is not None
            and right.low is not None
            and right.high is not None
        ):
            products = [
                left.low * right.low,
                left.low * right.high,
                left.high * right.low,
                left.high * right.high,
            ]
            return CQLInterval(low=min(products), high=max(products))
        if (
            isinstance(left, CQLInterval)
            and isinstance(right, (int, Decimal))
            and left.low is not None
            and left.high is not None
        ):
            products = [left.low * right, left.high * right]
            return CQLInterval(low=min(products), high=max(products))
        if (
            isinstance(right, CQLInterval)
            and isinstance(left, (int, Decimal))
            and right.low is not None
            and right.high is not None
        ):
            products = [left * right.low, left * right.high]
            return CQLInterval(low=min(products), high=max(products))

        if isinstance(left, Quantity) and isinstance(right, (int, float, Decimal)):
            return Quantity(value=left.value * Decimal(str(right)), unit=left.unit)
        if isinstance(right, Quantity) and isinstance(left, (int, float, Decimal)):
            return Quantity(value=right.value * Decimal(str(left)), unit=right.unit)
        # The isinstance chain above leaves a union the checker will not multiply, because an interval
        # with an open bound falls through to here; multiplication is left to the values themselves.
        return left * right  # pyright: ignore[reportOperatorIssue]

    def _divide(self, left: Any, right: Any) -> Any:
        """Divide two values.

        Per CQL spec: Division is limited to 8 decimal places.
        """
        left, right = system_value(left), system_value(right)
        if right == 0:
            return None
        if isinstance(left, Quantity) and isinstance(right, (int, float, Decimal)):
            result = left.value / Decimal(str(right))
            # Limit to 8 decimal places
            result = result.quantize(Decimal("0.00000001"))
            return Quantity(value=result, unit=left.unit)
        if isinstance(left, (int, float, Decimal)) and isinstance(right, (int, float, Decimal)):
            result = Decimal(str(left)) / Decimal(str(right))
            # Limit to 8 decimal places per CQL spec
            result = result.quantize(Decimal("0.00000001"))
            return result
        return left / right

    def _truncated_divide(self, left: Any, right: Any) -> Any:
        """Truncated division (div).

        Per CQL spec: Performs integer division truncated toward zero.
        """
        from dhis2w_fhir_engine.evaluation.types import Quantity

        # Handle Quantity division
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            return left // right

        if right == 0:
            return None
        # A Quantity by a plain number is not a pair `div` is defined for
        if isinstance(left, Quantity) or isinstance(right, Quantity):
            return None
        return truncated_quotient(left, right)

    def _modulo(self, left: Any, right: Any) -> Any:
        """Return the remainder of a truncated division, which has the sign of the dividend."""
        if right == 0:
            return None
        if isinstance(left, Quantity):
            return left % right
        return left - right * truncated_quotient(left, right)

    # DateTime uncertainty helpers
    # Three-valued logic helpers
    def _three_valued_and(self, left: Any, right: Any) -> bool | None:
        """Three-valued AND logic."""
        if left is False or right is False:
            return False
        if left is None or right is None:
            return None
        return bool(left) and bool(right)

    def _three_valued_or(self, left: Any, right: Any) -> bool | None:
        """Three-valued OR logic."""
        if left is True or right is True:
            return True
        if left is None or right is None:
            return None
        return bool(left) or bool(right)

    def _three_valued_xor(self, left: Any, right: Any) -> bool | None:
        """Three-valued XOR logic."""
        if left is None or right is None:
            return None
        return bool(left) != bool(right)

    def _three_valued_implies(self, left: Any, right: Any) -> bool | None:
        """Three-valued IMPLIES logic (left implies right).

        Per CQL spec: A implies B is equivalent to (not A) or B.
        """
        # false implies anything = true
        if left is False:
            return True
        # anything implies true = true
        if right is True:
            return True
        # true implies false = false
        if left is True and right is False:
            return False
        # All other cases (involving null) = null
        return None

    # Equality helpers
    def _equals(self, left: Any, right: Any, decimal_seconds: bool = True) -> bool | None:
        """Check equality with CQL semantics, reading seconds as a decimal unless told otherwise."""
        if left is None or right is None:
            return None

        # Handle lists
        if isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return False
            # Compare element by element, track null results
            has_null = False
            for left_item, right_item in zip(left, right, strict=True):
                result = self._equals(left_item, right_item, decimal_seconds)
                if result is False:
                    return False
                if result is None:
                    has_null = True
            # If any element comparison was null, return null
            return None if has_null else True

        # Handle Quantity with unit conversion
        if isinstance(left, Quantity) and isinstance(right, Quantity):
            compared = compare_points(left, right)
            return None if compared is None else compared == 0

        if is_temporal(left) and is_temporal(right):
            if isinstance(left, FHIRTime | time) != isinstance(right, FHIRTime | time):
                return False
            compared = compare_points(left, right, decimal_seconds=decimal_seconds)
            return None if compared is None else compared == 0

        # Handle Interval
        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            return left.same_as(right)

        if isinstance(left, CQLConcept) and isinstance(right, CQLConcept) and 1 in (len(left.codes), len(right.codes)):
            return any(mine == theirs for mine in left.codes for theirs in right.codes)

        # Handle Code
        if isinstance(left, CQLCode) and isinstance(right, CQLCode):
            return left.equivalent(right)

        # Handle CodeableConcept (dict with 'coding') vs CQLCode
        # This allows comparing FHIR CodeableConcept to CQL Code definitions
        if isinstance(left, dict) and "coding" in left and isinstance(right, CQLCode):
            codings = left.get("coding", [])
            return any(c.get("system") == right.system and c.get("code") == right.code for c in codings)
        if isinstance(right, dict) and "coding" in right and isinstance(left, CQLCode):
            codings = right.get("coding", [])
            return any(c.get("system") == left.system and c.get("code") == left.code for c in codings)

        values_are_equal: bool = left == right
        return values_are_equal

    def _equivalent(self, left: Any, right: Any) -> bool | None:
        """Check equivalence with CQL semantics (null ~ null = true)."""
        # null ~ null = true, null ~ x = false
        if left is None and right is None:
            return True
        if left is None or right is None:
            return False

        # Handle lists - compare element-wise with equivalence semantics
        if isinstance(left, list) and isinstance(right, list):
            # If lists have different lengths and either has nulls, result is null
            if len(left) != len(right):
                if any(item is None for item in left) or any(item is None for item in right):
                    return None
                return False
            # Compare element-wise - null ~ null = true
            return all(
                self._equivalent(left_item, right_item) for left_item, right_item in zip(left, right, strict=True)
            )

        if isinstance(left, CQLInterval) and isinstance(right, CQLInterval):
            return self._equivalent(left.start(), right.start()) and self._equivalent(left.end(), right.end())

        if isinstance(left, str) and isinstance(right, str):
            return " ".join(left.lower().split()) == " ".join(right.lower().split())

        if isinstance(left, Quantity) or is_temporal(left):
            return self._equals(left, right) is True

        if isinstance(left, CQLConcept) and isinstance(right, CQLConcept):
            return any(mine == theirs for mine in left.codes for theirs in right.codes)

        # Handle Code
        if isinstance(left, CQLCode) and isinstance(right, CQLCode):
            return left.equivalent(right)

        # Handle CodeableConcept (dict with 'coding') vs CQLCode
        if isinstance(left, dict) and "coding" in left and isinstance(right, CQLCode):
            codings = left.get("coding", [])
            return any(c.get("system") == right.system and c.get("code") == right.code for c in codings)
        if isinstance(right, dict) and "coding" in right and isinstance(left, CQLCode):
            codings = right.get("coding", [])
            return any(c.get("system") == left.system and c.get("code") == left.code for c in codings)

        values_are_equivalent: bool = left == right
        return values_are_equivalent

    # Type checking helpers
    def _check_type(self, value: Any, type_name: str) -> bool:
        """Report whether a value is of a type, a FHIR element being of the type it stands for."""
        if value is None:
            return False
        full_name = type_name.replace('"', "")
        name = full_name.lower().removeprefix("system.").removeprefix("fhir.")
        generic = re.fullmatch(r"(list|interval)<(.+)>", name)
        if generic is not None:
            kind, of = generic.groups()
            value = system_value(value)
            if kind == "list":
                return isinstance(value, list) and all(item is None or self._check_type(item, of) for item in value)
            return isinstance(value, CQLInterval) and all(
                bound is None or self._check_type(bound, of) for bound in (value.low, value.high)
            )
        if isinstance(value, dict):
            resource_type = value.get("resourceType")
            if resource_type is not None and str(resource_type).lower().removeprefix("fhir.") == name:
                return True
            value = system_value(value)
            if name == "period":
                return isinstance(value, CQLInterval) and is_temporal(_temporal_shape_of(value))
            if name in ("coding", "codeableconcept"):
                return isinstance(value, CQLCode if name == "coding" else CQLConcept)
        # Text in a document that states a date is one to a date type, and a string to a string type
        read = temporal_from_text(value) if isinstance(value, str) and name in _TEMPORAL_TYPES else value
        kinds: dict[str, type | tuple[type, ...]] = {
            **_TEMPORAL_TYPES,
            "integer": int,
            "decimal": (Decimal, float),
            "string": str,
            "boolean": bool,
            "quantity": Quantity,
            "code": CQLCode,
            "concept": CQLConcept,
            "ratio": CQLRatio,
            "any": object,
        }
        expected = kinds.get(name)
        if expected is None or (isinstance(read, bool) and name not in ("boolean", "any")):
            return False
        return isinstance(read, expected)

    def _cast_type(self, value: Any, type_name: str, strict: bool = False) -> Any:
        """Return a value as a type it is of: `as` tests a type and never converts to it.

        A value of another type is null, or with `cast` an error. An element whose type a document does not
        say, such as a Reference, is returned as it is.
        """
        if value is None:
            return None
        name = type_name.replace('"', "").lower().removeprefix("system.").removeprefix("fhir.")
        if self._check_type(value, type_name):
            if isinstance(value, str) and name in _TEMPORAL_TYPES:
                return temporal_from_text(value)
            return system_value(value) if name in ("quantity", "code", "concept") else value
        if name == "decimal" and isinstance(value, int) and not isinstance(value, bool):
            return Decimal(value)
        known = name in _NAMED_TYPES or name.startswith(("list<", "interval<"))
        if not known and not (isinstance(value, dict) and "resourceType" in value):
            return value
        if isinstance(value, dict) and name in ("resource", "domainresource", "element"):
            return value
        if strict:
            raise CQLError(f"cast: the value is not of type {type_name}")
        return None

    # =========================================================================
    # Phase 3: Date/Time Helpers
    # =========================================================================

    def _to_date(self, value: Any) -> date | None:
        """Convert a value to a Python date."""
        if value is None:
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, FHIRDate):
            return value.to_date()
        if isinstance(value, FHIRDateTime):
            dt = value.to_datetime()
            return dt.date() if dt else None
        return None

    def _to_datetime(self, value: Any) -> datetime | None:
        """Convert a value to a Python datetime."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime.combine(value, time(0, 0, 0))
        if isinstance(value, FHIRDateTime):
            return value.to_datetime()
        if isinstance(value, FHIRDate):
            d = value.to_date()
            return datetime.combine(d, time(0, 0, 0)) if d else None
        return None

    def _to_time(self, value: Any) -> time | None:
        """Convert a value to a Python time."""
        if value is None:
            return None
        if isinstance(value, time):
            return value
        if isinstance(value, FHIRTime):
            return value.to_time()
        return None

    def _get_patient_birthdate(self) -> date | None:
        """Get the patient's birthdate from context."""
        resource = self.context.resource
        if resource:
            birthdate = resource.get("birthDate")
            if birthdate:
                if isinstance(birthdate, str):
                    try:
                        return date.fromisoformat(birthdate[:10])
                    except ValueError:
                        return None
                if isinstance(birthdate, date):
                    return birthdate
                if isinstance(birthdate, FHIRDate):
                    return birthdate.to_date()
        return None

    def _calculate_age_in_years(self, birthdate: Any, as_of: Any) -> int | None:
        """Calculate age in years."""
        birth = self._to_date(birthdate)
        ref = self._to_date(as_of) if not isinstance(as_of, datetime) else as_of.date()
        if birth is None or ref is None:
            return None

        age = ref.year - birth.year
        if (ref.month, ref.day) < (birth.month, birth.day):
            age -= 1
        return age

    def _calculate_age_in_months(self, birthdate: Any, as_of: Any) -> int | None:
        """Calculate age in months."""
        birth = self._to_date(birthdate)
        ref = self._to_date(as_of) if not isinstance(as_of, datetime) else as_of.date()
        if birth is None or ref is None:
            return None

        months = (ref.year - birth.year) * 12 + (ref.month - birth.month)
        if ref.day < birth.day:
            months -= 1
        return months

    def _calculate_age_in_weeks(self, birthdate: Any, as_of: Any) -> int | None:
        """Calculate age in weeks."""
        birth = self._to_date(birthdate)
        ref = self._to_date(as_of) if not isinstance(as_of, datetime) else as_of.date()
        if birth is None or ref is None:
            return None

        delta = ref - birth
        return delta.days // 7

    def _calculate_age_in_days(self, birthdate: Any, as_of: Any) -> int | None:
        """Calculate age in days."""
        birth = self._to_date(birthdate)
        ref = self._to_date(as_of) if not isinstance(as_of, datetime) else as_of.date()
        if birth is None or ref is None:
            return None

        delta = ref - birth
        return delta.days

    def _age(self, args: list[Any], unit: str) -> Any:
        """Return the age a birth date gives at a date, which is today where the call names none."""
        born, at = point_value(args[0]) if args else None, point_value(args[1]) if len(args) > 1 else self._get_now()
        if born is None or at is None:
            return None
        if isinstance(as_fhir_temporal(born), FHIRDate):
            at = as_fhir_temporal(at)
            at = FHIRDate(year=at.year, month=at.month, day=at.day)
        return self._distance(born, at, unit, units_between)

    def _distance(
        self, start: Any, end: Any, unit: str, count: Callable[[Any, Any, str], int]
    ) -> int | CQLInterval[Any] | None:
        """Return how many of a unit lie between two points, as `count` counts them.

        A point that does not state the unit gives the interval of the distances there can be.
        """
        counted = duration_unit(unit.lower())
        if counted is None or not is_temporal(start) or not is_temporal(end):
            return None
        if self._has_precision_uncertainty(start, end, counted):
            return self._date_diff_uncertain(start, end, counted)
        return count(start, end, counted)

    def _has_precision_uncertainty(self, start: Any, end: Any, precision: str) -> bool:
        """Check if there's precision uncertainty for the given calculation.

        Returns True if either operand lacks the precision required for an
        exact calculation at the specified precision level.
        """
        precision_lower = precision.lower().rstrip("s")  # Normalize: "days" -> "day"

        # Map precision to required attribute
        precision_attrs = {
            "year": [],  # year is always present
            "month": ["month"],
            "day": ["month", "day"],
            "hour": ["month", "day", "hour"],
            "minute": ["month", "day", "hour", "minute"],
            "second": ["month", "day", "hour", "minute", "second"],
            "millisecond": ["month", "day", "hour", "minute", "second", "millisecond"],
        }

        required_attrs = precision_attrs.get(precision_lower, [])
        if not required_attrs:
            return False

        for value in [start, end]:
            if isinstance(value, (FHIRDate, FHIRDateTime)):
                for attr in required_attrs:
                    if getattr(value, attr, None) is None:
                        return True
            # Python date/datetime always have full precision
        return False

    def _date_diff_uncertain(self, start: Any, end: Any, precision: str) -> CQLInterval | None:
        """Calculate duration with uncertainty, returning an interval.

        When operands have imprecise components, calculates the minimum and
        maximum possible values and returns them as an interval.
        """
        precision_lower = precision.lower().rstrip("s")

        # Get the min/max datetime for each operand
        start_min, start_max = self._get_datetime_bounds(start)
        end_min, end_max = self._get_datetime_bounds(end)

        if start_min is None or start_max is None or end_min is None or end_max is None:
            return None

        # Calculate min and max differences
        # For "X days between A and B":
        # - Minimum: calculate with start at its max and end at its min
        # - Maximum: calculate with start at its min and end at its max
        min_diff = self._calculate_diff_between_datetimes(start_max, end_min, precision_lower)
        max_diff = self._calculate_diff_between_datetimes(start_min, end_max, precision_lower)

        if min_diff is None or max_diff is None:
            return None

        # Ensure min <= max
        if min_diff > max_diff:
            min_diff, max_diff = max_diff, min_diff

        return CQLInterval(low=min_diff, high=max_diff)

    def _get_datetime_bounds(self, value: Any) -> tuple[datetime | None, datetime | None]:
        """Get the minimum and maximum possible datetime for a value with uncertain components."""
        import calendar

        if isinstance(value, datetime):
            return (value, value)
        if isinstance(value, date):
            dt = datetime.combine(value, time())
            return (dt, dt)

        if isinstance(value, FHIRDateTime):
            year = value.year
            month = value.month
            day = value.day
            hour = value.hour
            minute = value.minute
            second = value.second
            ms = value.millisecond

            # Calculate min datetime (use earliest possible values for None)
            min_month = month if month is not None else 1
            min_day = day if day is not None else 1
            min_hour = hour if hour is not None else 0
            min_minute = minute if minute is not None else 0
            min_second = second if second is not None else 0
            min_ms = ms if ms is not None else 0

            min_dt = datetime(year, min_month, min_day, min_hour, min_minute, min_second, min_ms * 1000)

            # Calculate max datetime (use latest possible values for None)
            max_month = month if month is not None else 12
            if day is not None:
                max_day = day
            else:
                # Last day of the month
                _, last_day = calendar.monthrange(year, max_month)
                max_day = last_day
            max_hour = hour if hour is not None else 23
            max_minute = minute if minute is not None else 59
            max_second = second if second is not None else 59
            max_ms = ms if ms is not None else 999

            max_dt = datetime(year, max_month, max_day, max_hour, max_minute, max_second, max_ms * 1000)

            return (min_dt, max_dt)

        if isinstance(value, FHIRDate):
            year = value.year
            month = value.month
            day = value.day

            min_month = month if month is not None else 1
            min_day = day if day is not None else 1
            min_dt = datetime(year, min_month, min_day)

            max_month = month if month is not None else 12
            if day is not None:
                max_day = day
            else:
                _, last_day = calendar.monthrange(year, max_month)
                max_day = last_day
            max_dt = datetime(year, max_month, max_day, 23, 59, 59, 999000)

            return (min_dt, max_dt)

        return (None, None)

    def _calculate_diff_between_datetimes(self, start: datetime, end: datetime, precision: str) -> int | None:
        """Calculate the difference between two exact datetimes at the given precision.

        For uncertainty calculations, this counts calendar boundaries rather than
        complete periods. For example, "months between Dec and May" = 5 months.
        """
        if precision == "year":
            # Count calendar year boundaries
            return end.year - start.year

        if precision == "month":
            # Count calendar month boundaries
            return (end.year - start.year) * 12 + (end.month - start.month)

        if precision == "day":
            delta = end.date() - start.date()
            return delta.days

        if precision == "hour":
            delta = end - start
            return int(delta.total_seconds() // 3600)

        if precision == "minute":
            delta = end - start
            return int(delta.total_seconds() // 60)

        if precision == "second":
            delta = end - start
            return int(delta.total_seconds())

        if precision == "millisecond":
            delta = end - start
            return int(delta.total_seconds() * 1000)

        return None

    def _to_datetime_with_defaults(self, value: Any, preserve_local: bool = False) -> datetime | None:
        """Convert to datetime using defaults for missing precision.

        Args:
            value: The value to convert
            preserve_local: If True, preserve local time without UTC conversion
        """
        if isinstance(value, datetime):
            if preserve_local:
                return value.replace(tzinfo=None)
            return value
        if isinstance(value, date):
            return datetime.combine(value, time())
        if isinstance(value, FHIRDateTime):
            dt = datetime(
                value.year,
                value.month or 1,
                value.day or 1,
                value.hour or 0,
                value.minute or 0,
                value.second or 0,
                (value.millisecond or 0) * 1000,
            )
            # Apply timezone offset to normalize to UTC (unless preserving local time)
            if not preserve_local and value.tz_offset:
                offset_minutes = self._parse_tz_offset(value.tz_offset)
                if offset_minutes is not None:
                    # Subtract offset to convert to UTC
                    dt = dt - timedelta(minutes=offset_minutes)
            return dt
        if isinstance(value, FHIRDate):
            return datetime(value.year, value.month or 1, value.day or 1)
        if isinstance(value, FHIRTime):
            # Use epoch date (1970-01-01) for time-only values
            return datetime(
                1970,
                1,
                1,
                value.hour or 0,
                value.minute or 0,
                value.second or 0,
                (value.millisecond or 0) * 1000,
            )
        if isinstance(value, time):
            return datetime.combine(date(1970, 1, 1), value)
        return None

    def _parse_tz_offset(self, tz_offset: str) -> int | None:
        """Parse timezone offset string to minutes from UTC.

        Examples: "Z" -> 0, "+05:00" -> 300, "-06.0" -> -360
        """
        if tz_offset == "Z":
            return 0
        # Handle formats like "+05:00", "-08:00", "-6.0"
        import re

        # Match +/-HH:MM or +/-H.H format
        match = re.match(r"^([+-])(\d{1,2})(?::(\d{2})|\.(\d+))?$", tz_offset)
        if match:
            sign = 1 if match.group(1) == "+" else -1
            hours = int(match.group(2))
            if match.group(3):  # :MM format
                minutes = int(match.group(3))
            elif match.group(4):  # .H format (fractional hours)
                minutes = int(float("0." + match.group(4)) * 60)
            else:
                minutes = 0
            return sign * (hours * 60 + minutes)
        return None

    def _add_to_date(self, d: date, value: int, unit: str) -> date | None:
        """Add duration to a date."""
        if unit == "year":
            new_year = d.year + value
            # Validate year range (1-9999 per CQL spec)
            if new_year < 1 or new_year > 9999:
                raise CQLError(f"DateTime arithmetic result year {new_year} out of range (1-9999)")
            try:
                return d.replace(year=new_year)
            except ValueError:
                # Handle Feb 29 -> Feb 28 for non-leap years
                return d.replace(year=new_year, day=28)
        elif unit == "month":
            month = d.month + value
            year = d.year + (month - 1) // 12
            month = ((month - 1) % 12) + 1
            # Validate year range (1-9999 per CQL spec)
            if year < 1 or year > 9999:
                raise CQLError(f"DateTime arithmetic result year {year} out of range (1-9999)")
            try:
                return d.replace(year=year, month=month)
            except ValueError:
                # Handle day overflow (e.g., Jan 31 + 1 month)
                import calendar

                max_day = calendar.monthrange(year, month)[1]
                return d.replace(year=year, month=month, day=min(d.day, max_day))
        elif unit == "week":
            result = d + timedelta(weeks=value)
            if result.year < 1 or result.year > 9999:
                raise CQLError(f"DateTime arithmetic result year {result.year} out of range (1-9999)")
            return result
        elif unit == "day":
            result = d + timedelta(days=value)
            if result.year < 1 or result.year > 9999:
                raise CQLError(f"DateTime arithmetic result year {result.year} out of range (1-9999)")
            return result
        return None

    # =========================================================================
    # Missing Expression Terms (Phase 8)
    # =========================================================================

    def visitAggregateExpressionTerm(self, ctx: cqlParser.AggregateExpressionTermContext) -> Any:
        """Visit aggregate expression term (distinct/flatten as expression)."""
        # Get the operation (first token: 'distinct' or 'flatten')
        op = _node_text(ctx.getChild(0)).lower()
        expr = ctx.expression()
        value = self.visit(expr)

        if op == "distinct":
            if isinstance(value, list):
                seen: list[Any] = []
                for item in value:
                    # Skip null values per CQL spec
                    if item is None:
                        continue
                    if item not in seen:
                        seen.append(item)
                return seen
            return value

        elif op == "flatten":
            if isinstance(value, list):
                result: list[Any] = []
                for item in value:
                    if isinstance(item, list):
                        result.extend(item)
                    else:
                        result.append(item)
                return result
            return value

        return value

    def visitElementExtractorExpressionTerm(self, ctx: cqlParser.ElementExtractorExpressionTermContext) -> Any:
        """Visit element extractor expression (singleton from X)."""
        expr = ctx.expressionTerm()
        value = self.visit(expr)

        if isinstance(value, list):
            if len(value) == 0:
                return None
            elif len(value) == 1:
                return value[0]
            else:
                raise CQLError("singleton from requires a list with at most one element")
        return value

    def visitPointExtractorExpressionTerm(self, ctx: cqlParser.PointExtractorExpressionTermContext) -> Any:
        """Visit point extractor expression (point from Interval)."""
        expr = ctx.expressionTerm()
        value = system_value(self.visit(expr))

        if isinstance(value, CQLInterval):
            return _point_from(value)
        return None

    def visitSuccessorExpressionTerm(self, ctx: cqlParser.SuccessorExpressionTermContext) -> Any:
        """Visit successor expression (successor of X)."""
        return successor(self.visit(ctx.expressionTerm()))

    def visitPredecessorExpressionTerm(self, ctx: cqlParser.PredecessorExpressionTermContext) -> Any:
        """Visit predecessor expression (predecessor of X)."""
        return predecessor(self.visit(ctx.expressionTerm()))

    def visitConversionExpressionTerm(self, ctx: cqlParser.ConversionExpressionTermContext) -> Any:
        """Visit conversion expression (convert X to Y)."""
        expr = ctx.expression()
        value = system_value(self.visit(expr))

        if value is None:
            return None

        # Check if converting to a type specifier or unit
        type_spec = ctx.typeSpecifier()
        unit = ctx.unit()

        if type_spec:
            # Type conversion
            type_name = type_spec.getText()
            return self._convert_to_type(value, type_name)

        if unit:
            # Unit conversion for quantities
            unit_text = self._unquote_string(unit.getText())
            if isinstance(value, Quantity):
                return value.converted_to(unit_text)
            elif isinstance(value, (int, float, Decimal)):
                return Quantity(value=Decimal(str(value)), unit=unit_text)

        return value

    def _convert_to_type(self, value: Any, type_name: str) -> Any:
        """Convert a value to the specified type.

        Note: CQL 'convert' raises errors for invalid conversions,
        unlike ToX functions which return null.
        """
        from dhis2w_fhir_engine.evaluation.exceptions import CQLError

        type_lower = type_name.lower()

        if type_lower == "string":
            return str(value) if value is not None else None

        if type_lower == "integer":
            try:
                # Check if string is a valid integer format
                if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
                    raise CQLError(f"Cannot convert '{value}' to Integer")
                return int(value)
            except (ValueError, TypeError) as e:
                raise CQLError(f"Cannot convert '{value}' to Integer") from e

        if type_lower == "decimal":
            try:
                return Decimal(str(value))
            except (ValueError, TypeError, InvalidOperation) as e:
                raise CQLError(f"Cannot convert '{value}' to Decimal") from e

        if type_lower == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lower = value.lower()
                if lower in ("true", "t", "yes", "y", "1"):
                    return True
                if lower in ("false", "f", "no", "n", "0"):
                    return False
                raise CQLError(f"Cannot convert '{value}' to Boolean")
            raise CQLError("Cannot convert value to Boolean")

        if type_lower == "date":
            date_result = self._to_fhir_date(value)
            if date_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to Date")
            return date_result

        if type_lower == "datetime":
            datetime_result = self._to_fhir_datetime(value)
            if datetime_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to DateTime")
            return datetime_result

        if type_lower == "time":
            time_result = self._to_fhir_time(value)
            if time_result is None and value is not None:
                raise CQLError(f"Cannot convert '{value}' to Time")
            return time_result

        if type_lower == "quantity":
            if isinstance(value, Quantity):
                return value
            if isinstance(value, (int, float, Decimal)):
                return Quantity(value=Decimal(str(value)), unit="1")
            raise CQLError(f"Cannot convert '{value}' to Quantity")

        return value

    def _to_fhir_date(self, value: Any) -> FHIRDate | None:
        """Convert value to FHIRDate."""
        if isinstance(value, FHIRDate):
            return value
        if isinstance(value, date):
            return FHIRDate(year=value.year, month=value.month, day=value.day)
        if isinstance(value, str):
            # Use FHIRDate.parse which validates format
            return FHIRDate.parse(value)
        return None

    def _to_fhir_datetime(self, value: Any) -> FHIRDateTime | None:
        """Convert value to FHIRDateTime."""
        if isinstance(value, FHIRDateTime):
            return value
        if isinstance(value, datetime):
            return FHIRDateTime(
                year=value.year,
                month=value.month,
                day=value.day,
                hour=value.hour,
                minute=value.minute,
                second=value.second,
                millisecond=value.microsecond // 1000,
            )
        if isinstance(value, str):
            # Use FHIRDateTime.parse which validates format and raises errors for malformed input
            return FHIRDateTime.parse(value)
        return None

    def _to_fhir_time(self, value: Any) -> FHIRTime | None:
        """Convert value to FHIRTime."""
        if isinstance(value, FHIRTime):
            return value
        if isinstance(value, time):
            return FHIRTime(
                hour=value.hour,
                minute=value.minute,
                second=value.second,
                millisecond=value.microsecond // 1000,
            )
        if isinstance(value, str):
            # Use FHIRTime.parse which validates format and raises errors for malformed input
            return FHIRTime.parse(value)
        return None

    def visitDurationExpressionTerm(self, ctx: cqlParser.DurationExpressionTermContext) -> Any:
        """Visit duration expression (duration in X of Interval)."""
        # Get the precision (pluralDateTimePrecision)
        precision = _node_text(ctx.pluralDateTimePrecision()).lower()
        expr = ctx.expressionTerm()
        interval = system_value(self.visit(expr))

        if not isinstance(interval, CQLInterval):
            return None

        start, end = interval.start(), interval.end()
        return None if start is None or end is None else self._distance(start, end, precision, units_between)

    def visitDifferenceExpressionTerm(self, ctx: cqlParser.DifferenceExpressionTermContext) -> Any:
        """Visit difference expression (difference in X of Interval)."""
        # Get the precision
        precision = _node_text(ctx.pluralDateTimePrecision()).lower()
        expr = ctx.expressionTerm()
        interval = system_value(self.visit(expr))

        if not isinstance(interval, CQLInterval):
            return None

        start, end = interval.start(), interval.end()
        return None if start is None or end is None else self._distance(start, end, precision, boundaries_crossed)

    def visitTypeExtentExpressionTerm(self, ctx: cqlParser.TypeExtentExpressionTermContext) -> Any:
        """Visit type extent expression (minimum/maximum Type)."""
        # Get the extent (minimum or maximum)
        extent = _node_text(ctx.getChild(0)).lower()
        type_spec = ctx.namedTypeSpecifier()
        type_name = type_spec.getText().lower() if type_spec else ""

        if extent == "minimum":
            return self._get_type_minimum(type_name)
        elif extent == "maximum":
            return self._get_type_maximum(type_name)

        return None

    def _get_type_minimum(self, type_name: str) -> Any:
        """Get the minimum value for a type."""
        if type_name == "integer":
            return -(2**31)  # CQL Integer is 32-bit
        elif type_name == "long":
            return -(2**63)  # CQL Long is 64-bit
        elif type_name == "decimal":
            # CQL Decimal: -(10^28 - 10^-8) = -9999999999999999999999999999.99999999
            return Decimal("-9999999999999999999999999999.99999999")
        elif type_name == "date":
            return FHIRDate(year=1, month=1, day=1)
        elif type_name == "datetime":
            return FHIRDateTime(year=1, month=1, day=1, hour=0, minute=0, second=0, millisecond=0)
        elif type_name == "time":
            return FHIRTime(hour=0, minute=0, second=0, millisecond=0)
        elif type_name == "quantity":
            return Quantity(value=Decimal("-9999999999999999999999999999.99999999"), unit="1")
        return None

    def _get_type_maximum(self, type_name: str) -> Any:
        """Get the maximum value for a type."""
        if type_name == "integer":
            return 2**31 - 1  # CQL Integer is 32-bit
        elif type_name == "long":
            return 2**63 - 1  # CQL Long is 64-bit
        elif type_name == "decimal":
            # CQL Decimal: (10^28 - 10^-8) = 9999999999999999999999999999.99999999
            return Decimal("9999999999999999999999999999.99999999")
        elif type_name == "date":
            return FHIRDate(year=9999, month=12, day=31)
        elif type_name == "datetime":
            return FHIRDateTime(year=9999, month=12, day=31, hour=23, minute=59, second=59, millisecond=999)
        elif type_name == "time":
            return FHIRTime(hour=23, minute=59, second=59, millisecond=999)
        elif type_name == "quantity":
            return Quantity(value=Decimal("9999999999999999999999999999.99999999"), unit="1")
        return None

    def _expand_to_intervals(self, interval: CQLInterval[Any], per: Any) -> list[CQLInterval[Any]]:
        """Expand one interval of a list into the intervals of one step each that fit in it."""
        first, last = interval.first_point(), interval.last_point()
        step = 1 if per is None else per.value if isinstance(per, Quantity) else per
        if not (isinstance(first, int) and isinstance(last, int)) or step != int(step):
            return [
                item if isinstance(item, CQLInterval) else CQLInterval(low=item, high=item)
                for item in self._expand_interval(interval, per)
            ]
        size = int(step)
        if size < 1:
            return []
        return [CQLInterval(low=low, high=low + size - 1) for low in range(first, last - size + 2, size)]

    def _expand_interval(self, interval: CQLInterval[Any], per: Any = None) -> list[Any]:
        """Expand an interval into a list of points or unit intervals."""
        if interval.low is None or interval.high is None:
            return []

        # For integer intervals without per, expand to individual values
        if isinstance(interval.low, int) and isinstance(interval.high, int):
            start = interval.low if interval.low_closed else interval.low + 1
            end = interval.high if interval.high_closed else interval.high - 1
            if per is None:
                return list(range(start, end + 1))
            else:
                # With per, expand with step
                step = per.value if isinstance(per, Quantity) else Decimal(str(per))
                if step >= 1:
                    return list(range(start, end + 1, int(step)))
                else:
                    # Decimal step - convert to decimal interval and use decimal expansion
                    decimal_interval: CQLInterval[Decimal] = CQLInterval(
                        low=Decimal(str(interval.low)),
                        high=Decimal(str(interval.high)),
                        low_closed=interval.low_closed,
                        high_closed=interval.high_closed,
                    )
                    return self._expand_decimal_interval(decimal_interval, per)

        # For decimal intervals with per
        if isinstance(interval.low, Decimal) and per is not None:
            return self._expand_decimal_interval(interval, per)

        # For date intervals with a per quantity
        if isinstance(interval.low, (date, FHIRDate, FHIRDateTime)) and per is not None:
            return self._expand_date_interval(interval, per)

        # For time intervals with a per quantity
        if isinstance(interval.low, FHIRTime) and per is not None:
            return self._expand_time_interval(interval, per)

        return []

    def _expand_date_interval(self, interval: CQLInterval[Any], per: Any) -> list[CQLInterval[Any]]:
        """Expand a date interval by a given period, returning unit intervals."""
        low = self._to_date(interval.low)
        high = self._to_date(interval.high)
        if low is None or high is None:
            return []

        # Determine the unit from per (could be Quantity or string)
        if isinstance(per, Quantity):
            unit = per.unit.rstrip("s")
            step = int(per.value)
        elif isinstance(per, str):
            unit = per.rstrip("s")
            step = 1
        else:
            return []

        result: list[CQLInterval[Any]] = []
        current = low if interval.low_closed else self._add_to_date(low, 1, unit)

        while current and current <= high:
            if current < high or interval.high_closed:
                # Create a unit interval [current, end_of_period]
                end_of_period = self._add_to_date(current, step, unit)
                if end_of_period:
                    end_of_period = self._add_to_date(end_of_period, -1, "day")  # Subtract 1 day
                if end_of_period is None:
                    end_of_period = current
                # Don't go past the high bound
                if end_of_period > high:
                    end_of_period = high

                current_fhir = FHIRDate(year=current.year, month=current.month, day=current.day)
                end_fhir = FHIRDate(year=end_of_period.year, month=end_of_period.month, day=end_of_period.day)
                result.append(CQLInterval(low=current_fhir, high=end_fhir, low_closed=True, high_closed=True))

            next_date = self._add_to_date(current, step, unit)
            if next_date is None or next_date <= current:
                break
            current = next_date

        return result

    def _expand_decimal_interval(self, interval: CQLInterval[Any], per: Any) -> list[CQLInterval[Any]]:
        """Expand a decimal interval by a given step, returning unit intervals."""
        low = Decimal(str(interval.low))
        high = Decimal(str(interval.high))

        step = Decimal(str(per.value)) if isinstance(per, Quantity) else Decimal(str(per))
        if step <= 0:
            return []

        # For integer values with decimal step, expand within the integer range
        # e.g., Interval[10, 10] per 0.1 -> 10.0, 10.1, ..., 10.9 (up to but not including 11)
        if step < 1 and low == high and low == low.to_integral_value():
            # Integer point - expand to all decimal values within that integer
            high = low + 1 - step

        result: list[CQLInterval[Any]] = []
        current = low if interval.low_closed else low + step

        while current <= high:
            if current < high or interval.high_closed:
                # For decimal, create point intervals [current, current]
                result.append(CQLInterval(low=current, high=current, low_closed=True, high_closed=True))
            current += step

        return result

    def _expand_time_interval(self, interval: CQLInterval[Any], per: Any) -> list[CQLInterval[Any]]:
        """Expand a time interval by a given period, returning unit intervals."""
        low = interval.low
        high = interval.high

        if isinstance(per, Quantity):
            unit = per.unit.rstrip("s")
            step = int(per.value)
        elif isinstance(per, str):
            unit = per.rstrip("s")
            step = 1
        else:
            return []

        # Type narrowing - ensure low and high are not None (checked above)
        if low is None or high is None:
            return []

        # Check if the interval has sufficient precision for the given step
        # If expanding by minute but the interval doesn't have minute precision, return empty
        if unit == "minute" and (getattr(low, "minute", None) is None or getattr(high, "minute", None) is None):
            return []
        if unit == "second" and (getattr(low, "second", None) is None or getattr(high, "second", None) is None):
            return []
        if unit == "millisecond" and (
            getattr(low, "millisecond", None) is None or getattr(high, "millisecond", None) is None
        ):
            return []

        # Convert to milliseconds for easy arithmetic
        low_ms = (
            (low.hour * 3600000)
            + ((getattr(low, "minute", 0) or 0) * 60000)
            + ((getattr(low, "second", 0) or 0) * 1000)
            + (getattr(low, "millisecond", 0) or 0)
        )
        high_ms = (
            (high.hour * 3600000)
            + ((getattr(high, "minute", 0) or 0) * 60000)
            + ((getattr(high, "second", 0) or 0) * 1000)
            + (getattr(high, "millisecond", 0) or 0)
        )

        # Determine step in milliseconds
        if unit == "hour":
            step_ms = step * 3600000
        elif unit == "minute":
            step_ms = step * 60000
        elif unit == "second":
            step_ms = step * 1000
        elif unit == "millisecond":
            step_ms = step
        else:
            return []

        result: list[CQLInterval[Any]] = []
        current_ms = low_ms if interval.low_closed else low_ms + step_ms

        while current_ms <= high_ms:
            if current_ms < high_ms or interval.high_closed:
                # Create unit interval at hour precision
                hour = current_ms // 3600000
                current_time = FHIRTime(hour=hour, minute=None, second=None, millisecond=None)
                result.append(CQLInterval(low=current_time, high=current_time, low_closed=True, high_closed=True))
            current_ms += step_ms

        return result

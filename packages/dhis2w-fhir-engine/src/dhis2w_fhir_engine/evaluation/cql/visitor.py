"""CQL Evaluator Visitor.

This module implements the ANTLR visitor pattern for CQL evaluation.
It walks the parse tree and evaluates expressions.
"""

# Every visit method here overrides one on the generated ANTLR base class, whose methods carry no
# annotations and therefore read as returning `None`. A checker sees each typed override as widening
# that return type. The rule is switched off for the whole module because the mismatch is inherent to
# the generated base class; every other diagnostic stays on.
# pyright: reportIncompatibleMethodOverride=false

import re
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ...generated.cql.cqlParser import cqlParser
from ...generated.cql.cqlVisitor import cqlVisitor
from ..exceptions import CQLError
from ..points import (
    boundaries_crossed,
    predecessor,
    successor,
)
from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from .context import CQLContext
from .fhir_values import CHOICE_ELEMENT_NAMES, declared_value, member_of, system_value
from .functions import get_registry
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
from .literals import unquoted
from .operators import CQLOperators, coerce_temporal_operands, ordered_by
from .timing import quantity_of_phrase, read_timing_phrase
from .types import CQLCode, CQLConcept, CQLInterval, CQLRatio, CQLTuple


def _source_text(ctx: Any) -> str:
    """Return a phrase as it is written, with the spaces between its words."""
    return " ".join(_source_text(child) if child.getChildCount() else child.getText() for child in ctx.getChildren())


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


#: `AgeInYears()`, `AgeInMonthsAt(date)`, `CalculateAgeInDays(birthDate)`, `CalculateAgeInWeeksAt(birthDate, date)`.
_AGE_FUNCTION = re.compile(r"(?P<of>calculate)?agein(?P<unit>years|months|weeks|days|hours|minutes|seconds)(at)?")


def _members_of(item: Any, name: str) -> list[Any]:
    """Return the members an item of a list holds under a name, a list of them one by one."""
    if isinstance(item, list):
        return [member for inner in item for member in _members_of(inner, name)]
    member = member_of(item, name)
    return member if isinstance(member, list) else [member]


def _is_descending(direction: Any) -> bool:
    """Report whether a sort direction is `desc` or `descending`."""
    return direction is not None and _node_text(direction).lower().startswith("desc")


def _stated[Moment](moment: Moment | None, literal: Any) -> Moment:
    """Return the date or time a literal states.

    Raises:
        CQLError: There is no such date or time, `@2012-02-30`
    """
    if moment is None:
        raise CQLError(f"There is no date or time {_node_text(literal)}")
    return moment


class CQLEvaluatorVisitor(CQLOperators, cqlVisitor):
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

    def _get_now(self) -> datetime:
        """Return the moment the evaluation is made at, which is one moment however often it is asked for."""
        return self.context.evaluated_at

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
            version = unquoted(version_ctx.getText())

        return name, version

    def visitUsingDefinition(self, ctx: cqlParser.UsingDefinitionContext) -> UsingDefinition:
        """Visit using definition."""
        # UsingDefinition uses qualifiedIdentifier for the model name
        model_id = ctx.qualifiedIdentifier()
        model = self._get_identifier_text(model_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        return UsingDefinition(model=model, version=version)

    def visitIncludeDefinition(self, ctx: cqlParser.IncludeDefinitionContext) -> IncludeDefinition:
        """Visit include definition."""
        lib_id = ctx.qualifiedIdentifier()
        library = self._get_identifier_text(lib_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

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
        cs_id = unquoted(_node_text(ctx.codesystemId()))

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        return CodeSystemDefinition(name=name, id=cs_id, version=version)

    def visitValuesetDefinition(self, ctx: cqlParser.ValuesetDefinitionContext) -> ValueSetDefinition:
        """Visit valueset definition."""
        name = self._get_identifier_text(ctx.identifier())
        vs_id = unquoted(_node_text(ctx.valuesetId()))

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        codesystems: list[str] = []
        cs_ctx = ctx.codesystems()
        if cs_ctx:
            for cs_id in _rule_contexts(cs_ctx.codesystemIdentifier()):
                codesystems.append(self._get_identifier_text(cs_id))

        return ValueSetDefinition(name=name, id=vs_id, version=version, codesystems=codesystems)

    def visitCodeDefinition(self, ctx: cqlParser.CodeDefinitionContext) -> CodeDefinition:
        """Visit code definition."""
        name = self._get_identifier_text(ctx.identifier())
        code = unquoted(_node_text(ctx.codeId()))
        codesystem = self._get_identifier_text(ctx.codesystemIdentifier())

        display = None
        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            display = unquoted(_node_text(display_ctx.STRING()))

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
            display = unquoted(_node_text(display_ctx.STRING()))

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
        return unquoted(ctx.getText())

    def visitSimpleStringLiteral(self, ctx: cqlParser.SimpleStringLiteralContext) -> str:
        """Visit a simple string literal (used in starting clause)."""
        return unquoted(ctx.getText())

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

    def visitDateTimeLiteral(self, ctx: cqlParser.DateTimeLiteralContext) -> FHIRDateTime:
        """Visit a datetime literal (@YYYY-MM-DDThh:mm:ss)."""
        return _stated(FHIRDateTime.parse(ctx.getText()), ctx)

    def visitDateLiteral(self, ctx: cqlParser.DateLiteralContext) -> FHIRDate:
        """Visit a date literal (@YYYY-MM-DD)."""
        text = ctx.getText()
        # Remove @ prefix
        if text.startswith("@"):
            text = text[1:]
        return _stated(FHIRDate.parse(text), ctx)

    def visitTimeLiteral(self, ctx: cqlParser.TimeLiteralContext) -> FHIRTime:
        """Visit a time literal (@Thh:mm:ss)."""
        text = ctx.getText()
        # Remove @T prefix
        if text.startswith("@T"):
            text = text[2:]
        elif text.startswith("@"):
            text = text[1:]
        return _stated(FHIRTime.parse(text), ctx)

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
            unit = unquoted(unit_ctx.getText())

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

        return self.interval(low, high, low_closed=low_closed, high_closed=high_closed)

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

        elements = {
            self._get_identifier_text(element.referentialIdentifier()): self.visit(element.expression())
            for element in _rule_contexts(ctx.instanceElementSelector())
        }
        return self.instance(type_name.replace('"', ""), elements)

    def visitCodeSelectorTerm(self, ctx: cqlParser.CodeSelectorTermContext) -> CQLCode:
        """Visit code selector term."""
        code_value: CQLCode = self.visit(ctx.codeSelector())
        return code_value

    def visitCodeSelector(self, ctx: cqlParser.CodeSelectorContext) -> CQLCode:
        """Visit code selector (Code 'code' from "system")."""
        code = unquoted(_node_text(ctx.STRING()))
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
            display = unquoted(_node_text(display_ctx.STRING()))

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
            display = unquoted(_node_text(display_ctx.STRING()))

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
            return self.add(left, right)
        elif op == "-":
            return self.subtract(left, right)

        return None

    def visitMultiplicationExpressionTerm(self, ctx: cqlParser.MultiplicationExpressionTermContext) -> Any:
        """Visit multiplication/division expression."""
        left = self.visit(ctx.expressionTerm(0))
        right = self.visit(ctx.expressionTerm(1))
        op = _node_text(ctx.getChild(1))

        if left is None or right is None:
            return None

        if op == "*":
            return self.multiply(left, right)
        elif op == "/":
            return self.divide(left, right)
        elif op == "div":
            return self.truncated_divide(left, right)
        elif op == "mod":
            return self.modulo(left, right)

        return None

    def visitPowerExpressionTerm(self, ctx: cqlParser.PowerExpressionTermContext) -> Any:
        """Visit power expression (x ^ y)."""
        return self.power(self.visit(ctx.expressionTerm(0)), self.visit(ctx.expressionTerm(1)))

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
        return self.negated(value) if op == "-" else value

    # =========================================================================
    # Boolean Operations
    # =========================================================================

    def visitAndExpression(self, ctx: cqlParser.AndExpressionContext) -> bool | None:
        """Visit AND expression with three-valued logic."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        return self.three_valued_and(left, right)

    def visitOrExpression(self, ctx: cqlParser.OrExpressionContext) -> bool | None:
        """Visit OR/XOR expression with three-valued logic."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        op = _node_text(ctx.getChild(1)).lower()

        if op == "or":
            return self.three_valued_or(left, right)
        elif op == "xor":
            return self.three_valued_xor(left, right)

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
        return self.three_valued_implies(left, right)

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
        return self.equality(self.visit(ctx.expression(0)), self.visit(ctx.expression(1)), _node_text(ctx.getChild(1)))

    def visitInequalityExpression(self, ctx: cqlParser.InequalityExpressionContext) -> bool | None:
        """Visit inequality expression (<, <=, >, >=)."""
        return self.inequality(
            self.visit(ctx.expression(0)), self.visit(ctx.expression(1)), _node_text(ctx.getChild(1))
        )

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
                if self.equals(comparand, when_value):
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

        if isinstance(target, list):
            return [member for item in target for member in _members_of(item, name) if member is not None]
        return member_of(target, name)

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
        """Visit membership expression (in, contains), with the precision it compares dates to."""
        left = self.visit(ctx.expression(0))
        right = self.visit(ctx.expression(1))
        element, container = (left, right) if _node_text(ctx.getChild(1)).lower() == "in" else (right, left)
        specifier = ctx.dateTimePrecisionSpecifier()
        precision = None if specifier is None else _node_text(specifier.dateTimePrecision()).lower()
        return self.membership(element, container, precision)

    def visitBetweenExpression(self, ctx: cqlParser.BetweenExpressionContext) -> bool | None:
        """Visit between expression (x between y and z)."""
        value = self.visit(ctx.expression())
        expressions = _rule_contexts(ctx.expressionTerm())
        low = self.visit(expressions[0])
        high = self.visit(expressions[1])

        if value is None or low is None or high is None:
            return None

        value, _ = coerce_temporal_operands(value, low, "between")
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
            return self.check_type(value, type_name)
        elif op == "as":
            return self.cast_type(value, type_name)

        return value

    def visitCastExpression(self, ctx: cqlParser.CastExpressionContext) -> Any:
        """Visit cast expression."""
        value = self.visit(ctx.expression())
        type_name = _node_text(ctx.typeSpecifier())
        return self.cast_type(value, type_name, strict=True)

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
        results, is_list = self._process_query_sources(source_clause)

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
            else:
                results = [CQLTuple(elements=dict(row)) for row in results]

        if not is_list:
            # A query over one thing that is no list answers with one, or null where it is filtered out
            return results[0] if results else None

        # Apply sort clause
        sort_clause = ctx.sortClause()
        if sort_clause:
            results = self._apply_sort_clause(results, sort_clause)

        return results

    def _process_query_sources(self, ctx: cqlParser.SourceClauseContext) -> tuple[list[Any], bool]:
        """Return a row for each combination of the sources' items, and whether any source is a list."""
        results: list[dict[str, Any]] | None = None
        is_list = False

        for alias_def in _rule_contexts(ctx.aliasedQuerySource()):
            source = alias_def.querySource()
            alias = self._get_identifier_text(alias_def.alias().identifier())

            # Evaluate the source expression
            source_value = self._evaluate_query_source(source)

            # Convert to list if necessary
            is_list = is_list or source_value is None or isinstance(source_value, list)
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

        return results if results is not None else [], is_list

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
                return self._resolve_name(name)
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
        return self.distinct_values(returned)

    def _apply_sort_clause(self, results: list[Any], ctx: cqlParser.SortClauseContext) -> list[Any]:
        """Apply sort clause to order results.

        Raises:
            CQLError: Two of the keys have no order between them, so neither has the result.
        """
        sort_items = _rule_contexts(ctx.sortByItem())
        if not sort_items:
            return ordered_by(results, results, _is_descending(ctx.sortDirection()))
        # Applied last item first, so an earlier item wins the tie
        for sort_item in reversed(sort_items):
            expr = sort_item.expressionTerm()
            keys = [self._sort_key_for(expr, item) for item in results] if expr else results
            results = ordered_by(results, keys, _is_descending(sort_item.sortDirection()))
        return results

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
            choices = {name: member_of(item, name) for name in CHOICE_ELEMENT_NAMES}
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
        words = {"|": "union"}
        text = _node_text(ctx.getChild(1)).lower()
        return self.combined(self.visit(ctx.expression(0)), self.visit(ctx.expression(1)), words.get(text, text))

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
        return self.timing(phrase, left, right, _source_text(phrase_ctx))

    # =========================================================================
    # Duration and Difference Expressions
    # =========================================================================

    def visitDurationBetweenExpression(self, ctx: cqlParser.DurationBetweenExpressionContext) -> Any:
        """Visit duration between expression (years/months/days between X and Y)."""
        start, end = (self.visit(term) for term in _rule_contexts(ctx.expressionTerm()))
        return self.duration(start, end, _node_text(ctx.pluralDateTimePrecision()).lower())

    def visitDifferenceBetweenExpression(self, ctx: cqlParser.DifferenceBetweenExpressionContext) -> Any:
        """Visit difference between expression (difference in years between X and Y)."""
        start, end = (self.visit(term) for term in _rule_contexts(ctx.expressionTerm()))
        return self.difference(start, end, _node_text(ctx.pluralDateTimePrecision()).lower())

    def visitTimeUnitExpressionTerm(self, ctx: cqlParser.TimeUnitExpressionTermContext) -> Any:
        """Visit time unit expression (year from X, month from X, date from X, time from X, etc.)."""
        return self.component(self.visit(ctx.expressionTerm()), _node_text(ctx.dateTimeComponent()))

    def visitWidthExpressionTerm(self, ctx: cqlParser.WidthExpressionTermContext) -> Any:
        """Visit width of expression (width of Interval)."""
        return self.width(self.visit(ctx.expressionTerm()))

    def visitTimeBoundaryExpressionTerm(self, ctx: cqlParser.TimeBoundaryExpressionTermContext) -> Any:
        """Visit time boundary expression (start of / end of Interval)."""
        return self.boundary(self.visit(ctx.expressionTerm()), _node_text(ctx.getChild(0)).lower())

    def visitSetAggregateExpressionTerm(self, ctx: cqlParser.SetAggregateExpressionTermContext) -> Any:
        """Visit set aggregate expression (expand / collapse)."""
        values = [self.visit(expression) for expression in _rule_contexts(ctx.expression())]
        if _node_text(ctx.getChild(0)).lower() == "collapse":
            return self.collapsed(values[0])
        precision = ctx.dateTimePrecision()
        per = values[1] if len(values) > 1 else None
        if precision is not None:
            per = Quantity(value=Decimal(1), unit=_node_text(precision).lower())
        return self.expanded(values[0], per)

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
            if all(arg is None or self.check_type(arg, type_name) for arg, type_name in zip(args, types, strict=True)):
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
        if name_lower in ("start", "startof", "end", "endof"):
            return self.boundary(args[0], name_lower.removesuffix("of")) if args else None

        if name_lower in ("width", "widthof"):
            return self.width(args[0]) if args else None

        if name_lower in ("size", "sizeof"):
            return self.size(args[0]) if args else None

        if name_lower == "pointfrom":
            return self.point(args[0]) if args else None

        if name_lower == "collapse":
            return self.collapsed(args[0]) if args else []

        if name_lower == "expand":
            return self.expanded(args[0], args[1] if len(args) > 1 else None) if args else []

        if name_lower in ("timezone", "timezonefrom", "timezoneoffsetfrom"):
            return self.component(args[0], "timezoneoffset") if args else None

        if name_lower == "datediff":
            if len(args) >= 2:
                return self.distance(args[0], args[1], "day", boundaries_crossed)
            return None

        # Clinical age functions (need context)
        age = _AGE_FUNCTION.fullmatch(name_lower)
        if age is not None:
            given = list(args) if age["of"] else [(self.context.resource or {}).get("birthDate"), *args]
            at = given[1] if len(given) > 1 else self._get_now()
            return self.age(given[0], at, age["unit"]) if given else None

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

    # DateTime uncertainty helpers
    # Three-valued logic helpers

    # Equality helpers

    # Type checking helpers

    # =========================================================================
    # Phase 3: Date/Time Helpers
    # =========================================================================

    # =========================================================================
    # Missing Expression Terms (Phase 8)
    # =========================================================================

    def visitAggregateExpressionTerm(self, ctx: cqlParser.AggregateExpressionTermContext) -> Any:
        """Visit aggregate expression term (distinct/flatten as expression)."""
        value = self.visit(ctx.expression())
        return self.distinct(value) if _node_text(ctx.getChild(0)).lower() == "distinct" else self.flattened(value)

    def visitElementExtractorExpressionTerm(self, ctx: cqlParser.ElementExtractorExpressionTermContext) -> Any:
        """Visit element extractor expression (singleton from X)."""
        return self.singleton(self.visit(ctx.expressionTerm()))

    def visitPointExtractorExpressionTerm(self, ctx: cqlParser.PointExtractorExpressionTermContext) -> Any:
        """Visit point extractor expression (point from Interval)."""
        return self.point(self.visit(ctx.expressionTerm()))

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
            return self.convert_to_type(value, type_name)

        if unit:
            return self.converted_to_unit(value, unquoted(unit.getText()))

        return value

    def visitDurationExpressionTerm(self, ctx: cqlParser.DurationExpressionTermContext) -> Any:
        """Visit duration expression (duration in X of Interval)."""
        interval = system_value(self.visit(ctx.expressionTerm()))
        if not isinstance(interval, CQLInterval):
            return None
        return self.duration(interval.start(), interval.end(), _node_text(ctx.pluralDateTimePrecision()).lower())

    def visitDifferenceExpressionTerm(self, ctx: cqlParser.DifferenceExpressionTermContext) -> Any:
        """Visit difference expression (difference in X of Interval)."""
        interval = system_value(self.visit(ctx.expressionTerm()))
        if not isinstance(interval, CQLInterval):
            return None
        return self.difference(interval.start(), interval.end(), _node_text(ctx.pluralDateTimePrecision()).lower())

    def visitTypeExtentExpressionTerm(self, ctx: cqlParser.TypeExtentExpressionTermContext) -> Any:
        """Visit type extent expression (minimum/maximum Type)."""
        # Get the extent (minimum or maximum)
        extent = _node_text(ctx.getChild(0)).lower()
        type_spec = ctx.namedTypeSpecifier()
        type_name = type_spec.getText().lower() if type_spec else ""

        if extent == "minimum":
            return self.type_minimum(type_name)
        elif extent == "maximum":
            return self.type_maximum(type_name)

        return None

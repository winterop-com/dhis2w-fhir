"""CQL-to-ELM Serializer.

This module converts CQL parse trees to ELM (Expression Logical Model) JSON.
It enables exporting CQL source code to the standardized ELM format for
interoperability with other CQL implementations.
"""

# The ANTLR output this module builds on carries no type information: `cqlVisitor` is emitted with
# bare `def visitX(self, ctx)` bodies, so a strict checker reads every override as returning None,
# and each parse-tree context reaches its children through untyped `ctx.<rule>()` accessors that read
# as possibly-None. Suppress only the three rules that stem from that boundary; every other rule stays
# on, and the hand-written helpers in this file are checked normally.
# pyright: reportIncompatibleMethodOverride=false, reportOptionalMemberAccess=false
# pyright: reportAttributeAccessIssue=false

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from antlr4 import CommonTokenStream, InputStream  # type: ignore[import-untyped]

from ...generated.cql.cqlLexer import cqlLexer
from ...generated.cql.cqlParser import cqlParser
from ...generated.cql.cqlVisitor import cqlVisitor
from ..cql.literals import unquoted
from ..cql.timing import TimingPhrase, TimingRelation, quantity_of_phrase, read_timing_phrase
from ..exceptions import CQLError
from ..parsing import ThrowingErrorListener, require_end_of_input
from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from .exceptions import ELMValidationError
from .loader import ELMLoader
from .models.library import ELMLibrary

# ELM type URN prefix
ELM_TYPE_PREFIX = "{urn:hl7-org:elm-types:r1}"

#: The functions ELM models as an AggregateExpression, which carries its list under `source`.
AGGREGATE_FUNCTIONS = frozenset(
    {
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
    }
)

#: The selectors that read one end of a list. ELM names their list `source` as an aggregate does.
LIST_SELECTOR_FUNCTIONS = frozenset({"First", "Last"})


def _elm_type(type_name: str) -> str:
    """Create an ELM type URN."""
    return f"{ELM_TYPE_PREFIX}{type_name}"


def _child_contexts(children: Any) -> list[Any]:
    """Return the child contexts a repeated-rule accessor yields, as a list."""
    return cast(list[Any], children)


def _strip_at(text: str) -> str:
    """Drop the `@` that opens every CQL date, datetime, and time literal."""
    return text[1:] if text.startswith("@") else text


def _integer_literal(value: int) -> dict[str, Any]:
    """An ELM Integer literal node carrying one component of a date, time, or datetime."""
    return {"type": "Literal", "valueType": _elm_type("Integer"), "value": str(value)}


def _decimal_literal(value: str) -> dict[str, Any]:
    """An ELM Decimal literal node, which is how ELM carries a timezone offset in hours."""
    return {"type": "Literal", "valueType": _elm_type("Decimal"), "value": value}


def _put_component(node: dict[str, Any], name: str, value: int | None) -> None:
    """Write one date or time component onto an ELM node, leaving unstated precision absent."""
    if value is not None:
        node[name] = _integer_literal(value)


def _offset_hours(tz_offset: str) -> str:
    """The hours an ISO timezone suffix stands for, which is what ELM's `timezoneOffset` carries."""
    if tz_offset == "Z":
        return "0.0"
    sign = -1 if tz_offset.startswith("-") else 1
    hours = int(tz_offset[1:3])
    minutes = int(tz_offset[4:6])
    return str(sign * (hours + minutes / 60))


class _SyntaxErrorListener(ThrowingErrorListener):
    """Error listener that refuses CQL with a syntax error, which would otherwise be exported in part."""

    error_type = ELMValidationError


def _parser_of(source: str) -> cqlParser:
    """Return a parser of CQL source that raises on the first syntax error."""
    lexer = cqlLexer(InputStream(source))
    parser = cqlParser(CommonTokenStream(lexer))
    for recognizer in (lexer, parser):
        recognizer.removeErrorListeners()
        recognizer.addErrorListener(_SyntaxErrorListener())
    return parser


def _written(ctx: Any) -> str:
    """Return the source text a parse context was read from."""
    return str(ctx.start.getInputStream().getText(ctx.start.start, ctx.stop.stop))


#: The ELM expression each timing relation is, as the relation itself and as its proper form.
_RELATION_NODES: dict[TimingRelation, tuple[str, str]] = {
    TimingRelation.SAME: ("SameAs", "SameAs"),
    TimingRelation.SAME_OR_BEFORE: ("SameOrBefore", "SameOrBefore"),
    TimingRelation.SAME_OR_AFTER: ("SameOrAfter", "SameOrAfter"),
    TimingRelation.INCLUDES: ("Includes", "ProperIncludes"),
    TimingRelation.INCLUDED_IN: ("IncludedIn", "ProperIncludedIn"),
    TimingRelation.BEFORE: ("Before", "Before"),
    TimingRelation.AFTER: ("After", "After"),
    TimingRelation.MEETS: ("Meets", "Meets"),
    TimingRelation.MEETS_BEFORE: ("MeetsBefore", "MeetsBefore"),
    TimingRelation.MEETS_AFTER: ("MeetsAfter", "MeetsAfter"),
    TimingRelation.OVERLAPS: ("Overlaps", "Overlaps"),
    TimingRelation.OVERLAPS_BEFORE: ("OverlapsBefore", "OverlapsBefore"),
    TimingRelation.OVERLAPS_AFTER: ("OverlapsAfter", "OverlapsAfter"),
    TimingRelation.STARTS: ("Starts", "Starts"),
    TimingRelation.ENDS: ("Ends", "Ends"),
}

#: The expressions that are an interval whatever is in them, and the ones nothing in the source says it of.
_INTERVAL_NODES = frozenset({"Interval"})
_UNTYPED_NODES = frozenset(
    {"Property", "AliasRef", "QueryLetRef", "OperandRef", "ExpressionRef", "ParameterRef", "FunctionRef", "First"}
    | {"Last", "Indexer", "SingletonFrom", "If", "Case", "Coalesce", "Union", "Intersect", "Except", "As", "Query"}
)


def _is_interval(node: dict[str, Any], written: str) -> bool:
    """Report whether an operand is an interval, which decides where a distance to it is measured from.

    Raises:
        ELMValidationError: The operand is a reference, and the source does not say what it refers to is.
    """
    if node.get("type") in _INTERVAL_NODES:
        return True
    if node.get("type") in _UNTYPED_NODES:
        raise ELMValidationError(
            f"No ELM is written for `{written}`: it measures a distance, and whether its operands are points or "
            "intervals is not stated - name the boundaries with `start of` and `end of`"
        )
    return False


def _with_precision(node: dict[str, Any], precision: str | None) -> dict[str, Any]:
    """Return an expression with the precision it compares at, where it names one."""
    return node if precision is None else {**node, "precision": precision.capitalize()}


def _context_definition(context: str) -> dict[str, Any] | None:
    """Return the definition ELM gives the resource of a context, which is what `Patient` refers to."""
    if context == "Unfiltered":
        return None
    retrieve = {"type": "Retrieve", "dataType": f"{{http://hl7.org/fhir}}{context}"}
    return {"name": context, "context": context, "expression": {"type": "SingletonFrom", "operand": retrieve}}


def _integer(value: int) -> dict[str, Any]:
    """Return an integer literal."""
    return {"type": "Literal", "valueType": _elm_type("Integer"), "value": str(value)}


def _singular(precision: str) -> str:
    """Return a plural precision keyword as the ELM precision it names."""
    return precision.lower().removesuffix("s").capitalize()


class ELMSerializer(cqlVisitor):
    """Converts CQL parse trees to ELM JSON/models.

    This visitor walks the ANTLR parse tree produced from CQL source
    and generates corresponding ELM expression nodes as dictionaries.

    Example:
        serializer = ELMSerializer()
        elm_dict = serializer.serialize_library(cql_source)
        elm_json = serializer.serialize_library_json(cql_source)
    """

    def __init__(self) -> None:
        """Initialize the serializer."""
        self._library_name: str | None = None
        self._library_version: str | None = None
        self._current_context: str = "Patient"
        self._alias_scopes: list[set[str]] = []
        self._let_scopes: list[set[str]] = []
        self._operand_scopes: list[set[str]] = []
        self._functions: set[str] = set()
        self._includes: set[str] = set()
        #: Whether a sort clause is read, whose bare names are elements of what is sorted
        self._sorting = False
        #: What kind of ELM reference each name a library declares is referred to by
        self._declared: dict[str, str] = {}

    # =========================================================================
    # Query Scope
    # =========================================================================

    def _reference_node(self, name: str) -> dict[str, Any]:
        """The ELM reference a name resolves to: an alias, a query let, a function operand, or a definition."""
        for scope in reversed(self._alias_scopes):
            if name in scope:
                return {"type": "AliasRef", "name": name}
        for scope in reversed(self._let_scopes):
            if name in scope:
                return {"type": "QueryLetRef", "name": name}
        for scope in reversed(self._operand_scopes):
            if name in scope:
                return {"type": "OperandRef", "name": name}
        if self._sorting and name not in self._declared:
            return {"type": "Property", "path": name, "source": {"type": "AliasRef", "name": "$this"}}
        return {"type": self._declared.get(name, "ExpressionRef"), "name": name}

    def _declare(self, ctx: cqlParser.LibraryContext) -> None:
        """Note what each name of a library is, before anything that refers to one is serialized."""
        kinds = {
            cqlParser.ParameterDefinitionContext: "ParameterRef",
            cqlParser.CodesystemDefinitionContext: "CodeSystemRef",
            cqlParser.ValuesetDefinitionContext: "ValueSetRef",
            cqlParser.CodeDefinitionContext: "CodeRef",
            cqlParser.ConceptDefinitionContext: "ConceptRef",
        }
        self._declared = {}
        self._functions = set()
        self._includes = set()
        for definition in _child_contexts(ctx.definition()):
            for child in definition.getChildren():
                kind = kinds.get(type(child))
                if kind is not None:
                    self._declared[self._get_identifier_text(child.identifier())] = kind
                if isinstance(child, cqlParser.FunctionDefinitionContext):
                    self._functions.add(self._get_identifier_text(child.identifierOrFunctionIdentifier()))
                if isinstance(child, cqlParser.IncludeDefinitionContext):
                    local = child.localIdentifier() or child.qualifiedIdentifier()
                    self._includes.add(self._get_identifier_text(local).rpartition(".")[2])
        for statement in _child_contexts(ctx.statement()):
            for child in statement.getChildren():
                if isinstance(child, cqlParser.ExpressionDefinitionContext):
                    self._declared[self._get_identifier_text(child.identifier())] = "ExpressionRef"
                elif isinstance(child, cqlParser.FunctionDefinitionContext):
                    self._functions.add(self._get_identifier_text(child.identifierOrFunctionIdentifier()))

    def serialize_library(self, source: str) -> dict[str, Any]:
        """Serialize CQL source to ELM dictionary.

        Args:
            source: CQL source code.

        Returns:
            ELM library as a dictionary.
        """
        tree = self._parse_library(source)
        return self._visit_node(tree)

    def serialize_library_json(self, source: str, indent: int = 2) -> str:
        """Serialize CQL source to ELM JSON string.

        Args:
            source: CQL source code.
            indent: JSON indentation level.

        Returns:
            ELM library as JSON string.
        """
        import json

        elm_dict = self.serialize_library(source)
        return json.dumps(elm_dict, indent=indent, default=self._json_default)

    def serialize_to_model(self, source: str) -> ELMLibrary:
        """Serialize CQL source to ELMLibrary model.

        Args:
            source: CQL source code.

        Returns:
            ELMLibrary model instance.
        """
        elm_dict = self.serialize_library(source)
        return ELMLoader.parse(elm_dict)

    def serialize_expression(self, expression: str) -> dict[str, Any]:
        """Serialize a single CQL expression to ELM.

        Args:
            expression: CQL expression.

        Returns:
            ELM expression dictionary.
        """
        tree = self._parse_expression(expression)
        return self._visit_node(tree)

    def _parse_library(self, source: str) -> cqlParser.LibraryContext:
        """Parse CQL library source code."""
        parser = _parser_of(source)
        library_context: cqlParser.LibraryContext = parser.library()
        return library_context

    def _parse_expression(self, expression: str) -> cqlParser.ExpressionContext:
        """Parse a single CQL expression, which must be the whole of the text it was given."""
        parser = _parser_of(expression)
        expression_context: cqlParser.ExpressionContext = parser.expression()
        require_end_of_input(parser, CQLError)
        return expression_context

    def visitChildren(self, node: Any) -> Any:
        """Pass a rule that only wraps another through to it, and refuse any other rule without its own method.

        Raises:
            ELMValidationError: The rule says something of its own, which would be missing from the ELM.
        """
        children = list(node.getChildren())
        wrapped = [child for child in children if hasattr(child, "getRuleIndex")]
        if len(children) == 1 and wrapped:
            return self.visit(wrapped[0])
        raise ELMValidationError(f"No ELM is written for `{_written(node)}`")

    def _visit_node(self, tree: Any) -> dict[str, Any]:
        """Dispatch the generated visitor at a parse-tree node and return the ELM node it builds."""
        return cast(dict[str, Any], self.visit(tree))

    def _json_default(self, obj: Any) -> Any:
        """JSON serializer for special types."""
        if isinstance(obj, Decimal):
            return str(obj)
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        raise TypeError(f"Object of type {type(obj)} is not JSON serializable")

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _get_identifier_text(self, ctx: Any) -> str:
        """Extract identifier text from various context types."""
        if ctx is None:
            return ""
        text: str = ctx.getText()
        # Handle quoted identifiers
        if text.startswith('"') and text.endswith('"'):
            return text[1:-1]
        if text.startswith("`") and text.endswith("`"):
            return text[1:-1]
        return text

    # =========================================================================
    # Library Structure
    # =========================================================================

    def visitLibrary(self, ctx: cqlParser.LibraryContext) -> dict[str, Any]:
        """Visit library and build ELM library structure."""
        self._declare(ctx)
        # Initialize library structure
        library: dict[str, Any] = {
            "library": {
                "identifier": {"id": "Anonymous"},
                "schemaIdentifier": {"id": "urn:hl7-org:elm", "version": "r1"},
                "usings": {"def": []},
                "includes": {"def": []},
                "parameters": {"def": []},
                "codeSystems": {"def": []},
                "valueSets": {"def": []},
                "codes": {"def": []},
                "concepts": {"def": []},
                "contexts": {"def": []},
                "statements": {"def": []},
            }
        }

        # Process all children
        for child in ctx.children or []:
            # A child rule the serializer does not override falls through to the generated visitor,
            # which returns None rather than an ELM node.
            result: Any = self.visit(child)
            if result is None:
                continue

            if isinstance(result, dict):
                result_type = result.get("_type")
                if result_type == "identifier":
                    library["library"]["identifier"] = result["value"]
                elif result_type == "using":
                    library["library"]["usings"]["def"].append(result["value"])
                elif result_type == "include":
                    library["library"]["includes"]["def"].append(result["value"])
                elif result_type == "parameter":
                    library["library"]["parameters"]["def"].append(result["value"])
                elif result_type == "codesystem":
                    library["library"]["codeSystems"]["def"].append(result["value"])
                elif result_type == "valueset":
                    library["library"]["valueSets"]["def"].append(result["value"])
                elif result_type == "code":
                    library["library"]["codes"]["def"].append(result["value"])
                elif result_type == "concept":
                    library["library"]["concepts"]["def"].append(result["value"])
                elif result_type == "context":
                    library["library"]["contexts"]["def"].append(result["value"])
                    resource = _context_definition(result["value"]["name"])
                    if resource is not None and resource not in library["library"]["statements"]["def"]:
                        library["library"]["statements"]["def"].append(resource)
                elif result_type == "definition" or result_type == "function":
                    library["library"]["statements"]["def"].append(result["value"])

        # Clean up empty sections
        lib = library["library"]
        for key in ["usings", "includes", "parameters", "codeSystems", "valueSets", "codes", "concepts", "contexts"]:
            if not lib[key]["def"]:
                del lib[key]

        return library

    def visitLibraryDefinition(self, ctx: cqlParser.LibraryDefinitionContext) -> dict[str, Any]:
        """Visit library definition and extract identifier."""
        name_ctx = ctx.qualifiedIdentifier()
        name = self._get_identifier_text(name_ctx)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        self._library_name = name
        self._library_version = version

        result: dict[str, Any] = {"id": name}
        if version:
            result["version"] = version

        return {"_type": "identifier", "value": result}

    def visitUsingDefinition(self, ctx: cqlParser.UsingDefinitionContext) -> dict[str, Any]:
        """Visit using definition."""
        model_id = ctx.qualifiedIdentifier()
        model = self._get_identifier_text(model_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        result: dict[str, Any] = {"localIdentifier": model}
        if model == "FHIR":
            result["uri"] = "http://hl7.org/fhir"
        elif model == "System":
            result["uri"] = "urn:hl7-org:elm-types:r1"
        if version:
            result["version"] = version

        return {"_type": "using", "value": result}

    def visitIncludeDefinition(self, ctx: cqlParser.IncludeDefinitionContext) -> dict[str, Any]:
        """Visit include definition."""
        lib_id = ctx.qualifiedIdentifier()
        library = self._get_identifier_text(lib_id)

        version = None
        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            version = unquoted(version_ctx.getText())

        alias = library
        local_id = ctx.localIdentifier()
        if local_id:
            alias = self._get_identifier_text(local_id)

        result: dict[str, Any] = {"localIdentifier": alias, "path": library}
        if version:
            result["version"] = version

        return {"_type": "include", "value": result}

    def visitParameterDefinition(self, ctx: cqlParser.ParameterDefinitionContext) -> dict[str, Any]:
        """Visit parameter definition."""
        name = self._get_identifier_text(ctx.identifier())

        result: dict[str, Any] = {"name": name}

        type_ctx = ctx.typeSpecifier()
        if type_ctx:
            result["parameterTypeSpecifier"] = self._serialize_type_specifier(type_ctx)

        expr = ctx.expression()
        if expr:
            result["default"] = self._visit_node(expr)

        return {"_type": "parameter", "value": result}

    def visitCodesystemDefinition(self, ctx: cqlParser.CodesystemDefinitionContext) -> dict[str, Any]:
        """Visit codesystem definition."""
        name = self._get_identifier_text(ctx.identifier())
        cs_id = unquoted(ctx.codesystemId().getText())

        result: dict[str, Any] = {"name": name, "id": cs_id, "accessLevel": "Public"}

        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            result["version"] = unquoted(version_ctx.getText())

        return {"_type": "codesystem", "value": result}

    def visitValuesetDefinition(self, ctx: cqlParser.ValuesetDefinitionContext) -> dict[str, Any]:
        """Visit valueset definition."""
        name = self._get_identifier_text(ctx.identifier())
        vs_id = unquoted(ctx.valuesetId().getText())

        result: dict[str, Any] = {"name": name, "id": vs_id, "accessLevel": "Public"}

        version_ctx = ctx.versionSpecifier()
        if version_ctx:
            result["version"] = unquoted(version_ctx.getText())

        # Process codesystems
        cs_ctx = ctx.codesystems()
        if cs_ctx:
            codesystems = []
            for cs_id in _child_contexts(cs_ctx.codesystemIdentifier()):
                codesystems.append({"name": self._get_identifier_text(cs_id)})
            if codesystems:
                result["codeSystem"] = codesystems

        return {"_type": "valueset", "value": result}

    def visitCodeDefinition(self, ctx: cqlParser.CodeDefinitionContext) -> dict[str, Any]:
        """Visit code definition."""
        name = self._get_identifier_text(ctx.identifier())
        code = unquoted(ctx.codeId().getText())
        codesystem = self._get_identifier_text(ctx.codesystemIdentifier())

        result: dict[str, Any] = {
            "name": name,
            "id": code,
            "accessLevel": "Public",
            "codeSystem": {"name": codesystem},
        }

        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            result["display"] = unquoted(display_ctx.STRING().getText())

        return {"_type": "code", "value": result}

    def visitConceptDefinition(self, ctx: cqlParser.ConceptDefinitionContext) -> dict[str, Any]:
        """Visit concept definition."""
        name = self._get_identifier_text(ctx.identifier())

        codes = []
        for code_id in _child_contexts(ctx.codeIdentifier()):
            codes.append({"name": self._get_identifier_text(code_id)})

        result: dict[str, Any] = {"name": name, "accessLevel": "Public", "code": codes}

        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            result["display"] = unquoted(display_ctx.STRING().getText())

        return {"_type": "concept", "value": result}

    def visitContextDefinition(self, ctx: cqlParser.ContextDefinitionContext) -> dict[str, Any]:
        """Visit context definition."""
        context_name = self._get_identifier_text(ctx.identifier())
        self._current_context = context_name
        return {"_type": "context", "value": {"name": context_name}}

    def visitExpressionDefinition(self, ctx: cqlParser.ExpressionDefinitionContext) -> dict[str, Any]:
        """Visit expression definition (define statement)."""
        name = self._get_identifier_text(ctx.identifier())

        access_level = "Public"
        access_ctx = ctx.accessModifier()
        if access_ctx and access_ctx.getText().lower() == "private":
            access_level = "Private"

        expr = ctx.expression()
        expression = self._visit_node(expr) if expr else None

        result: dict[str, Any] = {"name": name, "context": self._current_context, "accessLevel": access_level}

        if expression:
            result["expression"] = expression

        return {"_type": "definition", "value": result}

    def visitFunctionDefinition(self, ctx: cqlParser.FunctionDefinitionContext) -> dict[str, Any]:
        """Visit function definition."""
        name = self._get_identifier_text(ctx.identifierOrFunctionIdentifier())

        operands: list[dict[str, Any]] = []
        parameter_names: set[str] = set()
        for operand in _child_contexts(ctx.operandDefinition()):
            param_name = self._get_identifier_text(operand.referentialIdentifier())
            operands.append(
                {"name": param_name, "operandTypeSpecifier": self._serialize_type_specifier(operand.typeSpecifier())}
            )
            parameter_names.add(param_name)

        result: dict[str, Any] = {
            "name": name,
            "context": self._current_context,
            "accessLevel": "Public",
            "type": "FunctionDef",
        }

        if operands:
            result["operand"] = operands

        return_ctx = ctx.typeSpecifier()
        if return_ctx:
            result["resultTypeSpecifier"] = self._serialize_type_specifier(return_ctx)

        fluent = ctx.fluentModifier() is not None
        if fluent:
            result["fluent"] = True

        body = ctx.functionBody()
        if body and body.expression():
            # Inside the body a parameter name is an OperandRef, not a reference to a library
            # definition, so the parameter names are in scope only while the body is serialized.
            self._operand_scopes.append(parameter_names)
            try:
                result["expression"] = self._visit_node(body.expression())
            finally:
                self._operand_scopes.pop()
        else:
            result["external"] = True

        return {"_type": "function", "value": result}

    # =========================================================================
    # Type Specifiers
    # =========================================================================

    def _serialize_type_specifier(self, ctx: Any) -> dict[str, Any]:
        """Serialize a type specifier context to ELM."""
        return self._type_specifier(ctx.getText())

    def _type_specifier(self, text: str) -> dict[str, Any]:
        """Return the specifier of a type as CQL writes it."""
        # Check for list type
        if text.startswith("List<") and text.endswith(">"):
            inner = text[5:-1]
            return {"type": "ListTypeSpecifier", "elementType": self._type_specifier(inner)}

        # Check for interval type
        if text.startswith("Interval<") and text.endswith(">"):
            inner = text[9:-1]
            return {"type": "IntervalTypeSpecifier", "pointType": self._type_specifier(inner)}

        # Check for choice type
        if text.startswith("Choice<") and text.endswith(">"):
            inner = text[7:-1]
            choices = [c.strip() for c in inner.split(",")]
            return {"type": "ChoiceTypeSpecifier", "choice": [self._type_specifier(c) for c in choices]}

        return self._make_named_type_specifier(text)

    def _make_named_type_specifier(self, type_name: str) -> dict[str, Any]:
        """Create a named type specifier."""
        # Map CQL types to ELM types
        elm_types = {
            "Integer": f"{ELM_TYPE_PREFIX}Integer",
            "Long": f"{ELM_TYPE_PREFIX}Long",
            "Decimal": f"{ELM_TYPE_PREFIX}Decimal",
            "String": f"{ELM_TYPE_PREFIX}String",
            "Boolean": f"{ELM_TYPE_PREFIX}Boolean",
            "Date": f"{ELM_TYPE_PREFIX}Date",
            "DateTime": f"{ELM_TYPE_PREFIX}DateTime",
            "Time": f"{ELM_TYPE_PREFIX}Time",
            "Quantity": f"{ELM_TYPE_PREFIX}Quantity",
            "Ratio": f"{ELM_TYPE_PREFIX}Ratio",
            "Any": f"{ELM_TYPE_PREFIX}Any",
            "Code": f"{ELM_TYPE_PREFIX}Code",
            "Concept": f"{ELM_TYPE_PREFIX}Concept",
        }

        if type_name in elm_types:
            return {"type": "NamedTypeSpecifier", "name": elm_types[type_name]}

        model, _, name = type_name.rpartition(".")
        if model == "System" and name in elm_types:
            return {"type": "NamedTypeSpecifier", "name": elm_types[name]}
        if model == "FHIR":
            type_name = name
        # Default to FHIR namespace for unknown types
        return {"type": "NamedTypeSpecifier", "name": f"{{http://hl7.org/fhir}}{type_name}"}

    # =========================================================================
    # Literals
    # =========================================================================

    def visitLiteralTerm(self, ctx: cqlParser.LiteralTermContext) -> dict[str, Any]:
        """Visit a literal term."""
        return self._visit_node(ctx.literal())

    def visitBooleanLiteral(self, ctx: cqlParser.BooleanLiteralContext) -> dict[str, Any]:
        """Visit boolean literal."""
        value = ctx.getText().lower()
        return {"type": "Literal", "valueType": _elm_type("Boolean"), "value": value}

    def visitNullLiteral(self, ctx: cqlParser.NullLiteralContext) -> dict[str, Any]:
        """Visit null literal."""
        return {"type": "Null"}

    def visitStringLiteral(self, ctx: cqlParser.StringLiteralContext) -> dict[str, Any]:
        """Visit string literal."""
        value = unquoted(ctx.getText())
        return {"type": "Literal", "valueType": _elm_type("String"), "value": value}

    def visitNumberLiteral(self, ctx: cqlParser.NumberLiteralContext) -> dict[str, Any]:
        """Visit number literal."""
        text = ctx.getText()
        if "." in text:
            return {"type": "Literal", "valueType": _elm_type("Decimal"), "value": text}
        return {"type": "Literal", "valueType": _elm_type("Integer"), "value": text}

    def visitSimpleStringLiteral(self, ctx: cqlParser.SimpleStringLiteralContext) -> dict[str, Any]:
        """Visit a string literal in a position that admits only simple literals."""
        value = unquoted(ctx.getText())
        return {"type": "Literal", "valueType": _elm_type("String"), "value": value}

    def visitSimpleNumberLiteral(self, ctx: cqlParser.SimpleNumberLiteralContext) -> dict[str, Any]:
        """Visit a number literal in a position that admits only simple literals."""
        text = ctx.getText()
        if "." in text:
            return {"type": "Literal", "valueType": _elm_type("Decimal"), "value": text}
        return {"type": "Literal", "valueType": _elm_type("Integer"), "value": text}

    def visitLongNumberLiteral(self, ctx: cqlParser.LongNumberLiteralContext) -> dict[str, Any]:
        """Visit long number literal."""
        text = ctx.getText()
        if text.endswith("L"):
            text = text[:-1]
        return {"type": "Literal", "valueType": _elm_type("Long"), "value": text}

    def visitDateTimeLiteral(self, ctx: cqlParser.DateTimeLiteralContext) -> dict[str, Any]:
        """Visit datetime literal."""
        text = _strip_at(ctx.getText())
        parsed = FHIRDateTime.parse(text)
        if parsed is None:
            raise ELMValidationError(f"Malformed datetime literal: @{text}")

        node: dict[str, Any] = {"type": "DateTime", "year": _integer_literal(parsed.year)}
        _put_component(node, "month", parsed.month)
        _put_component(node, "day", parsed.day)
        _put_component(node, "hour", parsed.hour)
        _put_component(node, "minute", parsed.minute)
        _put_component(node, "second", parsed.second)
        _put_component(node, "millisecond", parsed.millisecond)
        if parsed.tz_offset is not None:
            node["timezoneOffset"] = _decimal_literal(_offset_hours(parsed.tz_offset))
        return node

    def visitDateLiteral(self, ctx: cqlParser.DateLiteralContext) -> dict[str, Any]:
        """Visit date literal."""
        text = _strip_at(ctx.getText())
        parsed = FHIRDate.parse(text)
        if parsed is None:
            raise ELMValidationError(f"Malformed date literal: @{text}")

        node: dict[str, Any] = {"type": "Date", "year": _integer_literal(parsed.year)}
        _put_component(node, "month", parsed.month)
        _put_component(node, "day", parsed.day)
        return node

    def visitTimeLiteral(self, ctx: cqlParser.TimeLiteralContext) -> dict[str, Any]:
        """Visit time literal."""
        text = _strip_at(ctx.getText())
        if text.startswith("T"):
            text = text[1:]
        parsed = FHIRTime.parse(text)
        if parsed is None:
            raise ELMValidationError(f"Malformed time literal: @T{text}")

        node: dict[str, Any] = {"type": "Time", "hour": _integer_literal(parsed.hour)}
        _put_component(node, "minute", parsed.minute)
        _put_component(node, "second", parsed.second)
        _put_component(node, "millisecond", parsed.millisecond)
        return node

    def visitQuantityLiteral(self, ctx: cqlParser.QuantityLiteralContext) -> dict[str, Any]:
        """Visit quantity literal."""
        return self._visit_node(ctx.quantity())

    def visitQuantity(self, ctx: cqlParser.QuantityContext) -> dict[str, Any]:
        """Visit quantity value."""
        value = ctx.NUMBER().getText()
        unit = "1"
        unit_ctx = ctx.unit()
        if unit_ctx:
            unit = unquoted(unit_ctx.getText())
        return {"type": "Quantity", "value": value, "unit": unit}

    def visitRatioLiteral(self, ctx: cqlParser.RatioLiteralContext) -> dict[str, Any]:
        """Visit ratio literal."""
        return self._visit_node(ctx.ratio())

    def visitRatio(self, ctx: cqlParser.RatioContext) -> dict[str, Any]:
        """Visit ratio value."""
        quantities = _child_contexts(ctx.quantity())
        return {
            "type": "Ratio",
            "numerator": self.visitQuantity(quantities[0]),
            "denominator": self.visitQuantity(quantities[1]),
        }

    # =========================================================================
    # Selectors (Constructors)
    # =========================================================================

    def visitIntervalSelectorTerm(self, ctx: cqlParser.IntervalSelectorTermContext) -> dict[str, Any]:
        """Visit interval selector term."""
        return self._visit_node(ctx.intervalSelector())

    def visitIntervalSelector(self, ctx: cqlParser.IntervalSelectorContext) -> dict[str, Any]:
        """Visit interval selector."""
        text = ctx.getText()
        low_closed = text.startswith("Interval[")
        high_closed = text.endswith("]")

        expressions = _child_contexts(ctx.expression())
        result: dict[str, Any] = {"type": "Interval", "lowClosed": low_closed, "highClosed": high_closed}

        if len(expressions) > 0:
            result["low"] = self._visit_node(expressions[0])
        if len(expressions) > 1:
            result["high"] = self._visit_node(expressions[1])

        return result

    def visitListSelectorTerm(self, ctx: cqlParser.ListSelectorTermContext) -> dict[str, Any]:
        """Visit list selector term."""
        return self._visit_node(ctx.listSelector())

    def visitListSelector(self, ctx: cqlParser.ListSelectorContext) -> dict[str, Any]:
        """Visit list selector."""
        elements = []
        for expr in _child_contexts(ctx.expression()):
            elements.append(self._visit_node(expr))
        return {"type": "List", "element": elements}

    def visitTupleSelectorTerm(self, ctx: cqlParser.TupleSelectorTermContext) -> dict[str, Any]:
        """Visit tuple selector term."""
        return self._visit_node(ctx.tupleSelector())

    def visitTupleSelector(self, ctx: cqlParser.TupleSelectorContext) -> dict[str, Any]:
        """Visit tuple selector."""
        elements = []
        for element in _child_contexts(ctx.tupleElementSelector()):
            name = self._get_identifier_text(element.referentialIdentifier())
            value = self._visit_node(element.expression())
            elements.append({"name": name, "value": value})
        return {"type": "Tuple", "element": elements}

    def visitInstanceSelectorTerm(self, ctx: cqlParser.InstanceSelectorTermContext) -> dict[str, Any]:
        """Visit instance selector term."""
        return self._visit_node(ctx.instanceSelector())

    def visitInstanceSelector(self, ctx: cqlParser.InstanceSelectorContext) -> dict[str, Any]:
        """Visit instance selector."""
        type_spec = ctx.namedTypeSpecifier()
        elements = []
        for element in _child_contexts(ctx.instanceElementSelector()):
            name = self._get_identifier_text(element.referentialIdentifier())
            value = self._visit_node(element.expression())
            elements.append({"name": name, "value": value})

        class_type = self._make_named_type_specifier(type_spec.getText().replace('"', ""))["name"]
        return {"type": "Instance", "classType": class_type, "element": elements}

    def visitCodeSelectorTerm(self, ctx: cqlParser.CodeSelectorTermContext) -> dict[str, Any]:
        """Visit code selector term."""
        return self._visit_node(ctx.codeSelector())

    def visitCodeSelector(self, ctx: cqlParser.CodeSelectorContext) -> dict[str, Any]:
        """Visit code selector."""
        code = unquoted(ctx.STRING().getText())
        system_ctx = ctx.codesystemIdentifier()
        system = self._get_identifier_text(system_ctx) if system_ctx else ""

        result: dict[str, Any] = {"type": "Code", "code": code, "system": {"name": system}}

        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            result["display"] = unquoted(display_ctx.STRING().getText())

        return result

    def visitConceptSelectorTerm(self, ctx: cqlParser.ConceptSelectorTermContext) -> dict[str, Any]:
        """Visit concept selector term."""
        return self._visit_node(ctx.conceptSelector())

    def visitConceptSelector(self, ctx: cqlParser.ConceptSelectorContext) -> dict[str, Any]:
        """Visit concept selector."""
        codes = []
        for code_selector in _child_contexts(ctx.codeSelector()):
            codes.append(self._visit_node(code_selector))

        result: dict[str, Any] = {"type": "Concept", "code": codes}

        display_ctx = ctx.displayClause() if hasattr(ctx, "displayClause") else None
        if display_ctx:
            result["display"] = unquoted(display_ctx.STRING().getText())

        return result

    # =========================================================================
    # Expression Terms
    # =========================================================================

    def visitTermExpression(self, ctx: cqlParser.TermExpressionContext) -> dict[str, Any]:
        """Visit term expression."""
        return self._visit_node(ctx.expressionTerm())

    def visitTermExpressionTerm(self, ctx: cqlParser.TermExpressionTermContext) -> dict[str, Any]:
        """Visit term expression term."""
        return self._visit_node(ctx.term())

    def visitParenthesizedTerm(self, ctx: cqlParser.ParenthesizedTermContext) -> dict[str, Any]:
        """Visit parenthesized term."""
        return self._visit_node(ctx.expression())

    def visitExternalConstantTerm(self, ctx: cqlParser.ExternalConstantTermContext) -> dict[str, Any]:
        """Visit external constant."""
        return self._visit_node(ctx.externalConstant())

    def visitExternalConstant(self, ctx: cqlParser.ExternalConstantContext) -> dict[str, Any]:
        """Visit external constant."""
        name = ctx.getText()[1:]  # Remove % prefix
        return {"type": "ParameterRef", "name": name}

    # =========================================================================
    # Arithmetic Operations
    # =========================================================================

    def visitAdditionExpressionTerm(self, ctx: cqlParser.AdditionExpressionTermContext) -> dict[str, Any]:
        """Visit addition/subtraction expression."""
        left = self._visit_node(ctx.expressionTerm(0))
        right = self._visit_node(ctx.expressionTerm(1))
        op = ctx.getChild(1).getText()

        additive_types = {"+": "Add", "-": "Subtract", "&": "Concatenate"}
        return {"type": additive_types.get(op, "Add"), "operand": [left, right]}

    def visitMultiplicationExpressionTerm(self, ctx: cqlParser.MultiplicationExpressionTermContext) -> dict[str, Any]:
        """Visit multiplication/division expression."""
        left = self._visit_node(ctx.expressionTerm(0))
        right = self._visit_node(ctx.expressionTerm(1))
        op = ctx.getChild(1).getText()

        multiplicative_types = {"*": "Multiply", "/": "Divide", "div": "TruncatedDivide", "mod": "Modulo"}
        return {"type": multiplicative_types.get(op, "Multiply"), "operand": [left, right]}

    def visitPowerExpressionTerm(self, ctx: cqlParser.PowerExpressionTermContext) -> dict[str, Any]:
        """Visit power expression."""
        left = self._visit_node(ctx.expressionTerm(0))
        right = self._visit_node(ctx.expressionTerm(1))
        return {"type": "Power", "operand": [left, right]}

    def visitPolarityExpressionTerm(self, ctx: cqlParser.PolarityExpressionTermContext) -> dict[str, Any]:
        """Visit polarity expression (+x or -x)."""
        operand = self._visit_node(ctx.expressionTerm())
        op = ctx.getChild(0).getText()

        if op == "-":
            return {"type": "Negate", "operand": operand}
        return operand

    # =========================================================================
    # Boolean Operations
    # =========================================================================

    def visitAndExpression(self, ctx: cqlParser.AndExpressionContext) -> dict[str, Any]:
        """Visit AND expression."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        return {"type": "And", "operand": [left, right]}

    def visitOrExpression(self, ctx: cqlParser.OrExpressionContext) -> dict[str, Any]:
        """Visit OR/XOR expression."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        op = ctx.getChild(1).getText().lower()

        if op == "xor":
            return {"type": "Xor", "operand": [left, right]}
        return {"type": "Or", "operand": [left, right]}

    def visitNotExpression(self, ctx: cqlParser.NotExpressionContext) -> dict[str, Any]:
        """Visit NOT expression."""
        operand = self._visit_node(ctx.expression())
        return {"type": "Not", "operand": operand}

    def visitImpliesExpression(self, ctx: cqlParser.ImpliesExpressionContext) -> dict[str, Any]:
        """Visit IMPLIES expression."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        return {"type": "Implies", "operand": [left, right]}

    def visitBooleanExpression(self, ctx: cqlParser.BooleanExpressionContext) -> dict[str, Any]:
        """Visit boolean IS/IS NOT expression."""
        operand = self._visit_node(ctx.expression())
        text = ctx.getText().lower()

        if "isnotnull" in text:
            return {"type": "Not", "operand": {"type": "IsNull", "operand": operand}}
        elif "isnull" in text:
            return {"type": "IsNull", "operand": operand}
        elif "isnottrue" in text:
            return {"type": "Not", "operand": {"type": "IsTrue", "operand": operand}}
        elif "istrue" in text:
            return {"type": "IsTrue", "operand": operand}
        elif "isnotfalse" in text:
            return {"type": "Not", "operand": {"type": "IsFalse", "operand": operand}}
        elif "isfalse" in text:
            return {"type": "IsFalse", "operand": operand}

        return {"type": "IsNull", "operand": operand}

    # =========================================================================
    # Comparison Operations
    # =========================================================================

    def visitEqualityExpression(self, ctx: cqlParser.EqualityExpressionContext) -> dict[str, Any]:
        """Visit equality expression."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        op = ctx.getChild(1).getText()

        if op == "!~":
            return {"type": "Not", "operand": {"type": "Equivalent", "operand": [left, right]}}

        equality_types = {"~": "Equivalent", "!=": "NotEqual"}
        return {"type": equality_types.get(op, "Equal"), "operand": [left, right]}

    def visitInequalityExpression(self, ctx: cqlParser.InequalityExpressionContext) -> dict[str, Any]:
        """Visit inequality expression."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        op = ctx.getChild(1).getText()

        type_map = {"<": "Less", "<=": "LessOrEqual", ">": "Greater", ">=": "GreaterOrEqual"}
        return {"type": type_map.get(op, "Less"), "operand": [left, right]}

    # =========================================================================
    # Conditional Expressions
    # =========================================================================

    def visitIfThenElseExpressionTerm(self, ctx: cqlParser.IfThenElseExpressionTermContext) -> dict[str, Any]:
        """Visit if-then-else expression."""
        condition = self._visit_node(ctx.expression(0))
        then_expr = self._visit_node(ctx.expression(1))
        else_expr = self._visit_node(ctx.expression(2))

        return {"type": "If", "condition": condition, "then": then_expr, "else": else_expr}

    def visitCaseExpressionTerm(self, ctx: cqlParser.CaseExpressionTermContext) -> dict[str, Any]:
        """Visit a case expression in either its searched or its comparand form."""
        # The grammar is `case expression? caseExpressionItem+ 'else' expression 'end'`, so the
        # expressions hanging directly off this node are the else clause, preceded by the comparand
        # when one was written. `ctx.expression()` yields them as a list, not as a single node.
        expressions = _child_contexts(ctx.expression())
        if not expressions:
            raise ELMValidationError("A case expression needs an else clause")

        result: dict[str, Any] = {"type": "Case"}
        if len(expressions) > 1:
            result["comparand"] = self._visit_node(expressions[0])

        result["caseItem"] = [
            {"when": self._visit_node(item.expression(0)), "then": self._visit_node(item.expression(1))}
            for item in _child_contexts(ctx.caseExpressionItem())
        ]
        result["else"] = self._visit_node(expressions[-1])
        return result

    # =========================================================================
    # Invocations and References
    # =========================================================================

    def visitInvocationTerm(self, ctx: cqlParser.InvocationTermContext) -> dict[str, Any]:
        """Visit invocation term."""
        return self._visit_node(ctx.invocation())

    def visitMemberInvocation(self, ctx: cqlParser.MemberInvocationContext) -> dict[str, Any]:
        """Visit member invocation (identifier reference)."""
        name = self._get_identifier_text(ctx.referentialIdentifier())
        return self._reference_node(name)

    def visitFunctionInvocation(self, ctx: cqlParser.FunctionInvocationContext) -> dict[str, Any]:
        """Visit function invocation."""
        func_ctx = ctx.function()
        name = self._get_identifier_text(func_ctx.referentialIdentifier())

        # Evaluate arguments
        args = []
        param_list = func_ctx.paramList()
        if param_list:
            for expr in _child_contexts(param_list.expression()):
                args.append(self._visit_node(expr))

        # Map to built-in ELM functions
        return self._serialize_function_call(name, args)

    def _serialize_function_call(self, name: str, args: list[dict[str, Any]]) -> dict[str, Any]:
        """Serialize a function call to ELM: one the library defines by reference, and any other as its own node."""
        if name in self._functions:
            return {"type": "FunctionRef", "name": name, "operand": args}

        # Single argument functions
        unary_functions = {
            "Abs": "Abs",
            "Ceiling": "Ceiling",
            "Floor": "Floor",
            "Truncate": "Truncate",
            "Round": "Round",
            "Ln": "Ln",
            "Exp": "Exp",
            "Length": "Length",
            "Upper": "Upper",
            "Lower": "Lower",
            "Count": "Count",
            "Sum": "Sum",
            "Avg": "Avg",
            "Min": "Min",
            "Max": "Max",
            "Distinct": "Distinct",
            "Flatten": "Flatten",
            "Exists": "Exists",
            "SingletonFrom": "SingletonFrom",
            "ToBoolean": "ToBoolean",
            "ToInteger": "ToInteger",
            "ToDecimal": "ToDecimal",
            "ToString": "ToString",
            "ToDate": "ToDate",
            "ToDateTime": "ToDateTime",
            "ToTime": "ToTime",
            "ToQuantity": "ToQuantity",
            "ToConcept": "ToConcept",
            "ToList": "ToList",
            "Start": "Start",
            "End": "End",
            "Width": "Width",
            "PointFrom": "PointFrom",
            "Today": "Today",
            "Now": "Now",
            "TimeOfDay": "TimeOfDay",
            "Not": "Not",
            "IsNull": "IsNull",
            "IsTrue": "IsTrue",
            "IsFalse": "IsFalse",
            "Successor": "Successor",
            "Predecessor": "Predecessor",
        }

        # Two argument functions
        binary_functions = {
            "Add": "Add",
            "Subtract": "Subtract",
            "Multiply": "Multiply",
            "Divide": "Divide",
            "Power": "Power",
            "Modulo": "Modulo",
            "Log": "Log",
            "And": "And",
            "Or": "Or",
            "Xor": "Xor",
            "Implies": "Implies",
            "Equal": "Equal",
            "NotEqual": "NotEqual",
            "Less": "Less",
            "LessOrEqual": "LessOrEqual",
            "Greater": "Greater",
            "GreaterOrEqual": "GreaterOrEqual",
            "Equivalent": "Equivalent",
            "Concatenate": "Concatenate",
            "StartsWith": "StartsWith",
            "EndsWith": "EndsWith",
            "Matches": "Matches",
            "Contains": "Contains",
            "In": "In",
            "Includes": "Includes",
            "IncludedIn": "IncludedIn",
            "ProperIncludes": "ProperIncludes",
            "ProperIncludedIn": "ProperIncludedIn",
            "Before": "Before",
            "After": "After",
            "Meets": "Meets",
            "MeetsBefore": "MeetsBefore",
            "MeetsAfter": "MeetsAfter",
            "Overlaps": "Overlaps",
            "OverlapsBefore": "OverlapsBefore",
            "OverlapsAfter": "OverlapsAfter",
            "Union": "Union",
            "Intersect": "Intersect",
            "Except": "Except",
        }

        # N-ary functions
        nary_functions = {"Coalesce": "Coalesce"}

        # Date/Time functions with special handling
        age = re.fullmatch(r"(Calculate)?AgeIn(Years|Months|Weeks|Days|Hours|Minutes|Seconds)(At)?", name)
        if age is not None:
            birth = {"type": "Property", "path": "birthDate", "source": {"type": "ExpressionRef", "name": "Patient"}}
            operands = args if age[1] else [birth, *args]
            kind = "CalculateAgeAt" if len(operands) > 1 else "CalculateAge"
            operand = operands if len(operands) > 1 else operands[0]
            return {"type": kind, "operand": operand, "precision": _singular(age[2])}

        # Duration functions
        if name in ["years", "months", "weeks", "days", "hours", "minutes", "seconds", "milliseconds"]:
            return {
                "type": "DurationBetween",
                "operand": args,
                "precision": name[:-1].capitalize() if name.endswith("s") else name.capitalize(),
            }

        if name in ["year", "month", "week", "day", "hour", "minute", "second", "millisecond"]:
            return {"type": "DifferenceBetween", "operand": args, "precision": name.capitalize()}

        # Substring
        if name == "Substring":
            result: dict[str, Any] = {"type": "Substring", "stringToSub": args[0] if args else None}
            if len(args) > 1:
                result["startIndex"] = args[1]
            if len(args) > 2:
                result["length"] = args[2]
            return result

        # ELM names the list these two walk `source`, and its second argument by what it does there.
        if name == "IndexOf":
            return {
                "type": "IndexOf",
                "source": args[0] if args else None,
                "element": args[1] if len(args) > 1 else None,
            }

        if name == "Combine":
            combined: dict[str, Any] = {"type": "Combine", "source": args[0] if args else None}
            if len(args) > 1:
                combined["separator"] = args[1]
            return combined

        if name == "Split":
            return {
                "type": "Split",
                "stringToSplit": args[0] if args else None,
                "separator": args[1] if len(args) > 1 else None,
            }

        if name == "ReplaceMatches":
            return {"type": "ReplaceMatches", "operand": args}

        if name in ("PositionOf", "LastPositionOf") and len(args) == 2:
            return {"type": name, "pattern": args[0], "string": args[1]}

        # ELM has one node for the part of a list `Skip`, `Take` and `Tail` leave
        if name == "Tail" and len(args) == 1:
            return {"type": "Slice", "source": args[0], "startIndex": _integer(1), "endIndex": {"type": "Null"}}
        if name == "Skip" and len(args) == 2:
            return {"type": "Slice", "source": args[0], "startIndex": args[1], "endIndex": {"type": "Null"}}
        if name == "Take" and len(args) == 2:
            end = {"type": "Coalesce", "operand": [args[1], _integer(0)]}
            return {"type": "Slice", "source": args[0], "startIndex": _integer(0), "endIndex": end}

        # No-arg functions
        if name in ["Today", "Now", "TimeOfDay"]:
            return {"type": name}

        # An ELM aggregate names the list it folds `source`, not `operand`, and a list selector names
        # the list it picks from the same way, so a reader of the ELM finds the list where the schema
        # says it is - and the evaluator, which reads `source`, finds it too.
        if name in AGGREGATE_FUNCTIONS or name in LIST_SELECTOR_FUNCTIONS:
            return {"type": name, "source": args[0] if args else None}

        # Check function maps
        if name in unary_functions:
            node: dict[str, Any] = {"type": unary_functions[name], "operand": args[0] if args else None}
            if name == "Round" and len(args) > 1:
                node["precision"] = args[1]
            return node

        if name in binary_functions:
            return {"type": binary_functions[name], "operand": args}

        if name in nary_functions:
            return {"type": nary_functions[name], "operand": args}

        # Default: treat as FunctionRef
        result = {"type": "FunctionRef", "name": name}
        if args:
            result["operand"] = args
        return result

    def _included_library(self, ctx: Any) -> str | None:
        """Return the library an expression names, or None where it is anything else."""
        name = self._get_identifier_text(ctx)
        return name if self._is_library(name) else None

    def _is_library(self, name: str) -> bool:
        """Report whether a name is an included library, and not hidden by something nearer."""
        scopes = (*self._alias_scopes, *self._let_scopes, *self._operand_scopes)
        return name in self._includes and not any(name in scope for scope in scopes)

    def _serialize_included(self, library: str, invocation: Any) -> dict[str, Any]:
        """Serialize a reference to a definition or a function of an included library."""
        if isinstance(invocation, cqlParser.QualifiedMemberInvocationContext):
            name = self._get_identifier_text(invocation.referentialIdentifier())
            return {"type": "ExpressionRef", "libraryName": library, "name": name}
        function = invocation.qualifiedFunction()
        parameters = function.paramList()
        arguments = [] if parameters is None else _child_contexts(parameters.expression())
        return {
            "type": "FunctionRef",
            "libraryName": library,
            "name": self._get_identifier_text(function.identifierOrFunctionIdentifier()),
            "operand": [self._visit_node(argument) for argument in arguments],
        }

    def visitInvocationExpressionTerm(self, ctx: cqlParser.InvocationExpressionTermContext) -> dict[str, Any]:
        """Visit invocation expression (method chaining)."""
        library = self._included_library(ctx.expressionTerm())
        if library is not None:
            return self._serialize_included(library, ctx.qualifiedInvocation())
        target = self._visit_node(ctx.expressionTerm())
        invocation = ctx.qualifiedInvocation()

        if isinstance(invocation, cqlParser.QualifiedMemberInvocationContext):
            # Property access
            name = self._get_identifier_text(invocation.referentialIdentifier())
            return {"type": "Property", "path": name, "source": target}
        elif isinstance(invocation, cqlParser.QualifiedFunctionInvocationContext):
            # Method call
            func_ctx = invocation.qualifiedFunction()
            name = self._get_identifier_text(func_ctx.identifierOrFunctionIdentifier())

            args = [target]
            param_list = func_ctx.paramList()
            if param_list:
                for expr in _child_contexts(param_list.expression()):
                    args.append(self._visit_node(expr))

            return self._serialize_function_call(name, args)

        return target

    # =========================================================================
    # Type Operations
    # =========================================================================

    def visitTypeExpression(self, ctx: cqlParser.TypeExpressionContext) -> dict[str, Any]:
        """Visit type expression (as/is)."""
        operand = self._visit_node(ctx.expression())
        type_spec = ctx.typeSpecifier()

        op = ctx.getChild(1).getText().lower()

        if op == "as":
            return {"type": "As", "operand": operand, "asTypeSpecifier": self._serialize_type_specifier(type_spec)}
        elif op == "is":
            return {"type": "Is", "operand": operand, "isTypeSpecifier": self._serialize_type_specifier(type_spec)}

        return operand

    def visitCastExpression(self, ctx: cqlParser.CastExpressionContext) -> dict[str, Any]:
        """Visit cast expression."""
        operand = self._visit_node(ctx.expression())

        return {
            "type": "As",
            "operand": operand,
            "asTypeSpecifier": self._serialize_type_specifier(ctx.typeSpecifier()),
            "strict": True,
        }

    # =========================================================================
    # Membership Operations
    # =========================================================================

    def visitMembershipExpression(self, ctx: cqlParser.MembershipExpressionContext) -> dict[str, Any]:
        """Visit membership expression (in/contains), with the precision it compares at."""
        operand = [self._visit_node(ctx.expression(0)), self._visit_node(ctx.expression(1))]
        specifier = ctx.dateTimePrecisionSpecifier()
        precision = None if specifier is None else specifier.dateTimePrecision().getText().lower()
        kind = "In" if ctx.getChild(1).getText().lower() == "in" else "Contains"
        return _with_precision({"type": kind, "operand": operand}, precision)

    def visitInFixSetExpression(self, ctx: cqlParser.InFixSetExpressionContext) -> dict[str, Any]:
        """Visit infix set expression (union/intersect/except)."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        op = ctx.getChild(1).getText().lower()

        type_map = {"union": "Union", "|": "Union", "intersect": "Intersect", "except": "Except"}
        return {"type": type_map.get(op, "Union"), "operand": [left, right]}

    # =========================================================================
    # Between Expression
    # =========================================================================

    def visitBetweenExpression(self, ctx: cqlParser.BetweenExpressionContext) -> dict[str, Any]:
        """Visit between expression."""
        # x between a and b is equivalent to (x >= a) and (x <= b)
        value = self._visit_node(ctx.expression())
        bounds = _child_contexts(ctx.expressionTerm())
        low = self._visit_node(bounds[0])
        high = self._visit_node(bounds[1])

        # Check for properly keyword
        properly = "properly" in ctx.getText().lower()

        if properly:
            return {
                "type": "And",
                "operand": [{"type": "Greater", "operand": [value, low]}, {"type": "Less", "operand": [value, high]}],
            }

        return {
            "type": "And",
            "operand": [
                {"type": "GreaterOrEqual", "operand": [value, low]},
                {"type": "LessOrEqual", "operand": [value, high]},
            ],
        }

    # =========================================================================
    # Timing Expressions
    # =========================================================================

    def visitTimingExpression(self, ctx: cqlParser.TimingExpressionContext) -> dict[str, Any]:
        """Visit timing expression, as the ELM the specification rewrites each phrase to."""
        left = self._visit_node(ctx.expression(0))
        right = self._visit_node(ctx.expression(1))
        phrase_ctx = ctx.intervalOperatorPhrase()
        quantity = quantity_of_phrase(phrase_ctx)
        offset = None if quantity is None else self._visit_node(quantity)
        read = None if offset is None else Quantity(value=Decimal(str(offset["value"])), unit=offset.get("unit", "1"))
        phrase = read_timing_phrase(phrase_ctx, read)
        if phrase.left_boundary is not None:
            left = {"type": phrase.left_boundary.capitalize(), "operand": left}
        if phrase.right_boundary is not None:
            right = {"type": phrase.right_boundary.capitalize(), "operand": right}
        if offset is not None:
            return self._serialize_distance(phrase, offset, left, right, _written(ctx))
        kind = _RELATION_NODES[phrase.relation][phrase.proper]
        if phrase.inclusive:
            kind = f"SameOr{kind}"
        if phrase.left_boundary is not None and phrase.relation is TimingRelation.INCLUDED_IN:
            kind = "ProperIn" if phrase.proper else "In"
        return _with_precision({"type": kind, "operand": [left, right]}, phrase.precision)

    def _serialize_distance(
        self, phrase: TimingPhrase, offset: dict[str, Any], left: dict[str, Any], right: dict[str, Any], written: str
    ) -> dict[str, Any]:
        """Serialize a phrase that states a distance, such as `3 days or less before`."""

        def moved(kind: str, point: dict[str, Any]) -> dict[str, Any]:
            """Return a point moved by the distance."""
            return {"type": kind, "operand": [point, offset]}

        def end(boundary: str, operand: dict[str, Any]) -> dict[str, Any]:
            """Return the boundary of an operand that is an interval, and a point as it is."""
            return {"type": boundary, "operand": operand} if _is_interval(operand, written) else operand

        if phrase.relation is TimingRelation.WITHIN:
            window = {
                "type": "Interval",
                "low": moved("Subtract", end("Start", right)),
                "high": moved("Add", end("End", right)),
                "lowClosed": not phrase.proper,
                "highClosed": not phrase.proper,
            }
            return {"type": "IncludedIn" if _is_interval(left, written) else "In", "operand": [left, window]}
        before = phrase.relation is TimingRelation.BEFORE
        point, anchor = end("End" if before else "Start", left), end("Start" if before else "End", right)
        limit = moved("Subtract" if before else "Add", anchor)
        direction = "Before" if before else "After"
        if phrase.offset_qualifier is None:
            unit = str(offset.get("unit", "1")).lower().removesuffix("s")
            return _with_precision({"type": "SameAs", "operand": [point, limit]}, phrase.precision or unit)
        if phrase.offset_qualifier in ("or more", "ormore", "more than", "morethan"):
            kind = direction if phrase.offset_qualifier.startswith("more") else f"SameOr{direction}"
            return _with_precision({"type": kind, "operand": [point, limit]}, phrase.precision)
        reaches = phrase.offset_qualifier in ("or less", "orless")
        window = {
            "type": "Interval",
            "low": limit if before else anchor,
            "high": anchor if before else limit,
            "lowClosed": reaches if before else phrase.inclusive,
            "highClosed": phrase.inclusive if before else reaches,
        }
        return _with_precision({"type": "In", "operand": [point, window]}, phrase.precision)

    # =========================================================================
    # Query Expressions
    # =========================================================================

    def visitQueryExpression(self, ctx: cqlParser.QueryExpressionContext) -> dict[str, Any]:
        """Visit query expression."""
        return self._visit_node(ctx.query())

    def visitQuery(self, ctx: cqlParser.QueryContext) -> dict[str, Any]:
        """Visit query."""
        result: dict[str, Any] = {"type": "Query"}

        # The source aliases name rows, not library definitions, so the whole query serializes inside
        # a scope that resolves those names to AliasRef. A source clause binds its aliases one at a
        # time, because a later source may be written in terms of an earlier one.
        self._alias_scopes.append(set())
        self._let_scopes.append(set())
        try:
            # Process source clause; the grammar makes it mandatory in a query.
            source_clause = cast(cqlParser.SourceClauseContext, ctx.sourceClause())
            result["source"] = self._serialize_source_clause(source_clause)

            # Process let clause
            let_clause = ctx.letClause()
            if let_clause:
                result["let"] = self._serialize_let_clause(let_clause)

            # Process relationship clauses (with/without)
            relationships = []
            for inclusion in _child_contexts(ctx.queryInclusionClause()):
                relationships.append(self._serialize_inclusion_clause(inclusion))
            if relationships:
                result["relationship"] = relationships

            # Process where clause
            where_clause = ctx.whereClause()
            if where_clause:
                result["where"] = self._visit_node(where_clause.expression())

            # Process return clause
            return_clause = ctx.returnClause()
            if return_clause:
                result["return"] = self._serialize_return_clause(return_clause)

            # Process aggregate clause
            aggregate_clause = ctx.aggregateClause()
            if aggregate_clause:
                result["aggregate"] = self._serialize_aggregate_clause(aggregate_clause)

        finally:
            self._let_scopes.pop()
            self._alias_scopes.pop()

        # The sort clause runs over the query's result rather than over its sources, so the aliases
        # are out of scope by the time a sort names a column.
        sort_clause = ctx.sortClause()
        if sort_clause:
            result["sort"] = self._serialize_sort_clause(sort_clause)

        return result

    def _serialize_source_clause(self, ctx: cqlParser.SourceClauseContext) -> list[dict[str, Any]]:
        """Serialize query source clause."""
        sources = []
        for source in _child_contexts(ctx.aliasedQuerySource()):
            alias = self._get_identifier_text(source.alias().identifier())
            expression = self._serialize_query_source(source.querySource())
            if self._alias_scopes:
                self._alias_scopes[-1].add(alias)
            sources.append({"alias": alias, "expression": expression})

        return sources

    def _serialize_query_source(self, ctx: Any) -> dict[str, Any] | None:
        """Serialize a query source, dispatching at the child that carries it.

        `querySource: retrieve | qualifiedIdentifierExpression | '(' expression ')'` wraps its
        alternatives in a context of its own, so the source is reached through that wrapper.
        """
        if ctx is None:
            return None
        retrieve = ctx.retrieve()
        if retrieve is not None:
            return self._visit_node(retrieve)
        qualified = ctx.qualifiedIdentifierExpression()
        if qualified is not None:
            return self._serialize_path(qualified)
        expression = ctx.expression()
        if expression is not None:
            return self._visit_node(expression)
        return None

    def _serialize_path(self, ctx: Any) -> dict[str, Any]:
        """Serialize a name, or a path from one such as `E.location` or `Common.Encounters`."""
        names = [
            self._get_identifier_text(qualifier.referentialIdentifier())
            for qualifier in _child_contexts(ctx.qualifierExpression())
        ]
        names.append(self._get_identifier_text(ctx.referentialIdentifier()))
        if len(names) > 1 and self._is_library(names[0]):
            node: dict[str, Any] = {"type": "ExpressionRef", "libraryName": names[0], "name": names[1]}
            rest = names[2:]
        else:
            node, rest = self._reference_node(names[0]), names[1:]
        for name in rest:
            node = {"type": "Property", "path": name, "source": node}
        return node

    def _serialize_let_clause(self, ctx: cqlParser.LetClauseContext) -> list[dict[str, Any]]:
        """Serialize let clause."""
        lets = []
        for let_item in _child_contexts(ctx.letClauseItem()):
            name = self._get_identifier_text(let_item.identifier())
            expr = self._visit_node(let_item.expression())
            # A let binds its name only after its own expression, which is why the scope grows here
            # and not before the loop.
            if self._let_scopes:
                self._let_scopes[-1].add(name)
            lets.append({"identifier": name, "expression": expr})
        return lets

    def _serialize_inclusion_clause(self, ctx: Any) -> dict[str, Any]:
        """Serialize with/without clause.

        `queryInclusionClause: withClause | withoutClause` wraps the clause in a context of its own,
        so the clause the query carries is reached through that wrapper.
        """
        if isinstance(ctx, cqlParser.QueryInclusionClauseContext):
            ctx = ctx.withClause() or ctx.withoutClause()
        if isinstance(ctx, cqlParser.WithClauseContext):
            return self._serialize_with_clause(ctx)
        elif isinstance(ctx, cqlParser.WithoutClauseContext):
            return self._serialize_without_clause(ctx)
        return {}

    def _serialize_with_clause(self, ctx: cqlParser.WithClauseContext) -> dict[str, Any]:
        """Serialize with clause."""
        source = ctx.aliasedQuerySource()
        alias = self._get_identifier_text(source.alias().identifier())

        source_expr = self._serialize_query_source(source.querySource())
        such_that = self._such_that(alias, ctx)

        result: dict[str, Any] = {"type": "With", "alias": alias, "expression": source_expr}
        if such_that:
            result["suchThat"] = such_that
        return result

    def _serialize_without_clause(self, ctx: cqlParser.WithoutClauseContext) -> dict[str, Any]:
        """Serialize without clause."""
        source = ctx.aliasedQuerySource()
        alias = self._get_identifier_text(source.alias().identifier())

        source_expr = self._serialize_query_source(source.querySource())
        such_that = self._such_that(alias, ctx)

        result: dict[str, Any] = {"type": "Without", "alias": alias, "expression": source_expr}
        if such_that:
            result["suchThat"] = such_that
        return result

    def _such_that(self, alias: str, ctx: Any) -> dict[str, Any] | None:
        """Serialize a relationship's such-that condition with the relationship alias in scope."""
        expression = ctx.expression()
        if not expression:
            return None
        self._alias_scopes.append({alias})
        try:
            return self._visit_node(expression)
        finally:
            self._alias_scopes.pop()

    def _serialize_return_clause(self, ctx: cqlParser.ReturnClauseContext) -> dict[str, Any]:
        """Serialize return clause, stating the qualifier the clause carries.

        `returnClause: 'return' ('all' | 'distinct')? expression` - the qualifier is the middle child,
        and `distinct` is the default, so only `all` needs stating.
        """
        expr = self._visit_node(ctx.expression())
        result: dict[str, Any] = {"expression": expr}

        qualifier = ctx.getChild(1).getText().lower() if ctx.getChildCount() > 2 else ""
        result["distinct"] = qualifier != "all"

        return result

    def _serialize_aggregate_clause(self, ctx: cqlParser.AggregateClauseContext) -> dict[str, Any]:
        """Serialize aggregate clause."""
        name = self._get_identifier_text(ctx.identifier())

        result: dict[str, Any] = {"identifier": name}

        # The grammar gives an aggregate clause exactly one accumulator expression. The accumulator
        # is bound per iteration the way a source alias is, so it resolves as one inside that
        # expression - and only there, since the starting value is evaluated before any accumulation.
        expression_ctx = ctx.expression()
        if expression_ctx:
            self._alias_scopes.append({name})
            try:
                result["expression"] = self._visit_node(expression_ctx)
            finally:
                self._alias_scopes.pop()

        # The starting value is a separate clause holding a literal, a quantity, or an expression.
        starting_clause = ctx.startingClause()
        if starting_clause:
            starting_ctx = starting_clause.expression() or starting_clause.quantity() or starting_clause.simpleLiteral()
            starting_value = self._visit_node(starting_ctx) if starting_ctx else None
            if starting_value is not None:
                result["starting"] = starting_value

        return result

    def _serialize_sort_clause(self, ctx: cqlParser.SortClauseContext) -> dict[str, Any]:
        """Serialize sort clause."""
        if ctx.sortDirection() is not None:
            return {"by": [{"type": "ByDirection", "direction": ctx.sortDirection().getText().lower()}]}
        items: list[dict[str, Any]] = []
        for sort_item in _child_contexts(ctx.sortByItem()):
            direction = "asc" if sort_item.sortDirection() is None else sort_item.sortDirection().getText().lower()
            self._sorting = True
            try:
                expression = self._visit_node(sort_item.expressionTerm())
            finally:
                self._sorting = False
            items.append({"type": "ByExpression", "direction": direction, "expression": expression})

        return {"by": items}

    # =========================================================================
    # Retrieve Expression
    # =========================================================================

    def visitRetrieve(self, ctx: cqlParser.RetrieveContext) -> dict[str, Any]:
        """Visit retrieve expression."""
        # Get the data type
        data_type = self._get_identifier_text(ctx.namedTypeSpecifier())

        result: dict[str, Any] = {"type": "Retrieve", "dataType": f"{{http://hl7.org/fhir}}{data_type}"}

        # Process terminology filter
        term_ctx = ctx.terminology() if hasattr(ctx, "terminology") else None
        if term_ctx:
            # Check for code path
            code_path = ctx.codePath() if hasattr(ctx, "codePath") else None
            if code_path:
                result["codeProperty"] = self._get_identifier_text(code_path)

            term = self.visitTerminology(term_ctx)
            if term is not None and term.get("type") == "Literal":
                raise ELMValidationError(
                    f"the retrieve [{ctx.getText().strip('[]')}] filters on a literal where a "
                    "terminology reference belongs - name a valueset, code, or concept the library declares"
                )
            if term:
                result["codes"] = term

        return result

    def visitRetrieveExpression(self, ctx: cqlParser.RetrieveExpressionContext) -> dict[str, Any]:
        """Visit retrieve expression wrapper."""
        return self._visit_node(ctx.retrieve())

    # =========================================================================
    # Terminology References
    # =========================================================================

    def visitTerminology(self, ctx: Any) -> dict[str, Any] | None:
        """Visit terminology reference, dispatching at the child that carries the reference.

        `terminology: qualifiedIdentifierExpression | expression` - a named reference becomes a
        `ValueSetRef`, anything else is serialized as the expression it is.
        """
        if ctx is None:
            return None
        qualified = ctx.qualifiedIdentifierExpression()
        if qualified is not None:
            reference = self._serialize_path(qualified)
            if "libraryName" in reference:
                raise ELMValidationError(
                    f"No ELM is written for a retrieve filtered by `{qualified.getText()}`: what it names is declared "
                    f"in another library - define it in this one, as in `define X: {qualified.getText()}`"
                )
            # A name the library does not declare is a value set of the data source, as it was given
            unknown = reference["type"] == "ExpressionRef" and reference["name"] not in self._declared
            return self.visitValueSetRef(qualified) if unknown else reference
        expression = ctx.expression()
        if expression is not None:
            return self._visit_node(expression)
        return None

    def visitCodeSystemRef(self, ctx: Any) -> dict[str, Any]:
        """Visit code system reference."""
        name = self._get_identifier_text(ctx)
        return {"type": "CodeSystemRef", "name": name}

    def visitValueSetRef(self, ctx: Any) -> dict[str, Any]:
        """Visit value set reference."""
        name = self._get_identifier_text(ctx)
        return {"type": "ValueSetRef", "name": name}

    def visitCodeRef(self, ctx: Any) -> dict[str, Any]:
        """Visit code reference."""
        name = self._get_identifier_text(ctx)
        return {"type": "CodeRef", "name": name}

    def visitConceptRef(self, ctx: Any) -> dict[str, Any]:
        """Visit concept reference."""
        name = self._get_identifier_text(ctx)
        return {"type": "ConceptRef", "name": name}

    # =========================================================================
    # Access and Index Expressions
    # =========================================================================

    def visitIndexedExpressionTerm(self, ctx: cqlParser.IndexedExpressionTermContext) -> dict[str, Any]:
        """Visit indexed expression."""
        source = self._visit_node(ctx.expressionTerm())
        index = self._visit_node(ctx.expression())
        return {"type": "Indexer", "operand": [source, index]}

    def visitTimeBoundaryExpressionTerm(self, ctx: cqlParser.TimeBoundaryExpressionTermContext) -> dict[str, Any]:
        """Visit an interval boundary (`start of` / `end of`)."""
        boundary = "Start" if ctx.getChild(0).getText().lower() == "start" else "End"
        return {"type": boundary, "operand": self._visit_node(ctx.expressionTerm())}

    # =========================================================================
    # This/Context Expressions
    # =========================================================================

    def visitThisInvocation(self, ctx: cqlParser.ThisInvocationContext) -> dict[str, Any]:
        """Visit $this reference."""
        return {"type": "AliasRef", "name": "$this"}

    def visitIndexInvocation(self, ctx: cqlParser.IndexInvocationContext) -> dict[str, Any]:
        """Visit $index reference."""
        return {"type": "AliasRef", "name": "$index"}

    def visitTotalInvocation(self, ctx: cqlParser.TotalInvocationContext) -> dict[str, Any]:
        """Visit $total reference."""
        return {"type": "AliasRef", "name": "$total"}

    # =========================================================================
    # Aggregate Expressions
    # =========================================================================

    def visitAggregateExpressionTerm(self, ctx: cqlParser.AggregateExpressionTermContext) -> dict[str, Any]:
        """Visit `distinct x` or `flatten x`, whose keyword is the term's first child token."""
        operand = self._visit_node(ctx.expression())
        keyword = ctx.getChild(0).getText().lower()

        if keyword == "flatten":
            return {"type": "Flatten", "operand": operand}
        return {"type": "Distinct", "operand": operand}

    # =========================================================================
    # Existence Expressions
    # =========================================================================

    def visitExistenceExpression(self, ctx: cqlParser.ExistenceExpressionContext) -> dict[str, Any]:
        """Visit existence expression."""
        operand = self._visit_node(ctx.expression())
        return {"type": "Exists", "operand": operand}

    # =========================================================================
    # Duration Expressions
    # =========================================================================

    def visitDurationExpressionTerm(self, ctx: cqlParser.DurationExpressionTermContext) -> dict[str, Any]:
        """Visit duration of an interval (`duration in days of X`)."""
        return self._serialize_extent("DurationBetween", ctx)

    def visitDifferenceExpressionTerm(self, ctx: cqlParser.DifferenceExpressionTermContext) -> dict[str, Any]:
        """Visit difference of an interval (`difference in days of X`)."""
        return self._serialize_extent("DifferenceBetween", ctx)

    def _serialize_extent(self, kind: str, ctx: Any) -> dict[str, Any]:
        """Serialize the duration or difference between the ends of an interval."""
        operand = self._visit_node(ctx.expressionTerm())
        return {
            "type": kind,
            "precision": _singular(ctx.pluralDateTimePrecision().getText()),
            "operand": [{"type": "Start", "operand": operand}, {"type": "End", "operand": operand}],
        }

    def visitDurationBetweenExpression(self, ctx: cqlParser.DurationBetweenExpressionContext) -> dict[str, Any]:
        """Visit duration between expression."""
        return self._serialize_between("DurationBetween", ctx)

    def visitDifferenceBetweenExpression(self, ctx: cqlParser.DifferenceBetweenExpressionContext) -> dict[str, Any]:
        """Visit difference between expression."""
        return self._serialize_between("DifferenceBetween", ctx)

    def _serialize_between(self, kind: str, ctx: Any) -> dict[str, Any]:
        """Serialize the duration or difference between two points."""
        operand = [self._visit_node(term) for term in _child_contexts(ctx.expressionTerm())]
        return {"type": kind, "precision": _singular(ctx.pluralDateTimePrecision().getText()), "operand": operand}

    # =========================================================================
    # Operators Over One Term
    # =========================================================================

    def visitWidthExpressionTerm(self, ctx: cqlParser.WidthExpressionTermContext) -> dict[str, Any]:
        """Visit `width of`."""
        return {"type": "Width", "operand": self._visit_node(ctx.expressionTerm())}

    def visitSuccessorExpressionTerm(self, ctx: cqlParser.SuccessorExpressionTermContext) -> dict[str, Any]:
        """Visit `successor of`."""
        return {"type": "Successor", "operand": self._visit_node(ctx.expressionTerm())}

    def visitPredecessorExpressionTerm(self, ctx: cqlParser.PredecessorExpressionTermContext) -> dict[str, Any]:
        """Visit `predecessor of`."""
        return {"type": "Predecessor", "operand": self._visit_node(ctx.expressionTerm())}

    def visitElementExtractorExpressionTerm(
        self, ctx: cqlParser.ElementExtractorExpressionTermContext
    ) -> dict[str, Any]:
        """Visit `singleton from`."""
        return {"type": "SingletonFrom", "operand": self._visit_node(ctx.expressionTerm())}

    def visitPointExtractorExpressionTerm(self, ctx: cqlParser.PointExtractorExpressionTermContext) -> dict[str, Any]:
        """Visit `point from`."""
        return {"type": "PointFrom", "operand": self._visit_node(ctx.expressionTerm())}

    def visitTimeUnitExpressionTerm(self, ctx: cqlParser.TimeUnitExpressionTermContext) -> dict[str, Any]:
        """Visit `year from`, `date from`, `timezoneoffset from` and the rest."""
        operand = self._visit_node(ctx.expressionTerm())
        unit = ctx.dateTimeComponent().getText().lower()
        whole = {"date": "DateFrom", "time": "TimeFrom", "timezoneoffset": "TimezoneOffsetFrom"}
        if unit in whole or unit == "timezone":
            return {"type": whole.get(unit, "TimezoneOffsetFrom"), "operand": operand}
        return {"type": "DateTimeComponentFrom", "precision": _singular(unit), "operand": operand}

    def visitTypeExtentExpressionTerm(self, ctx: cqlParser.TypeExtentExpressionTermContext) -> dict[str, Any]:
        """Visit `minimum Integer` and `maximum Integer`."""
        kind = "MinValue" if ctx.getChild(0).getText().lower() == "minimum" else "MaxValue"
        return {"type": kind, "valueType": self._make_named_type_specifier(ctx.namedTypeSpecifier().getText())["name"]}

    def visitConversionExpressionTerm(self, ctx: cqlParser.ConversionExpressionTermContext) -> dict[str, Any]:
        """Visit `convert X to Type` and `convert X to 'unit'`."""
        operand = self._visit_node(ctx.expression())
        if ctx.unit() is not None:
            unit = {
                "type": "Literal",
                "valueType": _elm_type("String"),
                "value": unquoted(ctx.unit().getText()),
            }
            return {"type": "ConvertQuantity", "operand": [operand, unit]}
        return {
            "type": "Convert",
            "operand": operand,
            "toTypeSpecifier": self._serialize_type_specifier(ctx.typeSpecifier()),
        }

    def visitSetAggregateExpressionTerm(self, ctx: cqlParser.SetAggregateExpressionTermContext) -> dict[str, Any]:
        """Visit `expand` and `collapse`, whose second operand is the step."""
        operands = [self._visit_node(expression) for expression in _child_contexts(ctx.expression())]
        precision = ctx.dateTimePrecision()
        if precision is not None:
            operands.append({"type": "Quantity", "value": 1, "unit": precision.getText().lower()})
        elif len(operands) == 1:
            operands.append({"type": "Null"})
        return {"type": ctx.getChild(0).getText().capitalize(), "operand": operands}


def serialize_to_elm(source: str) -> dict[str, Any]:
    """Convenience function to serialize CQL to ELM dict.

    Args:
        source: CQL source code.

    Returns:
        ELM library dictionary.
    """
    serializer = ELMSerializer()
    return serializer.serialize_library(source)


def serialize_to_elm_json(source: str, indent: int = 2) -> str:
    """Convenience function to serialize CQL to ELM JSON.

    Args:
        source: CQL source code.
        indent: JSON indentation level.

    Returns:
        ELM library JSON string.
    """
    serializer = ELMSerializer()
    return serializer.serialize_library_json(source, indent)


def serialize_to_elm_model(source: str) -> ELMLibrary:
    """Convenience function to serialize CQL to ELMLibrary model.

    Args:
        source: CQL source code.

    Returns:
        ELMLibrary model.
    """
    serializer = ELMSerializer()
    return serializer.serialize_to_model(source)

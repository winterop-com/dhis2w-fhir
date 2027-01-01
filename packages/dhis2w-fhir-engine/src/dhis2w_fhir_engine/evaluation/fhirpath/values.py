"""The values a FHIRPath expression works on: primitives read out of a document, and what they stand for.

A document holds a date as text, a Quantity as an object, and a decimal as a number. FHIRPath converts each
to its own type where an operator meets it. Every operator and function asks this module for that, so
`=`, `<`, `+`, `in`, and `sum()` cannot disagree about what one element is.
"""

from decimal import Decimal, InvalidOperation
from typing import Any, TypeGuard

from ..exceptions import CQLError, FHIRPathError
from ..points import is_temporal
from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity

#: The type of a resource's own elements, where a type test or a conversion has to know it.
FHIR_ELEMENT_TYPES: dict[tuple[str | None, str], str] = {
    ("Patient", "gender"): "code",
    ("Patient", "language"): "code",
    ("Patient", "active"): "boolean",
    ("Questionnaire", "url"): "uri",
    ("Questionnaire", "version"): "string",
    ("Questionnaire", "name"): "string",
    ("Questionnaire", "status"): "code",
    ("Observation", "status"): "code",
    ("Observation", "effectiveDateTime"): "dateTime",
    ("ValueSet", "url"): "uri",
    ("ValueSet", "version"): "string",
    ("ValueSet", "name"): "string",
    ("ValueSet", "status"): "code",
    (None, "birthDate"): "date",
    (None, "reference"): "string",
}

#: The words a duration is written with, singular and plural, under the UCUM code where the length is fixed.
#: A calendar year and month keep their names: a UCUM `a` and `mo` are averages, and no calendar has them.
CALENDAR_WORDS: dict[str, str] = {
    spelling: code
    for word, code in {
        "year": "year",
        "month": "month",
        "week": "wk",
        "day": "d",
        "hour": "h",
        "minute": "min",
        "second": "s",
        "millisecond": "ms",
    }.items()
    for spelling in (word, f"{word}s")
}

_QUANTITY_KEYS = frozenset({"value", "comparator", "unit", "system", "code", "id", "extension", "resourceType"})


class FhirPrimitive:
    """A FHIR primitive read out of a document, with its extensions and the element it was read from.

    JSON writes the two apart - `{"birthDate": "1974-12-25", "_birthDate": {"extension": [...]}}` - and
    `extension()` and the type tests need them together.
    """

    __slots__ = ("value", "extension_data", "element_name", "resource_type", "parent", "member_name")

    def __init__(
        self,
        value: Any,
        extension_data: dict[str, Any] | None = None,
        element_name: str | None = None,
        resource_type: str | None = None,
        parent: dict[str, Any] | None = None,
        member_name: str | None = None,
    ):
        self.value = value
        self.extension_data = extension_data or {}
        self.element_name = element_name
        self.resource_type = resource_type
        self.parent = parent
        self.member_name = element_name if member_name is None else member_name

    @property
    def choice_type(self) -> str | None:
        """The type a choice element was written as: `dateTime` for the value under `effectiveDateTime`."""
        return self.element_name if self.member_name != self.element_name else None

    @property
    def declared_type(self) -> str | None:
        """The FHIR type of the element, or None where nothing says what it is."""
        if self.choice_type is not None or self.element_name is None:
            return self.choice_type
        own = FHIR_ELEMENT_TYPES.get((self.resource_type, self.element_name))
        return own or FHIR_ELEMENT_TYPES.get((None, self.element_name))

    def __eq__(self, other: Any) -> bool:
        """Compare by the value."""
        equal: bool = self.value == underlying_value(other)
        return equal

    def __hash__(self) -> int:
        """Hash by the value."""
        return hash(self.value)

    def __repr__(self) -> str:
        """Show the value inside the wrapper."""
        return f"FhirPrimitive({self.value!r})"

    def __str__(self) -> str:
        """Write the value."""
        return str(self.value)


class ChoiceElement(dict[str, Any]):
    """A complex element read from a choice, `valueQuantity` under the name `value`, with the type it was written as."""

    def __init__(self, element: dict[str, Any], fhir_type: str):
        super().__init__(element)
        self.fhir_type = fhir_type


def underlying_value(value: Any) -> Any:
    """Return the plain value of a primitive read out of a document, and anything else as it is."""
    return value.value if isinstance(value, FhirPrimitive) else value


def typed_primitive(value: Any, type_name: str | None, extension_data: dict[str, Any] | None = None) -> Any:
    """Present a primitive as the evaluator sees one navigated out of a resource, with its FHIR type and extensions."""
    return FhirPrimitive(value, extension_data, type_name, member_name="")


def unwrap_primitives(value: Any) -> Any:
    """Return a FHIRPath result with FHIR primitives replaced by their plain Python values, at any depth."""
    if isinstance(value, FhirPrimitive):
        return value.value
    if isinstance(value, list):
        return [unwrap_primitives(item) for item in value]
    if isinstance(value, dict):
        return {key: unwrap_primitives(item) for key, item in value.items()}
    return value


def require_single(collection: list[Any], reader: str) -> None:
    """Refuse several items where one is read, rather than answer from the first and drop the others."""
    if len(collection) > 1:
        raise FHIRPathError(f"{reader} takes a single item and was given {len(collection)}")


def singleton_boolean(collection: list[Any] | None) -> bool | None:
    """Read a collection as a boolean under the FHIRPath singleton evaluation of collections rule.

    A single Boolean item evaluates to its own value, so `active` reads as false when the resource says
    `"active": false` - a FHIR primitive carrying its `_element` extensions counts as the boolean it wraps,
    not as "an item is present". A single item of any other type evaluates to true, and an empty collection
    evaluates to empty, which the callers spell as `None`. Several items are an error.
    """
    if not collection:
        return None
    require_single(collection, "A condition")
    value = underlying_value(collection[0])
    return value if isinstance(value, bool) else True


def is_number(value: Any) -> TypeGuard[int | Decimal]:
    """Whether arithmetic applies to a value; a Python bool is an int, and a FHIRPath Boolean is no number."""
    return isinstance(value, int | Decimal) and not isinstance(value, bool)


def calendar_quantity(amount: Decimal, word: str) -> Quantity:
    """Return an amount of a calendar duration, which remembers the word it was written with."""
    code = CALENDAR_WORDS[word]
    return Quantity(value=amount, unit=code, original_unit=word)


def states_a_quantity(element: Any) -> bool:
    """Whether an element of a document is a Quantity, by what it states."""
    if not isinstance(element, dict) or "value" not in element or not element.keys() <= _QUANTITY_KEYS:
        return False
    return isinstance(element, ChoiceElement) or "unit" in element or "code" in element


def _quantity(element: dict[str, Any]) -> Quantity | None:
    """Return the amount a Quantity element states; one with a comparator states a bound and no amount."""
    if element.get("comparator"):
        return None
    try:
        magnitude = Decimal(str(element["value"]))
    except InvalidOperation:
        return None
    return Quantity(value=magnitude, unit=str(element.get("code") or element.get("unit") or "1"))


def system_value(value: Any) -> Any:
    """Return the FHIRPath value an item stands for: a Quantity for a Quantity element, a Decimal for a float.

    A date stays the text it is written as, because text is also a string; `temporal_value` reads it.
    """
    value = underlying_value(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if states_a_quantity(value):
        quantity = _quantity(value)
        return value if quantity is None else quantity
    return value


def _time(text: str) -> FHIRTime | None:
    """Read a time of day, or return None for text that states none there is."""
    try:
        return FHIRTime.parse(text)
    except CQLError:
        return None


def temporal_value(value: Any) -> FHIRDate | FHIRDateTime | FHIRTime | None:
    """Return the date, dateTime or time an item states, or None for an item that is none of them.

    An element whose type is known is read as that type, so a dateTime of `2015-02` stays a DateTime, and a
    string that looks like a year stays a string.
    """
    text = underlying_value(value)
    if isinstance(text, FHIRDate | FHIRDateTime | FHIRTime):
        return text
    if not isinstance(text, str):
        return None
    declared = value.declared_type if isinstance(value, FhirPrimitive) else None
    if declared in ("dateTime", "instant"):
        return FHIRDateTime.parse(text)
    if declared == "date":
        return FHIRDate.parse(text)
    if declared == "time":
        return _time(text)
    if declared is not None:
        return None
    if "T" in text:
        return FHIRDateTime.parse(text)
    return _time(text) if text[2:3] == ":" else FHIRDate.parse(text)


def operand_pair(left: Any, right: Any) -> tuple[Any, Any]:
    """Return two items as the values an operator compares.

    Text is read as a date beside a date, and where both sides come from a document that may write one
    instant in two time zones. Two strings of the expression's own are strings.
    """
    left_value, right_value = system_value(left), system_value(right)
    from_document = isinstance(left, FhirPrimitive) and isinstance(right, FhirPrimitive)
    if from_document or is_temporal(left_value) or is_temporal(right_value):
        left_moment, right_moment = temporal_value(left), temporal_value(right)
        if left_moment is not None and right_moment is not None:
            return left_moment, right_moment
    return left_value, right_value

"""Values read out of a FHIR document, as the CQL values they stand for.

A document holds its elements as JSON: a date is a string, a Quantity, a Period and a CodeableConcept are
objects. CQL defines its operators over its own types and converts a FHIR value where one meets an
operator, which is what FHIRHelpers does and what an author may leave out. These functions recognise an
element by what it states, because JSON does not say what type it is.
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

from ..types import FHIRDate, FHIRDateTime, FHIRTime, Quantity
from .types import CQLCode, CQLConcept, CQLInterval, CQLTuple

_QUANTITY_KEYS = frozenset({"value", "comparator", "unit", "system", "code", "id", "extension", "resourceType"})
_PERIOD_KEYS = frozenset({"start", "end", "id", "extension", "resourceType"})
_RANGE_KEYS = frozenset({"low", "high", "id", "extension", "resourceType"})
_CODING_KEYS = frozenset({"system", "version", "code", "display", "userSelected", "id", "extension", "resourceType"})


# The R4 choice elements a CQL author names without its type. Held as a list rather than derived from a
# prefix rule because a prefix rule cannot tell `Observation.value[x]` from `QuestionnaireResponse.linkId`
# or `Observation.referenceRange`, and answering one of those for a choice would be worse than answering
# nothing. A choice element this list has not heard of is reachable under its concrete name.
CHOICE_ELEMENT_NAMES: frozenset[str] = frozenset(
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


def temporal_from_text(text: str) -> FHIRDate | FHIRDateTime | FHIRTime | None:
    """Read a FHIR date, dateTime, instant or time, or return None for a string that is none of them."""
    if "T" in text:
        return FHIRDateTime.parse(text)
    return FHIRTime.parse(text) if text[2:3] == ":" else FHIRDate.parse(text)


def _date_time(value: Any) -> Any:
    """Read one end of a Period, whose type is dateTime even where it states a day."""
    return FHIRDateTime.parse(value) if isinstance(value, str) else value


def _quantity(element: dict[str, Any]) -> Quantity | CQLInterval[Any] | None:
    """Read a Quantity, which with a comparator is the interval of what it may be."""
    try:
        magnitude = Decimal(str(element["value"]))
    except (InvalidOperation, KeyError):
        return None
    unit = element.get("code") or element.get("unit") or "1"
    quantity = Quantity(value=magnitude, unit=str(unit))
    comparator = element.get("comparator")
    if comparator in ("<", "<="):
        return CQLInterval(low=None, low_closed=True, high=quantity, high_closed=comparator == "<=")
    if comparator in (">", ">="):
        return CQLInterval(low=quantity, low_closed=comparator == ">=", high=None, high_closed=True)
    return quantity


def _code(element: dict[str, Any]) -> CQLCode:
    """Read a Coding."""
    return CQLCode(
        code=str(element.get("code")),
        system=str(element.get("system") or ""),
        display=element.get("display"),
        version=element.get("version"),
    )


def system_value(value: Any) -> Any:
    """Return the CQL value a FHIR element stands for, and anything else as it is.

    A Period is an interval whose missing start is unknown and whose missing end has not come yet. A date
    stays a string here, because a string is also a string: see `temporal_from_text`.
    """
    if not isinstance(value, dict):
        return value
    keys = {key for key in value if not key.startswith("_")}
    if "value" in keys and keys <= _QUANTITY_KEYS and isinstance(value["value"], int | float | Decimal | str):
        quantity = _quantity(value)
        return value if quantity is None else quantity
    if keys & {"start", "end"} and keys <= _PERIOD_KEYS:
        start, end = _date_time(value.get("start")), _date_time(value.get("end"))
        return CQLInterval(low=start, low_closed=start is not None, high=end, high_closed=True)
    if keys & {"low", "high"} and keys <= _RANGE_KEYS:
        low, high = system_value(value.get("low")), system_value(value.get("high"))
        return CQLInterval(low=low, high=high, low_closed=True, high_closed=True)
    if isinstance(value.get("coding"), list):
        codes = [_code(coding) for coding in value["coding"] if isinstance(coding, dict) and coding.get("code")]
        return CQLConcept(codes=tuple(codes), display=value.get("text"))
    if "code" in keys and isinstance(value["code"], str) and keys <= _CODING_KEYS:
        return _code(value)
    return value


def point_value(value: Any) -> Any:
    """Return an operand of a date operator: a FHIR element as its value, and a date's text as the date."""
    if isinstance(value, str):
        read = temporal_from_text(value)
        return value if read is None else read
    return system_value(value)


def declared_value(value: Any, type_name: str | None) -> Any:
    """Return what a function hands back as the type it declares it returns.

    `returns DateTime` over `period.start.value` is a DateTime, although what the document holds is text.
    """
    if value is None or type_name is None:
        return value
    name = type_name.lower().removeprefix("system.")
    if isinstance(value, str):
        readers: dict[str, Any] = {"datetime": FHIRDateTime.parse, "date": FHIRDate.parse, "time": FHIRTime.parse}
        reader = readers.get(name)
        read = reader(value) if reader is not None else None
        return value if read is None else read
    if name in ("quantity", "code", "concept") or name.startswith("interval<"):
        return system_value(value)
    return value


def _element_of(resource: dict[str, Any], name: str) -> Any:
    """Read a member of a FHIR resource dict, resolving a choice element to the type it was written as.

    FHIR writes a choice element under its concrete type - `Observation.effective[x]` reaches the wire as
    `effectiveDateTime` or `effectivePeriod` - and a CQL author names the choice, not the type. When the
    plain name holds nothing, the one key that continues it with a capitalised type name answers instead.
    """
    value = resource.get(name)
    if value is not None:
        return value
    if name not in CHOICE_ELEMENT_NAMES:
        return None
    for key, choice_value in resource.items():
        if key.startswith(name) and len(key) > len(name) and key[len(name)].isupper():
            return choice_value
    return None


def member_of(value: Any, name: str) -> Any:
    """Return one member of a value: an element of a document, of a tuple, or of one of CQL's own values.

    FHIR's primitive types hold what they are in `value`, which a document writes as the primitive itself.
    """
    if isinstance(value, dict):
        return _element_of(value, name)
    if isinstance(value, CQLTuple):
        return value.elements.get(name)
    if isinstance(value, CQLInterval):
        members = {
            "low": value.low,
            "high": value.high,
            "lowClosed": value.low_closed,
            "highClosed": value.high_closed,
            "start": value.low,
            "end": value.high,
        }
        return members.get(name)
    if isinstance(value, BaseModel) and name in type(value).model_fields:
        return getattr(value, name)
    return value if name == "value" else None

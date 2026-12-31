"""What tells resources of one DHIS2 name apart in the guide's own list of resources.

The IG publisher refuses a guide whose list names two resources alike, and DHIS2 metadata gives several
resources one name as a matter of course: an option set is a CodeSystem, a ValueSet and a ConceptMap, and
an organisation unit is an Organization and a Location.

A resource with a `title` is listed under it, so the title says which of them it is. An Organization and a
Location have no title and are listed under `name`, which holds the name DHIS2 has; what is listed instead
is the `instance-name` extension of `meta`, the one SUSHI reads. HL7 has renamed that extension and refuses
the new one both on `meta` and beside a `title`, so neither kind of resource can use the other's way.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from dhis2w_fhir_engine.r4.resources import Extension, Meta

#: The extension SUSHI takes a resource's name in `ImplementationGuide.definition.resource` from.
LIST_NAME_EXTENSION_URL = "http://hl7.org/fhir/StructureDefinition/instance-name"


def told_apart(name: str, *distinctions: str) -> str:
    """A DHIS2 name and what this resource is of it, as `Sex (value set)`."""
    return f"{name} ({', '.join(distinctions)})"


def listed_as(name: str, *distinctions: str, profile: list[str]) -> Meta:
    """The `meta` of a resource without a title: its profile, and the name the guide lists it under."""
    listed = told_apart(name, *distinctions)
    return Meta(extension=[Extension(url=LIST_NAME_EXTENSION_URL, valueString=listed)], profile=profile)


def repeated(names: Iterable[str]) -> frozenset[str]:
    """The names held more than once, which a resource type alone does not tell apart."""
    return frozenset(name for name, count in Counter(names).items() if count > 1)

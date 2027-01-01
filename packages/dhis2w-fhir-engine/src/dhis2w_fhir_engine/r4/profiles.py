"""R4 profiles: load StructureDefinitions and IG packages, and check a resource against one.

`ProfileRegistry` holds what was loaded and is handed to an `EvaluationContext` as `profiles`, which is
where FHIRPath's `conformsTo()`, `elementDefinition()` and `slice()` read it. Nothing is downloaded: a
package is a file, or its bytes, the caller already has.

A check walks a definition's snapshot beside the document. It judges cardinality, elements the
definition does not have, primitive formats, fixed and pattern values, `minValue`, `maxValue` and
`maxLength`, slices, required bindings, and invariants of severity `error`. What it could not decide
because something was not loaded is in `ProfileReport.unchecked`, beside the violations it found. The
target types of references, the order of slices, and bindings weaker than required are not judged.
"""

import gzip
import io
import json
import re
import tarfile
from collections.abc import Iterator, Mapping
from copy import deepcopy
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..evaluation.context import EvaluationContext
from ..evaluation.exceptions import FHIRPathError
from ..evaluation.fhirpath import FHIRPathEvaluator, unwrap_primitives
from ..evaluation.fhirpath.values import typed_primitive
from ..ingest import ResourceInput, as_resource_dict
from .binding import STRUCTURE_DEFINITION_BASE

_LOADED_TYPES = ("StructureDefinition", "ValueSet", "CodeSystem")

#: Keys a parsed document may carry that no definition names: the type marker the evaluator leaves on a choice.
_UNDEFINED_KEYS = frozenset({"resourceType", "fhir_comments"})

#: The primitives whose published regex is worth holding a value to. The others admit nearly any string.
_FORMATTED_PRIMITIVES = frozenset({"code", "date", "dateTime", "id", "instant", "oid", "time", "uuid"})
_NUMBER_PRIMITIVES = frozenset({"decimal", "integer", "positiveInt", "unsignedInt"})
#: Invariants R4 publishes with a mistake, by the expression as published, and as they are meant.
_CORRECTED_INVARIANTS = {
    "operator = 'exists' implies (answer is Boolean)": "operator = 'exists' implies (answer is boolean)",
    # ref-1 is about a local reference, and has no answer for one that only displays a name.
    (
        "reference.startsWith('#').not() or "
        "(reference.substring(1).trace('url') in %rootResource.contained.id.trace('ids'))"
    ): (
        "reference.exists() implies (reference.startsWith('#').not() or "
        "(reference.substring(1) in %rootResource.contained.id))"
    ),
}
_REGEX_EXTENSION_URL = "http://hl7.org/fhir/StructureDefinition/regex"


class ProfileIssueKind(StrEnum):
    """What a document did that its profile does not allow."""

    TYPE = "type"
    CARDINALITY = "cardinality"
    UNKNOWN_ELEMENT = "unknown-element"
    VALUE = "value"
    SLICING = "slicing"
    BINDING = "binding"
    INVARIANT = "invariant"


class ProfileIssue(BaseModel):
    """One way a document departs from its profile, and where."""

    model_config = ConfigDict(frozen=True)

    path: str
    kind: ProfileIssueKind
    message: str


class ProfileReport(BaseModel):
    """What checking one document against one profile found."""

    model_config = ConfigDict(frozen=True)

    profile: str
    issues: tuple[ProfileIssue, ...] = ()
    unchecked: tuple[str, ...] = Field(
        default=(), description="What could not be decided, such as a value set nothing loaded."
    )

    @property
    def conforms(self) -> bool:
        """Whether nothing the check could decide was violated."""
        return not self.issues


class _Node:
    """One element of a snapshot, with the elements and slices under it."""

    def __init__(self, element: dict[str, Any], definition: "_Definition") -> None:
        """Hold one ElementDefinition and the definition it came from."""
        self.element = element
        self.definition = definition
        self.children: dict[str, _Node] = {}
        self.slices: dict[str, _Node] = {}

    @property
    def path(self) -> str:
        """The element's path in its definition."""
        return str(self.element.get("path", ""))

    @property
    def types(self) -> list[dict[str, Any]]:
        """The types the element allows."""
        return self.element.get("type") or []

    def stated(self, prefix: str) -> Any:
        """The value of a `fixed[x]`, `pattern[x]`, `minValue[x]` or `maxValue[x]`, None when it states none."""
        return next((value for key, value in self.element.items() if re.fullmatch(prefix + "[A-Z].*", key)), None)


class _Definition:
    """One StructureDefinition with its snapshot arranged as a tree."""

    def __init__(self, document: dict[str, Any]) -> None:
        """Arrange the snapshot; a definition without one cannot be checked against."""
        self.url = str(document.get("url", ""))
        self.type = str(document.get("type", ""))
        self.kind = str(document.get("kind", ""))
        self.abstract = bool(document.get("abstract"))
        elements = (document.get("snapshot") or {}).get("element") or []
        if not elements:
            raise FHIRPathError(f"Profile {self.url} has no snapshot to check against")
        self.nodes: dict[str, _Node] = {}
        for element in elements:
            node = _Node(element, self)
            identity = str(element.get("id") or element["path"])
            self.nodes[identity] = node
            parent_id, _, segment = identity.rpartition(".")
            name, _, slice_name = segment.partition(":")
            if slice_name:
                owner = self.nodes.get(f"{parent_id}.{name}" if parent_id else name)
                if owner is not None:
                    owner.slices[slice_name] = node
            elif parent_id in self.nodes:
                self.nodes[parent_id].children[name] = node
        self.root = next(iter(self.nodes.values()))


class _Item:
    """One value in a document: where it is, its type when the document says, and its `_x` sibling."""

    def __init__(self, value: Any, path: str, type_code: str | None = None, sibling: Any = None) -> None:
        """Hold the value beside what surrounds it."""
        self.value = value
        self.path = path
        self.type_code = type_code
        self.sibling: dict[str, Any] = sibling if isinstance(sibling, dict) else {}

    @property
    def content(self) -> dict[str, Any]:
        """The elements inside this one: its own, or what a primitive's sibling holds."""
        return self.value if isinstance(self.value, dict) else self.sibling


class ProfileRegistry:
    """The StructureDefinitions, ValueSets and CodeSystems profiles are resolved from."""

    def __init__(self) -> None:
        """Start with nothing loaded."""
        self._documents: dict[str, dict[str, bytes | dict[str, Any]]] = {}
        self._definitions: dict[str, _Definition] = {}
        self.evaluator = FHIRPathEvaluator()

    def add(self, resource: ResourceInput) -> None:
        """Load one StructureDefinition, ValueSet or CodeSystem, replacing the same version of the same url."""
        document = as_resource_dict(resource) or {}
        if document.get("resourceType") not in _LOADED_TYPES or not document.get("url"):
            raise ValueError(f"Expected a {', '.join(_LOADED_TYPES)} with a url, got {document.get('resourceType')!r}")
        self._store(document["url"], str(document.get("version", "")), deepcopy(document))

    def load_package(self, package: str | Path | bytes) -> int:
        """Load a FHIR package - the `package.tgz` a registry or an IG build serves - from a path or its bytes.

        Args:
            package: Path to the package, or its content

        Returns:
            How many StructureDefinitions, ValueSets and CodeSystems it held
        """
        content = package if isinstance(package, bytes) else Path(package).read_bytes()
        loaded = 0
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(content))) as archive:
            members = {member.name: member for member in archive.getmembers() if member.isfile()}

            def read(name: str) -> bytes:
                """The content of one file of the package."""
                file = archive.extractfile(members[name])
                return file.read() if file else b""

            if "package/package.json" not in members:
                raise ValueError("Not a FHIR package: it holds no package/package.json")
            if "package/.index.json" in members:
                for entry in json.loads(read("package/.index.json")).get("files", []):
                    name = f"package/{entry.get('filename')}"
                    if entry.get("resourceType") in _LOADED_TYPES and entry.get("url") and name in members:
                        self._store(entry["url"], str(entry.get("version", "")), read(name))
                        loaded += 1
                return loaded
            for name in members:
                if re.fullmatch(r"package/[^/]+\.json", name):
                    document = json.loads(read(name))
                    if document.get("resourceType") in _LOADED_TYPES and document.get("url"):
                        self._store(document["url"], str(document.get("version", "")), document)
                        loaded += 1
        return loaded

    def _store(self, url: str, version: str, document: bytes | dict[str, Any]) -> None:
        """Keep one document, the last loaded being the one an unversioned canonical means."""
        versions = self._documents.setdefault(url, {})
        versions.pop(version, None)
        versions[version] = document
        for known in (url, f"{url}|{version}"):
            self._definitions.pop(known, None)

    def resolve(self, canonical: str) -> dict[str, Any] | None:
        """The document a canonical url names, at its `|version` when it states one, or None when not loaded."""
        url, _, version = canonical.partition("|")
        versions = self._documents.get(url)
        if not versions:
            return None
        key = version or next(reversed(versions))
        document = versions.get(key)
        if isinstance(document, bytes):
            document = versions[key] = json.loads(document)
        return document

    def definition(self, canonical: str) -> _Definition | None:
        """The arranged StructureDefinition a canonical names, or None when it is not loaded."""
        if canonical not in self._definitions:
            document = self.resolve(canonical)
            if document is None or document.get("resourceType") != "StructureDefinition":
                return None
            self._definitions[canonical] = _Definition(document)
        return self._definitions[canonical]

    def type_definition(self, type_code: str) -> _Definition | None:
        """The base definition of an R4 type, or None when it is not loaded."""
        return self.definition(f"{STRUCTURE_DEFINITION_BASE}/{type_code}")

    def check(self, resource: ResourceInput, profile: str, context: EvaluationContext | None = None) -> ProfileReport:
        """Check a resource, or one element of a datatype, against a profile.

        Args:
            resource: The document to judge, as a wire dict or a pydantic model
            profile: The profile's canonical url, optionally with `|version`
            context: Where invariants find a reference resolver, a terminology provider and `%resource`

        Returns:
            The violations found, and what could not be decided

        Raises:
            FHIRPathError: The profile is not loaded, or carries no snapshot
        """
        definition = self.definition(profile)
        if definition is None:
            raise FHIRPathError(f"Cannot resolve profile {profile}: load its StructureDefinition first")
        document = deepcopy(as_resource_dict(resource) or {})
        return _Check(self, context, document).run(definition, profile)

    def conforms(self, element: Any, profile: str, context: EvaluationContext) -> bool:
        """Whether an element conforms to a profile - what FHIRPath's `conformsTo()` answers."""
        if self.definition(profile) is None:
            by_type = _conforms_by_type(element, profile)
            if by_type is not None:
                return by_type
            raise FHIRPathError(f"Cannot resolve profile {profile}: load its StructureDefinition first")
        return isinstance(element, dict) and self.check(element, profile, context).conforms

    def element_definition(self, element: Any, context: EvaluationContext) -> dict[str, Any] | None:
        """The base ElementDefinition of an element navigated out of the context's resource."""
        node = self._locate(element, context)
        return deepcopy(node.element) if node else None

    def in_slice(self, elements: list[Any], profile: str, name: str, context: EvaluationContext) -> list[Any]:
        """The elements a profile puts in a named slice - what FHIRPath's `slice()` answers."""
        definition = self.definition(profile)
        if definition is None:
            raise FHIRPathError(f"Cannot resolve profile {profile}: load its StructureDefinition first")
        owners = [node for node in definition.nodes.values() if name in node.slices]
        if not owners:
            raise FHIRPathError(f"Profile {profile} has no slice named {name}")
        matched: list[Any] = []
        for element in elements:
            owner = owners[0]
            if len(owners) > 1:
                located = self._locate(element, context)
                owner = next((node for node in owners if located and node.path == located.path), owner)
            check = _Check(self, context, context.root_resource or {})
            if check.matching_slice(owner, _Item(deepcopy(unwrap_primitives(element)), owner.path)) == name:
                matched.append(element)
        return matched

    def _locate(self, element: Any, context: EvaluationContext) -> _Node | None:
        """The base definition's node for an element, found by where it sits in the context's resource."""
        parent = getattr(element, "parent", None)
        target, member = (parent, getattr(element, "member_name", None)) if parent is not None else (element, None)
        if not isinstance(target, dict) or not context.root_resource:
            return None
        node = self._find(target, context.root_resource, None)
        return self._child(node, member) if node and member else node

    def _find(self, target: dict[str, Any], value: Any, node: _Node | None) -> _Node | None:
        """Walk a document and its definitions together until the target object itself is reached."""
        if isinstance(value, dict):
            if "resourceType" in value:
                definition = self.type_definition(str(value["resourceType"]))
                node = definition.root if definition else None
            if node is None:
                return None
            if value is target:
                return node
            for key, held in value.items():
                child = self._child(node, key) if isinstance(held, (dict, list)) else None
                for item in held if isinstance(held, list) else [held]:
                    found = self._find(target, item, child) if isinstance(item, dict) else None
                    if found:
                        return found
        return None

    def _child(self, node: _Node, key: str) -> _Node | None:
        """The node of one JSON key under an element, reading through the element's type."""
        for name, child in self.children(node).items():
            if name == key or (name.endswith("[x]") and _choice_type(child, name, key)):
                return child
        return None

    def children(self, node: _Node, type_code: str | None = None) -> dict[str, _Node]:
        """The elements under a node: its own, those it refers to, or those of its type."""
        if node.children:
            return node.children
        reference = str(node.element.get("contentReference", ""))
        if reference:
            url, _, identity = reference.partition("#")
            definition = (self.definition(url) if url else None) or node.definition
            referred = definition.nodes.get(identity) or node.definition.nodes.get(identity)
            return referred.children if referred else {}
        code = type_code or (node.types[0].get("code") if len(node.types) == 1 else None)
        described = self.type_definition(code) if code else None
        return described.root.children if described else {}


def _conforms_by_type(element: Any, profile: str) -> bool | None:
    """Judge a base R4 type's own canonical by type alone, or None when the canonical names no concrete type."""
    base, _, name = profile.partition("|")[0].rpartition("/")
    if base != STRUCTURE_DEFINITION_BASE or not name[:1].isupper() or name in ("Resource", "DomainResource"):
        return None
    return isinstance(element, dict) and element.get("resourceType") == name


def _choice_type(node: _Node, name: str, key: str) -> str | None:
    """The type a JSON key gives a choice element: `Quantity` for `valueQuantity` under `value[x]`."""
    stem = name.removesuffix("[x]")
    if not key.startswith(stem):
        return None
    suffix = key.removeprefix(stem)
    return next(
        (
            code
            for allowed in node.types
            if (code := str(allowed.get("code"))) and code[:1].upper() + code[1:] == suffix
        ),
        None,
    )


def _is_number(value: Any) -> bool:
    """Whether a JSON value is a number, which a boolean is not."""
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _is_exactly(value: Any, fixed: Any) -> bool:
    """Whether a value is the fixed one, setting aside the type marker the evaluator leaves on a choice."""
    if isinstance(value, dict):
        value = {key: held for key, held in value.items() if key not in _UNDEFINED_KEYS}
    return bool(value == fixed) and isinstance(value, bool) == isinstance(fixed, bool)


def _matches_pattern(value: Any, pattern: Any) -> bool:
    """Whether a value holds everything a pattern states, in any position of a list."""
    if isinstance(pattern, dict):
        return isinstance(value, dict) and all(
            key in value and _matches_pattern(value[key], wanted) for key, wanted in pattern.items()
        )
    if isinstance(pattern, list):
        return isinstance(value, list) and all(
            any(_matches_pattern(held, wanted) for held in value) for wanted in pattern
        )
    return bool(value == pattern) and isinstance(value, bool) == isinstance(pattern, bool)


def _values_at(value: Any, path: list[str]) -> list[Any]:
    """Every value a plain element path reaches inside a JSON value."""
    if isinstance(value, list):
        return [found for item in value for found in _values_at(item, path)]
    if not path:
        return [value]
    return _values_at(value[path[0]], path[1:]) if isinstance(value, dict) and path[0] in value else []


class _Check:
    """One document being judged against one profile."""

    def __init__(self, registry: ProfileRegistry, context: EvaluationContext | None, document: dict[str, Any]) -> None:
        """Set out from the document's root; a datatype element is judged inside the context's resource."""
        self.registry = registry
        self.context = context
        self.document = document
        whole = "resourceType" in document or context is None or context.resource is None
        self.resource: dict[str, Any] = document if whole or context is None else context.resource or document
        self.root = self.resource if context is None or context.root_resource is None else context.root_resource
        self.issues: dict[ProfileIssue, None] = {}
        self.unchecked: dict[str, None] = {}

    def run(self, definition: _Definition, profile: str) -> ProfileReport:
        """Judge the whole document."""
        path = str(self.document.get("resourceType") or definition.type)
        self._check_definition(_Item(self.document, path), definition)
        return ProfileReport(profile=profile, issues=tuple(self.issues), unchecked=tuple(self.unchecked))

    def _report(self, item_path: str, kind: ProfileIssueKind, message: str) -> None:
        """Record one violation, once however many definitions state the rule."""
        self.issues[ProfileIssue(path=item_path, kind=kind, message=message)] = None

    def _violates(self, item: _Item, definition: _Definition) -> bool:
        """Whether an item breaks a definition, judged aside so a choice of profiles can be tried in turn."""
        aside = _Check(self.registry, self.context, self.document)
        aside.resource, aside.root = self.resource, self.root
        aside._check_definition(item, definition)
        self.unchecked.update(aside.unchecked)
        return bool(aside.issues)

    def _check_definition(self, item: _Item, definition: _Definition) -> None:
        """Judge an item against a whole definition: its type, then everything from the snapshot's root down."""
        if definition.kind == "resource" and not definition.abstract:
            actual = item.content.get("resourceType")
            if actual != definition.type:
                self._report(item.path, ProfileIssueKind.TYPE, f"expected {definition.type}, found {actual}")
                return
        self._check_rules(item, definition.root)
        self._check_children(item, definition.root.children)

    def _check_item(self, item: _Item, node: _Node) -> None:
        """Judge one value against its element: the element's rules, then what is inside it."""
        self._check_rules(item, node)
        code = item.type_code
        if node.children:
            self._check_children(item, node.children)
        elif node.element.get("contentReference"):
            self._check_children(item, self.registry.children(node))
        elif code:
            self._check_type(item, node, code)

    def _check_type(self, item: _Item, node: _Node, code: str) -> None:
        """Judge a value by its datatype, by the profiles its element puts on that type, or by its resource type."""
        self._check_primitive(item, code)
        allowed = next((entry for entry in node.types if entry.get("code") == code), {})
        profiles = [str(url) for url in allowed.get("profile") or []]
        definitions = [found for url in profiles if (found := self.registry.definition(url))]
        if profiles:
            if len(definitions) < len(profiles):
                missing = sorted(url for url in profiles if self.registry.definition(url) is None)
                self.unchecked[f"profile {', '.join(missing)} is not loaded"] = None
            elif len(definitions) == 1:
                self._check_within(item, definitions[0])
            elif all(self._violates(item, definition) for definition in definitions):
                self._report(item.path, ProfileIssueKind.TYPE, f"conforms to none of {', '.join(profiles)}")
            return
        if not isinstance(item.value, dict):
            for index, extension in enumerate(item.sibling.get("extension") or []):
                extension_type = self.registry.type_definition("Extension")
                if extension_type:
                    self._check_definition(_Item(extension, f"{item.path}.extension[{index}]"), extension_type)
            return
        name = str(item.value.get("resourceType", code))
        definition = self.registry.type_definition(name)
        if definition is None:
            self.unchecked[f"type {name} is not loaded"] = None
            return
        self._check_within(item, definition)

    def _check_within(self, item: _Item, definition: _Definition) -> None:
        """Judge a value against a definition, moving `%resource` when the value is a resource of its own."""
        resource = self.resource
        if isinstance(item.value, dict) and "resourceType" in item.value:
            self.resource = item.value
        self._check_definition(item, definition)
        self.resource = resource

    def _check_children(self, item: _Item, children: dict[str, _Node]) -> None:
        """Judge the elements inside a value: how many of each, each of them, and any no element accounts for."""
        content = item.content
        known: set[str] = set()
        for name, node in children.items():
            held = list(self._held(item, name, node, known))
            self._check_count(item.path, name, len(held), node)
            for child in held:
                self._check_item(child, node)
            if node.slices:
                self._check_slices(item.path, name, held, node)
        if children:
            for key in content:
                if key.removeprefix("_") not in known and key not in _UNDEFINED_KEYS:
                    self._report(
                        f"{item.path}.{key}", ProfileIssueKind.UNKNOWN_ELEMENT, f"{key} is not an element of this type"
                    )

    def _held(self, item: _Item, name: str, node: _Node, known: set[str]) -> Iterator[_Item]:
        """The values a document holds for one element, noting the keys they came from."""
        content = item.content
        if name.endswith("[x]"):
            stated = {key.removeprefix("_") for key in content if _choice_type(node, name, key.removeprefix("_"))}
        else:
            stated = {name} if name in content or f"_{name}" in content else set()
        for key in sorted(stated):
            known.add(key)
            code = _choice_type(node, name, key) if name.endswith("[x]") else None
            if code is None and node.types:
                code = str(node.types[0].get("code"))
            value, sibling = content.get(key), content.get(f"_{key}")
            many = isinstance(value, list) or isinstance(sibling, list)
            repeats = node.element.get("base", {}).get("max", node.element.get("max")) != "1"
            if value is not None and many != repeats:
                expected = "a list" if repeats else "one value"
                self._report(f"{item.path}.{key}", ProfileIssueKind.TYPE, f"expected {expected}")
                if not many:
                    value, sibling = [value], [sibling]
            values: list[Any] = value if isinstance(value, list) else [value]
            siblings: list[Any] = sibling if isinstance(sibling, list) else [sibling]
            for index in range(max(len(values), len(siblings))):
                one = values[index] if index < len(values) else None
                beside = siblings[index] if index < len(siblings) else None
                if one is not None or beside is not None:
                    suffix = f"[{index}]" if repeats else ""
                    yield _Item(one, f"{item.path}.{key}{suffix}", code, beside)

    def _check_count(self, path: str, name: str, count: int, node: _Node, label: str = "") -> None:
        """Judge how often an element or a slice occurs."""
        minimum, maximum = int(node.element.get("min", 0)), str(node.element.get("max", "*"))
        if count < minimum or (maximum != "*" and count > int(maximum)):
            self._report(
                f"{path}.{name}{label}", ProfileIssueKind.CARDINALITY, f"found {count}, allowed {minimum}..{maximum}"
            )

    def _check_rules(self, item: _Item, node: _Node) -> None:
        """Judge a value against what its ElementDefinition states about the value itself."""
        value = item.value
        if value is not None:
            fixed, pattern = node.stated("fixed"), node.stated("pattern")
            if fixed is not None and not _is_exactly(value, fixed):
                self._report(item.path, ProfileIssueKind.VALUE, f"must be exactly {json.dumps(fixed)}")
            if pattern is not None and not _matches_pattern(value, pattern):
                self._report(item.path, ProfileIssueKind.VALUE, f"must match {json.dumps(pattern)}")
            self._check_bounds(item, node)
            binding = node.element.get("binding") or {}
            if binding.get("strength") == "required" and binding.get("valueSet"):
                self._check_binding(item, str(binding["valueSet"]))
        for constraint in node.element.get("constraint") or []:
            if constraint.get("severity") == "error":
                self._check_invariant(item, constraint)

    def _check_bounds(self, item: _Item, node: _Node) -> None:
        """Judge a value against the largest and smallest its element admits."""
        length = node.element.get("maxLength")
        if length is not None and isinstance(item.value, str) and len(item.value) > length:
            self._report(item.path, ProfileIssueKind.VALUE, f"is longer than {length} characters")
        for prefix, sign in (("minValue", 1), ("maxValue", -1)):
            bound = node.stated(prefix)
            if bound is None:
                continue
            if not _is_number(bound):
                self.unchecked[f"{prefix} of {node.path} is not a number"] = None
            elif _is_number(item.value) and (Decimal(str(item.value)) - Decimal(str(bound))) * sign < 0:
                side = "at least" if sign > 0 else "at most"
                self._report(item.path, ProfileIssueKind.VALUE, f"must be {side} {bound}")

    def _check_primitive(self, item: _Item, code: str) -> None:
        """Judge the JSON kind of a primitive, and the format of the primitives that have one."""
        value = item.value
        if value is None or not (code[:1].islower() or "/" in code) or code == "xhtml":
            return
        if code == "boolean":
            valid = isinstance(value, bool)
        elif code in _NUMBER_PRIMITIVES:
            whole = code != "decimal"
            least = {"positiveInt": 1, "unsignedInt": 0}.get(code)
            valid = isinstance(value, int if whole else (int, float, Decimal)) and not isinstance(value, bool)
            valid = valid and (least is None or value >= least)
        else:
            valid = isinstance(value, str) and value != ""
            definition = self.registry.type_definition(code) if valid and code in _FORMATTED_PRIMITIVES else None
            if definition:
                expression = _primitive_regex(definition)
                valid = expression is None or re.fullmatch(expression, value) is not None
        if not valid:
            name = "string" if "/" in code else code
            self._report(item.path, ProfileIssueKind.VALUE, f"{json.dumps(value, default=str)} is not a valid {name}")

    def _check_invariant(self, item: _Item, constraint: Mapping[str, Any]) -> None:
        """Judge one invariant, true being the only answer that satisfies it."""
        key, expression = str(constraint.get("key")), constraint.get("expression")
        if not expression:
            self.unchecked[f"invariant {key} has no FHIRPath expression"] = None
            return
        if key == "ele-1":
            if item.value in (None, "", {}) and not item.sibling:
                self._report(item.path, ProfileIssueKind.INVARIANT, "ele-1: has neither a value nor children")
            return
        if item.value is None:
            return
        if key == "dom-3":
            self._check_contained_are_used(item)
            return
        expression = _CORRECTED_INVARIANTS.get(str(expression), str(expression))
        try:
            focus = [
                item.value
                if isinstance(item.value, dict)
                else typed_primitive(item.value, item.type_code, item.sibling)
            ]
            answer = self.registry.evaluator.evaluate(str(expression), focus, self._invariant_context())
        except Exception as error:  # A rule the engine cannot run is undecided, and never the document's fault.
            self.unchecked[f"invariant {key} could not be evaluated: {error}"] = None
            return
        if not answer:
            self.unchecked[f"invariant {key} has no answer: {constraint.get('human', expression)}"] = None
        elif unwrap_primitives(answer) != [True]:
            self._report(item.path, ProfileIssueKind.INVARIANT, f"{key}: {constraint.get('human', expression)}")

    def _check_contained_are_used(self, item: _Item) -> None:
        """Judge dom-3 directly: its expression turns on which strings are canonicals, which JSON does not say."""
        contained = item.content.get("contained") or []
        strings = set(_strings(item.content))
        for index, resource in enumerate(contained):
            if f"#{resource.get('id')}" not in strings and "#" not in set(_strings(resource)):
                path = f"{item.path}.contained[{index}]"
                self._report(path, ProfileIssueKind.INVARIANT, "dom-3: is referred to from nowhere in the resource")

    def _invariant_context(self) -> EvaluationContext:
        """The context an invariant is evaluated in, reading the caller's resolver and terminology."""
        given = self.context
        return EvaluationContext(
            resource=self.resource,
            root_resource=self.root,
            now=given.now if given else None,
            reference_resolver=given.reference_resolver if given else None,
            terminology_provider=given.terminology_provider if given else None,
            fhir_binding=given.fhir_binding if given else None,
            profiles=self.registry,
        )

    def _check_binding(self, item: _Item, value_set: str) -> None:
        """Judge a coded value against the value set its element requires."""
        value = item.value
        if isinstance(value, dict):
            codings = value.get("coding") or [] if "coding" in value or "text" in value else [value]
        else:
            codings = [{"code": value}]
        verdicts = [self._is_member(value_set, coding) for coding in codings if isinstance(coding, dict)]
        if True in verdicts:
            return
        if None in verdicts:
            self.unchecked[f"value set {value_set} could not be decided"] = None
            return
        shown = ", ".join(str(coding.get("code")) for coding in codings if isinstance(coding, dict)) or "no code"
        self._report(item.path, ProfileIssueKind.BINDING, f"{shown} is not in the required value set {value_set}")

    def _is_member(self, value_set: str, coding: dict[str, Any]) -> bool | None:
        """Whether a code is in a value set, from what is loaded or the caller's terminology, None when unknown."""
        code, system = coding.get("code"), coding.get("system")
        if not isinstance(code, str):
            return False
        verdict = _in_value_set(self.registry, value_set, system, code, frozenset())
        provider = self.context.terminology_provider if self.context else None
        if verdict is None and provider is not None and system:
            return provider.member_of(value_set.partition("|")[0], code, str(system))
        return verdict

    def _check_slices(self, path: str, name: str, held: list[_Item], node: _Node) -> None:
        """Sort the values of a sliced element into its slices, and judge each slice."""
        members: dict[str, list[_Item]] = {slice_name: [] for slice_name in node.slices}
        for item in held:
            slice_name = self.matching_slice(node, item)
            if slice_name is not None:
                members[slice_name].append(item)
            elif (node.element.get("slicing") or {}).get("rules") == "closed":
                self._report(item.path, ProfileIssueKind.SLICING, "is in no slice, and no other value is allowed")
        for slice_name, items in members.items():
            slice_node = node.slices[slice_name]
            self._check_count(path, name, len(items), slice_node, f":{slice_name}")
            for item in items:
                self._check_item(item, slice_node)

    def matching_slice(self, node: _Node, item: _Item) -> str | None:
        """The slice whose discriminators a value meets, None when it is in none that could be decided."""
        discriminators = (node.element.get("slicing") or {}).get("discriminator") or []
        for name, slice_node in node.slices.items():
            verdicts = [self._discriminates(item, slice_node, entry) for entry in discriminators]
            if False in verdicts:
                continue
            if not verdicts or None in verdicts:
                self.unchecked[f"slice {node.path}:{name} could not be told apart"] = None
                continue
            return name
        return None

    def _discriminates(self, item: _Item, slice_node: _Node, discriminator: Mapping[str, Any]) -> bool | None:
        """Whether a value meets one discriminator of a slice, None when it cannot be decided."""
        kind, path = str(discriminator.get("type")), str(discriminator.get("path"))
        segments = [] if path == "$this" else path.split(".")
        if any(not re.fullmatch(r"\w+", segment) for segment in segments):
            return None
        if kind == "type":
            return self._has_slice_type(item, slice_node, segments)
        found = _values_at(item.content if segments or item.value is None else item.value, segments)
        stated = self._stated_at(slice_node, segments)
        if stated is None:
            return None
        target, pattern = stated
        if kind == "exists":
            return bool(found) == (target is not None and target.element.get("max") != "0")
        if kind not in ("value", "pattern"):
            return None
        if pattern is not None:
            return any(_matches_pattern(value, pattern) for value in found)
        binding = (target.element.get("binding") or {}) if target else {}
        if binding.get("strength") != "required" or not binding.get("valueSet"):
            return None
        verdicts = [
            self._is_member(str(binding["valueSet"]), coding) for value in found for coding in (_codings(value))
        ]
        return True if True in verdicts else None if None in verdicts else False

    def _has_slice_type(self, item: _Item, slice_node: _Node, segments: list[str]) -> bool | None:
        """Whether the value a type discriminator points at is of a type the slice allows."""
        if segments:
            target = self._stated_at(slice_node, segments)
            values = _values_at(item.content, segments)
            actual = {value.get("resourceType") for value in values if isinstance(value, dict)}
            node = target[0] if target else None
        else:
            inner = item.value.get("resourceType") if isinstance(item.value, dict) else None
            actual, node = {inner or item.type_code}, slice_node
        if node is None or None in actual:
            return None
        return bool(actual & {allowed.get("code") for allowed in node.types})

    def _stated_at(self, node: _Node, segments: list[str]) -> tuple[_Node | None, Any] | None:
        """The element a slice describes at a path, with the fixed or pattern value stated for it there.

        The value may be stated on the element itself, or inside the pattern of an element above it, or
        in the profile the slice puts on its type. None when the slice says nothing about the path.
        """
        for depth in range(len(segments) + 1):
            stated = node.stated("fixed")
            stated = node.stated("pattern") if stated is None else stated
            if stated is not None:
                inside = _values_at(stated, segments[depth:])
                if inside:
                    return (node if depth == len(segments) else None), inside[0]
            if depth == len(segments):
                return node, None
            child = node.children.get(segments[depth])
            if child is None:
                profiles = [str(url) for entry in node.types for url in entry.get("profile") or []]
                definition = self.registry.definition(profiles[0]) if len(profiles) == 1 else None
                children = definition.root.children if definition else self.registry.children(node)
                child = children.get(segments[depth])
            if child is None:
                return None
            node = child
        return None


def _strings(value: Any) -> Iterator[str]:
    """Every string inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for held in value.values() if isinstance(value, dict) else value:
            yield from _strings(held)


def _codings(value: Any) -> list[dict[str, Any]]:
    """The codings a coded value holds: a code, a Coding, or a CodeableConcept."""
    if isinstance(value, dict):
        return [coding for coding in value.get("coding", [value]) if isinstance(coding, dict)]
    return [{"code": value}]


def _primitive_regex(definition: _Definition) -> str | None:
    """The regular expression an R4 primitive's definition states for its value."""
    value = definition.root.children.get("value")
    extensions = [extension for entry in (value.types if value else []) for extension in entry.get("extension") or []]
    return next((str(entry["valueString"]) for entry in extensions if entry.get("url") == _REGEX_EXTENSION_URL), None)


def _in_value_set(
    registry: ProfileRegistry, canonical: str, system: Any, code: str, visiting: frozenset[str]
) -> bool | None:
    """Whether a code is in a loaded value set; a code without a system matches in any. None when undecidable."""
    document = registry.resolve(canonical)
    if document is None or document.get("resourceType") != "ValueSet" or canonical in visiting:
        return None
    visiting = visiting | {canonical}
    compose = document.get("compose") or {}
    included = _any_of(_in_component(registry, part, system, code, visiting) for part in compose.get("include") or [])
    excluded = _any_of(_in_component(registry, part, system, code, visiting) for part in compose.get("exclude") or [])
    verdict = False if excluded else None if excluded is None and included is not False else included
    expansion = document.get("expansion") or {}
    if (verdict is None or not compose) and expansion.get("contains"):
        entries = list(_expanded(expansion["contains"]))
        if any(entry.get("code") == code and system in (None, entry.get("system")) for entry in entries):
            return True
        return None if int(expansion.get("total", 0)) > len(entries) else False
    return verdict if compose else None


def _any_of(verdicts: Iterator[bool | None]) -> bool | None:
    """Whether any verdict holds: True wins, then an undecided one, then False."""
    found = set(verdicts)
    return True if True in found else None if None in found else False


def _expanded(entries: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Every selectable entry of an expansion, however deep."""
    for entry in entries:
        if not entry.get("abstract"):
            yield entry
        yield from _expanded(entry.get("contains") or [])


def _in_component(
    registry: ProfileRegistry, component: dict[str, Any], system: Any, code: str, visiting: frozenset[str]
) -> bool | None:
    """Whether one include or exclude of a value set selects a code; everything it states must hold."""
    verdicts: list[bool | None] = [
        _in_value_set(registry, str(url), system, code, visiting) for url in component.get("valueSet") or []
    ]
    stated = component.get("system")
    if stated:
        if system not in (None, stated):
            return False
        if "concept" in component:
            verdicts.append(any(concept.get("code") == code for concept in component["concept"]))
        else:
            listed = _in_code_system(registry, str(stated), code)
            verdicts.append(None if component.get("filter") and listed is not False else listed)
    return False if False in verdicts else None if None in verdicts or not verdicts else True


def _in_code_system(registry: ProfileRegistry, url: str, code: str) -> bool | None:
    """Whether a loaded code system defines a code, None when it is not loaded or not complete."""
    document = registry.resolve(url)
    if document is None or document.get("resourceType") != "CodeSystem" or document.get("content") != "complete":
        return None
    folded = document.get("caseSensitive") is False
    wanted = code.casefold() if folded else code
    pending = list(document.get("concept") or [])
    while pending:
        concept = pending.pop()
        held = str(concept.get("code"))
        if (held.casefold() if folded else held) == wanted:
            return True
        pending.extend(concept.get("concept") or [])
    return False

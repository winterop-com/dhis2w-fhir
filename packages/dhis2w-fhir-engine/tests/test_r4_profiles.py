"""Tests for loading R4 profiles and judging documents against them."""

import gzip
import io
import json
import tarfile
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from dhis2w_fhir_engine import EvaluationContext, FHIRPathEvaluator, ProfileRegistry, unwrap_primitives
from dhis2w_fhir_engine.evaluation.exceptions import FHIRPathError
from dhis2w_fhir_engine.r4.resources import Patient

BASE = "http://hl7.org/fhir/StructureDefinition"
CHILD = "http://example.org/fhir/StructureDefinition/child"
WEIGHT = "http://example.org/fhir/StructureDefinition/weight"
SEXES = "http://example.org/fhir/ValueSet/sexes"
VILLAGE = "http://example.org/fhir/StructureDefinition/village"


def _element(identity: str, types: str = "", low: int = 0, high: str = "1", **stated: Any) -> dict[str, Any]:
    """One snapshot element; `types` is space separated, and `base` repeats when the element does."""
    element: dict[str, Any] = {"id": identity, "path": identity.split(":")[0], "min": low, "max": high}
    element["base"] = {"max": stated.pop("base", high)}
    if types:
        element["type"] = [{"code": code} for code in types.split()]
    return {**element, **stated}


def _definition(url: str, type_name: str, *elements: dict[str, Any], **stated: Any) -> dict[str, Any]:
    """A StructureDefinition with the snapshot given."""
    return {
        "resourceType": "StructureDefinition",
        "url": url,
        "type": type_name,
        "kind": "resource",
        "snapshot": {"element": [_element(type_name, high="*"), *elements]},
        **stated,
    }


def _invariant(key: str, expression: str, severity: str = "error") -> dict[str, Any]:
    """One constraint of an element."""
    return {"key": key, "severity": severity, "human": f"{key} holds", "expression": expression}


CHILD_PROFILE = _definition(
    CHILD,
    "Patient",
    _element("Patient.id", "http://hl7.org/fhirpath/System.String"),
    _element("Patient.meta", "Meta"),
    _element("Patient.contained", "Resource", high="*"),
    _element(
        "Patient.extension",
        "Extension",
        high="*",
        slicing={"discriminator": [{"type": "value", "path": "url"}], "rules": "open"},
    ),
    _element("Patient.extension:village", low=1, base="*", type=[{"code": "Extension", "profile": [VILLAGE]}]),
    _element("Patient.active", "boolean"),
    _element(
        "Patient.identifier",
        "Identifier",
        low=1,
        high="*",
        slicing={"discriminator": [{"type": "value", "path": "system"}], "rules": "closed"},
    ),
    _element("Patient.identifier:uid", "Identifier", low=1, base="*"),
    _element("Patient.identifier:uid.system", "uri", low=1, fixedUri="http://example.org/uid"),
    _element("Patient.identifier:uid.value", "string", low=1, maxLength=11),
    _element(
        "Patient.name",
        "HumanName",
        low=1,
        high="*",
        constraint=[
            _invariant("kid-1", "family.exists() or text.exists()"),
            _invariant("kid-2", "false", "warning"),
        ],
    ),
    _element("Patient.gender", "code", low=1, binding={"strength": "required", "valueSet": f"{SEXES}|1.0"}),
    _element("Patient.birthDate", "date"),
    _element("Patient.deceased[x]", "boolean dateTime"),
    _element("Patient.multipleBirth[x]", "integer", minValueInteger=1, maxValueInteger=9),
    _element("Patient.maritalStatus", "CodeableConcept", patternCodeableConcept={"coding": [{"code": "S"}]}),
    _element("Patient.photo", "Attachment", high="0", base="*"),
    _element("Patient.contact", "BackboneElement", high="*"),
    _element("Patient.contact.name", "HumanName", low=1),
)

VILLAGE_EXTENSION = _definition(
    VILLAGE,
    "Extension",
    _element("Extension.url", "uri", low=1, fixedUri=VILLAGE),
    _element("Extension.value[x]", "string", low=1),
    kind="complex-type",
)

HUMAN_NAME = _definition(
    f"{BASE}/HumanName",
    "HumanName",
    _element("HumanName.use", "code"),
    _element("HumanName.text", "string"),
    _element("HumanName.family", "string"),
    _element("HumanName.given", "string", high="*"),
    kind="complex-type",
)

DATE_TYPE = _definition(
    f"{BASE}/date",
    "date",
    _element(
        "date.value",
        type=[
            {
                "code": "http://hl7.org/fhirpath/System.Date",
                "extension": [{"url": f"{BASE}/regex", "valueString": "[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?"}],
            }
        ],
    ),
    kind="primitive-type",
)

SEX_VALUES = {
    "resourceType": "ValueSet",
    "url": SEXES,
    "version": "1.0",
    "compose": {
        "include": [{"system": "http://example.org/sex"}],
        "exclude": [{"system": "http://example.org/sex", "concept": [{"code": "other"}]}],
    },
}
SEX_CODES = {
    "resourceType": "CodeSystem",
    "url": "http://example.org/sex",
    "content": "complete",
    "concept": [{"code": "female"}, {"code": "male", "concept": [{"code": "boy"}]}, {"code": "other"}],
}

VALID: dict[str, Any] = {
    "resourceType": "Patient",
    "id": "p1",
    "extension": [{"url": VILLAGE, "valueString": "Bo"}, {"url": "http://example.org/other", "valueString": "x"}],
    "identifier": [{"system": "http://example.org/uid", "value": "Kj9HgT4mQpz"}],
    "name": [{"family": "Kamara", "given": ["Aminata"]}],
    "gender": "female",
    "birthDate": "2024-06-01",
    "deceasedBoolean": False,
    "multipleBirthInteger": 2,
    "maritalStatus": {"coding": [{"code": "S", "display": "Never married"}], "text": "single"},
    "contact": [{"name": {"text": "Mother"}}],
}


@pytest.fixture
def registry() -> ProfileRegistry:
    """The profile, and everything it refers to."""
    loaded = ProfileRegistry()
    for document in (CHILD_PROFILE, VILLAGE_EXTENSION, HUMAN_NAME, DATE_TYPE, SEX_VALUES, SEX_CODES):
        loaded.add(document)
    return loaded


def test_a_document_meeting_the_profile_conforms(registry: ProfileRegistry) -> None:
    """Every rule of the profile is met, and what is not loaded is named rather than passed in silence."""
    report = registry.check(VALID, CHILD)
    assert report.issues == ()
    assert report.conforms
    assert "type CodeableConcept is not loaded" in report.unchecked


@pytest.mark.parametrize(
    ("change", "kind", "path"),
    [
        ({"name": None}, "cardinality", "Patient.name"),
        ({"photo": [{"title": "x"}]}, "cardinality", "Patient.photo"),
        ({"deceasedDateTime": "2024"}, "cardinality", "Patient.deceased[x]"),
        ({"contact": [{}]}, "cardinality", "Patient.contact[0].name"),
        ({"extension": None}, "cardinality", "Patient.extension:village"),
        ({"extension": [{"url": VILLAGE}]}, "cardinality", "Patient.extension[0].value[x]"),
        ({"brithDate": "2024"}, "unknown-element", "Patient.brithDate"),
        ({"deceasedString": "yes"}, "unknown-element", "Patient.deceasedString"),
        ({"name": [{"family": "K", "famly": "K"}]}, "unknown-element", "Patient.name[0].famly"),
        ({"name": {"family": "K"}}, "type", "Patient.name"),
        ({"gender": ["female"]}, "type", "Patient.gender"),
        ({"active": "true"}, "value", "Patient.active"),
        ({"birthDate": "1 June"}, "value", "Patient.birthDate"),
        ({"multipleBirthInteger": 10}, "value", "Patient.multipleBirthInteger"),
        ({"multipleBirthInteger": 0}, "value", "Patient.multipleBirthInteger"),
        ({"multipleBirthInteger": True}, "value", "Patient.multipleBirthInteger"),
        ({"maritalStatus": {"text": "single"}}, "value", "Patient.maritalStatus"),
        (
            {"identifier": [{"system": "http://example.org/uid", "value": "far too long"}]},
            "value",
            "Patient.identifier[0].value",
        ),
        (
            {"identifier": [*VALID["identifier"], {"system": "http://example.org/x", "value": "1"}]},
            "slicing",
            "Patient.identifier[1]",
        ),
        ({"gender": "woman"}, "binding", "Patient.gender"),
        ({"gender": "other"}, "binding", "Patient.gender"),
        ({"name": [{"given": ["Aminata"]}]}, "invariant", "Patient.name[0]"),
        ({"resourceType": "Person"}, "type", "Person"),
    ],
)
def test_each_rule_is_judged(registry: ProfileRegistry, change: dict[str, Any], kind: str, path: str) -> None:
    """Breaking one rule reports that rule, at the element that broke it."""
    document = {key: value for key, value in {**VALID, **change}.items() if value is not None}
    report = registry.check(document, CHILD)
    assert not report.conforms
    assert (kind, path) in {(issue.kind.value, issue.path) for issue in report.issues}


def test_a_primitive_stating_only_its_extension_is_present(registry: ProfileRegistry) -> None:
    """`_gender` carrying a data-absent-reason meets the cardinality, and gives no code to judge."""
    document = {key: value for key, value in VALID.items() if key != "gender"}
    document["_gender"] = {"extension": [{"url": f"{BASE}/data-absent-reason", "valueCode": "unknown"}]}
    assert registry.check(document, CHILD).conforms


def test_a_value_set_that_is_not_loaded_is_left_undecided() -> None:
    """A code is not refused for want of a value set, and the report says it was not judged."""
    registry = ProfileRegistry()
    registry.add(CHILD_PROFILE)
    registry.add(VILLAGE_EXTENSION)
    report = registry.check({**VALID, "gender": "anything"}, CHILD)
    assert report.conforms
    assert f"value set {SEXES}|1.0 could not be decided" in report.unchecked


def test_an_invariant_without_an_answer_is_left_undecided() -> None:
    """A rule that answers empty says nothing about the document, and one that cannot run is no fault of its."""
    registry = ProfileRegistry()
    rules = [_invariant("a-1", "text.contains('x').not()"), _invariant("a-2", "nonsense(")]
    registry.add(_definition(CHILD, "Patient", _element("Patient.name", "HumanName", high="*", constraint=rules)))
    report = registry.check({"resourceType": "Patient", "name": [{"family": "K"}]}, CHILD)
    assert report.conforms
    assert any("a-1 has no answer" in note for note in report.unchecked)
    assert any("a-2 could not be evaluated" in note for note in report.unchecked)


@pytest.mark.parametrize(
    ("reference", "conforms"),
    [
        ({"display": "Dr Adams"}, True),
        ({"reference": "Practitioner/1"}, True),
        ({"reference": "#adams"}, True),
        ({"reference": "#nobody"}, False),
    ],
)
def test_only_a_local_reference_needs_a_contained_resource(reference: dict[str, str], conforms: bool) -> None:
    """R4's ref-1 is decided for every reference, one that only displays a name included."""
    registry = ProfileRegistry()
    rule = _invariant(
        "ref-1",
        "reference.startsWith('#').not() or "
        "(reference.substring(1).trace('url') in %rootResource.contained.id.trace('ids'))",
    )
    element = _element("Patient.managingOrganization", "Reference", constraint=[rule])
    registry.add(_definition(CHILD, "Patient", element))
    patient = {
        "resourceType": "Patient",
        "contained": [{"resourceType": "Organization", "id": "adams", "name": "Adams"}],
        "managingOrganization": reference,
    }
    report = registry.check(patient, CHILD)
    assert not any("ref-1" in note for note in report.unchecked)
    assert any("ref-1" in issue.message for issue in report.issues) is not conforms


def test_checking_leaves_the_document_alone(registry: ProfileRegistry) -> None:
    """The evaluator marks the choice elements it reads, and does so on a copy."""
    document = deepcopy(VALID)
    registry.check(document, CHILD)
    assert document == VALID


def test_a_model_is_judged_as_its_document(registry: ProfileRegistry) -> None:
    """A pydantic resource is accepted, elements the model does not name included."""
    assert registry.check(Patient.read_document(VALID), CHILD).conforms


@pytest.mark.parametrize("canonical", ["http://example.org/none", f"{CHILD}|9.9"])
def test_a_profile_that_is_not_loaded_is_an_error(registry: ProfileRegistry, canonical: str) -> None:
    """Neither an unknown url nor an unknown version of a known one is guessed at."""
    with pytest.raises(FHIRPathError, match="Cannot resolve profile"):
        registry.check(VALID, canonical)


def test_a_profile_without_a_snapshot_is_an_error() -> None:
    """A differential alone does not say what the whole profile requires."""
    registry = ProfileRegistry()
    registry.add({"resourceType": "StructureDefinition", "url": CHILD, "type": "Patient", "differential": {}})
    with pytest.raises(FHIRPathError, match="has no snapshot"):
        registry.check(VALID, CHILD)


def test_only_profile_documents_are_loaded() -> None:
    """A document no profile is resolved from is refused where it is given."""
    with pytest.raises(ValueError, match="Expected a StructureDefinition"):
        ProfileRegistry().add(VALID)


def _package(files: dict[str, Any]) -> bytes:
    """A FHIR package holding the files given."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, document in files.items():
            content = json.dumps(document).encode()
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return gzip.compress(buffer.getvalue())


@pytest.mark.parametrize("indexed", [True, False])
def test_a_package_is_loaded_with_or_without_its_index(tmp_path: Path, indexed: bool) -> None:
    """The definitions and vocabulary are taken, and the examples and other resources are not."""
    files: dict[str, Any] = {
        "package/package.json": {"name": "example"},
        "package/profile.json": {**CHILD_PROFILE, "version": "2.0"},
        "package/sexes.json": SEX_VALUES,
        "package/patient.json": VALID,
        "package/example/old.json": {**CHILD_PROFILE, "version": "1.0"},
    }
    if indexed:
        entries = [
            {
                "filename": name.removeprefix("package/"),
                **{key: files[name].get(key) for key in ("resourceType", "url")},
            }
            for name in ("package/profile.json", "package/sexes.json", "package/patient.json")
        ]
        files["package/.index.json"] = {"files": [{**entry, "version": "2.0"} for entry in entries]}
    path = tmp_path / "package.tgz"
    path.write_bytes(_package(files))

    registry = ProfileRegistry()
    assert registry.load_package(path) == 2
    assert registry.resolve(f"{CHILD}|2.0") is not None
    assert registry.resolve(f"{CHILD}|1.0") is None


def test_an_archive_that_is_no_package_is_refused() -> None:
    """A tarball without package.json is some other file."""
    with pytest.raises(ValueError, match="Not a FHIR package"):
        ProfileRegistry().load_package(_package({"readme.json": {}}))


def test_an_unversioned_canonical_means_the_version_loaded_last() -> None:
    """Two versions live side by side, and each is still reached by its own number."""
    registry = ProfileRegistry()
    registry.add({**CHILD_PROFILE, "version": "1"})
    registry.add({**CHILD_PROFILE, "version": "2"})
    latest, first = registry.resolve(CHILD), registry.resolve(f"{CHILD}|1")
    assert latest is not None
    assert first is not None
    assert (latest["version"], first["version"]) == ("2", "1")


def _blood_pressure() -> dict[str, Any]:
    """A profile telling its slices apart by pattern, by type and by presence."""
    return _definition(
        WEIGHT,
        "Observation",
        _element(
            "Observation.category",
            "CodeableConcept",
            high="*",
            slicing={"discriminator": [{"type": "pattern", "path": "$this"}], "rules": "open"},
        ),
        _element("Observation.category:vital", low=1, base="*", patternCodeableConcept={"coding": [{"code": "vital"}]}),
        _element(
            "Observation.value[x]",
            "Quantity string",
            slicing={"discriminator": [{"type": "type", "path": "$this"}], "rules": "closed"},
        ),
        _element("Observation.value[x]:valueQuantity", "Quantity", low=1),
        _element("Observation.value[x]:valueQuantity.value", "decimal"),
        _element("Observation.value[x]:valueQuantity.unit", "string", low=1),
        _element(
            "Observation.component",
            "BackboneElement",
            high="*",
            slicing={"discriminator": [{"type": "value", "path": "code.coding.code"}], "rules": "open"},
        ),
        _element("Observation.component:upper", low=1, base="*"),
        _element("Observation.component:upper.code", low=1, patternCodeableConcept={"coding": [{"code": "up"}]}),
    )


@pytest.mark.parametrize(
    ("change", "path"),
    [
        ({}, None),
        ({"category": [{"coding": [{"code": "lab"}]}]}, "Observation.category:vital"),
        ({"valueQuantity": {"value": 1}}, "Observation.valueQuantity.unit"),
        ({"component": [{"code": {"coding": [{"code": "down"}]}}]}, "Observation.component:upper"),
    ],
)
def test_slices_are_told_apart_by_their_discriminators(change: dict[str, Any], path: str | None) -> None:
    """A value lands in the slice its pattern, type or nested code names, and the slice's rules follow."""
    registry = ProfileRegistry()
    registry.add(_blood_pressure())
    document = {
        "resourceType": "Observation",
        "category": [{"coding": [{"code": "lab"}]}, {"coding": [{"code": "vital"}]}],
        "valueQuantity": {"value": 1, "unit": "kg"},
        "component": [{"code": {"coding": [{"code": "other"}, {"code": "up"}]}}],
        **change,
    }
    assert [issue.path for issue in registry.check(document, WEIGHT).issues] == ([path] if path else [])


class TestFromFHIRPath:
    """The three FHIRPath functions read the registry an evaluation context carries."""

    @staticmethod
    def _evaluate(expression: str, registry: ProfileRegistry, document: dict[str, Any] = VALID) -> list[Any]:
        """Evaluate one expression with the profiles loaded."""
        held = deepcopy(document)
        context = EvaluationContext(resource=held, profiles=registry)
        result: list[Any] = unwrap_primitives(FHIRPathEvaluator().evaluate(expression, held, context))
        return result

    def test_conforms_to_judges_the_document(self, registry: ProfileRegistry) -> None:
        """Claiming the profile is not enough, and not claiming it is no fault."""
        claimed = {"resourceType": "Patient", "meta": {"profile": [CHILD]}}
        assert self._evaluate(f"conformsTo('{CHILD}')", registry) == [True]
        assert self._evaluate(f"conformsTo('{CHILD}')", registry, claimed) == [False]
        assert self._evaluate(f"name.conformsTo('{BASE}/HumanName')", registry) == [True]
        assert self._evaluate(f"gender.conformsTo('{CHILD}')", registry) == [False]

    def test_a_base_type_answers_without_its_definition(self, registry: ProfileRegistry) -> None:
        """An R4 type's own canonical is known by name, and any other profile has to be loaded."""
        assert self._evaluate(f"conformsTo('{BASE}/Patient')", registry) == [True]
        assert self._evaluate(f"conformsTo('{BASE}/Person')", registry) == [False]
        for canonical in ("http://trash", f"{BASE}/bmi", f"{BASE}/DomainResource"):
            with pytest.raises(FHIRPathError, match="Cannot resolve profile"):
                self._evaluate(f"conformsTo('{canonical}')", registry)

    def test_element_definition_reads_through_the_type(self, registry: ProfileRegistry) -> None:
        """An element answers its definition in the base resource, and one inside a datatype in the datatype."""
        registry.add({**CHILD_PROFILE, "url": f"{BASE}/Patient"})
        assert self._evaluate("name.elementDefinition().path", registry) == ["Patient.name"]
        assert self._evaluate("name.family.elementDefinition().path", registry) == ["HumanName.family"]
        assert self._evaluate("deceased.elementDefinition().path", registry) == ["Patient.deceased[x]"]
        assert self._evaluate("elementDefinition().path", registry) == ["Patient"]
        assert self._evaluate("('literal').elementDefinition()", registry) == []

    def test_slice_keeps_the_elements_in_it(self, registry: ProfileRegistry) -> None:
        """The slice's discriminator picks its members out of the others."""
        assert self._evaluate(f"extension.slice('{CHILD}', 'village').value", registry) == ["Bo"]
        assert self._evaluate(f"identifier.slice('{CHILD}', 'uid').value", registry) == ["Kj9HgT4mQpz"]
        with pytest.raises(FHIRPathError, match="has no slice named hamlet"):
            self._evaluate(f"extension.slice('{CHILD}', 'hamlet')", registry)
        with pytest.raises(FHIRPathError, match="Cannot resolve profile"):
            self._evaluate("extension.slice('http://trash', 'village')", registry)


def test_a_name_that_merely_continues_is_no_choice_element() -> None:
    """`value` reads `valueQuantity`; `status` does not read `statusReason`, nor `response` `responseCode`."""
    evaluator = FHIRPathEvaluator()
    document = {"statusReason": [{"text": "x"}], "responseCode": "200", "valueSet": "http://example.org/vs"}
    for expression in ("status", "response", "value"):
        assert evaluator.evaluate(expression, document) == []
    assert unwrap_primitives(evaluator.evaluate("value", {"valueString": "a"})) == ["a"]


def _slices_by(discriminator: dict[str, str], **slice_stated: Any) -> ProfileRegistry:
    """A registry with one profile whose closed `identifier` slice `nat` is required."""
    registry = ProfileRegistry()
    registry.add(
        _definition(
            CHILD,
            "Patient",
            _element(
                "Patient.identifier",
                "Identifier",
                high="*",
                slicing={"discriminator": [discriminator], "rules": "closed"},
            ),
            _element("Patient.identifier:nat", "Identifier", low=1, base="*", **slice_stated),
        )
    )
    return registry


@pytest.mark.parametrize(
    "discriminator",
    [
        {"type": "profile", "path": "$this"},
        {"type": "value", "path": "assigner.resolve().name"},
        {"type": "value", "path": "extension('http://example.org/kind').value"},
        {"type": "value", "path": "use"},
    ],
)
def test_a_slice_that_cannot_be_told_apart_is_no_violation(discriminator: dict[str, str]) -> None:
    """Neither the closed slicing nor the slice's minimum is held against a value that may be in the slice."""
    registry = _slices_by(discriminator)
    report = registry.check({"resourceType": "Patient", "identifier": [{"use": "usual"}]}, CHILD)
    assert report.conforms
    assert any("Patient.identifier:nat could not be told apart" in line for line in report.unchecked)
    assert [issue.kind for issue in registry.check({"resourceType": "Patient"}, CHILD).issues] == ["cardinality"]


def test_a_type_profile_that_cannot_be_used_is_left_undecided(registry: ProfileRegistry) -> None:
    """An extension loaded without a snapshot is unchecked, like one that is not loaded at all."""
    registry.add({key: value for key, value in VILLAGE_EXTENSION.items() if key != "snapshot"})
    report = registry.check(VALID, CHILD)
    assert report.conforms
    assert "slice Patient.extension:village could not be told apart" in report.unchecked


@pytest.mark.parametrize("name", ["John Smith", 5, True, ["John"]])
def test_a_complex_type_is_an_object(registry: ProfileRegistry, name: Any) -> None:
    """A string or a number where a HumanName belongs is a violation at that place."""
    issues = registry.check({**VALID, "name": [name]}, CHILD).issues
    assert [(issue.path, issue.kind) for issue in issues] == [("Patient.name[0]", "type")]


def test_a_primitive_is_judged_when_the_snapshot_looks_inside_it(registry: ProfileRegistry) -> None:
    """A profile that describes `birthDate.extension` still holds `birthDate` to its format."""
    inside = [
        _element("Patient.birthDate.extension", "Extension", high="*"),
        _element("Patient.birthDate.value", "http://hl7.org/fhirpath/System.Date"),
    ]
    elements = CHILD_PROFILE["snapshot"]["element"]
    registry.add({**CHILD_PROFILE, "snapshot": {"element": [*elements, *inside]}})
    assert registry.check(VALID, CHILD).conforms
    for value in ("yesterday", 19990101):
        assert [issue.path for issue in registry.check({**VALID, "birthDate": value}, CHILD).issues] == [
            "Patient.birthDate"
        ]


def test_rules_follow_a_content_reference() -> None:
    """An item inside an item is held to what the definition says of every item."""
    registry = ProfileRegistry()
    registry.add(
        _definition(
            WEIGHT,
            "Questionnaire",
            _element(
                "Questionnaire.item",
                "BackboneElement",
                high="*",
                constraint=[_invariant("que-x", "text.exists() or linkId.exists()")],
            ),
            _element("Questionnaire.item.linkId", "string"),
            _element("Questionnaire.item.text", "string"),
            _element("Questionnaire.item.item", high="*", contentReference="#Questionnaire.item"),
        )
    )
    nested: dict[str, Any] = {"linkId": "1", "item": [{"text": "a", "item": [{"item": [{"linkId": "2"}]}]}]}
    report = registry.check({"resourceType": "Questionnaire", "item": [nested]}, WEIGHT)
    assert [issue.path for issue in report.issues] == ["Questionnaire.item[0].item[0].item[0]"]


REFERENCE_RULE = (
    "reference.startsWith('#').not() or "
    "(reference.substring(1).trace('url') in %rootResource.contained.id.trace('ids'))"
)


@pytest.mark.parametrize(("contained", "conforms"), [("org", True), ("other", False)])
def test_a_resource_in_a_bundle_is_its_own_root(contained: str, conforms: bool) -> None:
    """A local reference is looked for in the entry's resource, and not in the Bundle around it."""
    registry = ProfileRegistry()
    registry.add(
        _definition(
            f"{BASE}/Bundle",
            "Bundle",
            _element("Bundle.entry", "BackboneElement", high="*"),
            _element("Bundle.entry.resource", "Resource"),
        )
    )
    registry.add(
        _definition(
            f"{BASE}/Patient",
            "Patient",
            _element("Patient.contained", "Resource", high="*"),
            _element("Patient.managingOrganization", "Reference", constraint=[_invariant("ref-1", REFERENCE_RULE)]),
        )
    )
    registry.add(_definition(f"{BASE}/Organization", "Organization", _element("Organization.id", "id")))
    registry.add(
        _definition(f"{BASE}/Reference", "Reference", _element("Reference.reference", "string"), kind="complex-type")
    )
    patient = {
        "resourceType": "Patient",
        "contained": [{"resourceType": "Organization", "id": contained}],
        "managingOrganization": {"reference": "#org"},
    }
    bundle = {"resourceType": "Bundle", "entry": [{"resource": patient}]}
    assert registry.check(bundle, f"{BASE}/Bundle").conforms is conforms


def test_a_coding_states_its_own_system(registry: ProfileRegistry) -> None:
    """A bare code takes its system from the binding, and a Coding without one is in no value set."""
    gender = _element("Patient.gender", "Coding", low=1, binding={"strength": "required", "valueSet": SEXES})
    elements = [gender if held["id"] == "Patient.gender" else held for held in CHILD_PROFILE["snapshot"]["element"]]
    registry.add({**CHILD_PROFILE, "snapshot": {"element": elements}})
    for coding, conforms in (({"system": "http://example.org/sex", "code": "male"}, True), ({"code": "male"}, False)):
        assert registry.check({**VALID, "gender": coding}, CHILD).conforms is conforms


class _BrokenTerminology:
    """A terminology provider whose server is down."""

    def member_of(self, valueset_url: str, code: str, system: str) -> bool:
        """Fail as a client does when nothing answers."""
        raise ConnectionError("no answer")

    def subsumes(self, system: str, code_a: str, code_b: str) -> dict[str, Any]:
        """Fail as a client does when nothing answers."""
        raise ConnectionError("no answer")


def test_a_terminology_server_that_fails_decides_nothing() -> None:
    """The binding is unchecked, and the document is not blamed."""
    registry = ProfileRegistry()
    binding = {"strength": "required", "valueSet": SEXES}
    registry.add(_definition(CHILD, "Patient", _element("Patient.maritalStatus", "Coding", binding=binding)))
    document = {"resourceType": "Patient", "maritalStatus": {"system": "http://example.org/sex", "code": "male"}}
    report = registry.check(document, CHILD, EvaluationContext(terminology_provider=_BrokenTerminology()))
    assert report.conforms
    assert f"value set {SEXES} could not be decided" in report.unchecked


def test_a_document_with_a_padded_list_is_read() -> None:
    """R4 writes null for a given name that has only an extension, and its place in the list is kept."""
    absent = {"extension": [{"url": f"{BASE}/data-absent-reason", "valueCode": "masked"}]}
    document = {"resourceType": "Patient", "name": [{"given": [None, "B"], "_given": [absent, None]}]}
    patient = Patient.read_document(document)
    assert patient.name is not None
    assert patient.name[0].given == [None, "B"]
    evaluate = FHIRPathEvaluator().evaluate
    assert unwrap_primitives(evaluate("name.given.where($this.exists())", patient))[-1:] == ["B"]

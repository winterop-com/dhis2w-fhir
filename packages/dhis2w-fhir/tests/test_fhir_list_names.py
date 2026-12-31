"""Tests that a guide lists no two resources under one name, which the IG publisher refuses."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import dhis2w_fhir.scaffold
import pytest
from dhis2w_fhir_engine.facade.attributes import AttributeCodeIndex
from dhis2w_fhir_engine.facade.config import GenerateConfig
from dhis2w_fhir_engine.facade.list_names import LIST_NAME_EXTENSION_URL, listed_as, repeated, told_apart
from dhis2w_fhir_engine.facade.resources.organisation_units.instances import build_organisation_unit_instances
from dhis2w_fhir_engine.facade.resources.organisation_units.schemas import (
    OrganisationUnitIn,
    OrganisationUnitLevelNames,
)

_PROJECTS = Path(dhis2w_fhir.scaffold.__file__).parent / "projects"
_TEMPLATES = sorted(path.name for path in _PROJECTS.iterdir() if path.is_dir())


def _listed(document: dict[str, Any]) -> str:
    """What SUSHI lists a pre-built resource under: the extension, then the title, the name and the id."""
    for extension in document.get("meta", {}).get("extension", []):
        if extension["url"] == LIST_NAME_EXTENSION_URL:
            return str(extension["valueString"])
    return str(document.get("title") or document.get("name") or document["id"])


def _listed_names(project: Path) -> Iterator[str]:
    """Every name one bundled guide lists: its pre-built resources, and what its FSH titles."""
    for path in sorted(project.glob("ig/input/resources/**/*.json")):
        yield _listed(json.loads(path.read_text(encoding="utf-8")))
    for path in sorted(project.glob("ig/input/fsh/**/*.fsh")):
        yield from re.findall(r'^Title: "(.*)"$', path.read_text(encoding="utf-8"), flags=re.MULTILINE)


@pytest.mark.parametrize("template", _TEMPLATES)
def test_a_bundled_guide_lists_no_name_twice(template: str) -> None:
    """The three guides `init --template` lays down pass the publisher's own rule."""
    names = list(_listed_names(_PROJECTS / template))
    assert len(names) > 100
    assert repeated(names) == frozenset()


def test_units_of_one_name_are_listed_by_their_id_as_well() -> None:
    """DHIS2 lets two units share a name, and only those two carry the id."""
    units = [
        OrganisationUnitIn(uid=uid, name=name, level=1, path=f"/{uid}")
        for uid, name in (("AAAAAAAAAA1", "MCH Static"), ("AAAAAAAAAA2", "MCH  Static"), ("AAAAAAAAAA3", "Bo"))
    ]
    build = build_organisation_unit_instances(
        units,
        GenerateConfig(),
        "http://example.org/fhir",
        attribute_codes=AttributeCodeIndex(),
        level_names=OrganisationUnitLevelNames(),
    )
    documents = [json.loads(artifact.content) for artifact in build.artifacts]
    assert {_listed(document) for document in documents} == {
        "MCH Static (Organization, AAAAAAAAAA1)",
        "MCH Static (Location, AAAAAAAAAA1)",
        "MCH Static (Organization, AAAAAAAAAA2)",
        "MCH Static (Location, AAAAAAAAAA2)",
        "Bo (Organization)",
        "Bo (Location)",
    }
    assert {document["name"] for document in documents} == {"MCH Static", "Bo"}


def test_the_name_leads_and_what_tells_it_apart_follows() -> None:
    """One spelling for both ways of saying it."""
    assert told_apart("Sex", "value set") == "Sex (value set)"
    meta = listed_as("Bo", "Location", profile=["http://example.org/p"])
    assert meta.extension is not None
    assert meta.extension[0].valueString == "Bo (Location)"
    assert meta.profile == ["http://example.org/p"]

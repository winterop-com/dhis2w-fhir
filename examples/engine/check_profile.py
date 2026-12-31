"""Check a Patient against a profile: load the definition, ask what breaks it, and ask the same from FHIRPath.

A profile narrows a resource - this element is required here, that one takes only these codes. An IG
publishes its profiles as a package, `package.tgz`, and `ProfileRegistry().load_package(path)` reads one.
The profile here is small enough to write inline, so this runs with nothing downloaded.

Two answers come back from a check. `issues` is what the document got wrong. `unchecked` is what nobody
could decide, because something the profile refers to was not loaded - here, the datatypes of R4 itself,
which come with the `hl7.fhir.r4.core` package.

Usage:
    uv run python examples/engine/check_profile.py

Needs no DHIS2, no server, and no project: the profile and the patients are inline.
"""

from __future__ import annotations

from typing import Any

from dhis2w_fhir_engine import EvaluationContext, FHIRPathEvaluator, ProfileRegistry

PROFILE_URL = "http://example.org/fhir/StructureDefinition/registered-child"

REGISTERED_CHILD: dict[str, Any] = {
    "resourceType": "StructureDefinition",
    "url": PROFILE_URL,
    "type": "Patient",
    "kind": "resource",
    "snapshot": {
        "element": [
            {"id": "Patient", "path": "Patient", "min": 0, "max": "*"},
            {"id": "Patient.meta", "path": "Patient.meta", "min": 0, "max": "1", "type": [{"code": "Meta"}]},
            {
                "id": "Patient.name",
                "path": "Patient.name",
                "min": 1,
                "max": "*",
                "type": [{"code": "HumanName"}],
                "constraint": [
                    {
                        "key": "child-1",
                        "severity": "error",
                        "human": "a name states the family name or the whole name",
                        "expression": "family.exists() or text.exists()",
                    }
                ],
            },
            {"id": "Patient.birthDate", "path": "Patient.birthDate", "min": 1, "max": "1", "type": [{"code": "date"}]},
        ]
    },
}

PATIENTS: dict[str, dict[str, Any]] = {
    "meets it, and does not say so": {
        "resourceType": "Patient",
        "name": [{"family": "Kamara", "given": ["Aminata"]}],
        "birthDate": "2023-02-11",
    },
    "claims it, and does not meet it": {
        "resourceType": "Patient",
        "meta": {"profile": [PROFILE_URL]},
        "name": [{"given": ["Aminata"]}],
        "brithDate": "2023-02-11",
    },
}


def main() -> None:
    """Check both patients, then ask FHIRPath the same question."""
    registry = ProfileRegistry()
    registry.add(REGISTERED_CHILD)

    for label, patient in PATIENTS.items():
        report = registry.check(patient, PROFILE_URL)
        print(f"{label}: conforms = {report.conforms}")
        for issue in report.issues:
            print(f"  {issue.kind.value:<16} {issue.path}: {issue.message}")
        for note in report.unchecked:
            print(f"  not judged       {note}")

    print("\nthe same question in FHIRPath:")
    expression = f"conformsTo('{PROFILE_URL}')"
    for label, patient in PATIENTS.items():
        context = EvaluationContext(resource=patient, profiles=registry)
        print(f"  {label}: {FHIRPathEvaluator().evaluate(expression, patient, context)}")


if __name__ == "__main__":
    main()

# Profiles

A **profile** narrows a FHIR resource for one purpose: this element is required here,
that one takes only these codes, the identifier has to include one from this system.
An implementation guide is mostly a set of them. This page is about asking whether a
document meets one, and what it got wrong when it does not.

## Load the definitions

A `ProfileRegistry` holds what profiles are resolved from: StructureDefinitions, and
the ValueSets and CodeSystems their bindings name. A guide publishes all three as one
**package**, the `package.tgz` a registry serves and an IG build writes:

```python
from dhis2w_fhir_engine import ProfileRegistry

registry = ProfileRegistry()
registry.load_package("hl7.fhir.r4.core-4.0.1.tgz")
registry.load_package("hl7.fhir.us.core-6.1.0.tgz")
```

Nothing is downloaded. `load_package` takes a path, or the bytes of a package you
fetched yourself, and `add()` takes one definition at a time.

Load `hl7.fhir.r4.core` beside your own guide. A profile says what it changes about a
name or an address, and what a name is in the first place is in the core package.
Later versions of a url do not replace earlier ones: `url|version` reaches each, and
the bare url means the one loaded last.

## Check a document

```python
report = registry.check(patient, "http://hl7.org/fhir/us/core/StructureDefinition/us-core-patient")
report.conforms
# False
[(issue.path, issue.message) for issue in report.issues]
# [('Patient.identifier', 'found 0, allowed 1..*'), ('Patient.name', 'found 0, allowed 1..*'), ...]
```

A check judges the document against the profile, and ignores what it claims for
itself in `meta.profile`. It covers:

| Rule | `kind` |
| --- | --- |
| How many of each element and each slice | `cardinality` |
| Keys the definition has no element for | `unknown-element` |
| JSON type, resource type, and the profiles a type must meet | `type` |
| Primitive formats, fixed and pattern values, `minValue`, `maxValue`, `maxLength` | `value` |
| A value in no slice, where the slicing is closed | `slicing` |
| Codes outside a value set the binding *requires* | `binding` |
| Invariants of severity `error` | `invariant` |

It does not judge the target types of references, the order of slices, or bindings
that are extensible or weaker.

### What could not be decided

`report.unchecked` names what the check had to leave open: a value set or a type that
is not loaded, a value set defined by a filter, an invariant with no answer, a slice the
document's own content cannot tell apart, such as one chosen by profile. These do
not count against the document, so read them beside `conforms`. A context with a
`terminology_provider` is asked about the value sets the registry cannot decide, and a
provider that fails leaves them undecided.

A profile that is not loaded at all is no undecided rule. It raises a `FHIRPathError`,
as does one published without a snapshot. A profile that an element of the checked one
refers to is reported as unchecked instead.

## From FHIRPath

Hand the registry to the evaluation context, and three functions read it:

```python
from dhis2w_fhir_engine import EvaluationContext, FHIRPathEvaluator

context = EvaluationContext(resource=patient, profiles=registry)
FHIRPathEvaluator().evaluate(
    "conformsTo('http://hl7.org/fhir/us/core/StructureDefinition/us-core-patient')", patient, context
)
```

| Function | Answers |
| --- | --- |
| `conformsTo(profile)` | Whether the element meets the profile - `report.conforms`, as an expression |
| `slice(profile, name)` | The elements the profile puts in that slice |
| `elementDefinition()` | The base ElementDefinition of each element |

With no registry, `conformsTo()` still answers for an R4 resource type's own url, such
as `http://hl7.org/fhir/StructureDefinition/Patient`, by looking at the type alone.
Any other profile is an error, because nothing can be said about it.

The runnable version is
[`examples/engine/check_profile.py`](https://github.com/winterop-com/dhis2w-fhir/blob/main/examples/engine/check_profile.py).

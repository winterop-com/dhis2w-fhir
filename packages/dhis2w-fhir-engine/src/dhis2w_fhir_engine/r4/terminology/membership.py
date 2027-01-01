"""Whether a code is in a value set, read from the documents that are loaded.

Three answers are possible. A value set composed from something nothing loaded - another value set, a
code system, a filter - is undecided rather than empty, so a caller can tell "no" from "cannot say".
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

#: Finds the ValueSet or CodeSystem a canonical names, None when it is not loaded.
type Resolve = Callable[[str], Mapping[str, Any] | None]


def in_value_set(resolve: Resolve, canonical: str, system: str | None, code: str) -> bool | None:
    """Whether a code is in the value set a canonical names; without a system the code alone is compared."""
    return _in_named(resolve, canonical, system, code, frozenset())


def in_document(resolve: Resolve, value_set: Mapping[str, Any], system: str | None, code: str) -> bool | None:
    """Whether a code is in a value set given as its document."""
    return _in_document(resolve, value_set, system, code, frozenset())


def _in_named(resolve: Resolve, canonical: str, system: str | None, code: str, visiting: frozenset[str]) -> bool | None:
    """Judge a value set by its canonical, None when it is not loaded or is made of itself."""
    document = resolve(canonical)
    if document is None or document.get("resourceType") != "ValueSet" or canonical in visiting:
        return None
    return _in_document(resolve, document, system, code, visiting | {canonical})


def _in_document(
    resolve: Resolve, document: Mapping[str, Any], system: str | None, code: str, visiting: frozenset[str]
) -> bool | None:
    """Judge a value set by its composition, then by its expansion where the composition does not decide."""
    compose = document.get("compose") or {}
    included = any_of(_in_component(resolve, part, system, code, visiting) for part in compose.get("include") or [])
    excluded = any_of(_in_component(resolve, part, system, code, visiting) for part in compose.get("exclude") or [])
    verdict = False if excluded else None if excluded is None and included is not False else included
    expansion = document.get("expansion") or {}
    if (verdict is None or not compose) and expansion.get("contains"):
        entries = list(_expanded(expansion["contains"]))
        if any(entry.get("code") == code and system in (None, entry.get("system")) for entry in entries):
            return True
        return None if int(expansion.get("total") or 0) > len(entries) else False
    return verdict if compose else None


def any_of(verdicts: Iterable[bool | None]) -> bool | None:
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
    resolve: Resolve, component: Mapping[str, Any], system: str | None, code: str, visiting: frozenset[str]
) -> bool | None:
    """Whether one include or exclude of a value set selects a code; everything it states must hold."""
    verdicts: list[bool | None] = [
        _in_named(resolve, str(url), system, code, visiting) for url in component.get("valueSet") or []
    ]
    stated = component.get("system")
    if stated:
        if system not in (None, stated):
            return False
        if component.get("concept"):
            verdicts.append(any(concept.get("code") == code for concept in component["concept"]))
        else:
            listed = _in_code_system(resolve, str(stated), code)
            verdicts.append(None if component.get("filter") and listed is not False else listed)
    return False if False in verdicts else None if None in verdicts or not verdicts else True


def _in_code_system(resolve: Resolve, url: str, code: str) -> bool | None:
    """Whether a loaded code system defines a code, None when it is not loaded or not complete."""
    document = resolve(url)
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

"""Text a project states about itself, written so YAML and TOML read back exactly what was given."""

from __future__ import annotations

import json
import re

__all__ = ["quoted_string", "read_yaml_scalar", "yaml_scalar"]

#: Text YAML reads as itself without quotes: it opens on a letter and holds nothing YAML gives a meaning.
_PLAIN_YAML_TEXT = re.compile(r"[^\W\d_](?:[\w ,.()/'&-]*[\w.)])?")

#: The words YAML 1.1 reads as a boolean or a null rather than as text.
_YAML_KEYWORDS = frozenset({"y", "n", "yes", "no", "on", "off", "true", "false", "null"})


def quoted_string(value: str) -> str:
    """One double-quoted string, in the escapes TOML basic strings and YAML double-quoted scalars share."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def yaml_scalar(value: str) -> str:
    """One YAML scalar holding `value`: plain where YAML reads it as written, double-quoted everywhere else."""
    if _PLAIN_YAML_TEXT.fullmatch(value) and value.lower() not in _YAML_KEYWORDS:
        return value
    return quoted_string(value)


def read_yaml_scalar(text: str) -> str:
    """The value one single-line YAML scalar states, read out of either quoting style or as the plain text it is."""
    stated = text.strip()
    if len(stated) >= 2 and stated[0] == stated[-1] == '"':
        try:
            return str(json.loads(stated))
        except ValueError:
            return stated
    if len(stated) >= 2 and stated[0] == stated[-1] == "'":
        return stated[1:-1].replace("''", "'")
    return stated

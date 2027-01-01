"""The text of CQL literals, as the evaluator and the ELM export both read it."""

import re

#: An escape within a string: a Unicode code point, or the one character after the backslash.
_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.DOTALL)

#: What the escapes that name a character stand for. Any other character stands for itself.
_NAMED = {"n": "\n", "r": "\r", "t": "\t", "f": "\f"}


def unquoted(text: str) -> str:
    """Return what a quoted string or identifier says, its escapes read once from left to right."""
    if len(text) < 2 or text[0] != text[-1] or text[0] not in "'\"`":
        return text
    return _ESCAPE.sub(lambda found: chr(int(found[1], 16)) if found[1] else _NAMED.get(found[2], found[2]), text[1:-1])

"""RFC 8785 JSON Canonicalization Scheme (JCS), restricted per APEX §5.1.

APEX forbids non-integer numbers in signed content, so this implementation
handles the full JCS rules for strings, integers, booleans, null, arrays and
objects, and *rejects* floats instead of implementing ECMAScript number
formatting. Integers must lie within the IEEE-754 safe range (±(2**53 - 1)).
"""

from __future__ import annotations

from typing import Any

MAX_SAFE_INTEGER = 2**53 - 1

_SHORT_ESCAPES = {
    0x08: "\\b",
    0x09: "\\t",
    0x0A: "\\n",
    0x0C: "\\f",
    0x0D: "\\r",
    0x22: '\\"',
    0x5C: "\\\\",
}


class CanonicalizationError(ValueError):
    """Raised for values that APEX canonical JSON cannot represent."""


def canonicalize(value: Any) -> bytes:
    """Return the canonical UTF-8 encoding of ``value``.

    Args:
        value: A JSON-compatible Python value (dict with str keys, list, str,
            int, bool or None).

    Returns:
        The RFC 8785 serialisation as bytes.

    Raises:
        CanonicalizationError: for floats, out-of-range integers, non-string
            keys, lone surrogates or unsupported types.
    """
    parts: list[str] = []
    _write(value, parts)
    return "".join(parts).encode("utf-8")


def _write(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalizationError(f"integer {value} outside safe range")
        out.append(str(value))
    elif isinstance(value, float):
        raise CanonicalizationError("non-integer numbers are forbidden in APEX signed content")
    elif isinstance(value, str):
        out.append(_quote(value))
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out)
        out.append("]")
    elif isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalizationError(f"object key {key!r} is not a string")
        # RFC 8785 §3.2.3: sort by UTF-16 code units of the raw key.
        keys = sorted(value, key=lambda k: k.encode("utf-16-be"))
        out.append("{")
        for index, key in enumerate(keys):
            if index:
                out.append(",")
            out.append(_quote(key))
            out.append(":")
            _write(value[key], out)
        out.append("}")
    else:
        raise CanonicalizationError(f"unsupported type {type(value).__name__}")


def _quote(text: str) -> str:
    chunks = ['"']
    for char in text:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            raise CanonicalizationError("lone surrogate in string")
        if code in _SHORT_ESCAPES:
            chunks.append(_SHORT_ESCAPES[code])
        elif code < 0x20:
            chunks.append(f"\\u{code:04x}")
        else:
            chunks.append(char)
    chunks.append('"')
    return "".join(chunks)

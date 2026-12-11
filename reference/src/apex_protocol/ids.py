"""Identifier generation: UUIDv7 (RFC 9562) and idempotency keys (spec §6.1)."""

from __future__ import annotations

import re
import secrets
import threading
import uuid
from datetime import datetime

_UUID7_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_lock = threading.Lock()
_last_ms = -1
_counter = 0


def uuid7(moment: datetime) -> str:
    """Return a lowercase UUIDv7 whose timestamp is ``moment``.

    Uses RFC 9562 method 1 (a 12-bit counter in ``rand_a``) so IDs generated
    in the same millisecond remain strictly ordered.
    """
    global _last_ms, _counter
    unix_ms = int(moment.timestamp() * 1000)
    with _lock:
        if unix_ms <= _last_ms:
            unix_ms = _last_ms
            _counter += 1
            if _counter > 0xFFF:
                unix_ms += 1
                _counter = 0
        else:
            _counter = secrets.randbits(11)  # leave headroom for increments
        _last_ms = unix_ms
        rand_a = _counter
    rand_b = secrets.randbits(62)
    value = (unix_ms & 0xFFFFFFFFFFFF) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0b10 << 62
    value |= rand_b
    return str(uuid.UUID(int=value))


def is_uuid7(text: object) -> bool:
    """Whether ``text`` is a lowercase hyphenated UUIDv7."""
    return isinstance(text, str) and bool(_UUID7_RE.match(text))


def new_idempotency_key() -> str:
    """Return 32 CSPRNG bytes as 64 lowercase hex characters."""
    return secrets.token_hex(32)


def is_idempotency_key(text: object) -> bool:
    """Whether ``text`` is a well-formed idempotency key."""
    return isinstance(text, str) and bool(_HEX64_RE.match(text))

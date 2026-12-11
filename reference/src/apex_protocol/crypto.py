"""Hashing, Ed25519 signing, key identifiers, attestations and the key registry.

Ed25519 operations are delegated to the ``cryptography`` package (a vetted,
constant-time implementation); everything else uses the standard library.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .canonical import canonicalize


def sha3_hex(data: bytes) -> str:
    """Return the lowercase hex SHA3-256 digest of ``data`` (spec notation ``H``)."""
    return hashlib.sha3_256(data).hexdigest()


def b64url_encode(data: bytes) -> str:
    """Encode bytes as base64url without padding (RFC 4648 §5)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Decode unpadded base64url; raises ``ValueError`` on malformed input."""
    if not isinstance(text, str) or any(c in text for c in "+/="):
        raise ValueError("not unpadded base64url")
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def key_id_for(public_raw: bytes) -> str:
    """Key identifier: hex of the first 16 bytes of SHA3-256(raw public key)."""
    return hashlib.sha3_256(public_raw).digest()[:16].hex()


class SigningKey:
    """An Ed25519 private key with its derived APEX key identifier."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private = private_key
        self.public_raw: bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.key_id: str = key_id_for(self.public_raw)

    @classmethod
    def generate(cls) -> "SigningKey":
        """Create a fresh random key."""
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes) -> "SigningKey":
        """Create a key from a 32-byte seed (used for test vectors)."""
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    def sign(self, data: bytes) -> str:
        """Sign ``data`` and return the base64url signature."""
        return b64url_encode(self._private.sign(data))


def verify_raw(public_raw: bytes, data: bytes, signature_b64: str) -> bool:
    """Verify an Ed25519 signature; returns False on any malformed input."""
    try:
        signature = b64url_decode(signature_b64)
        Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, data)
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


@dataclass
class KeyRecord:
    """A key registered in the (simulated) APEX-PKI (spec §14.3)."""

    institution_id: str
    key_id: str
    public_raw: bytes
    not_before: datetime | None = None
    not_after: datetime | None = None
    revoked_at: datetime | None = None
    usages: frozenset[str] = field(default_factory=lambda: frozenset({"MESSAGE", "ATTESTATION", "AUDIT"}))

    def valid_at(self, moment: datetime | None) -> bool:
        """Whether the key may be used at ``moment`` (``None`` skips time checks)."""
        if moment is None:
            return True
        if self.not_before and moment < self.not_before:
            return False
        if self.not_after and moment > self.not_after:
            return False
        if self.revoked_at and moment >= self.revoked_at:
            return False
        return True


class KeyRegistry:
    """Directory of public keys by key id, shared by all simulated participants."""

    def __init__(self) -> None:
        self._keys: dict[str, KeyRecord] = {}

    def register(
        self,
        institution_id: str,
        key: SigningKey,
        *,
        not_before: datetime | None = None,
        not_after: datetime | None = None,
        usages: frozenset[str] | None = None,
    ) -> KeyRecord:
        """Register ``key`` as belonging to ``institution_id``."""
        record = KeyRecord(
            institution_id=institution_id,
            key_id=key.key_id,
            public_raw=key.public_raw,
            not_before=not_before,
            not_after=not_after,
        )
        if usages is not None:
            record.usages = usages
        self._keys[key.key_id] = record
        return record

    def revoke(self, key_id: str, at: datetime) -> None:
        """Mark a key revoked from ``at`` onwards."""
        self._keys[key_id].revoked_at = at

    def get(self, key_id: str) -> KeyRecord | None:
        """Return the record for ``key_id`` or ``None``."""
        return self._keys.get(key_id)

    def verify(
        self,
        *,
        institution_id: str,
        key_id: str,
        data: bytes,
        signature: str,
        at: datetime | None,
        usage: str = "MESSAGE",
    ) -> bool:
        """Verify that ``signature`` over ``data`` was made by a valid key of ``institution_id``."""
        record = self._keys.get(key_id)
        if record is None or record.institution_id != institution_id:
            return False
        if usage not in record.usages or not record.valid_at(at):
            return False
        return verify_raw(record.public_raw, data, signature)


# --------------------------------------------------------------------------- #
# Attestations (spec §5.3)
# --------------------------------------------------------------------------- #


def make_attestation(key: SigningKey, claims: dict[str, Any]) -> dict[str, Any]:
    """Return ``{"claims", "signing_key_id", "signature"}`` signed over JCS(claims)."""
    return {
        "claims": claims,
        "signing_key_id": key.key_id,
        "signature": key.sign(canonicalize(claims)),
    }


def verify_attestation(
    registry: KeyRegistry,
    attestation: Any,
    *,
    expected_type: str,
    expected_institution: str | None = None,
    institution_field: str | None = None,
) -> dict[str, Any] | None:
    """Verify an attestation and return its claims, or ``None`` if invalid.

    The issuing institution is either ``expected_institution`` or, when
    ``institution_field`` is given, read from that claims member. The key must
    be registered to that institution. Revocation is not applied: an
    attestation remains evidence of what was asserted (spec §14.3).
    """
    if not isinstance(attestation, dict):
        return None
    claims = attestation.get("claims")
    key_id = attestation.get("signing_key_id")
    signature = attestation.get("signature")
    if not isinstance(claims, dict) or not isinstance(key_id, str) or not isinstance(signature, str):
        return None
    if claims.get("type") != expected_type:
        return None
    institution = expected_institution
    if institution_field is not None:
        claimed = claims.get(institution_field)
        if not isinstance(claimed, str):
            return None
        if expected_institution is not None and claimed != expected_institution:
            return None
        institution = claimed
    if institution is None:
        return None
    try:
        data = canonicalize(claims)
    except ValueError:
        return None
    ok = registry.verify(
        institution_id=institution,
        key_id=key_id,
        data=data,
        signature=signature,
        at=None,
        usage="ATTESTATION",
    )
    return claims if ok else None


def attestation_hash(attestation: dict[str, Any]) -> str:
    """Stable hash of an attestation, used to cite evidence in DRN rulings."""
    return sha3_hex(canonicalize(attestation))

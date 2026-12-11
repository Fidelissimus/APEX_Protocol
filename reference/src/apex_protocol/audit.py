"""Hash-chained, signed audit log and witness checkpoints (spec §13.1–13.2)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from .canonical import canonicalize
from .clock import Clock, format_ts
from .crypto import KeyRegistry, SigningKey, make_attestation, sha3_hex, verify_attestation
from .ids import uuid7
from .storage import Database, dumps, loads

GENESIS_HASH = "0" * 64


def compute_entry_hash(entry: dict[str, Any]) -> str:
    """``H(JCS(entry without entry_hash and entry_signature))``."""
    content = {k: v for k, v in entry.items() if k not in ("entry_hash", "entry_signature")}
    return sha3_hex(canonicalize(content))


class AuditLog:
    """Append-only audit log stored in a node's database.

    Entries are appended inside the caller's database transaction so that the
    audit record commits atomically with the state change it describes.
    """

    def __init__(self, db: Database, institution_id: str, node_id: str, key: SigningKey, clock: Clock) -> None:
        self.db = db
        self.institution_id = institution_id
        self.node_id = node_id
        self.key = key
        self.clock = clock

    def append(
        self,
        conn: sqlite3.Connection,
        *,
        transaction_id: str | None,
        state_machine: str,
        state_from: str,
        state_to: str,
        trigger_envelope_id: str | None = None,
        trigger_message_type: str | None = None,
        financial_effect: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Append one entry within ``conn``'s open transaction and return it."""
        last = conn.execute("SELECT sequence, entry_hash FROM audit_log ORDER BY sequence DESC LIMIT 1").fetchone()
        sequence = 0 if last is None else last["sequence"] + 1
        prev_hash = GENESIS_HASH if last is None else last["entry_hash"]
        now = self.clock.now()
        entry: dict[str, Any] = {
            "sequence": sequence,
            "entry_id": uuid7(now),
            "prev_entry_hash": prev_hash,
            "transaction_id": transaction_id,
            "state_machine": state_machine,
            "state_from": state_from,
            "state_to": state_to,
            "transition_at": format_ts(now),
            "actor_institution": self.institution_id,
            "actor_node": self.node_id,
            "trigger_envelope_id": trigger_envelope_id,
            "trigger_message_type": trigger_message_type,
            "financial_effect": financial_effect,
            "note": note,
            "signing_key_id": self.key.key_id,
        }
        entry["entry_hash"] = compute_entry_hash(entry)
        entry["entry_signature"] = self.key.sign(entry["entry_hash"].encode("ascii"))
        conn.execute(
            "INSERT INTO audit_log(sequence, entry_hash, entry_json) VALUES (?,?,?)",
            (sequence, entry["entry_hash"], dumps(entry)),
        )
        return entry

    def entries(self) -> list[dict[str, Any]]:
        """All entries in order."""
        rows = self.db.conn.execute("SELECT entry_json FROM audit_log ORDER BY sequence").fetchall()
        return [loads(r["entry_json"]) for r in rows]

    def for_transaction(self, transaction_id: str) -> list[dict[str, Any]]:
        """Entries concerning one transaction."""
        return [e for e in self.entries() if e["transaction_id"] == transaction_id]

    def checkpoint(self) -> dict[str, Any]:
        """``AUDIT_CHECKPOINT`` content: ``{log_id, entry_count, head_hash}``."""
        last = self.db.conn.execute(
            "SELECT sequence, entry_hash FROM audit_log ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        return {
            "log_id": f"{self.institution_id}/{self.node_id}",
            "entry_count": 0 if last is None else last["sequence"] + 1,
            "head_hash": GENESIS_HASH if last is None else last["entry_hash"],
        }


@dataclass
class VerificationResult:
    """Outcome of :func:`verify_chain`."""

    ok: bool
    problems: list[str]


def verify_chain(entries: list[dict[str, Any]], registry: KeyRegistry, institution_id: str) -> VerificationResult:
    """Recompute hashes, check links and signatures for a whole log."""
    problems: list[str] = []
    prev = GENESIS_HASH
    for index, entry in enumerate(entries):
        if entry.get("sequence") != index:
            problems.append(f"entry {index}: sequence gap or reorder")
        if entry.get("prev_entry_hash") != prev:
            problems.append(f"entry {index}: broken link to previous entry")
        recomputed = compute_entry_hash(entry)
        if recomputed != entry.get("entry_hash"):
            problems.append(f"entry {index}: content does not match entry_hash")
        if not registry.verify(
            institution_id=institution_id,
            key_id=entry.get("signing_key_id", ""),
            data=str(entry.get("entry_hash", "")).encode("ascii"),
            signature=entry.get("entry_signature", ""),
            at=None,
            usage="AUDIT",
        ):
            problems.append(f"entry {index}: bad signature")
        prev = entry.get("entry_hash", "")
    return VerificationResult(ok=not problems, problems=problems)


class Witness:
    """A Witness node: counter-signs checkpoints and later checks logs against them."""

    def __init__(self, institution_id: str, key: SigningKey, registry: KeyRegistry) -> None:
        self.institution_id = institution_id
        self.key = key
        self.registry = registry
        self.cosigned: list[dict[str, Any]] = []

    def cosign(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """Return an ``AUDIT_COSIGN`` attestation over the checkpoint and keep a copy."""
        claims = {"type": "CHECKPOINT", "witness": self.institution_id, **checkpoint}
        attestation = make_attestation(self.key, claims)
        self.cosigned.append(attestation)
        return attestation

    def check_log(self, entries: list[dict[str, Any]], log_id: str) -> list[str]:
        """Compare a presented log with every checkpoint co-signed for ``log_id``."""
        problems: list[str] = []
        for attestation in self.cosigned:
            claims = verify_attestation(
                self.registry, attestation, expected_type="CHECKPOINT", expected_institution=self.institution_id
            )
            if claims is None or claims["log_id"] != log_id:
                continue
            count = claims["entry_count"]
            if len(entries) < count:
                problems.append(f"log truncated: witness saw {count} entries, log has {len(entries)}")
                continue
            if count and entries[count - 1]["entry_hash"] != claims["head_hash"]:
                problems.append(f"log rewritten: entry {count - 1} differs from co-signed head")
        return problems

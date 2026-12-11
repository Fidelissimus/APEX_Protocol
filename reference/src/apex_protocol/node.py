"""Base participant node: the receive pipeline (spec §7.1) and the CDP sender (spec §7.3)."""

from __future__ import annotations

import random
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Callable

from .audit import AuditLog
from .clock import Clock, format_ts, parse_ts
from .config import TimingProfile
from .crypto import KeyRegistry, SigningKey, make_attestation
from .errors import ApexError, DeliveryFailed, ErrorCode, ProtocolRejected, SimulatedCrash
from .messages import (
    IDEMPOTENT_REQUESTS,
    REJECTION_FOR,
    MessageType,
    Party,
    Role,
    body_hash,
    build_envelope,
    rejection_body,
    validate_body,
    validate_envelope_structure,
    verify_envelope_signature,
    version_compatible,
)
from .storage import Database, dumps, loads

if TYPE_CHECKING:  # pragma: no cover
    from .network import SimNetwork


@dataclass
class HandlerResult:
    """What a message handler decided: the business response to send back."""

    response_type: MessageType
    body: dict[str, Any]


@dataclass
class Reply:
    """A verified reply received by a sender."""

    ack: dict[str, Any]
    response_type: MessageType | None
    body: dict[str, Any] | None
    duplicate: bool


Handler = Callable[[sqlite3.Connection, dict[str, Any]], HandlerResult]


class Node:
    """Common behaviour of every APEX participant.

    Subclasses register handlers in ``self.handlers`` and may override
    :meth:`housekeeping` (run at the start of every inbound transaction) and
    :meth:`superseded` (spec §6.3 third row).
    """

    role: Role = Role.INITIATOR

    def __init__(
        self,
        institution_id: str,
        *,
        key: SigningKey,
        registry: KeyRegistry,
        clock: Clock,
        timing: TimingProfile | None = None,
        db: Database | None = None,
        node_id: str = "node-1",
        trusted_drns: frozenset[str] = frozenset(),
        seed: int | None = None,
    ) -> None:
        self.institution_id = institution_id
        self.party = Party(institution_id, node_id, self.role)
        self.key = key
        self.registry = registry
        self.clock = clock
        self.timing = (timing or TimingProfile()).validate()
        self.db = db or Database()
        self.audit = AuditLog(self.db, institution_id, node_id, key, clock)
        self.trusted_drns = trusted_drns
        self.handlers: dict[MessageType, Handler] = {MessageType.STATUS_PING: self._on_ping}
        self.network: SimNetwork | None = None
        self.rng = random.Random(seed)
        self._crash_pending = False

    # ------------------------------------------------------------------ #
    # Hooks for subclasses
    # ------------------------------------------------------------------ #

    def housekeeping(self, conn: sqlite3.Connection) -> None:
        """Run inside every inbound transaction before processing (e.g. lock expiry)."""

    def superseded(self, conn: sqlite3.Connection, message_type: MessageType, transaction_id: str) -> ErrorCode | None:
        """Return APEX-012/013 if a cached response has been overtaken by a later terminal state."""
        return None

    # ------------------------------------------------------------------ #
    # Fault injection
    # ------------------------------------------------------------------ #

    def crash_during_next_message(self) -> None:
        """Make the next inbound message fail after processing but before commit (class F3)."""
        self._crash_pending = True

    # ------------------------------------------------------------------ #
    # Receive pipeline (spec §7.1)
    # ------------------------------------------------------------------ #

    def receive(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Process one inbound envelope and return ``{"cdp_ack": ..., "response": ...}``."""
        now = self.clock.now()
        skew = timedelta(seconds=self.timing.clock_skew_s)
        try:
            validate_envelope_structure(envelope)
            if not version_compatible(envelope["apex_version"]):
                raise ApexError(ErrorCode.UNSUPPORTED_VERSION, envelope["apex_version"])
            try:
                message_type = MessageType(envelope["message_type"])
            except ValueError:
                raise ApexError(ErrorCode.UNKNOWN_MESSAGE_TYPE, envelope["message_type"]) from None
            if envelope["recipient"]["institution_id"] != self.institution_id:
                raise ApexError(ErrorCode.RECIPIENT_MISMATCH)
            if now > parse_ts(envelope["expires_at"]) + skew:
                raise ApexError(ErrorCode.MESSAGE_EXPIRED)
            if parse_ts(envelope["created_at"]) > now + skew:
                raise ApexError(ErrorCode.CREATED_IN_FUTURE)
            if not verify_envelope_signature(envelope, self.registry, now):
                raise ApexError(ErrorCode.INVALID_SIGNATURE)
            return self._process(envelope, message_type)
        except ApexError as error:
            return self._protocol_reject(envelope, error)

    def _process(self, envelope: dict[str, Any], message_type: MessageType) -> dict[str, Any]:
        duplicate = False
        with self.db.transaction() as conn:
            self.housekeeping(conn)
            cached = conn.execute(
                "SELECT signature, response_type, response_body FROM envelope_cache WHERE envelope_id=?",
                (envelope["envelope_id"],),
            ).fetchone()
            if cached is not None:
                if cached["signature"] != envelope["security"]["signature"]:
                    raise ApexError(ErrorCode.ENVELOPE_REPLAY_CONFLICT)
                result = HandlerResult(MessageType(cached["response_type"]), loads(cached["response_body"]))
                duplicate = True
            else:
                validate_body(message_type, envelope["body"])
                handler = self.handlers.get(message_type)
                if handler is None:
                    raise ApexError(ErrorCode.UNKNOWN_MESSAGE_TYPE, f"{message_type.value} not handled here")
                if message_type in IDEMPOTENT_REQUESTS:
                    result, duplicate = self._idempotent(conn, envelope, message_type, handler)
                else:
                    result = handler(conn, envelope)
                conn.execute(
                    "INSERT INTO envelope_cache(envelope_id, signature, expires_at, response_type, response_body) "
                    "VALUES (?,?,?,?,?)",
                    (
                        envelope["envelope_id"],
                        envelope["security"]["signature"],
                        envelope["expires_at"],
                        result.response_type.value,
                        dumps(result.body),
                    ),
                )
            if self._crash_pending:
                self._crash_pending = False
                raise SimulatedCrash(f"{self.institution_id} crashed processing {message_type.value}")
        return self._reply(envelope, result, duplicate)

    def _idempotent(
        self, conn: sqlite3.Connection, envelope: dict[str, Any], message_type: MessageType, handler: Handler
    ) -> tuple[HandlerResult, bool]:
        corr = envelope["correlation"]
        sender = envelope["sender"]["institution_id"]
        key, txn = corr.get("idempotency_key"), corr.get("transaction_id")
        if key is None or txn is None:
            raise ApexError(ErrorCode.INVALID_ENVELOPE, "idempotent request needs transaction_id and idempotency_key")
        payload_hash = body_hash(envelope["body"])
        row = conn.execute(
            "SELECT payload_hash, transaction_id, response_type, response_body FROM idempotency "
            "WHERE sender=? AND idem_key=? AND message_type=?",
            (sender, key, message_type.value),
        ).fetchone()
        if row is not None:
            if row["payload_hash"] != payload_hash or row["transaction_id"] != txn:
                raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
            overtaken = self.superseded(conn, message_type, txn)
            if overtaken is not None and message_type in REJECTION_FOR:
                return HandlerResult(REJECTION_FOR[message_type], rejection_body(overtaken)), True
            return HandlerResult(MessageType(row["response_type"]), loads(row["response_body"])), True
        other = conn.execute(
            "SELECT transaction_id FROM idempotency WHERE sender=? AND idem_key=? LIMIT 1", (sender, key)
        ).fetchone()
        if other is not None and other["transaction_id"] != txn:
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
        result = handler(conn, envelope)
        conn.execute(
            "INSERT INTO idempotency(sender, idem_key, message_type, payload_hash, transaction_id, "
            "response_type, response_body, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (sender, key, message_type.value, payload_hash, txn, result.response_type.value,
             dumps(result.body), format_ts(self.clock.now())),
        )
        return result, False

    def _reply(self, request: dict[str, Any], result: HandlerResult, duplicate: bool) -> dict[str, Any]:
        recipient = request["sender"]["institution_id"]
        corr = request["correlation"]
        now = self.clock.now()
        ack_body = {
            "acknowledged_envelope_id": request["envelope_id"],
            "acknowledged_message_type": request["message_type"],
            "acknowledgement_type": "PERSISTED",
            "processing_result": "DUPLICATE_DETECTED" if duplicate else "SUCCESS",
            "persisted_at": format_ts(now),
            "error_code": None,
        }
        return {
            "cdp_ack": self._envelope(MessageType.CDP_ACK, recipient, corr, ack_body),
            "response": self._envelope(result.response_type, recipient, corr, result.body),
        }

    def _protocol_reject(self, request: Any, error: ApexError) -> dict[str, Any]:
        sender = request.get("sender") if isinstance(request, dict) else None
        recipient = sender.get("institution_id") if isinstance(sender, dict) else None
        recipient = recipient if isinstance(recipient, str) else "UNKNOWN"
        corr = request.get("correlation") if isinstance(request, dict) else None
        corr = corr if isinstance(corr, dict) else {"transaction_id": None, "idempotency_key": None}
        envelope_id = request.get("envelope_id") if isinstance(request, dict) else None
        message_type = request.get("message_type") if isinstance(request, dict) else None
        ack_body = {
            "acknowledged_envelope_id": envelope_id if isinstance(envelope_id, str) else "",
            "acknowledged_message_type": message_type if isinstance(message_type, str) else "",
            "acknowledgement_type": "REJECTED",
            "processing_result": "VALIDATION_FAILED",
            "persisted_at": format_ts(self.clock.now()),
            "error_code": error.code.value,
        }
        error_body = {
            "error_code": error.code.value,
            "message": error.message,
            "offending_envelope_id": ack_body["acknowledged_envelope_id"],
        }
        return {
            "cdp_ack": self._envelope(MessageType.CDP_ACK, recipient, corr, ack_body),
            "response": self._envelope(MessageType.APEX_ERROR, recipient, corr, error_body),
        }

    def _envelope(self, message_type: MessageType, recipient: str, corr: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        return build_envelope(
            message_type=message_type,
            sender=self.party,
            recipient_institution=recipient,
            correlation_block=dict(corr),
            body=body,
            key=self.key,
            now=self.clock.now(),
            timing=self.timing,
        )

    def _on_ping(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        return HandlerResult(
            MessageType.STATUS_PONG,
            {"nonce": envelope["body"]["nonce"], "node_time": format_ts(self.clock.now()), "connectivity": "FULL"},
        )

    # ------------------------------------------------------------------ #
    # Helpers for subclasses
    # ------------------------------------------------------------------ #

    def attest(self, claims: dict[str, Any]) -> dict[str, Any]:
        """Sign an attestation with this node's key."""
        return make_attestation(self.key, claims)

    def state_attestation(self, transaction_id: str, state: str) -> dict[str, Any]:
        """``STATE`` attestation (spec §5.3)."""
        return self.attest(
            {
                "type": "STATE",
                "transaction_id": transaction_id,
                "participant_role": self.role.value,
                "participant_state": state,
                "observed_at": format_ts(self.clock.now()),
            }
        )

    # ------------------------------------------------------------------ #
    # Sending with CDP retransmission (spec §7.3)
    # ------------------------------------------------------------------ #

    def build(self, message_type: MessageType, recipient: str, corr: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        """Build a signed outbound envelope."""
        return self._envelope(message_type, recipient, corr, body)

    def send(self, envelope: dict[str, Any]) -> Reply:
        """Deliver ``envelope`` with CDP retransmission; return the verified reply.

        Raises:
            DeliveryFailed: CDP budget exhausted (the caller treats this as F5).
            ProtocolRejected: the receiver rejected the message at protocol level.
        """
        if self.network is None:
            raise RuntimeError("node is not attached to a network")
        from .network import NoAck  # local import avoids a cycle

        expires = parse_ts(envelope["expires_at"])
        recipient = envelope["recipient"]["institution_id"]
        for attempt in range(1, self.timing.max_attempts + 1):
            if self.clock.now() > expires:
                break
            try:
                raw = self.network.deliver(envelope)
            except NoAck:
                self.clock.sleep(self.timing.cdp_ack_timeout_s)
            else:
                reply = self._verify_reply(envelope, raw, recipient)
                if reply is not None:
                    return reply
                self.clock.sleep(self.timing.cdp_ack_timeout_s)
            if attempt < self.timing.max_attempts:
                jitter = 1 + self.timing.jitter_factor * (2 * self.rng.random() - 1)
                self.clock.sleep(self.timing.backoff_delay(attempt) * jitter)
        raise DeliveryFailed(ErrorCode.MAX_RETRIES_EXCEEDED)

    def _verify_reply(self, request: dict[str, Any], raw: Any, expected_sender: str) -> Reply | None:
        """Validate a reply; ``None`` means "treat as no acknowledgement"."""
        if not isinstance(raw, dict):
            return None
        ack = raw.get("cdp_ack")
        response = raw.get("response")
        if not self._trusted(ack, expected_sender, MessageType.CDP_ACK):
            return None
        ack_body = ack["body"]
        if ack_body["acknowledged_envelope_id"] != request["envelope_id"]:
            return None
        if ack_body["acknowledgement_type"] == "REJECTED":
            code = ack_body.get("error_code") or ErrorCode.INVALID_ENVELOPE.value
            message = ""
            if self._trusted(response, expected_sender, MessageType.APEX_ERROR):
                message = response["body"]["message"]
            raise ProtocolRejected(ErrorCode(code), message)
        if ack_body["acknowledgement_type"] != "PERSISTED":
            return None
        if response is None:
            return Reply(ack, None, None, ack_body["processing_result"] == "DUPLICATE_DETECTED")
        if not self._trusted(response, expected_sender, None):
            return None
        return Reply(
            ack,
            MessageType(response["message_type"]),
            response["body"],
            ack_body["processing_result"] == "DUPLICATE_DETECTED",
        )

    def _trusted(self, envelope: Any, expected_sender: str, expected_type: MessageType | None) -> bool:
        try:
            validate_envelope_structure(envelope)
            message_type = MessageType(envelope["message_type"])
            if expected_type is not None and message_type != expected_type:
                return False
            if envelope["sender"]["institution_id"] != expected_sender:
                return False
            if envelope["recipient"]["institution_id"] != self.institution_id:
                return False
            if not verify_envelope_signature(envelope, self.registry, self.clock.now()):
                return False
            validate_body(message_type, envelope["body"])
        except (ApexError, ValueError):
            return False
        return True

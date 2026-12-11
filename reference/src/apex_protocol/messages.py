"""APEX message envelope and body schemas (spec §5).

Functions here build and sign envelopes, compute signing input, and validate
envelopes and bodies. Validation raises :class:`ApexError` with ``APEX-001``
(envelope) or ``APEX-009`` (body).
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable

from .canonical import CanonicalizationError, canonicalize
from .clock import format_ts, parse_ts
from .config import TimingProfile
from .crypto import KeyRegistry, SigningKey, sha3_hex
from .errors import ApexError, ErrorCode
from .ids import is_idempotency_key, is_uuid7, uuid7
from .money import Amount, AmountError

APEX_VERSION = "1.1.0"


class MessageType(str, Enum):
    """All message types defined by spec §5."""

    LOCK_REQ = "LOCK_REQ"
    LOCK_ACK = "LOCK_ACK"
    LOCK_REJ = "LOCK_REJ"
    EXEC_REQ = "EXEC_REQ"
    EXEC_ACK = "EXEC_ACK"
    EXEC_REJ = "EXEC_REJ"
    CONFIRM_REQ = "CONFIRM_REQ"
    COMMIT_RCPT = "COMMIT_RCPT"
    CONFIRM_REJ = "CONFIRM_REJ"
    STATE_QRY = "STATE_QRY"
    STATE_RSP = "STATE_RSP"
    COMP_REQ = "COMP_REQ"
    COMP_ACK = "COMP_ACK"
    CDP_ACK = "CDP_ACK"
    APEX_ERROR = "APEX_ERROR"
    STATUS_PING = "STATUS_PING"
    STATUS_PONG = "STATUS_PONG"
    FX_LOCK_REQ = "FX_LOCK_REQ"
    FX_LOCK_ACK = "FX_LOCK_ACK"
    RECON_REQ = "RECON_REQ"
    RECON_RSP = "RECON_RSP"
    DRN_RULING = "DRN_RULING"
    AUDIT_CHECKPOINT = "AUDIT_CHECKPOINT"
    AUDIT_COSIGN = "AUDIT_COSIGN"


#: Request types that are protected by the idempotency store (spec §6.2).
IDEMPOTENT_REQUESTS = frozenset(
    {MessageType.LOCK_REQ, MessageType.EXEC_REQ, MessageType.CONFIRM_REQ, MessageType.COMP_REQ}
)

#: Business rejection type for each idempotent request.
REJECTION_FOR = {
    MessageType.LOCK_REQ: MessageType.LOCK_REJ,
    MessageType.EXEC_REQ: MessageType.EXEC_REJ,
    MessageType.CONFIRM_REQ: MessageType.CONFIRM_REJ,
}


class Role(str, Enum):
    """Participant roles (spec §3.2)."""

    INITIATOR = "INITIATOR"
    CUSTODIAN = "CUSTODIAN"
    ACCEPTOR = "ACCEPTOR"
    INTERMEDIARY = "INTERMEDIARY"
    WITNESS = "WITNESS"
    DRN = "DRN"


@dataclass(frozen=True)
class Party:
    """Identity of a sending node."""

    institution_id: str
    node_id: str
    role: Role


# --------------------------------------------------------------------------- #
# Building and signing
# --------------------------------------------------------------------------- #


def correlation(
    transaction_id: str,
    idempotency_key: str,
    *,
    business_fingerprint: str | None = None,
    saga_id: str | None = None,
    leg_sequence: int | None = None,
    parent_transaction_id: str | None = None,
) -> dict[str, Any]:
    """Build a correlation block."""
    return {
        "transaction_id": transaction_id,
        "idempotency_key": idempotency_key,
        "business_fingerprint": business_fingerprint,
        "saga_id": saga_id,
        "leg_sequence": leg_sequence,
        "parent_transaction_id": parent_transaction_id,
        "batch_id": None,
    }


def signing_input(envelope: dict[str, Any]) -> bytes:
    """JCS of the envelope with ``security.signature`` removed (spec §5.2)."""
    stripped = copy.deepcopy(envelope)
    security = stripped.get("security")
    if isinstance(security, dict):
        security.pop("signature", None)
    return canonicalize(stripped)


def build_envelope(
    *,
    message_type: MessageType,
    sender: Party,
    recipient_institution: str,
    correlation_block: dict[str, Any],
    body: dict[str, Any],
    key: SigningKey,
    now: datetime,
    timing: TimingProfile,
    priority: str = "NORMAL",
) -> dict[str, Any]:
    """Create and sign a complete envelope."""
    envelope: dict[str, Any] = {
        "apex_version": APEX_VERSION,
        "envelope_id": uuid7(now),
        "message_type": message_type.value,
        "created_at": format_ts(now),
        "expires_at": format_ts(now + timedelta(seconds=timing.envelope_lifetime_s)),
        "sender": {
            "institution_id": sender.institution_id,
            "node_id": sender.node_id,
            "participant_role": sender.role.value,
        },
        "recipient": {"institution_id": recipient_institution, "node_id": None},
        "routing": {
            "priority": priority,
            "network_path": [sender.institution_id, recipient_institution],
            "max_hops": 8,
        },
        "delivery": {
            "requires_cdp_ack": message_type in IDEMPOTENT_REQUESTS
            or message_type in (MessageType.STATE_QRY, MessageType.RECON_REQ, MessageType.STATUS_PING),
            "cdp_ack_timeout_ms": int(timing.cdp_ack_timeout_s * 1000),
            "retry_policy": {
                "max_attempts": timing.max_attempts,
                "backoff_strategy": "EXPONENTIAL_JITTER",
                "initial_delay_ms": int(timing.initial_delay_s * 1000),
                "max_delay_ms": int(timing.max_delay_s * 1000),
                "jitter_factor": str(timing.jitter_factor),
            },
        },
        "correlation": correlation_block,
        "security": {
            "signature_algorithm": "Ed25519",
            "signing_key_id": key.key_id,
            "encryption": None,
        },
        "body": body,
    }
    envelope["security"]["signature"] = key.sign(signing_input(envelope))
    return envelope


def body_hash(body: dict[str, Any]) -> str:
    """Payload hash ``H(JCS(body))`` stored by the idempotency layer."""
    return sha3_hex(canonicalize(body))


def wire_roundtrip(envelope: dict[str, Any]) -> dict[str, Any]:
    """Serialise and re-parse, as a real transport would (detaches shared references)."""
    return json.loads(json.dumps(envelope, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# Envelope validation (receive pipeline steps 1-7, spec §7.1)
# --------------------------------------------------------------------------- #


def _need(obj: Any, name: str, kind: type | tuple[type, ...], code: ErrorCode, nullable: bool = False) -> Any:
    if not isinstance(obj, dict) or name not in obj:
        raise ApexError(code, f"missing field {name!r}")
    value = obj[name]
    if value is None and nullable:
        return None
    if kind is int and isinstance(value, bool):
        raise ApexError(code, f"field {name!r} must be an integer")
    if not isinstance(value, kind):
        raise ApexError(code, f"field {name!r} has wrong type")
    return value


def validate_envelope_structure(envelope: Any) -> None:
    """Step 1: structural validation of the envelope (``APEX-001``)."""
    code = ErrorCode.INVALID_ENVELOPE
    if not isinstance(envelope, dict):
        raise ApexError(code, "envelope must be an object")
    for name in ("apex_version", "envelope_id", "message_type", "created_at", "expires_at"):
        _need(envelope, name, str, code)
    if not is_uuid7(envelope["envelope_id"]):
        raise ApexError(code, "envelope_id must be a UUIDv7")
    try:
        created = parse_ts(envelope["created_at"])
        expires = parse_ts(envelope["expires_at"])
    except ValueError as exc:
        raise ApexError(code, str(exc)) from exc
    if not created < expires <= created + timedelta(seconds=300):
        raise ApexError(code, "expires_at must be within (created_at, created_at + 300s]")
    sender = _need(envelope, "sender", dict, code)
    _need(sender, "institution_id", str, code)
    _need(sender, "node_id", str, code)
    _need(sender, "participant_role", str, code)
    recipient = _need(envelope, "recipient", dict, code)
    _need(recipient, "institution_id", str, code)
    corr = _need(envelope, "correlation", dict, code)
    txn = _need(corr, "transaction_id", str, code, nullable=True)
    if txn is not None and not is_uuid7(txn):
        raise ApexError(code, "transaction_id must be a UUIDv7")
    key = _need(corr, "idempotency_key", str, code, nullable=True)
    if key is not None and not is_idempotency_key(key):
        raise ApexError(code, "idempotency_key must be 64 lowercase hex")
    security = _need(envelope, "security", dict, code)
    if security.get("signature_algorithm") != "Ed25519":
        raise ApexError(code, "signature_algorithm must be Ed25519")
    _need(security, "signing_key_id", str, code)
    _need(security, "signature", str, code)
    _need(envelope, "body", dict, code)
    try:
        signing_input(envelope)
    except CanonicalizationError as exc:
        raise ApexError(code, f"not canonicalizable: {exc}") from exc


def version_compatible(version: str) -> bool:
    """Step 2: same MAJOR and MINOR <= ours (spec §5.2)."""
    try:
        major, minor, _patch = (int(part) for part in version.split("."))
    except ValueError:
        return False
    our_major, our_minor, _ = (int(part) for part in APEX_VERSION.split("."))
    return major == our_major and minor <= our_minor


def verify_envelope_signature(envelope: dict[str, Any], registry: KeyRegistry, now: datetime) -> bool:
    """Step 7: signature valid under a key registered to the sender institution."""
    return registry.verify(
        institution_id=envelope["sender"]["institution_id"],
        key_id=envelope["security"]["signing_key_id"],
        data=signing_input(envelope),
        signature=envelope["security"]["signature"],
        at=now,
        usage="MESSAGE",
    )


# --------------------------------------------------------------------------- #
# Body validation (receive pipeline step 9)
# --------------------------------------------------------------------------- #

_B = ErrorCode.INVALID_BODY


def _amount(obj: Any, name: str) -> Amount:
    raw = _need(obj, name, dict, _B)
    try:
        return Amount.from_wire(raw)
    except AmountError as exc:
        raise ApexError(_B, f"{name}: {exc}") from exc


def _account(obj: Any, name: str) -> None:
    account = _need(obj, name, dict, _B)
    _need(account, "account_identifier", str, _B)
    kind = _need(account, "account_type", str, _B)
    if kind not in ("IBAN", "BBAN", "PAN_TOKEN", "CRYPTO", "VIRTUAL"):
        raise ApexError(_B, f"unknown account_type {kind!r}")
    _need(account, "institution_id", str, _B)


def _uuid(obj: Any, name: str, nullable: bool = False) -> None:
    value = _need(obj, name, str, _B, nullable=nullable)
    if value is not None and not is_uuid7(value):
        raise ApexError(_B, f"{name} must be a UUIDv7")


def _ts(obj: Any, name: str) -> None:
    try:
        parse_ts(_need(obj, name, str, _B))
    except ValueError as exc:
        raise ApexError(_B, str(exc)) from exc


def _attestation(obj: Any, name: str) -> None:
    att = _need(obj, name, dict, _B)
    _need(att, "claims", dict, _B)
    _need(att, "signing_key_id", str, _B)
    _need(att, "signature", str, _B)


def _enum(obj: Any, name: str, allowed: set[str], nullable: bool = False) -> None:
    value = _need(obj, name, str, _B, nullable=nullable)
    if value is not None and value not in allowed:
        raise ApexError(_B, f"{name} must be one of {sorted(allowed)}")


def _rejection(body: dict) -> None:
    code = _need(body, "error_code", str, _B)
    if code not in {c.value for c in ErrorCode}:
        raise ApexError(_B, "unknown error_code")
    _need(body, "reason", str, _B)
    _need(body, "retry_permitted", bool, _B)


def _v_lock_req(body: dict) -> None:
    _account(body, "debiting_account")
    _amount(body, "amount")
    duration = _need(body, "lock_duration_seconds", int, _B)
    if duration <= 0:
        raise ApexError(_B, "lock_duration_seconds must be positive")
    purpose = _need(body, "purpose", dict, _B)
    _need(purpose, "code", str, _B)
    _need(purpose, "reference", str, _B)


def _v_lock_ack(body: dict) -> None:
    _uuid(body, "lock_reference")
    _amount(body, "locked_amount")
    _ts(body, "lock_expires_at")
    _attestation(body, "lock_attestation")


def _v_exec_req(body: dict) -> None:
    _attestation(body, "lock_attestation")
    _account(body, "crediting_account")
    _amount(body, "amount")
    settlement = _need(body, "settlement_instruction", dict, _B)
    _enum(settlement, "settlement_method", {"RTGS", "DNS", "CRYPTO_ON_CHAIN", "INTERNAL"})


def _v_exec_ack(body: dict) -> None:
    _uuid(body, "execution_reference")
    _amount(body, "credited_amount")
    _ts(body, "executed_at")
    _attestation(body, "execution_proof")


def _v_confirm_req(body: dict) -> None:
    _uuid(body, "lock_reference")
    _attestation(body, "execution_proof")
    _amount(body, "final_amount")


def _v_commit_rcpt(body: dict) -> None:
    _uuid(body, "commit_reference")
    _ts(body, "committed_at")
    _attestation(body, "commit_attestation")
    _need(body, "receipt_for_customer", dict, _B)


def _v_state_qry(body: dict) -> None:
    _uuid(body, "query_transaction_id")
    key = _need(body, "query_idempotency_key", str, _B)
    if not is_idempotency_key(key):
        raise ApexError(_B, "query_idempotency_key malformed")
    _enum(body, "reason", {"TIMEOUT_RESOLUTION", "RECONCILIATION", "DISPUTE", "AUDIT"})
    _need(body, "fence", bool, _B)


def _v_state_rsp(body: dict) -> None:
    _uuid(body, "queried_transaction_id")
    _need(body, "participant_role", str, _B)
    _need(body, "participant_state", str, _B)
    _need(body, "fenced_now", bool, _B)
    _need(body, "attestations", list, _B)
    _attestation(body, "state_attestation")


def _v_comp_req(body: dict) -> None:
    _enum(body, "compensation_type", {"LOCK_RELEASE", "CREDIT_REVERSAL"})
    _enum(
        body,
        "compensation_reason",
        {
            "EXECUTION_REJECTED", "CONFIRM_REJECTED", "UNCERTAIN_RESOLUTION",
            "SAGA_PARTIAL_FAILURE", "CUSTOMER_CANCEL", "FRAUD_DETECTED", "DRN_RULING",
        },
    )
    _uuid(body, "lock_reference", nullable=True)
    _uuid(body, "execution_reference", nullable=True)
    _amount(body, "original_amount")


def _v_comp_ack(body: dict) -> None:
    _enum(body, "result", {"COMPENSATED", "NOT_APPLICABLE", "FAILED"})
    _need(body, "participant_state", str, _B)
    _need(body, "error_code", str, _B, nullable=True)


def _v_cdp_ack(body: dict) -> None:
    _uuid(body, "acknowledged_envelope_id")
    _need(body, "acknowledged_message_type", str, _B)
    _enum(body, "acknowledgement_type", {"PERSISTED", "REJECTED", "RECEIVED", "PROCESSED"})
    _enum(body, "processing_result", {"SUCCESS", "DUPLICATE_DETECTED", "QUEUED", "VALIDATION_FAILED"})
    _need(body, "error_code", str, _B, nullable=True)


def _v_apex_error(body: dict) -> None:
    _need(body, "error_code", str, _B)
    _need(body, "message", str, _B)


def _v_ping(body: dict) -> None:
    _need(body, "nonce", str, _B)


def _v_pong(body: dict) -> None:
    _need(body, "nonce", str, _B)
    _ts(body, "node_time")


def _v_recon_req(body: dict) -> None:
    _need(body, "settlement_date", str, _B)
    ids = _need(body, "transaction_ids", list, _B)
    if not all(is_uuid7(i) for i in ids):
        raise ApexError(_B, "transaction_ids must be UUIDv7s")


def _v_recon_rsp(body: dict) -> None:
    _need(body, "settlement_date", str, _B)
    _need(body, "items", list, _B)


BODY_VALIDATORS: dict[MessageType, Callable[[dict], None]] = {
    MessageType.LOCK_REQ: _v_lock_req,
    MessageType.LOCK_ACK: _v_lock_ack,
    MessageType.LOCK_REJ: _rejection,
    MessageType.EXEC_REQ: _v_exec_req,
    MessageType.EXEC_ACK: _v_exec_ack,
    MessageType.EXEC_REJ: _rejection,
    MessageType.CONFIRM_REQ: _v_confirm_req,
    MessageType.COMMIT_RCPT: _v_commit_rcpt,
    MessageType.CONFIRM_REJ: _rejection,
    MessageType.STATE_QRY: _v_state_qry,
    MessageType.STATE_RSP: _v_state_rsp,
    MessageType.COMP_REQ: _v_comp_req,
    MessageType.COMP_ACK: _v_comp_ack,
    MessageType.CDP_ACK: _v_cdp_ack,
    MessageType.APEX_ERROR: _v_apex_error,
    MessageType.STATUS_PING: _v_ping,
    MessageType.STATUS_PONG: _v_pong,
    MessageType.RECON_REQ: _v_recon_req,
    MessageType.RECON_RSP: _v_recon_rsp,
}


def validate_body(message_type: MessageType, body: dict[str, Any]) -> None:
    """Step 9: validate ``body`` for ``message_type`` (``APEX-009``)."""
    validator = BODY_VALIDATORS.get(message_type)
    if validator is None:
        raise ApexError(ErrorCode.UNKNOWN_MESSAGE_TYPE, f"{message_type.value} not supported by this node")
    validator(body)


def rejection_body(code: ErrorCode, message: str = "", *, retry_permitted: bool = False) -> dict[str, Any]:
    """Body for ``LOCK_REJ`` / ``EXEC_REJ`` / ``CONFIRM_REJ`` (spec §5.6)."""
    return {
        "error_code": code.value,
        "reason": code.name,
        "message": message or code.description,
        "retry_permitted": retry_permitted,
        "retry_after_seconds": None,
    }

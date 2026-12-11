"""APEX error codes (specification §17) and the exception types used across the package."""

from __future__ import annotations

from enum import Enum


class ErrorCode(str, Enum):
    """Every error code defined in APEX v1.1.0 §17.

    The enum *value* is the wire representation (e.g. ``"APEX-020"``); the
    member's ``description`` property gives the human-readable meaning.
    """

    INVALID_ENVELOPE = "APEX-001"
    MESSAGE_EXPIRED = "APEX-002"
    INVALID_SIGNATURE = "APEX-003"
    UNKNOWN_MESSAGE_TYPE = "APEX-004"
    RECIPIENT_MISMATCH = "APEX-005"
    UNSUPPORTED_VERSION = "APEX-006"
    CREATED_IN_FUTURE = "APEX-007"
    ENVELOPE_REPLAY_CONFLICT = "APEX-008"
    INVALID_BODY = "APEX-009"

    DUPLICATE_CACHED = "APEX-010"
    DUPLICATE_BUSINESS_TRANSACTION = "APEX-011"
    TERMINAL_COMMITTED = "APEX-012"
    TERMINAL_ROLLED_BACK = "APEX-013"
    IDEMPOTENCY_KEY_REUSED = "APEX-014"

    INSUFFICIENT_FUNDS = "APEX-020"
    ACCOUNT_FROZEN = "APEX-021"
    DAILY_LIMIT_EXCEEDED = "APEX-022"
    AML_HOLD = "APEX-023"
    LOCK_NOT_FOUND = "APEX-024"
    LOCK_EXPIRED = "APEX-025"
    LOCK_FINALISED = "APEX-026"
    LOCK_TIME_INSUFFICIENT = "APEX-027"
    DEBIT_ACCOUNT_NOT_FOUND = "APEX-028"
    DEBIT_CURRENCY_MISMATCH = "APEX-029"

    CREDIT_ACCOUNT_NOT_FOUND = "APEX-030"
    CREDIT_CURRENCY_MISMATCH = "APEX-031"
    FX_LOCK_EXPIRED = "APEX-032"
    EXECUTION_PROOF_INVALID = "APEX-033"
    LOCK_ATTESTATION_INVALID = "APEX-034"
    CREDIT_ACCOUNT_UNAVAILABLE = "APEX-035"

    LOCK_REFERENCE_MISMATCH = "APEX-040"
    EXECUTION_REFERENCE_MISMATCH = "APEX-041"
    AMOUNT_MISMATCH = "APEX-042"
    INVALID_STATE_TRANSITION = "APEX-043"

    COMPENSATION_FAILED = "APEX-050"
    SAGA_TIMEOUT = "APEX-051"
    COMPENSATION_NOT_PERMITTED = "APEX-052"

    CDP_ACK_TIMEOUT = "APEX-060"
    MAX_RETRIES_EXCEEDED = "APEX-061"
    PARTICIPANT_UNREACHABLE = "APEX-062"

    RESOLUTION_ESCALATED = "APEX-070"
    CONFLICTING_EVIDENCE = "APEX-071"
    TRANSACTION_FENCED = "APEX-072"

    AMOUNT_DISCREPANCY = "APEX-080"
    MISSING_COUNTERPARTY_RECORD = "APEX-081"

    @property
    def description(self) -> str:
        """Return the specification's description for this code."""
        return _DESCRIPTIONS[self]


_DESCRIPTIONS: dict[ErrorCode, str] = {
    ErrorCode.INVALID_ENVELOPE: "Invalid envelope structure",
    ErrorCode.MESSAGE_EXPIRED: "Message expired",
    ErrorCode.INVALID_SIGNATURE: "Invalid signature, or unknown/expired/revoked key",
    ErrorCode.UNKNOWN_MESSAGE_TYPE: "Unknown or unsupported message type",
    ErrorCode.RECIPIENT_MISMATCH: "Recipient mismatch",
    ErrorCode.UNSUPPORTED_VERSION: "Unsupported apex_version",
    ErrorCode.CREATED_IN_FUTURE: "created_at in the future beyond skew",
    ErrorCode.ENVELOPE_REPLAY_CONFLICT: "Envelope ID reused with different content",
    ErrorCode.INVALID_BODY: "Invalid message body",
    ErrorCode.DUPLICATE_CACHED: "Duplicate - cached response returned",
    ErrorCode.DUPLICATE_BUSINESS_TRANSACTION: "Duplicate business transaction; override required",
    ErrorCode.TERMINAL_COMMITTED: "Transaction already COMMITTED",
    ErrorCode.TERMINAL_ROLLED_BACK: "Transaction already rolled back / released / expired / reversed",
    ErrorCode.IDEMPOTENCY_KEY_REUSED: "Idempotency key reused with different payload or transaction",
    ErrorCode.INSUFFICIENT_FUNDS: "Insufficient funds",
    ErrorCode.ACCOUNT_FROZEN: "Account frozen",
    ErrorCode.DAILY_LIMIT_EXCEEDED: "Daily limit exceeded",
    ErrorCode.AML_HOLD: "AML hold",
    ErrorCode.LOCK_NOT_FOUND: "Lock reference not found",
    ErrorCode.LOCK_EXPIRED: "Lock expired",
    ErrorCode.LOCK_FINALISED: "Lock already released or finalised",
    ErrorCode.LOCK_TIME_INSUFFICIENT: "Insufficient remaining lock time for execution",
    ErrorCode.DEBIT_ACCOUNT_NOT_FOUND: "Debiting account not found",
    ErrorCode.DEBIT_CURRENCY_MISMATCH: "Currency mismatch on debiting account",
    ErrorCode.CREDIT_ACCOUNT_NOT_FOUND: "Crediting account not found",
    ErrorCode.CREDIT_CURRENCY_MISMATCH: "Currency mismatch on crediting account",
    ErrorCode.FX_LOCK_EXPIRED: "FX lock expired",
    ErrorCode.EXECUTION_PROOF_INVALID: "Execution proof invalid",
    ErrorCode.LOCK_ATTESTATION_INVALID: "Lock attestation invalid",
    ErrorCode.CREDIT_ACCOUNT_UNAVAILABLE: "Crediting account cannot receive",
    ErrorCode.LOCK_REFERENCE_MISMATCH: "Lock reference or transaction mismatch",
    ErrorCode.EXECUTION_REFERENCE_MISMATCH: "Execution reference mismatch",
    ErrorCode.AMOUNT_MISMATCH: "Amount mismatch",
    ErrorCode.INVALID_STATE_TRANSITION: "Invalid state transition",
    ErrorCode.COMPENSATION_FAILED: "Compensation failed - manual intervention required",
    ErrorCode.SAGA_TIMEOUT: "Saga timeout exceeded",
    ErrorCode.COMPENSATION_NOT_PERMITTED: "Compensation not permitted (effect already settled)",
    ErrorCode.CDP_ACK_TIMEOUT: "CDP_ACK timeout",
    ErrorCode.MAX_RETRIES_EXCEEDED: "Max retransmissions exceeded",
    ErrorCode.PARTICIPANT_UNREACHABLE: "Participant unreachable",
    ErrorCode.RESOLUTION_ESCALATED: "Resolution window elapsed - escalated",
    ErrorCode.CONFLICTING_EVIDENCE: "Conflicting state evidence",
    ErrorCode.TRANSACTION_FENCED: "Transaction fenced",
    ErrorCode.AMOUNT_DISCREPANCY: "Amount discrepancy",
    ErrorCode.MISSING_COUNTERPARTY_RECORD: "Missing or unmatched counterparty record",
}


class ApexError(Exception):
    """A protocol or business error carrying an APEX error code."""

    def __init__(self, code: ErrorCode, message: str = "") -> None:
        self.code = code
        self.message = message or code.description
        super().__init__(f"{code.value}: {self.message}")


class ConfigurationError(ValueError):
    """Raised when a timing profile violates the inequalities of spec §8.2."""


class DeliveryFailed(Exception):
    """CDP budget exhausted without a final acknowledgement (spec §7.3)."""

    def __init__(self, code: ErrorCode = ErrorCode.MAX_RETRIES_EXCEEDED) -> None:
        self.code = code
        super().__init__(code.value)


class ProtocolRejected(Exception):
    """The receiver answered ``CDP_ACK REJECTED``; retransmission cannot help."""

    def __init__(self, code: ErrorCode, message: str = "") -> None:
        self.code = code
        super().__init__(f"{code.value}: {message}")


class SimulatedCrash(Exception):
    """Raised by fault injection to emulate a node failing mid-processing."""

"""The Initiator: orchestrates Lock-Execute-Confirm and resolves uncertainty (spec §3.4, §4.1–4.2, §8.3, §9).

The Initiator's correctness rests on three rules from the specification:

* **Write-ahead** (§3.4): every state change is committed before the message
  it causes is sent, so after a crash the node knows what *might* be in flight.
* **Never guess** (Axiom I, §8.3): when an outcome is unknown the node enters
  ``UNCERTAIN`` and asks the participants, fencing those whose "no record"
  answer would otherwise be unsafe (§8.4).
* **Undo exactly what was done** (§9): compensation targets only the party
  whose effect is proven, and compensations are idempotent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

from .canonical import canonicalize
from .clock import format_ts, parse_ts
from .crypto import sha3_hex, verify_attestation
from .errors import ApexError, DeliveryFailed, ErrorCode, ProtocolRejected, SimulatedCrash
from .ids import new_idempotency_key, uuid7
from .messages import MessageType, Role, correlation
from .money import Amount
from .node import Node, Reply
from .states import PENDING_STATES, TxState, check_transition
from .storage import dumps, loads

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    transaction_id   TEXT PRIMARY KEY,
    idem_key         TEXT NOT NULL,
    fingerprint      TEXT NOT NULL,
    state            TEXT NOT NULL,
    intent           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    requests         TEXT NOT NULL DEFAULT '{}',
    lock_attestation TEXT,
    execution_proof  TEXT,
    commit_body      TEXT,
    commit_attestation TEXT,
    exec_sent        INTEGER NOT NULL DEFAULT 0,
    compensation     TEXT,
    comp_started_at  TEXT,
    uncertain_since  TEXT,
    conflict         INTEGER NOT NULL DEFAULT 0,
    outcome_code     TEXT,
    note             TEXT,
    duplicate_of     TEXT,
    ruling           TEXT
);
CREATE INDEX IF NOT EXISTS tx_by_fingerprint ON transactions(fingerprint, created_at);
"""


class InitiatorCrash(SimulatedCrash):
    """Raised at a configured crash point to emulate the initiator dying (class F10)."""


@dataclass(frozen=True)
class PaymentIntent:
    """What the customer asked for."""

    debiting_account: str
    custodian: str
    crediting_account: str
    acceptor: str
    amount: Amount
    purpose_reference: str = ""
    purpose_code: str = "GDDS"
    terminal_id: str = ""
    merchant_name: str = ""
    account_type: str = "IBAN"
    duplicate_override: str | None = None

    def to_json(self) -> dict[str, Any]:
        """Serialisable form."""
        data = asdict(self)
        data["amount"] = self.amount.to_wire()
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "PaymentIntent":
        """Inverse of :meth:`to_json`."""
        data = dict(data)
        data["amount"] = Amount.from_wire(data["amount"])
        return cls(**data)


@dataclass
class TransactionView:
    """Read-only snapshot of a transaction for callers and UIs."""

    transaction_id: str
    state: TxState
    amount: Amount
    outcome_code: str | None
    note: str | None
    compensation: str | None
    receipt: dict[str, Any] | None
    duplicate_of: str | None
    ruling: dict[str, Any] | None
    history: list[str] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        """Whether the transaction reached COMMITTED or ROLLED_BACK."""
        return self.state.terminal

    def terminal_display(self) -> str:
        """What a POS terminal must show for this state (spec §11.1)."""
        if self.state is TxState.COMMITTED:
            return "PAYMENT APPROVED"
        if self.state is TxState.ROLLED_BACK:
            return "PAYMENT NOT PROCESSED - YOU HAVE NOT BEEN CHARGED"
        if self.state is TxState.ESCALATED:
            return "PAYMENT PENDING - DO NOT PAY AGAIN"
        return "PLEASE WAIT - VERIFYING PAYMENT"


def business_fingerprint(initiator: str, intent: PaymentIntent) -> str:
    """Spec §6.4 business fingerprint."""
    return sha3_hex(
        canonicalize(
            {
                "initiator": initiator,
                "debiting_account": intent.debiting_account,
                "crediting_account": intent.crediting_account,
                "amount": intent.amount.to_wire(),
                "purpose_reference": intent.purpose_reference,
                "terminal_id": intent.terminal_id,
            }
        )
    )


class Initiator(Node):
    """Initiator node.

    Attributes:
        crash_points: Names like ``"after:EXECUTED"``; when the transaction
            enters that state the node raises :class:`InitiatorCrash` right
            after committing it (test hook for class F10).
    """

    role = Role.INITIATOR

    def __init__(self, institution_id: str, **kwargs: Any) -> None:
        super().__init__(institution_id, **kwargs)
        self.db.executescript(_SCHEMA)
        self.crash_points: set[str] = set()

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def pay(self, intent: PaymentIntent) -> TransactionView:
        """Submit and drive a payment to a terminal state (or ESCALATED)."""
        return self.drive(self.submit(intent))

    def submit(self, intent: PaymentIntent) -> str:
        """Create and persist a transaction (state INITIATED) and run the F7 check.

        Returns:
            The new ``transaction_id``. If the business fingerprint matches a
            recent live transaction and no override was given, the
            transaction is immediately ROLLED_BACK with ``APEX-011``.
        """
        now = self.clock.now()
        transaction_id = uuid7(now)
        fingerprint = business_fingerprint(self.institution_id, intent)
        with self.db.transaction() as conn:
            duplicate = None
            if intent.duplicate_override is None:
                window_start = format_ts(now - timedelta(seconds=self.timing.dedup_window_s))
                duplicate = conn.execute(
                    "SELECT transaction_id, state FROM transactions WHERE fingerprint=? AND state<>? "
                    "AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                    (fingerprint, TxState.ROLLED_BACK.value, window_start),
                ).fetchone()
            conn.execute(
                "INSERT INTO transactions(transaction_id, idem_key, fingerprint, state, intent, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (transaction_id, new_idempotency_key(), fingerprint, TxState.INITIATED.value,
                 dumps(intent.to_json()), format_ts(now), format_ts(now)),
            )
            self.audit.append(conn, transaction_id=transaction_id, state_machine="TRANSACTION",
                              state_from="NONE", state_to=TxState.INITIATED.value,
                              note=f"override: {intent.duplicate_override}" if intent.duplicate_override else None)
            if duplicate is not None:
                self._transition_in(conn, transaction_id, TxState.ROLLED_BACK,
                                    note=f"business duplicate of {duplicate['transaction_id']} ({duplicate['state']})",
                                    outcome_code=ErrorCode.DUPLICATE_BUSINESS_TRANSACTION.value,
                                    duplicate_of=duplicate["transaction_id"])
        return transaction_id

    def drive(self, transaction_id: str) -> TransactionView:
        """Advance a transaction until it is terminal or ESCALATED."""
        while True:
            tx = self._load(transaction_id)
            state = TxState(tx["state"])
            if state.terminal or state is TxState.ESCALATED:
                return self.view(transaction_id)
            if state is TxState.INITIATED:
                self._phase_lock(tx)
            elif state is TxState.LOCKED:
                self._phase_execute(tx)
            elif state is TxState.EXECUTED:
                self._phase_confirm(tx)
            elif state in PENDING_STATES:
                # Only reachable after a crash: the request may or may not have left (spec §3.4).
                self._transition(transaction_id, TxState.UNCERTAIN, note="recovered: request possibly in flight")
            elif state is TxState.UNCERTAIN:
                self._resolve(tx)
            elif state is TxState.COMPENSATING:
                self._compensate(tx)

    def recover(self) -> list[TransactionView]:
        """Drive every unfinished, non-escalated transaction (call after a restart)."""
        rows = self.db.conn.execute(
            "SELECT transaction_id FROM transactions WHERE state NOT IN (?,?,?) ORDER BY created_at",
            (TxState.COMMITTED.value, TxState.ROLLED_BACK.value, TxState.ESCALATED.value),
        ).fetchall()
        return [self.drive(r["transaction_id"]) for r in rows]

    def escalation_package(self, transaction_id: str) -> dict[str, Any]:
        """What the DRN needs to arbitrate an ESCALATED transaction."""
        tx = self._load(transaction_id)
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        return {
            "transaction_id": transaction_id,
            "idempotency_key": tx["idem_key"],
            "custodian": intent.custodian,
            "acceptor": intent.acceptor,
            "initiator": self.institution_id,
            "reason": tx["outcome_code"],
        }

    def apply_ruling(self, ruling: dict[str, Any]) -> TransactionView:
        """Apply a signed DRN ruling to an ESCALATED transaction (spec §4.2)."""
        claims = verify_attestation(self.registry, ruling, expected_type="RULING", institution_field="drn_institution_id")
        if claims is None or claims["drn_institution_id"] not in self.trusted_drns:
            raise ApexError(ErrorCode.INVALID_SIGNATURE, "ruling not signed by a trusted DRN")
        target = TxState(claims["outcome"])
        self._transition(claims["transaction_id"], target, note=f"DRN ruling: {claims['reason']}", ruling=dumps(ruling))
        return self.view(claims["transaction_id"])

    def view(self, transaction_id: str) -> TransactionView:
        """Snapshot of a transaction."""
        tx = self._load(transaction_id)
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        receipt = None
        if tx["commit_body"]:
            receipt = loads(tx["commit_body"])["receipt_for_customer"]
        elif tx["commit_attestation"]:
            receipt = {"transaction_id": transaction_id, **loads(tx["commit_attestation"])["claims"]}
        history = [
            f"{e['transition_at'][11:23]}  {e['state_from']:>15} -> {e['state_to']:<15} {e.get('note') or ''}".rstrip()
            for e in self.audit.for_transaction(transaction_id)
        ]
        return TransactionView(
            transaction_id=transaction_id,
            state=TxState(tx["state"]),
            amount=intent.amount,
            outcome_code=tx["outcome_code"],
            note=tx["note"],
            compensation=tx["compensation"],
            receipt=receipt,
            duplicate_of=tx["duplicate_of"],
            ruling=loads(tx["ruling"]),
            history=history,
        )

    def transactions(self) -> list[TransactionView]:
        """Every transaction."""
        rows = self.db.conn.execute("SELECT transaction_id FROM transactions ORDER BY created_at").fetchall()
        return [self.view(r["transaction_id"]) for r in rows]

    # ------------------------------------------------------------------ #
    # Persistence helpers
    # ------------------------------------------------------------------ #

    def _load(self, transaction_id: str) -> dict[str, Any]:
        row = self.db.conn.execute("SELECT * FROM transactions WHERE transaction_id=?", (transaction_id,)).fetchone()
        if row is None:
            raise KeyError(transaction_id)
        return dict(row)

    def _transition(self, transaction_id: str, target: TxState, note: str | None = None, **fields: Any) -> None:
        with self.db.transaction() as conn:
            self._transition_in(conn, transaction_id, target, note=note, **fields)
        point = f"after:{target.value}"
        if point in self.crash_points:
            self.crash_points.discard(point)
            raise InitiatorCrash(point)

    def _transition_in(self, conn: sqlite3.Connection, transaction_id: str, target: TxState,
                       note: str | None = None, **fields: Any) -> None:
        row = conn.execute("SELECT state, uncertain_since FROM transactions WHERE transaction_id=?",
                           (transaction_id,)).fetchone()
        current = TxState(row["state"])
        check_transition(current, target)
        now = format_ts(self.clock.now())
        if target is TxState.UNCERTAIN and row["uncertain_since"] is None:
            fields.setdefault("uncertain_since", now)
        if target is TxState.COMPENSATING:
            fields.setdefault("comp_started_at", now)
        fields["state"] = target.value
        fields["updated_at"] = now
        if note is not None:
            fields["note"] = note
        conn.execute(
            f"UPDATE transactions SET {', '.join(f'{k}=?' for k in fields)} WHERE transaction_id=?",
            (*fields.values(), transaction_id),
        )
        self.audit.append(conn, transaction_id=transaction_id, state_machine="TRANSACTION",
                          state_from=current.value, state_to=target.value, note=note)

    def _request_body(self, tx: dict[str, Any], message_type: MessageType, builder) -> tuple[dict[str, Any], str]:
        """Return the stored body for ``message_type`` (byte-identical on re-send) or build a new one."""
        requests = loads(tx["requests"])
        body = requests.get(message_type.value)
        if body is None:
            body = builder()
            requests[message_type.value] = body
        return body, dumps(requests)

    def _corr(self, tx: dict[str, Any], with_fingerprint: bool = False) -> dict[str, Any]:
        return correlation(tx["transaction_id"], tx["idem_key"],
                           business_fingerprint=tx["fingerprint"] if with_fingerprint else None)

    def _send(self, message_type: MessageType, recipient: str, tx: dict[str, Any], body: dict[str, Any],
              with_fingerprint: bool = False) -> Reply | None:
        """Send with CDP; ``None`` means the outcome is unknown (F5)."""
        envelope = self.build(message_type, recipient, self._corr(tx, with_fingerprint), body)
        try:
            return self.send(envelope)
        except (DeliveryFailed, ProtocolRejected):
            return None

    # ------------------------------------------------------------------ #
    # Phase 1: LOCK
    # ------------------------------------------------------------------ #

    def _phase_lock(self, tx: dict[str, Any]) -> None:
        intent = PaymentIntent.from_json(loads(tx["intent"]))

        def build() -> dict[str, Any]:
            body: dict[str, Any] = {
                "debiting_account": {
                    "account_identifier": intent.debiting_account,
                    "account_type": intent.account_type,
                    "institution_id": intent.custodian,
                },
                "amount": intent.amount.to_wire(),
                "lock_duration_seconds": int(self.timing.lock_duration_s),
                "purpose": {"code": intent.purpose_code, "reference": intent.purpose_reference,
                            "regulatory_purpose_code": None},
                "merchant": {"name": intent.merchant_name, "terminal_id": intent.terminal_id}
                if intent.merchant_name or intent.terminal_id else None,
                "risk_signals": None,
                "offline_authorization": None,
            }
            if intent.duplicate_override:
                body["duplicate_override"] = {"reason": intent.duplicate_override}
            return body

        body, requests = self._request_body(tx, MessageType.LOCK_REQ, build)
        self._transition(tx["transaction_id"], TxState.LOCK_PENDING, requests=requests)
        reply = self._send(MessageType.LOCK_REQ, intent.custodian, tx, body, with_fingerprint=True)
        if reply is None:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="no final CDP_ACK for LOCK_REQ")
            return
        if reply.response_type is MessageType.LOCK_ACK:
            claims = self._verify_lock(tx, intent, reply.body["lock_attestation"])
            if claims is None:
                self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="invalid lock attestation", conflict=1)
                return
            self._transition(tx["transaction_id"], TxState.LOCKED, uncertain_since=None,
                             lock_attestation=dumps(reply.body["lock_attestation"]))
        elif reply.response_type is MessageType.LOCK_REJ:
            self._transition(tx["transaction_id"], TxState.ROLLED_BACK, note=f"lock rejected: {reply.body['reason']}",
                             outcome_code=reply.body["error_code"])
        else:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note=f"unexpected {reply.response_type}")

    def _verify_lock(self, tx: dict[str, Any], intent: PaymentIntent, attestation: Any) -> dict[str, Any] | None:
        claims = verify_attestation(self.registry, attestation, expected_type="LOCK",
                                    expected_institution=intent.custodian,
                                    institution_field="custodian_institution_id")
        if claims is None or claims.get("transaction_id") != tx["transaction_id"]:
            return None
        if claims.get("amount") != intent.amount.to_wire():
            return None
        return claims

    # ------------------------------------------------------------------ #
    # Phase 2: EXECUTE
    # ------------------------------------------------------------------ #

    def _phase_execute(self, tx: dict[str, Any]) -> None:
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        attestation = loads(tx["lock_attestation"])
        lock_expires = parse_ts(attestation["claims"]["lock_expires_at"])
        now = self.clock.now()
        if not tx["exec_sent"]:
            too_late = lock_expires - now < timedelta(seconds=self.timing.exec_safety_margin_s)
            too_old = now - parse_ts(tx["created_at"]) > timedelta(seconds=self.timing.transaction_completion_timeout_s)
            if too_late or too_old:
                self._transition(tx["transaction_id"], TxState.COMPENSATING,
                                 note="lock near expiry / completion timeout before execute",
                                 compensation="LOCK_RELEASE")
                return

        def build() -> dict[str, Any]:
            return {
                "lock_attestation": attestation,
                "crediting_account": {
                    "account_identifier": intent.crediting_account,
                    "account_type": intent.account_type,
                    "institution_id": intent.acceptor,
                },
                "amount": intent.amount.to_wire(),
                "fx_lock_reference": None,
                "settlement_instruction": {
                    "settlement_method": "INTERNAL",
                    "settlement_date": tx["created_at"][:10],
                    "settlement_window": "IMMEDIATE",
                },
                "remittance_information": {"structured": None, "unstructured": intent.purpose_reference},
            }

        body, requests = self._request_body(tx, MessageType.EXEC_REQ, build)
        # Write-ahead: exec_sent is durable before the first byte leaves (spec §3.4).
        self._transition(tx["transaction_id"], TxState.EXECUTE_PENDING, requests=requests, exec_sent=1)
        reply = self._send(MessageType.EXEC_REQ, intent.acceptor, tx, body)
        if reply is None:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="no final CDP_ACK for EXEC_REQ")
            return
        if reply.response_type is MessageType.EXEC_ACK:
            proof = reply.body["execution_proof"]
            if self._verify_execution(tx, intent, proof) is None:
                self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="invalid execution proof", conflict=1)
                return
            self._transition(tx["transaction_id"], TxState.EXECUTED, uncertain_since=None,
                             execution_proof=dumps(proof))
        elif reply.response_type is MessageType.EXEC_REJ:
            self._transition(tx["transaction_id"], TxState.COMPENSATING,
                             note=f"execution rejected: {reply.body['reason']}",
                             outcome_code=reply.body["error_code"], compensation="LOCK_RELEASE")
        else:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note=f"unexpected {reply.response_type}")

    def _verify_execution(self, tx: dict[str, Any], intent: PaymentIntent, proof: Any) -> dict[str, Any] | None:
        claims = verify_attestation(self.registry, proof, expected_type="EXECUTION",
                                    expected_institution=intent.acceptor, institution_field="acceptor_institution_id")
        if claims is None or claims.get("transaction_id") != tx["transaction_id"]:
            return None
        lock = loads(tx["lock_attestation"]) if tx["lock_attestation"] else None
        if lock is not None and claims.get("lock_reference") != lock["claims"]["lock_reference"]:
            return None
        if claims.get("amount") != intent.amount.to_wire():
            return None
        return claims

    # ------------------------------------------------------------------ #
    # Phase 3: CONFIRM
    # ------------------------------------------------------------------ #

    def _phase_confirm(self, tx: dict[str, Any]) -> None:
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        proof = loads(tx["execution_proof"])

        def build() -> dict[str, Any]:
            return {
                "lock_reference": proof["claims"]["lock_reference"],
                "execution_proof": proof,
                "final_amount": proof["claims"]["amount"],
            }

        body, requests = self._request_body(tx, MessageType.CONFIRM_REQ, build)
        self._transition(tx["transaction_id"], TxState.CONFIRM_PENDING, requests=requests)
        reply = self._send(MessageType.CONFIRM_REQ, intent.custodian, tx, body)
        if reply is None:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="no final CDP_ACK for CONFIRM_REQ")
            return
        if reply.response_type is MessageType.COMMIT_RCPT:
            if self._verify_commit(tx, intent, reply.body["commit_attestation"]) is None:
                self._transition(tx["transaction_id"], TxState.UNCERTAIN, note="invalid commit attestation", conflict=1)
                return
            self._transition(tx["transaction_id"], TxState.COMMITTED, commit_body=dumps(reply.body),
                             commit_attestation=dumps(reply.body["commit_attestation"]))
        elif reply.response_type is MessageType.CONFIRM_REJ:
            code = reply.body["error_code"]
            if code in (ErrorCode.LOCK_EXPIRED.value, ErrorCode.LOCK_FINALISED.value):
                self._transition(tx["transaction_id"], TxState.COMPENSATING,
                                 note=f"confirm rejected ({code}): reverse the credit",
                                 outcome_code=code, compensation="CREDIT_REVERSAL")
            else:
                self._transition(tx["transaction_id"], TxState.UNCERTAIN,
                                 note=f"confirm rejected ({code}) with lock live: conflicting evidence",
                                 outcome_code=code, conflict=1)
        else:
            self._transition(tx["transaction_id"], TxState.UNCERTAIN, note=f"unexpected {reply.response_type}")

    def _verify_commit(self, tx: dict[str, Any], intent: PaymentIntent, attestation: Any) -> dict[str, Any] | None:
        claims = verify_attestation(self.registry, attestation, expected_type="COMMIT",
                                    expected_institution=intent.custodian)
        if claims is None or claims.get("transaction_id") != tx["transaction_id"]:
            return None
        return claims

    # ------------------------------------------------------------------ #
    # Uncertainty resolution (spec §8.3)
    # ------------------------------------------------------------------ #

    def _resolve(self, tx: dict[str, Any]) -> None:
        transaction_id = tx["transaction_id"]
        if tx["conflict"]:
            self._transition(transaction_id, TxState.ESCALATED, note="conflicting evidence",
                             outcome_code=ErrorCode.CONFLICTING_EVIDENCE.value)
            return
        since = parse_ts(tx["uncertain_since"]) if tx["uncertain_since"] else self.clock.now()
        deadline = since + timedelta(seconds=self.timing.resolution_window_s)
        attempt = 0
        while True:
            if self.clock.now() >= deadline:
                self._transition(transaction_id, TxState.ESCALATED, note="resolution window elapsed",
                                 outcome_code=ErrorCode.RESOLUTION_ESCALATED.value)
                return
            decision = self._decide(self._load(transaction_id))
            if decision is not None:
                target, note, fields = decision
                self._transition(transaction_id, target, note=note, **fields)
                return
            attempt += 1
            self.clock.sleep(min(30.0, self.timing.initial_delay_s * 2 ** attempt))

    def _query(self, recipient: str, tx: dict[str, Any], fence: bool) -> dict[str, Any] | None:
        body = {
            "query_transaction_id": tx["transaction_id"],
            "query_idempotency_key": tx["idem_key"],
            "reason": "TIMEOUT_RESOLUTION",
            "fence": fence,
        }
        reply = self._send(MessageType.STATE_QRY, recipient, tx, body)
        if reply is None or reply.response_type is not MessageType.STATE_RSP:
            return None
        return reply.body

    @staticmethod
    def _find(attestations: list[Any], kind: str) -> Any:
        for attestation in attestations:
            if isinstance(attestation, dict) and isinstance(attestation.get("claims"), dict) \
                    and attestation["claims"].get("type") == kind:
                return attestation
        return None

    def _decide(self, tx: dict[str, Any]) -> tuple[TxState, str, dict[str, Any]] | None:
        """One pass of the §8.3 decision table. ``None`` = a needed party is unreachable."""
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        held_lock = loads(tx["lock_attestation"]) if tx["lock_attestation"] else None

        custodian = self._query(intent.custodian, tx, fence=True)
        if custodian is None:
            return None
        c_state = custodian["participant_state"]

        if c_state in ("NO_RECORD", "FENCED", "REJECTED"):
            if held_lock is not None and c_state != "REJECTED":
                return (TxState.ESCALATED, f"custodian reports {c_state} but a lock attestation is held",
                        {"outcome_code": ErrorCode.CONFLICTING_EVIDENCE.value})
            return TxState.ROLLED_BACK, f"custodian {c_state}: nothing happened (fenced)", {}

        if c_state == "COMMITTED":
            attestation = self._find(custodian["attestations"], "COMMIT")
            if attestation is None or self._verify_commit(tx, intent, attestation) is None:
                return (TxState.ESCALATED, "custodian claims COMMITTED without valid proof",
                        {"outcome_code": ErrorCode.CONFLICTING_EVIDENCE.value})
            return TxState.COMMITTED, "custodian reports COMMITTED", {"commit_attestation": dumps(attestation)}

        lock = held_lock or self._find(custodian["attestations"], "LOCK")
        lock_claims = self._verify_lock(tx, intent, lock) if lock is not None else None

        if c_state == "LOCKED":
            if lock_claims is None:
                return (TxState.ESCALATED, "custodian reports LOCKED without valid attestation",
                        {"outcome_code": ErrorCode.CONFLICTING_EVIDENCE.value})
            lock_fields = {"lock_attestation": dumps(lock)}
            if not tx["exec_sent"]:
                return TxState.LOCKED, "lock found; EXEC_REQ never sent: continue", lock_fields
            acceptor = self._query(intent.acceptor, tx, fence=False)
            if acceptor is None:
                return None
            a_state = acceptor["participant_state"]
            if a_state == "NO_RECORD":
                remaining = parse_ts(lock_claims["lock_expires_at"]) - self.clock.now()
                age = self.clock.now() - parse_ts(tx["created_at"])
                if remaining > timedelta(seconds=self.timing.exec_safety_margin_s) and \
                        age < timedelta(seconds=self.timing.transaction_completion_timeout_s):
                    return TxState.LOCKED, "lock live, EXEC_REQ never arrived: re-send", lock_fields
                acceptor = self._query(intent.acceptor, tx, fence=True)
                if acceptor is None:
                    return None
                a_state = acceptor["participant_state"]
            if a_state == "EXECUTED":
                proof = self._find(acceptor["attestations"], "EXECUTION")
                if proof is None or self._verify_execution({**tx, "lock_attestation": dumps(lock)}, intent, proof) is None:
                    return (TxState.ESCALATED, "acceptor claims EXECUTED without valid proof",
                            {"outcome_code": ErrorCode.CONFLICTING_EVIDENCE.value})
                return TxState.EXECUTED, "execution proven; confirm next", {**lock_fields, "execution_proof": dumps(proof)}
            return (TxState.COMPENSATING, f"lock live, acceptor {a_state}: release lock",
                    {**lock_fields, "compensation": "LOCK_RELEASE"})

        if c_state in ("RELEASED", "EXPIRED"):
            if not tx["exec_sent"]:
                return TxState.ROLLED_BACK, f"lock {c_state}; nothing executed", {}
            acceptor = self._query(intent.acceptor, tx, fence=True)
            if acceptor is None:
                return None
            if acceptor["participant_state"] == "EXECUTED":
                return (TxState.COMPENSATING, f"lock {c_state} but credit executed: reverse credit",
                        {"compensation": "CREDIT_REVERSAL", "outcome_code": ErrorCode.LOCK_EXPIRED.value
                         if c_state == "EXPIRED" else ErrorCode.LOCK_FINALISED.value})
            return TxState.ROLLED_BACK, f"lock {c_state}; acceptor {acceptor['participant_state']}", {}

        return (TxState.ESCALATED, f"unknown custodian state {c_state}",
                {"outcome_code": ErrorCode.CONFLICTING_EVIDENCE.value})

    # ------------------------------------------------------------------ #
    # Compensation
    # ------------------------------------------------------------------ #

    def _compensate(self, tx: dict[str, Any]) -> None:
        transaction_id = tx["transaction_id"]
        intent = PaymentIntent.from_json(loads(tx["intent"]))
        kind = tx["compensation"]
        target = intent.custodian if kind == "LOCK_RELEASE" else intent.acceptor
        lock = loads(tx["lock_attestation"]) if tx["lock_attestation"] else None
        proof = loads(tx["execution_proof"]) if tx["execution_proof"] else None

        def build() -> dict[str, Any]:
            return {
                "compensation_type": kind,
                "compensation_reason": "UNCERTAIN_RESOLUTION" if tx["uncertain_since"] else
                ("EXECUTION_REJECTED" if kind == "LOCK_RELEASE" else "CONFIRM_REJECTED"),
                "lock_reference": lock["claims"]["lock_reference"] if lock else None,
                "execution_reference": proof["claims"]["execution_reference"] if proof else None,
                "original_amount": intent.amount.to_wire(),
                "saga_context": None,
            }

        body, requests = self._request_body(tx, MessageType.COMP_REQ, build)
        with self.db.transaction() as conn:
            conn.execute("UPDATE transactions SET requests=? WHERE transaction_id=?", (requests, transaction_id))
        started = parse_ts(tx["comp_started_at"]) if tx["comp_started_at"] else self.clock.now()
        deadline = started + timedelta(seconds=self.timing.resolution_window_s)
        attempt = 0
        while True:
            if self.clock.now() >= deadline:
                self._transition(transaction_id, TxState.ESCALATED, note=f"{kind} undeliverable",
                                 outcome_code=ErrorCode.RESOLUTION_ESCALATED.value)
                return
            reply = self._send(MessageType.COMP_REQ, target, tx, body)
            if reply is not None and reply.response_type is MessageType.COMP_ACK:
                result = reply.body["result"]
                if result in ("COMPENSATED", "NOT_APPLICABLE"):
                    self._transition(transaction_id, TxState.ROLLED_BACK, note=f"{kind}: {result}")
                else:
                    self._transition(transaction_id, TxState.ESCALATED, note=f"{kind} FAILED",
                                     outcome_code=reply.body.get("error_code") or ErrorCode.COMPENSATION_FAILED.value)
                return
            attempt += 1
            self.clock.sleep(min(30.0, self.timing.initial_delay_s * 2 ** attempt))

"""The Acceptor: credits the destination account and issues execution proofs (spec §4.4, §5.7–5.8, §9.2)."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

from .canonical import canonicalize
from .clock import format_ts, parse_ts
from .crypto import sha3_hex, verify_attestation
from .errors import ApexError, DeliveryFailed, ErrorCode, ProtocolRejected
from .ids import uuid7
from .messages import MessageType, Role, correlation, rejection_body
from .money import Amount
from .node import HandlerResult, Node
from .states import EXEC_TRANSITIONS, ExecState, check_local_transition
from .storage import Ledger, dumps, loads

_SCHEMA = """
CREATE TABLE IF NOT EXISTS executions (
    transaction_id      TEXT PRIMARY KEY,
    idem_key            TEXT NOT NULL,
    initiator           TEXT NOT NULL,
    state               TEXT NOT NULL,
    custodian           TEXT,
    lock_reference      TEXT,
    lock_expires_at     TEXT,
    account_id          TEXT,
    currency            TEXT,
    amount_minor        INTEGER,
    execution_reference TEXT,
    execution_proof     TEXT,
    executed_at         TEXT,
    settled             INTEGER NOT NULL DEFAULT 0,
    commit_attestation  TEXT,
    error_code          TEXT,
    updated_at          TEXT NOT NULL
);
"""


class Acceptor(Node):
    """Acceptor node. Holds the beneficiary accounts in its own ledger."""

    role = Role.ACCEPTOR

    def __init__(self, institution_id: str, **kwargs: Any) -> None:
        super().__init__(institution_id, **kwargs)
        self.db.executescript(_SCHEMA)
        self.ledger = Ledger(self.db)
        self.handlers.update(
            {
                MessageType.EXEC_REQ: self._on_exec_req,
                MessageType.COMP_REQ: self._on_comp_req,
                MessageType.STATE_QRY: self._on_state_qry,
            }
        )

    # ------------------------------------------------------------------ #
    # Records
    # ------------------------------------------------------------------ #

    def execution(self, transaction_id: str) -> dict[str, Any] | None:
        """Return the execution record or ``None``."""
        row = self.db.conn.execute("SELECT * FROM executions WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else None

    def executions(self) -> list[dict[str, Any]]:
        """All execution records."""
        return [dict(r) for r in self.db.conn.execute("SELECT * FROM executions ORDER BY updated_at").fetchall()]

    def _get(self, conn: sqlite3.Connection, transaction_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM executions WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else None

    def _insert(self, conn: sqlite3.Connection, envelope: dict[str, Any], state: ExecState,
                effect: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        corr = envelope["correlation"]
        record = {
            "transaction_id": corr["transaction_id"],
            "idem_key": corr["idempotency_key"],
            "initiator": envelope["sender"]["institution_id"],
            "state": state.value,
            "updated_at": format_ts(self.clock.now()),
            **fields,
        }
        conn.execute(
            f"INSERT INTO executions({', '.join(record)}) VALUES ({', '.join('?' * len(record))})",
            tuple(record.values()),
        )
        self.audit.append(
            conn,
            transaction_id=record["transaction_id"],
            state_machine="EXECUTION",
            state_from=ExecState.NO_RECORD.value,
            state_to=state.value,
            trigger_envelope_id=envelope.get("envelope_id"),
            trigger_message_type=envelope.get("message_type"),
            financial_effect=effect,
        )
        return self._get(conn, record["transaction_id"])  # type: ignore[return-value]

    def _set_state(self, conn: sqlite3.Connection, record: dict[str, Any], target: ExecState,
                   trigger: dict[str, Any] | None, effect: dict[str, Any] | None = None,
                   note: str | None = None, **fields: Any) -> None:
        current = ExecState(record["state"])
        check_local_transition(EXEC_TRANSITIONS, current, target)
        fields["state"] = target.value
        fields["updated_at"] = format_ts(self.clock.now())
        conn.execute(
            f"UPDATE executions SET {', '.join(f'{k}=?' for k in fields)} WHERE transaction_id=?",
            (*fields.values(), record["transaction_id"]),
        )
        record.update(fields)
        self.audit.append(
            conn,
            transaction_id=record["transaction_id"],
            state_machine="EXECUTION",
            state_from=current.value,
            state_to=target.value,
            trigger_envelope_id=trigger["envelope_id"] if trigger else None,
            trigger_message_type=trigger["message_type"] if trigger else None,
            financial_effect=effect,
            note=note,
        )

    def superseded(self, conn: sqlite3.Connection, message_type: MessageType, transaction_id: str) -> ErrorCode | None:
        """A repeated EXEC_REQ after reversal gets APEX-013 instead of the stale EXEC_ACK."""
        if message_type is not MessageType.EXEC_REQ:
            return None
        record = self._get(conn, transaction_id)
        if record is not None and record["state"] == ExecState.REVERSED.value:
            return ErrorCode.TERMINAL_ROLLED_BACK
        return None

    # ------------------------------------------------------------------ #
    # EXEC_REQ (spec §5.7)
    # ------------------------------------------------------------------ #

    def _on_exec_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        corr = envelope["correlation"]
        existing = self._get(conn, corr["transaction_id"])
        if existing is not None:
            if existing["idem_key"] != corr["idempotency_key"]:
                raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
            if existing["state"] == ExecState.FENCED.value:
                return self._reject(ErrorCode.TRANSACTION_FENCED)
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED, "transaction already has an execution request")

        amount = Amount.from_wire(body["amount"])
        account_id = body["crediting_account"]["account_identifier"]

        def refuse(code: ErrorCode) -> HandlerResult:
            self._insert(conn, envelope, ExecState.REJECTED, account_id=account_id, currency=amount.currency,
                         amount_minor=amount.minor, error_code=code.value)
            return self._reject(code)

        # (a) offline verification of the custodian's lock guarantee
        claims = verify_attestation(
            self.registry, body["lock_attestation"], expected_type="LOCK",
            institution_field="custodian_institution_id",
        )
        # (b) bound to this transaction
        if claims is None or claims.get("transaction_id") != corr["transaction_id"]:
            return refuse(ErrorCode.LOCK_ATTESTATION_INVALID)
        # (c) amount within the lock
        try:
            locked = Amount.from_wire(claims.get("amount"))
        except ValueError:
            return refuse(ErrorCode.LOCK_ATTESTATION_INVALID)
        if locked.currency != amount.currency or amount.minor > locked.minor:
            return refuse(ErrorCode.AMOUNT_MISMATCH)
        # (d) enough lock time left for confirm (spec §8.2 exec_safety_margin)
        remaining = parse_ts(claims["lock_expires_at"]) - self.clock.now()
        if remaining < timedelta(seconds=self.timing.exec_safety_margin_s):
            return refuse(ErrorCode.LOCK_TIME_INSUFFICIENT)
        # account checks
        if body["crediting_account"]["institution_id"] != self.institution_id:
            return refuse(ErrorCode.CREDIT_ACCOUNT_NOT_FOUND)
        account = self.ledger.get(account_id, conn)
        if account is None:
            return refuse(ErrorCode.CREDIT_ACCOUNT_NOT_FOUND)
        if account.currency != amount.currency:
            return refuse(ErrorCode.CREDIT_CURRENCY_MISMATCH)
        if account.status != "OPEN":
            return refuse(ErrorCode.CREDIT_ACCOUNT_UNAVAILABLE)

        now = self.clock.now()
        execution_reference = uuid7(now)
        executed_at = format_ts(now)
        ledger_entry = {"account": account_id, "direction": "CREDIT", "amount": amount.to_wire(),
                        "execution_reference": execution_reference}
        proof = self.attest(
            {
                "type": "EXECUTION",
                "transaction_id": corr["transaction_id"],
                "lock_reference": claims["lock_reference"],
                "execution_reference": execution_reference,
                "acceptor_institution_id": self.institution_id,
                "crediting_account": account_id,
                "amount": amount.to_wire(),
                "executed_at": executed_at,
                "proof_type": "LEDGER_ENTRY",
                "proof_data": sha3_hex(canonicalize(ledger_entry)),
            }
        )
        Ledger.adjust(conn, account_id, balance=amount.minor)
        self._insert(
            conn,
            envelope,
            ExecState.EXECUTED,
            effect={"account": account_id, "direction": "CREDIT", "amount": amount.to_wire()},
            custodian=claims["custodian_institution_id"],
            lock_reference=claims["lock_reference"],
            lock_expires_at=claims["lock_expires_at"],
            account_id=account_id,
            currency=amount.currency,
            amount_minor=amount.minor,
            execution_reference=execution_reference,
            execution_proof=dumps(proof),
            executed_at=executed_at,
        )
        return HandlerResult(
            MessageType.EXEC_ACK,
            {
                "execution_reference": execution_reference,
                "credited_amount": amount.to_wire(),
                "executed_at": executed_at,
                "execution_proof": proof,
            },
        )

    @staticmethod
    def _reject(code: ErrorCode) -> HandlerResult:
        return HandlerResult(MessageType.EXEC_REJ, rejection_body(code))

    # ------------------------------------------------------------------ #
    # COMP_REQ (CREDIT_REVERSAL)
    # ------------------------------------------------------------------ #

    def _on_comp_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        corr = envelope["correlation"]
        if body["compensation_type"] != "CREDIT_REVERSAL":
            raise ApexError(ErrorCode.INVALID_BODY, "acceptors only perform CREDIT_REVERSAL")
        record = self._get(conn, corr["transaction_id"])
        if record is None:
            self._insert(conn, envelope, ExecState.FENCED)
            return self._comp_ack("NOT_APPLICABLE", ExecState.FENCED)
        if record["idem_key"] != corr["idempotency_key"]:
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
        state = ExecState(record["state"])
        if state is ExecState.REVERSED:
            return self._comp_ack("COMPENSATED", state)
        if state is not ExecState.EXECUTED:
            return self._comp_ack("NOT_APPLICABLE", state)
        code = self._reverse(conn, record, envelope, note="CREDIT_REVERSAL requested")
        if code is not None:
            return self._comp_ack("FAILED", state, code)
        return self._comp_ack("COMPENSATED", ExecState.REVERSED)

    def _reverse(self, conn: sqlite3.Connection, record: dict[str, Any], trigger: dict[str, Any] | None,
                 note: str) -> ErrorCode | None:
        """Reverse a credit; returns an error code when it definitively cannot be done."""
        if record["settled"]:
            return ErrorCode.COMPENSATION_NOT_PERMITTED
        account = self.ledger.get(record["account_id"], conn)
        if account is None or account.status == "CLOSED":
            return ErrorCode.CREDIT_ACCOUNT_UNAVAILABLE
        if account.available_minor < record["amount_minor"]:
            return ErrorCode.COMPENSATION_FAILED
        Ledger.adjust(conn, record["account_id"], balance=-record["amount_minor"])
        self._set_state(
            conn, record, ExecState.REVERSED, trigger,
            effect={"account": record["account_id"], "direction": "DEBIT",
                    "amount": Amount(record["currency"], record["amount_minor"]).to_wire()},
            note=note,
        )
        return None

    def _comp_ack(self, result: str, state: ExecState, code: ErrorCode | None = None) -> HandlerResult:
        return HandlerResult(
            MessageType.COMP_ACK,
            {
                "result": result,
                "participant_state": state.value,
                "error_code": code.value if code else None,
                "compensated_at": format_ts(self.clock.now()),
            },
        )

    # ------------------------------------------------------------------ #
    # STATE_QRY
    # ------------------------------------------------------------------ #

    def _on_state_qry(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        txn = body["query_transaction_id"]
        sender = envelope["sender"]["institution_id"]
        record = self._get(conn, txn)
        fenced_now = False
        authorised = record is not None and (
            record["idem_key"] == body["query_idempotency_key"] or sender in self.trusted_drns
        )
        if record is None:
            if body["fence"]:
                stub = {"envelope_id": envelope["envelope_id"], "message_type": envelope["message_type"],
                        "sender": envelope["sender"],
                        "correlation": {"transaction_id": txn, "idempotency_key": body["query_idempotency_key"]}}
                record = self._insert(conn, stub, ExecState.FENCED)
                fenced_now = authorised = True
            state = ExecState.FENCED if fenced_now else ExecState.NO_RECORD
        elif not authorised:
            state = ExecState.NO_RECORD
        else:
            state = ExecState(record["state"])
        attestations = []
        if authorised and record is not None:
            if record.get("execution_proof"):
                attestations.append(loads(record["execution_proof"]))
            if record.get("commit_attestation"):
                attestations.append(loads(record["commit_attestation"]))
        return HandlerResult(
            MessageType.STATE_RSP,
            {
                "queried_transaction_id": txn,
                "participant_role": self.role.value,
                "participant_state": state.value,
                "fenced_now": fenced_now,
                "lock_expires_at": record.get("lock_expires_at") if authorised and record else None,
                "attestations": attestations,
                "state_attestation": self.state_attestation(txn, state.value),
            },
        )

    # ------------------------------------------------------------------ #
    # Acceptor-side confirm (spec §9.2 rule 2)
    # ------------------------------------------------------------------ #

    def sweep(self) -> list[tuple[str, str]]:
        """Confirm, or self-reverse, executions left unsettled for longer than ``phase_timeout``.

        Returns:
            ``(transaction_id, outcome)`` pairs, where ``outcome`` is
            ``SETTLED``, ``REVERSED``, ``REVERSAL_FAILED`` or ``UNREACHABLE``.
        """
        cutoff = format_ts(self.clock.now() - timedelta(seconds=self.timing.phase_timeout_s))
        rows = self.db.conn.execute(
            "SELECT * FROM executions WHERE state=? AND settled=0 AND executed_at<=?",
            (ExecState.EXECUTED.value, cutoff),
        ).fetchall()
        outcomes: list[tuple[str, str]] = []
        for row in rows:
            record = dict(row)
            outcomes.append((record["transaction_id"], self._settle_one(record)))
        return outcomes

    def _settle_one(self, record: dict[str, Any]) -> str:
        body = {
            "lock_reference": record["lock_reference"],
            "execution_proof": loads(record["execution_proof"]),
            "final_amount": Amount(record["currency"], record["amount_minor"]).to_wire(),
        }
        envelope = self.build(
            MessageType.CONFIRM_REQ, record["custodian"],
            correlation(record["transaction_id"], record["idem_key"]), body,
        )
        try:
            reply = self.send(envelope)
        except (DeliveryFailed, ProtocolRejected):
            return "UNREACHABLE"
        if reply.response_type is MessageType.COMMIT_RCPT:
            claims = verify_attestation(
                self.registry, reply.body["commit_attestation"], expected_type="COMMIT",
                expected_institution=record["custodian"],
            )
            if claims is None or claims["execution_reference"] != record["execution_reference"]:
                return "UNREACHABLE"
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE executions SET settled=1, commit_attestation=?, updated_at=? WHERE transaction_id=?",
                    (dumps(reply.body["commit_attestation"]), format_ts(self.clock.now()), record["transaction_id"]),
                )
            return "SETTLED"
        if reply.response_type is MessageType.CONFIRM_REJ and reply.body["error_code"] in (
            ErrorCode.LOCK_EXPIRED.value, ErrorCode.LOCK_FINALISED.value,
        ):
            with self.db.transaction() as conn:
                fresh = self._get(conn, record["transaction_id"])
                if fresh is None or fresh["state"] != ExecState.EXECUTED.value:
                    return "SETTLED" if fresh and fresh["settled"] else "REVERSED"
                code = self._reverse(conn, fresh, None, note="self-reversal: lock gone before confirm (spec §9.2)")
                if code is not None:
                    conn.execute("UPDATE executions SET error_code=? WHERE transaction_id=?",
                                 (code.value, record["transaction_id"]))
                    return "REVERSAL_FAILED"
            return "REVERSED"
        return "UNREACHABLE"

    def mark_settled(self, transaction_id: str, commit_attestation: dict[str, Any]) -> None:
        """Record that the matching lock is COMMITTED (e.g. learned from a relayed receipt)."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE executions SET settled=1, commit_attestation=? WHERE transaction_id=?",
                (dumps(commit_attestation), transaction_id),
            )

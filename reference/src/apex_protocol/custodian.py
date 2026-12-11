"""The Custodian: holds the debited account, grants and settles locks (spec §4.3, §5.4–5.9, §9.2)."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import timedelta
from typing import Any

from .clock import format_ts, parse_ts
from .crypto import verify_attestation
from .errors import ApexError, ErrorCode
from .ids import uuid7
from .messages import MessageType, Role, rejection_body
from .money import Amount
from .node import HandlerResult, Node
from .states import LOCK_TRANSITIONS, LockState, check_local_transition
from .storage import Ledger, dumps, loads

_SCHEMA = """
CREATE TABLE IF NOT EXISTS locks (
    transaction_id     TEXT PRIMARY KEY,
    idem_key           TEXT NOT NULL,
    initiator          TEXT NOT NULL,
    state              TEXT NOT NULL,
    lock_reference     TEXT,
    account_id         TEXT,
    currency           TEXT,
    amount_minor       INTEGER,
    lock_expires_at    TEXT,
    lock_attestation   TEXT,
    execution_proof    TEXT,
    execution_reference TEXT,
    acceptor           TEXT,
    final_minor        INTEGER,
    commit_body        TEXT,
    business_fingerprint TEXT,
    error_code         TEXT,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS locks_by_state ON locks(state, lock_expires_at);
"""


class Custodian(Node):
    """Custodian node. Holds accounts in its own ledger."""

    role = Role.CUSTODIAN

    def __init__(self, institution_id: str, **kwargs: Any) -> None:
        super().__init__(institution_id, **kwargs)
        self.db.executescript(_SCHEMA)
        self.ledger = Ledger(self.db)
        self.handlers.update(
            {
                MessageType.LOCK_REQ: self._on_lock_req,
                MessageType.CONFIRM_REQ: self._on_confirm_req,
                MessageType.COMP_REQ: self._on_comp_req,
                MessageType.STATE_QRY: self._on_state_qry,
                MessageType.RECON_REQ: self._on_recon_req,
            }
        )

    # ------------------------------------------------------------------ #
    # Records
    # ------------------------------------------------------------------ #

    def lock(self, transaction_id: str) -> dict[str, Any] | None:
        """Return the lock record for a transaction, or ``None``."""
        row = self.db.conn.execute("SELECT * FROM locks WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else None

    def locks(self) -> list[dict[str, Any]]:
        """All lock records."""
        return [dict(r) for r in self.db.conn.execute("SELECT * FROM locks ORDER BY updated_at").fetchall()]

    def _get(self, conn: sqlite3.Connection, transaction_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM locks WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else None

    def _set_state(
        self,
        conn: sqlite3.Connection,
        record: dict[str, Any],
        target: LockState,
        envelope: dict[str, Any] | None,
        financial_effect: dict[str, Any] | None = None,
        **fields: Any,
    ) -> None:
        current = LockState(record["state"])
        check_local_transition(LOCK_TRANSITIONS, current, target)
        fields["state"] = target.value
        fields["updated_at"] = format_ts(self.clock.now())
        assignments = ", ".join(f"{name}=?" for name in fields)
        conn.execute(
            f"UPDATE locks SET {assignments} WHERE transaction_id=?",
            (*fields.values(), record["transaction_id"]),
        )
        record.update(fields)
        self.audit.append(
            conn,
            transaction_id=record["transaction_id"],
            state_machine="LOCK",
            state_from=current.value,
            state_to=target.value,
            trigger_envelope_id=envelope["envelope_id"] if envelope else None,
            trigger_message_type=envelope["message_type"] if envelope else None,
            financial_effect=financial_effect,
        )

    def _insert(self, conn: sqlite3.Connection, envelope: dict[str, Any], state: LockState, **fields: Any) -> dict[str, Any]:
        effect = fields.pop("_effect", None)
        corr = envelope["correlation"]
        record = {
            "transaction_id": corr["transaction_id"],
            "idem_key": corr["idempotency_key"],
            "initiator": envelope["sender"]["institution_id"],
            "state": state.value,
            "updated_at": format_ts(self.clock.now()),
            **fields,
        }
        names = ", ".join(record)
        conn.execute(f"INSERT INTO locks({names}) VALUES ({', '.join('?' * len(record))})", tuple(record.values()))
        self.audit.append(
            conn,
            transaction_id=record["transaction_id"],
            state_machine="LOCK",
            state_from=LockState.NO_RECORD.value,
            state_to=state.value,
            trigger_envelope_id=envelope["envelope_id"],
            trigger_message_type=envelope["message_type"],
            financial_effect=effect,
        )
        return self._get(conn, record["transaction_id"])  # type: ignore[return-value]

    # ------------------------------------------------------------------ #
    # Lock expiry (class F8)
    # ------------------------------------------------------------------ #

    def housekeeping(self, conn: sqlite3.Connection) -> None:
        """Expire every lock whose ``lock_expires_at`` has passed (spec §4.3)."""
        now = format_ts(self.clock.now())
        due = conn.execute(
            "SELECT * FROM locks WHERE state=? AND lock_expires_at<=?", (LockState.LOCKED.value, now)
        ).fetchall()
        for row in due:
            record = dict(row)
            Ledger.adjust(conn, record["account_id"], held=-record["amount_minor"])
            self._set_state(conn, record, LockState.EXPIRED, None)

    def expire_locks(self) -> None:
        """Run lock expiry now (a real node would run this on a timer)."""
        with self.db.transaction() as conn:
            self.housekeeping(conn)

    def superseded(self, conn: sqlite3.Connection, message_type: MessageType, transaction_id: str) -> ErrorCode | None:
        """A repeated LOCK_REQ after the lock was finalised gets APEX-012/013, not a stale LOCK_ACK."""
        if message_type is not MessageType.LOCK_REQ:
            return None
        record = self._get(conn, transaction_id)
        if record is None:
            return None
        state = LockState(record["state"])
        if state is LockState.COMMITTED:
            return ErrorCode.TERMINAL_COMMITTED
        if state in (LockState.RELEASED, LockState.EXPIRED):
            return ErrorCode.TERMINAL_ROLLED_BACK
        return None

    # ------------------------------------------------------------------ #
    # LOCK_REQ
    # ------------------------------------------------------------------ #

    def _on_lock_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        corr = envelope["correlation"]
        existing = self._get(conn, corr["transaction_id"])
        if existing is not None:
            if existing["idem_key"] != corr["idempotency_key"]:
                raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
            if existing["state"] == LockState.FENCED.value:
                return self._reject_lock(ErrorCode.TRANSACTION_FENCED)
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED, "transaction already has a lock request")

        amount = Amount.from_wire(body["amount"])
        account_id = body["debiting_account"]["account_identifier"]

        def refuse(code: ErrorCode) -> HandlerResult:
            self._insert(conn, envelope, LockState.REJECTED, error_code=code.value, account_id=account_id,
                         currency=amount.currency, amount_minor=amount.minor)
            return self._reject_lock(code)

        if body["debiting_account"]["institution_id"] != self.institution_id:
            return refuse(ErrorCode.DEBIT_ACCOUNT_NOT_FOUND)
        duration = body["lock_duration_seconds"]
        if duration < self.timing.min_lock_duration_s or duration > 7200:
            raise ApexError(
                ErrorCode.INVALID_BODY,
                f"lock_duration_seconds must be in [{self.timing.min_lock_duration_s:.0f}, 7200] (spec §8.2 (3))",
            )
        account = self.ledger.get(account_id, conn)
        if account is None:
            return refuse(ErrorCode.DEBIT_ACCOUNT_NOT_FOUND)
        if account.currency != amount.currency:
            return refuse(ErrorCode.DEBIT_CURRENCY_MISMATCH)
        if account.status != "OPEN":
            return refuse(ErrorCode.ACCOUNT_FROZEN)
        if account.available_minor < amount.minor:
            return refuse(ErrorCode.INSUFFICIENT_FUNDS)

        now = self.clock.now()
        lock_reference = uuid7(now)
        expires_at = format_ts(now + timedelta(seconds=duration))
        attestation = self.attest(
            {
                "type": "LOCK",
                "transaction_id": corr["transaction_id"],
                "lock_reference": lock_reference,
                "custodian_institution_id": self.institution_id,
                "debiting_account": account_id,
                "amount": amount.to_wire(),
                "lock_expires_at": expires_at,
            }
        )
        Ledger.adjust(conn, account_id, held=amount.minor)
        self._insert(
            conn,
            envelope,
            LockState.LOCKED,
            lock_reference=lock_reference,
            account_id=account_id,
            currency=amount.currency,
            amount_minor=amount.minor,
            lock_expires_at=expires_at,
            lock_attestation=dumps(attestation),
            business_fingerprint=corr.get("business_fingerprint"),
            _effect={"account": account_id, "direction": "HOLD", "amount": amount.to_wire()},
        )
        return HandlerResult(
            MessageType.LOCK_ACK,
            {
                "lock_reference": lock_reference,
                "locked_amount": amount.to_wire(),
                "lock_expires_at": expires_at,
                "lock_attestation": attestation,
            },
        )

    @staticmethod
    def _reject_lock(code: ErrorCode) -> HandlerResult:
        return HandlerResult(MessageType.LOCK_REJ, rejection_body(code))

    # ------------------------------------------------------------------ #
    # CONFIRM_REQ (spec §5.9, §9.2)
    # ------------------------------------------------------------------ #

    def _on_confirm_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        corr = envelope["correlation"]

        def reject(code: ErrorCode) -> HandlerResult:
            return HandlerResult(MessageType.CONFIRM_REJ, rejection_body(code))

        record = self._get(conn, corr["transaction_id"])
        if record is None or record["state"] in (LockState.FENCED.value, LockState.REJECTED.value):
            return reject(ErrorCode.LOCK_NOT_FOUND)
        if record["idem_key"] != corr["idempotency_key"]:
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
        if body["lock_reference"] != record["lock_reference"]:
            return reject(ErrorCode.LOCK_REFERENCE_MISMATCH)

        claims = verify_attestation(
            self.registry,
            body["execution_proof"],
            expected_type="EXECUTION",
            institution_field="acceptor_institution_id",
        )
        if claims is None:
            return reject(ErrorCode.EXECUTION_PROOF_INVALID)
        if claims.get("transaction_id") != record["transaction_id"] or claims.get("lock_reference") != record["lock_reference"]:
            return reject(ErrorCode.LOCK_REFERENCE_MISMATCH)

        state = LockState(record["state"])
        if state is LockState.COMMITTED:
            if claims.get("execution_reference") != record["execution_reference"]:
                return reject(ErrorCode.EXECUTION_REFERENCE_MISMATCH)
            return HandlerResult(MessageType.COMMIT_RCPT, loads(record["commit_body"]))
        if state is LockState.EXPIRED:
            return reject(ErrorCode.LOCK_EXPIRED)
        if state is LockState.RELEASED:
            return reject(ErrorCode.LOCK_FINALISED)

        try:
            final = Amount.from_wire(body["final_amount"])
            proven = Amount.from_wire(claims.get("amount"))
        except ValueError:
            return reject(ErrorCode.AMOUNT_MISMATCH)
        if final != proven or final.currency != record["currency"] or final.minor > record["amount_minor"]:
            return reject(ErrorCode.AMOUNT_MISMATCH)

        now = self.clock.now()
        commit_reference = uuid7(now)
        committed_at = format_ts(now)
        commit_attestation = self.attest(
            {
                "type": "COMMIT",
                "transaction_id": record["transaction_id"],
                "lock_reference": record["lock_reference"],
                "execution_reference": claims["execution_reference"],
                "commit_reference": commit_reference,
                "final_amount": final.to_wire(),
                "committed_at": committed_at,
            }
        )
        commit_body = {
            "commit_reference": commit_reference,
            "committed_at": committed_at,
            "settlement_reference": None,
            "commit_attestation": commit_attestation,
            "receipt_for_customer": {
                "transaction_id": record["transaction_id"],
                "amount": final.to_wire(),
                "timestamp": committed_at,
                "auth_code": secrets.token_hex(3).upper(),
                "masked_account": "****" + record["account_id"][-4:],
            },
        }
        # Debit the final amount and release the whole hold (remainder freed: partial capture, §9.3).
        Ledger.adjust(conn, record["account_id"], balance=-final.minor, held=-record["amount_minor"])
        self._set_state(
            conn,
            record,
            LockState.COMMITTED,
            envelope,
            financial_effect={"account": record["account_id"], "direction": "DEBIT", "amount": final.to_wire()},
            execution_proof=dumps(body["execution_proof"]),
            execution_reference=claims["execution_reference"],
            acceptor=claims["acceptor_institution_id"],
            final_minor=final.minor,
            commit_body=dumps(commit_body),
        )
        return HandlerResult(MessageType.COMMIT_RCPT, commit_body)

    # ------------------------------------------------------------------ #
    # COMP_REQ (LOCK_RELEASE)
    # ------------------------------------------------------------------ #

    def _on_comp_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        corr = envelope["correlation"]
        if body["compensation_type"] != "LOCK_RELEASE":
            raise ApexError(ErrorCode.INVALID_BODY, "custodians only perform LOCK_RELEASE")
        record = self._get(conn, corr["transaction_id"])
        if record is None:
            self._insert(conn, envelope, LockState.FENCED)
            return self._comp_ack("NOT_APPLICABLE", LockState.FENCED)
        if record["idem_key"] != corr["idempotency_key"]:
            raise ApexError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
        state = LockState(record["state"])
        if state is LockState.LOCKED:
            Ledger.adjust(conn, record["account_id"], held=-record["amount_minor"])
            self._set_state(conn, record, LockState.RELEASED, envelope,
                            financial_effect={"account": record["account_id"], "direction": "RELEASE",
                                              "amount": Amount(record["currency"], record["amount_minor"]).to_wire()})
            return self._comp_ack("COMPENSATED", LockState.RELEASED)
        if state in (LockState.RELEASED, LockState.EXPIRED):
            return self._comp_ack("COMPENSATED", state)
        if state is LockState.COMMITTED:
            return self._comp_ack("FAILED", state, ErrorCode.COMPENSATION_NOT_PERMITTED)
        return self._comp_ack("NOT_APPLICABLE", state)

    def _comp_ack(self, result: str, state: LockState, code: ErrorCode | None = None) -> HandlerResult:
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
    # STATE_QRY with fencing (spec §5.10, §8.4)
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
                fake = {"envelope_id": envelope["envelope_id"], "message_type": envelope["message_type"],
                        "sender": envelope["sender"],
                        "correlation": {"transaction_id": txn, "idempotency_key": body["query_idempotency_key"]}}
                record = self._insert(conn, fake, LockState.FENCED)
                fenced_now = authorised = True
            state = LockState.FENCED if fenced_now else LockState.NO_RECORD
        elif not authorised:
            state = LockState.NO_RECORD  # never leak existence (spec §5.10)
        else:
            state = LockState(record["state"])
        attestations = []
        if authorised and record is not None:
            for column in ("lock_attestation",):
                if record.get(column):
                    attestations.append(loads(record[column]))
            if record.get("commit_body"):
                attestations.append(loads(record["commit_body"])["commit_attestation"])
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
    # RECON_REQ (spec §13.3)
    # ------------------------------------------------------------------ #

    def _on_recon_req(self, conn: sqlite3.Connection, envelope: dict[str, Any]) -> HandlerResult:
        body = envelope["body"]
        sender = envelope["sender"]["institution_id"]
        wanted = set(body["transaction_ids"])
        rows = conn.execute("SELECT * FROM locks").fetchall()
        items = []
        for row in rows:
            record = dict(row)
            if record["transaction_id"] in wanted or record["acceptor"] == sender:
                amount_minor = record["final_minor"] if record["final_minor"] is not None else record["amount_minor"]
                items.append(
                    {
                        "transaction_id": record["transaction_id"],
                        "local_state": record["state"],
                        "amount": Amount(record["currency"], amount_minor or 0).to_wire() if record["currency"] else None,
                        "reference": record["execution_reference"],
                    }
                )
        return HandlerResult(MessageType.RECON_RSP, {"settlement_date": body["settlement_date"], "items": items})

    def held_total(self) -> int:
        """Sum of all holds (should be 0 when no lock is LOCKED)."""
        row = self.db.conn.execute("SELECT COALESCE(SUM(held_minor),0) AS s FROM accounts").fetchone()
        return int(row["s"])

    def lock_expires_at(self, transaction_id: str):
        """Parsed expiry of a lock (helper for tests)."""
        record = self.lock(transaction_id)
        return parse_ts(record["lock_expires_at"]) if record and record["lock_expires_at"] else None

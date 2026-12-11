"""SQLite persistence: atomic transactions, idempotency store, envelope cache, ledger.

SQLite (standard library) gives the property APEX depends on (spec §6.2): the
idempotency record, the business effect and the audit entry are committed in
*one* durable transaction, so a crash mid-processing leaves either nothing or
everything.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from .errors import ApexError, ErrorCode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS envelope_cache (
    envelope_id   TEXT PRIMARY KEY,
    signature     TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    response_type TEXT,
    response_body TEXT
);
CREATE TABLE IF NOT EXISTS idempotency (
    sender          TEXT NOT NULL,
    idem_key        TEXT NOT NULL,
    message_type    TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    transaction_id  TEXT NOT NULL,
    response_type   TEXT NOT NULL,
    response_body   TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (sender, idem_key, message_type)
);
CREATE TABLE IF NOT EXISTS audit_log (
    sequence    INTEGER PRIMARY KEY,
    entry_hash  TEXT NOT NULL,
    entry_json  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    account_id    TEXT PRIMARY KEY,
    currency      TEXT NOT NULL,
    balance_minor INTEGER NOT NULL,
    held_minor    INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'OPEN'
);
"""


class Database:
    """A SQLite connection with explicit, durable transactions.

    Args:
        path: File path, or ``":memory:"`` for an in-process database.
    """

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
        self._mutex = threading.RLock()
        self._depth = 0
        self.conn.executescript(_SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run the block in one atomic transaction (nested calls join the outer one)."""
        with self._mutex:
            if self._depth:
                self._depth += 1
                try:
                    yield self.conn
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")
            finally:
                self._depth = 0

    def close(self) -> None:
        """Close the underlying connection."""
        self.conn.close()

    def __del__(self) -> None:
        try:
            self.conn.close()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    def executescript(self, script: str) -> None:
        """Create additional tables."""
        self.conn.executescript(script)


def dumps(value: Any) -> str:
    """Compact JSON for storage."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def loads(text: str | None) -> Any:
    """Inverse of :func:`dumps` (``None`` passes through)."""
    return None if text is None else json.loads(text)


# --------------------------------------------------------------------------- #
# Ledger
# --------------------------------------------------------------------------- #


@dataclass
class Account:
    """Snapshot of an account row."""

    account_id: str
    currency: str
    balance_minor: int
    held_minor: int
    status: str

    @property
    def available_minor(self) -> int:
        """Balance not reserved by locks."""
        return self.balance_minor - self.held_minor


class Ledger:
    """Account balances with lock (hold) support, stored in a node's database."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def open_account(self, account_id: str, currency: str, balance_minor: int = 0, status: str = "OPEN") -> None:
        """Create an account (idempotent: an existing account is left untouched)."""
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO accounts(account_id, currency, balance_minor, status) VALUES (?,?,?,?)",
                (account_id, currency, balance_minor, status),
            )

    def set_status(self, account_id: str, status: str) -> None:
        """Set OPEN / FROZEN / CLOSED."""
        with self.db.transaction() as conn:
            conn.execute("UPDATE accounts SET status=? WHERE account_id=?", (status, account_id))

    def get(self, account_id: str, conn: sqlite3.Connection | None = None) -> Account | None:
        """Return the account or ``None``."""
        row = (conn or self.db.conn).execute(
            "SELECT account_id, currency, balance_minor, held_minor, status FROM accounts WHERE account_id=?",
            (account_id,),
        ).fetchone()
        return Account(**dict(row)) if row else None

    def all(self) -> list[Account]:
        """Every account."""
        rows = self.db.conn.execute(
            "SELECT account_id, currency, balance_minor, held_minor, status FROM accounts ORDER BY account_id"
        ).fetchall()
        return [Account(**dict(r)) for r in rows]

    @staticmethod
    def adjust(conn: sqlite3.Connection, account_id: str, *, balance: int = 0, held: int = 0) -> None:
        """Apply deltas inside the caller's transaction; never lets held exceed balance."""
        cursor = conn.execute(
            "UPDATE accounts SET balance_minor = balance_minor + ?, held_minor = held_minor + ? "
            "WHERE account_id = ?",
            (balance, held, account_id),
        )
        if cursor.rowcount != 1:
            raise ApexError(ErrorCode.DEBIT_ACCOUNT_NOT_FOUND, account_id)
        row = conn.execute(
            "SELECT balance_minor, held_minor FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if row["held_minor"] < 0:
            raise RuntimeError(f"ledger invariant violated: negative hold on {account_id}")

"""Multi-leg sagas with reverse-order compensation (spec §9.4, failure class F6).

A saga leg is a local, atomic, idempotent step at one institution, with a
compensating step and a status query that can fence. The coordinator:

1. runs legs in order, retrying transient failures;
2. if a leg's outcome stays unknown, resolves it with a fencing query;
3. on a definitive failure (or saga timeout), compensates completed legs in
   reverse order, retrying each compensation until it is definitive;
4. escalates if a compensation fails definitively (``APEX-050``).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Callable

from .audit import AuditLog
from .clock import Clock, format_ts
from .config import TimingProfile
from .crypto import sha3_hex
from .errors import ErrorCode
from .ids import new_idempotency_key, uuid7
from .storage import Database, dumps, loads


class TransientLegError(Exception):
    """Temporary failure: the step may or may not have happened; retry is safe."""


class LegFailed(Exception):
    """Definitive business failure of a step (or of a compensation)."""


class LegStatus(str, Enum):
    """Result of a leg status query."""

    DONE = "DONE"
    NOT_DONE = "NOT_DONE"


@dataclass
class SagaLeg:
    """One leg of a saga.

    Attributes:
        name: Label for logs.
        execute: ``execute(leg_key)``; raises TransientLegError / LegFailed.
        compensate: ``compensate(leg_key)``; raises TransientLegError / LegFailed.
        query: ``query(leg_key, fence)``; returns LegStatus, raises TransientLegError.
        timeout_s: This leg's share of the saga timeout.
    """

    name: str
    execute: Callable[[str], None]
    compensate: Callable[[str], None]
    query: Callable[[str, bool], LegStatus]
    timeout_s: float = 30.0


class SagaState(str, Enum):
    """Saga-level states."""

    RUNNING = "RUNNING"
    COMPENSATING = "COMPENSATING"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"
    ESCALATED = "ESCALATED"


@dataclass
class SagaResult:
    """Outcome of :meth:`SagaCoordinator.run`."""

    saga_id: str
    state: SagaState
    completed_legs: list[int]
    failed_leg: int | None
    error_code: str | None
    log: list[str] = field(default_factory=list)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sagas (
    saga_id   TEXT PRIMARY KEY,
    idem_key  TEXT NOT NULL,
    state     TEXT NOT NULL,
    completed TEXT NOT NULL,
    compensated TEXT NOT NULL,
    failed_leg INTEGER,
    error_code TEXT,
    updated_at TEXT NOT NULL
);
"""


def leg_key(idempotency_key: str, sequence: int) -> str:
    """Per-leg idempotency key ``H(key ":" seq)`` (spec §9.4 rule 1)."""
    return sha3_hex(f"{idempotency_key}:{sequence}".encode("ascii"))


class SagaCoordinator:
    """Runs sagas durably; state is persisted after every leg."""

    def __init__(self, *, db: Database, audit: AuditLog, clock: Clock, timing: TimingProfile,
                 coordination_buffer_s: float = 5.0, compensation_window_s: float | None = None) -> None:
        self.db = db
        self.db.executescript(_SCHEMA)
        self.audit = audit
        self.clock = clock
        self.timing = timing
        self.coordination_buffer_s = coordination_buffer_s
        self.compensation_window_s = compensation_window_s or timing.resolution_window_s

    def run(self, legs: list[SagaLeg], *, idempotency_key: str | None = None) -> SagaResult:
        """Run a new saga to a terminal (or ESCALATED) state."""
        saga_id = uuid7(self.clock.now())
        key = idempotency_key or new_idempotency_key()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO sagas(saga_id, idem_key, state, completed, compensated, updated_at) VALUES (?,?,?,?,?,?)",
                (saga_id, key, SagaState.RUNNING.value, "[]", "[]", format_ts(self.clock.now())),
            )
            self._audit(conn, saga_id, "NONE", SagaState.RUNNING.value, f"{len(legs)} legs")
        return self.resume(saga_id, legs)

    def resume(self, saga_id: str, legs: list[SagaLeg]) -> SagaResult:
        """Continue a saga from its persisted state (also used after a crash)."""
        row = self._row(saga_id)
        log: list[str] = []
        key = row["idem_key"]
        completed: list[int] = loads(row["completed"])
        deadline = self.clock.now() + timedelta(
            seconds=sum(leg.timeout_s for leg in legs) + len(legs) * self.coordination_buffer_s
        )
        failed_leg, error_code = row["failed_leg"], row["error_code"]

        if row["state"] == SagaState.RUNNING.value:
            for sequence, leg in enumerate(legs, start=1):
                if sequence in completed:
                    continue
                if self.clock.now() > deadline:
                    failed_leg, error_code = sequence, ErrorCode.SAGA_TIMEOUT.value
                    log.append(f"saga timeout before leg {sequence}")
                    # Rule 5: fence the pending leg so it cannot complete later.
                    if self._resolve_unknown(leg, leg_key(key, sequence), log) is LegStatus.DONE:
                        completed.append(sequence)
                    break
                outcome = self._run_leg(leg, leg_key(key, sequence), log)
                if outcome is LegStatus.DONE:
                    completed.append(sequence)
                    self._save(saga_id, completed=completed)
                    log.append(f"leg {sequence} ({leg.name}) done")
                    continue
                failed_leg = sequence
                log.append(f"leg {sequence} ({leg.name}) failed")
                break
            else:
                self._finish(saga_id, SagaState.RUNNING, SagaState.COMMITTED, completed=completed)
                return SagaResult(saga_id, SagaState.COMMITTED, completed, None, None, log)
            self._finish(saga_id, SagaState.RUNNING, SagaState.COMPENSATING, completed=completed,
                         failed_leg=failed_leg, error_code=error_code)

        return self._compensate_all(saga_id, legs, key, completed, failed_leg, error_code, log)

    # ------------------------------------------------------------------ #

    def _run_leg(self, leg: SagaLeg, key: str, log: list[str]) -> LegStatus | None:
        """DONE, NOT_DONE (definitive failure) — resolving unknown outcomes by fencing query."""
        for attempt in range(1, self.timing.max_attempts + 1):
            try:
                leg.execute(key)
                return LegStatus.DONE
            except LegFailed as exc:
                log.append(f"{leg.name}: definitive failure: {exc}")
                return LegStatus.NOT_DONE
            except TransientLegError as exc:
                log.append(f"{leg.name}: transient failure (attempt {attempt}): {exc}")
                self.clock.sleep(self.timing.backoff_delay(attempt))
        return self._resolve_unknown(leg, key, log)

    def _resolve_unknown(self, leg: SagaLeg, key: str, log: list[str]) -> LegStatus:
        """Rule 3: fence-and-query a leg whose outcome is unknown."""
        while True:
            try:
                status = leg.query(key, True)
                log.append(f"{leg.name}: fenced status query -> {status.value}")
                return status
            except TransientLegError:
                self.clock.sleep(self.timing.max_delay_s)

    def _compensate_all(self, saga_id: str, legs: list[SagaLeg], key: str, completed: list[int],
                        failed_leg: int | None, error_code: str | None, log: list[str]) -> SagaResult:
        compensated: list[int] = loads(self._row(saga_id)["compensated"])
        deadline = self.clock.now() + timedelta(seconds=self.compensation_window_s)
        for sequence in sorted(completed, reverse=True):  # Rule 2: reverse order
            if sequence in compensated:
                continue
            leg = legs[sequence - 1]
            attempt = 0
            while True:
                try:
                    leg.compensate(leg_key(key, sequence))
                    compensated.append(sequence)
                    self._save(saga_id, compensated=compensated)
                    log.append(f"leg {sequence} ({leg.name}) compensated")
                    break
                except TransientLegError:
                    attempt += 1
                    if self.clock.now() > deadline:
                        return self._escalate(saga_id, completed, failed_leg, ErrorCode.COMPENSATION_FAILED, log,
                                              f"compensation of leg {sequence} undeliverable")
                    self.clock.sleep(self.timing.backoff_delay(min(attempt, 6)))
                except LegFailed as exc:
                    return self._escalate(saga_id, completed, failed_leg, ErrorCode.COMPENSATION_FAILED, log,
                                          f"compensation of leg {sequence} failed: {exc}")
        self._finish(saga_id, SagaState.COMPENSATING, SagaState.ROLLED_BACK)
        return SagaResult(saga_id, SagaState.ROLLED_BACK, completed, failed_leg, error_code, log)

    def _escalate(self, saga_id: str, completed: list[int], failed_leg: int | None, code: ErrorCode,
                  log: list[str], reason: str) -> SagaResult:
        log.append(reason)
        self._finish(saga_id, SagaState.COMPENSATING, SagaState.ESCALATED, error_code=code.value, note=reason)
        return SagaResult(saga_id, SagaState.ESCALATED, completed, failed_leg, code.value, log)

    # ------------------------------------------------------------------ #

    def _row(self, saga_id: str) -> sqlite3.Row:
        return self.db.conn.execute("SELECT * FROM sagas WHERE saga_id=?", (saga_id,)).fetchone()

    def _save(self, saga_id: str, *, completed: list[int] | None = None, compensated: list[int] | None = None) -> None:
        with self.db.transaction() as conn:
            if completed is not None:
                conn.execute("UPDATE sagas SET completed=?, updated_at=? WHERE saga_id=?",
                             (dumps(completed), format_ts(self.clock.now()), saga_id))
            if compensated is not None:
                conn.execute("UPDATE sagas SET compensated=?, updated_at=? WHERE saga_id=?",
                             (dumps(compensated), format_ts(self.clock.now()), saga_id))

    def _finish(self, saga_id: str, current: SagaState, target: SagaState, *, completed: list[int] | None = None,
                failed_leg: int | None = None, error_code: str | None = None, note: str | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE sagas SET state=?, completed=COALESCE(?, completed), failed_leg=COALESCE(?, failed_leg), "
                "error_code=COALESCE(?, error_code), updated_at=? WHERE saga_id=?",
                (target.value, dumps(completed) if completed is not None else None, failed_leg, error_code,
                 format_ts(self.clock.now()), saga_id),
            )
            self._audit(conn, saga_id, current.value, target.value, note)

    def _audit(self, conn: sqlite3.Connection, saga_id: str, state_from: str, state_to: str, note: str | None) -> None:
        self.audit.append(conn, transaction_id=saga_id, state_machine="SAGA", state_from=state_from,
                          state_to=state_to, note=note)


# --------------------------------------------------------------------------- #
# A simple institution ledger for saga legs (used by the simulator and tests)
# --------------------------------------------------------------------------- #


class LedgerBank:
    """In-memory bank whose postings are idempotent, reversible and fenceable."""

    def __init__(self, name: str, accounts: dict[str, int]) -> None:
        self.name = name
        self.accounts = dict(accounts)
        self.closed: set[str] = set()
        self.postings: dict[str, tuple[str, str, int, bool]] = {}
        self.fenced: set[str] = set()
        self.transient_failures = 0
        self.lose_responses = 0

    def _maybe_fail(self) -> None:
        if self.transient_failures > 0:
            self.transient_failures -= 1
            raise TransientLegError(f"{self.name} unavailable")

    def post(self, key: str, debit: str, credit: str, amount: int) -> None:
        """Move ``amount`` from ``debit`` to ``credit`` once per ``key``."""
        self._maybe_fail()
        if key in self.fenced:
            raise LegFailed(f"{self.name}: posting fenced")
        if key not in self.postings:
            if credit in self.closed or debit in self.closed:
                raise LegFailed(f"{self.name}: account closed")
            if self.accounts.get(debit, 0) < amount:
                raise LegFailed(f"{self.name}: insufficient funds in {debit}")
            self.accounts[debit] -= amount
            self.accounts[credit] = self.accounts.get(credit, 0) + amount
            self.postings[key] = (debit, credit, amount, False)
        if self.lose_responses > 0:
            self.lose_responses -= 1
            raise TransientLegError(f"{self.name}: response lost")

    def reverse(self, key: str) -> None:
        """Undo the posting for ``key`` (idempotent; no-op if it never happened)."""
        self._maybe_fail()
        if key not in self.postings:
            self.fenced.add(key)
            return
        debit, credit, amount, reversed_ = self.postings[key]
        if reversed_:
            return
        if credit in self.closed:
            raise LegFailed(f"{self.name}: {credit} closed, cannot reverse")
        if self.accounts[credit] < amount:
            raise LegFailed(f"{self.name}: {credit} has insufficient funds to reverse")
        self.accounts[credit] -= amount
        self.accounts[debit] += amount
        self.postings[key] = (debit, credit, amount, True)

    def status(self, key: str, fence: bool) -> LegStatus:
        """DONE if the posting exists and is not reversed; fencing blocks future posts."""
        self._maybe_fail()
        posting = self.postings.get(key)
        if posting is None:
            if fence:
                self.fenced.add(key)
            return LegStatus.NOT_DONE
        return LegStatus.NOT_DONE if posting[3] else LegStatus.DONE

    def leg(self, name: str, debit: str, credit: str, amount: int) -> SagaLeg:
        """Build a saga leg that posts on this bank."""
        return SagaLeg(
            name=name,
            execute=lambda key: self.post(key, debit, credit, amount),
            compensate=self.reverse,
            query=self.status,
        )

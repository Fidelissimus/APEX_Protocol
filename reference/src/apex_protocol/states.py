"""The three APEX state machines (spec §4)."""

from __future__ import annotations

from enum import Enum

from .errors import ApexError, ErrorCode


class TxState(str, Enum):
    """Transaction states run by the Initiator (spec §4.1)."""

    INITIATED = "INITIATED"
    LOCK_PENDING = "LOCK_PENDING"
    LOCKED = "LOCKED"
    EXECUTE_PENDING = "EXECUTE_PENDING"
    EXECUTED = "EXECUTED"
    CONFIRM_PENDING = "CONFIRM_PENDING"
    UNCERTAIN = "UNCERTAIN"
    COMPENSATING = "COMPENSATING"
    ESCALATED = "ESCALATED"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"

    @property
    def terminal(self) -> bool:
        """Whether no further transition is possible."""
        return self in (TxState.COMMITTED, TxState.ROLLED_BACK)


_T = TxState
TX_TRANSITIONS: dict[TxState, frozenset[TxState]] = {
    _T.INITIATED: frozenset({_T.LOCK_PENDING, _T.ROLLED_BACK}),
    _T.LOCK_PENDING: frozenset({_T.LOCKED, _T.ROLLED_BACK, _T.UNCERTAIN}),
    _T.LOCKED: frozenset({_T.EXECUTE_PENDING, _T.COMPENSATING}),
    _T.EXECUTE_PENDING: frozenset({_T.EXECUTED, _T.COMPENSATING, _T.UNCERTAIN}),
    _T.EXECUTED: frozenset({_T.CONFIRM_PENDING}),
    _T.CONFIRM_PENDING: frozenset({_T.COMMITTED, _T.COMPENSATING, _T.UNCERTAIN}),
    _T.UNCERTAIN: frozenset(
        {_T.LOCKED, _T.EXECUTED, _T.COMMITTED, _T.COMPENSATING, _T.ROLLED_BACK, _T.ESCALATED}
    ),
    _T.COMPENSATING: frozenset({_T.ROLLED_BACK, _T.ESCALATED}),
    _T.ESCALATED: frozenset({_T.COMMITTED, _T.ROLLED_BACK}),
    _T.COMMITTED: frozenset(),
    _T.ROLLED_BACK: frozenset(),
}

#: States in which a request may be in flight (used by crash recovery).
PENDING_STATES = frozenset({_T.LOCK_PENDING, _T.EXECUTE_PENDING, _T.CONFIRM_PENDING})


def check_transition(current: TxState, target: TxState) -> None:
    """Raise ``APEX-043`` unless ``current -> target`` is listed in spec §4.2."""
    if target not in TX_TRANSITIONS[current]:
        raise ApexError(ErrorCode.INVALID_STATE_TRANSITION, f"{current.value} -> {target.value}")


class LockState(str, Enum):
    """Custodian lock states (spec §4.3)."""

    NO_RECORD = "NO_RECORD"
    LOCKED = "LOCKED"
    REJECTED = "REJECTED"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    FENCED = "FENCED"


LOCK_TRANSITIONS: dict[LockState, frozenset[LockState]] = {
    LockState.NO_RECORD: frozenset({LockState.LOCKED, LockState.REJECTED, LockState.FENCED}),
    LockState.LOCKED: frozenset({LockState.COMMITTED, LockState.RELEASED, LockState.EXPIRED}),
    LockState.REJECTED: frozenset(),
    LockState.COMMITTED: frozenset(),
    LockState.RELEASED: frozenset(),
    LockState.EXPIRED: frozenset(),
    LockState.FENCED: frozenset(),
}


class ExecState(str, Enum):
    """Acceptor execution states (spec §4.4)."""

    NO_RECORD = "NO_RECORD"
    EXECUTED = "EXECUTED"
    REJECTED = "REJECTED"
    REVERSED = "REVERSED"
    FENCED = "FENCED"


EXEC_TRANSITIONS: dict[ExecState, frozenset[ExecState]] = {
    ExecState.NO_RECORD: frozenset({ExecState.EXECUTED, ExecState.REJECTED, ExecState.FENCED}),
    ExecState.EXECUTED: frozenset({ExecState.REVERSED}),
    ExecState.REJECTED: frozenset(),
    ExecState.REVERSED: frozenset(),
    ExecState.FENCED: frozenset(),
}


def check_local_transition(table: dict, current: Enum, target: Enum) -> None:
    """Validate a custodian/acceptor local transition."""
    if target not in table[current]:
        raise ApexError(ErrorCode.INVALID_STATE_TRANSITION, f"{current.value} -> {target.value}")

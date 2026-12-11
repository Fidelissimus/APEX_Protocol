"""Structural tests of the state machines (spec §4) — including Axiom I as a graph property."""

import unittest

from apex_protocol.errors import ApexError, ErrorCode
from apex_protocol.states import (
    EXEC_TRANSITIONS,
    LOCK_TRANSITIONS,
    TX_TRANSITIONS,
    TxState,
    check_transition,
)

SPEC_TRANSITIONS = {
    ("INITIATED", "LOCK_PENDING"), ("INITIATED", "ROLLED_BACK"),
    ("LOCK_PENDING", "LOCKED"), ("LOCK_PENDING", "ROLLED_BACK"), ("LOCK_PENDING", "UNCERTAIN"),
    ("LOCKED", "EXECUTE_PENDING"), ("LOCKED", "COMPENSATING"),
    ("EXECUTE_PENDING", "EXECUTED"), ("EXECUTE_PENDING", "COMPENSATING"), ("EXECUTE_PENDING", "UNCERTAIN"),
    ("EXECUTED", "CONFIRM_PENDING"),
    ("CONFIRM_PENDING", "COMMITTED"), ("CONFIRM_PENDING", "COMPENSATING"), ("CONFIRM_PENDING", "UNCERTAIN"),
    ("UNCERTAIN", "LOCKED"), ("UNCERTAIN", "EXECUTED"), ("UNCERTAIN", "COMMITTED"),
    ("UNCERTAIN", "COMPENSATING"), ("UNCERTAIN", "ROLLED_BACK"), ("UNCERTAIN", "ESCALATED"),
    ("COMPENSATING", "ROLLED_BACK"), ("COMPENSATING", "ESCALATED"),
    ("ESCALATED", "COMMITTED"), ("ESCALATED", "ROLLED_BACK"),
}


class TransactionStateMachineTests(unittest.TestCase):
    def test_table_matches_spec_4_2_exactly(self):
        implemented = {(a.value, b.value) for a, targets in TX_TRANSITIONS.items() for b in targets}
        self.assertEqual(implemented, SPEC_TRANSITIONS)

    def test_exactly_two_terminal_states_with_no_exits(self):
        terminal = {s for s in TxState if s.terminal}
        self.assertEqual(terminal, {TxState.COMMITTED, TxState.ROLLED_BACK})
        for state in terminal:
            self.assertEqual(TX_TRANSITIONS[state], frozenset())

    def test_axiom_one_every_state_can_reach_a_terminal_state(self):
        for start in TxState:
            seen, frontier = {start}, [start]
            while frontier:
                for nxt in TX_TRANSITIONS[frontier.pop()]:
                    if nxt not in seen:
                        seen.add(nxt)
                        frontier.append(nxt)
            self.assertTrue(seen & {TxState.COMMITTED, TxState.ROLLED_BACK}, start)

    def test_invalid_transition_raises_apex_043(self):
        with self.assertRaises(ApexError) as ctx:
            check_transition(TxState.COMMITTED, TxState.ROLLED_BACK)
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_STATE_TRANSITION)
        with self.assertRaises(ApexError):
            check_transition(TxState.LOCK_PENDING, TxState.EXECUTED)  # never credit before lock (Axiom V)


class LocalStateMachineTests(unittest.TestCase):
    def test_lock_and_execution_terminal_states(self):
        for table in (LOCK_TRANSITIONS, EXEC_TRANSITIONS):
            non_terminal = [s.value for s, t in table.items() if t]
            self.assertIn("NO_RECORD", non_terminal)
        self.assertEqual({s.value for s in LOCK_TRANSITIONS if LOCK_TRANSITIONS[s]}, {"NO_RECORD", "LOCKED"})
        self.assertEqual({s.value for s in EXEC_TRANSITIONS if EXEC_TRANSITIONS[s]}, {"NO_RECORD", "EXECUTED"})


if __name__ == "__main__":
    unittest.main()

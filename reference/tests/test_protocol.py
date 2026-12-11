"""End-to-end protocol tests: every failure class, crash recovery, sagas and chaos (L2/L3)."""

import unittest

from apex_protocol.audit import AuditLog
from apex_protocol.clock import SimClock
from apex_protocol.config import TimingProfile
from apex_protocol.crypto import SigningKey
from apex_protocol.custodian import Custodian
from apex_protocol.initiator import InitiatorCrash
from apex_protocol.saga import LedgerBank, SagaCoordinator, SagaState
from apex_protocol.simulation import SCENARIOS, World, run_chaos, run_scenario
from apex_protocol.states import TxState
from apex_protocol.storage import Database


class ScenarioTests(unittest.TestCase):
    def test_every_scenario_passes(self):
        for key in SCENARIOS:
            with self.subTest(scenario=key):
                report = run_scenario(key)
                failed = [name for name, ok in report.checks if not ok]
                self.assertEqual(failed, [], key)
                self.assertEqual(report.problems, [], key)


class CrashRecoveryTests(unittest.TestCase):
    """Crash the initiator after every state it can enter; restart must converge (spec §3.4)."""

    # Crashing right after LOCK_PENDING is persisted means LOCK_REQ never left: recovery fences
    # the custodian and the payment is safely ROLLED_BACK. Every later point recovers forward.
    POINTS = {"after:LOCK_PENDING": TxState.ROLLED_BACK, "after:LOCKED": TxState.COMMITTED,
              "after:EXECUTE_PENDING": TxState.COMMITTED, "after:EXECUTED": TxState.COMMITTED,
              "after:CONFIRM_PENDING": TxState.COMMITTED, "after:COMMITTED": TxState.COMMITTED}

    def test_crash_at_every_point_then_recover(self):
        for point, expected in self.POINTS.items():
            with self.subTest(point=point):
                world = World()
                world.initiator.crash_points.add(point)
                txn = world.initiator.submit(world.intent())
                with self.assertRaises(InitiatorCrash):
                    world.initiator.drive(txn)
                world.restart_initiator().recover()
                view = world.initiator.view(txn)
                self.assertEqual(view.state, expected, view.history)
                self.assertEqual(world.check_invariants(), [])


class AblationTests(unittest.TestCase):
    """Show that the invariant checker is not vacuous: removing fencing (spec §8.4) breaks F9."""

    def test_without_fencing_late_lock_strands_funds(self):
        original = Custodian._on_state_qry

        def no_fence(self, conn, envelope):
            envelope = {**envelope, "body": {**envelope["body"], "fence": False}}
            return original(self, conn, envelope)

        Custodian._on_state_qry = no_fence
        try:
            report = run_scenario("f9")
        finally:
            Custodian._on_state_qry = original
        self.assertFalse(report.passed)
        self.assertTrue(report.problems, "expected a stranded hold / inconsistent state")


class SagaTests(unittest.TestCase):
    def coordinator(self):
        clock = SimClock()
        db = Database()
        audit = AuditLog(db, "COORD", "n1", SigningKey.generate(), clock)
        return SagaCoordinator(db=db, audit=audit, clock=clock, timing=TimingProfile())

    def test_success(self):
        a = LedgerBank("A", {"x": 100, "y": 0})
        b = LedgerBank("B", {"p": 100, "q": 0})
        result = self.coordinator().run([a.leg("1", "x", "y", 40), b.leg("2", "p", "q", 40)])
        self.assertIs(result.state, SagaState.COMMITTED)
        self.assertEqual((a.accounts, b.accounts), ({"x": 60, "y": 40}, {"p": 60, "q": 40}))

    def test_lost_responses_resolved_by_fenced_query(self):
        a = LedgerBank("A", {"x": 100, "y": 0})
        a.lose_responses = 10  # every attempt applies-or-dedups but the reply is lost
        result = self.coordinator().run([a.leg("1", "x", "y", 40)])
        self.assertIs(result.state, SagaState.COMMITTED)
        self.assertEqual(a.accounts, {"x": 60, "y": 40})  # applied exactly once

    def test_compensation_failure_escalates(self):
        a = LedgerBank("A", {"x": 100, "y": 0})
        b = LedgerBank("B", {"p": 100, "q": 0})
        b.closed.add("q")  # leg 2 fails definitively
        a_leg = a.leg("1", "x", "y", 40)

        def execute_then_close(key):
            a.post(key, "x", "y", 40)
            a.closed.add("y")  # ...and leg 1's beneficiary closes before compensation

        a_leg.execute = execute_then_close
        result = self.coordinator().run([a_leg, b.leg("2", "p", "q", 40)])
        self.assertIs(result.state, SagaState.ESCALATED)
        self.assertEqual(result.error_code, "APEX-050")


class ChaosTests(unittest.TestCase):
    def test_random_faults_never_break_invariants(self):
        for seed in range(100, 106):
            with self.subTest(seed=seed):
                report = run_chaos(seed, payments=20)
                self.assertEqual(report.problems, [])
                self.assertEqual(set(report.outcomes) - {"COMMITTED", "ROLLED_BACK"}, set())


if __name__ == "__main__":
    unittest.main()

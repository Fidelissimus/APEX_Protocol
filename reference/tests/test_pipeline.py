"""Receive pipeline (spec §7.1) and idempotency (spec §6.3) conformance tests."""

import copy
import unittest

from apex_protocol.messages import MessageType, correlation
from apex_protocol.simulation import ISSUER, MERCHANT_BANK, World
from apex_protocol.storage import loads


def ack_code(reply):
    return reply["cdp_ack"]["body"]["error_code"]


class ReceivePipelineTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.view = self.world.initiator.pay(self.world.intent())
        self.tx = self.world.initiator._load(self.view.transaction_id)
        self.corr = correlation(self.view.transaction_id, self.tx["idem_key"])
        self.query = {"query_transaction_id": self.view.transaction_id,
                      "query_idempotency_key": self.tx["idem_key"], "reason": "AUDIT", "fence": False}

    def envelope(self, message_type=MessageType.STATE_QRY, body=None, recipient=ISSUER):
        return self.world.initiator.build(message_type, recipient, self.corr, body or self.query)

    def test_valid_query_is_persisted(self):
        reply = self.world.custodian.receive(self.envelope())
        self.assertEqual(reply["cdp_ack"]["body"]["acknowledgement_type"], "PERSISTED")
        self.assertEqual(reply["response"]["body"]["participant_state"], "COMMITTED")

    def test_step1_malformed_envelope(self):
        env = self.envelope()
        del env["correlation"]
        self.assertEqual(ack_code(self.world.custodian.receive(env)), "APEX-001")
        self.assertEqual(ack_code(self.world.custodian.receive({"nonsense": True})), "APEX-001")

    def test_step2_version(self):
        env = self.envelope()
        env["apex_version"] = "2.0.0"
        self.assertEqual(ack_code(self.world.custodian.receive(env)), "APEX-006")

    def test_step3_unknown_type(self):
        env = self.envelope()
        env["message_type"] = "TELEPORT_REQ"
        self.assertEqual(ack_code(self.world.custodian.receive(env)), "APEX-004")

    def test_step4_recipient(self):
        self.assertEqual(ack_code(self.world.acceptor.receive(self.envelope())), "APEX-005")

    def test_step5_expiry_and_step6_future(self):
        env = self.envelope()
        self.world.clock.advance(self.world.timing.envelope_lifetime_s + self.world.timing.clock_skew_s + 1)
        self.assertEqual(ack_code(self.world.custodian.receive(env)), "APEX-002")
        future = self.envelope()
        self.world.clock._now -= __import__("datetime").timedelta(seconds=30)
        self.assertEqual(ack_code(self.world.custodian.receive(future)), "APEX-007")

    def test_step7_signature_covers_whole_envelope(self):
        def flip_last_hex(text):
            return text[:-1] + ("0" if text[-1] != "0" else "1")

        mutations = {
            "body": lambda e: e["body"].update(fence=True),
            "correlation": lambda e: e["correlation"].update(transaction_id=flip_last_hex(e["correlation"]["transaction_id"])),
            "expires_at": lambda e: e.update(expires_at=e["expires_at"][:-2] + ("0Z" if e["expires_at"][-2] != "0" else "1Z")),
            "recipient": lambda e: e["recipient"].update(node_id="other-node"),
            "routing": lambda e: e["routing"].update(priority="URGENT"),
        }
        for name, mutate in mutations.items():
            env = self.envelope()
            mutate(env)
            self.assertEqual(ack_code(self.world.custodian.receive(env)), "APEX-003", name)

    def test_step8_retransmission_and_conflict(self):
        env = self.envelope()
        first = self.world.custodian.receive(env)
        second = self.world.custodian.receive(copy.deepcopy(env))
        self.assertEqual(first["cdp_ack"]["body"]["processing_result"], "SUCCESS")
        self.assertEqual(second["cdp_ack"]["body"]["processing_result"], "DUPLICATE_DETECTED")
        self.assertEqual(second["response"]["body"]["participant_state"], "COMMITTED")
        conflicting = copy.deepcopy(env)
        conflicting["security"]["signature"] = self.envelope()["security"]["signature"]
        self.assertIn(ack_code(self.world.custodian.receive(conflicting)), ("APEX-003", "APEX-008"))

    def test_step9_body_validation(self):
        bad = dict(self.query, reason="CURIOSITY")
        self.assertEqual(ack_code(self.world.custodian.receive(self.envelope(body=bad))), "APEX-009")


class IdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.world = World()

    def test_repeat_returns_cached_response(self):
        view = self.world.initiator.pay(self.world.intent())
        tx = self.world.initiator._load(view.transaction_id)
        confirm = loads(tx["requests"])["CONFIRM_REQ"]
        env = self.world.initiator.build(MessageType.CONFIRM_REQ, ISSUER,
                                         correlation(view.transaction_id, tx["idem_key"]), confirm)
        reply = self.world.custodian.receive(env)
        self.assertEqual(reply["cdp_ack"]["body"]["processing_result"], "DUPLICATE_DETECTED")
        self.assertEqual(reply["response"]["message_type"], "COMMIT_RCPT")
        self.assertEqual(reply["response"]["body"]["commit_reference"], loads(tx["commit_body"])["commit_reference"])

    def test_repeat_after_terminal_gets_superseded_code(self):
        view = self.world.initiator.pay(self.world.intent())
        tx = self.world.initiator._load(view.transaction_id)
        lock_req = loads(tx["requests"])["LOCK_REQ"]
        env = self.world.initiator.build(MessageType.LOCK_REQ, ISSUER,
                                         correlation(view.transaction_id, tx["idem_key"]), lock_req)
        reply = self.world.custodian.receive(env)
        self.assertEqual(reply["response"]["message_type"], "LOCK_REJ")
        self.assertEqual(reply["response"]["body"]["error_code"], "APEX-012")

    def test_key_reuse_for_another_transaction(self):
        view = self.world.initiator.pay(self.world.intent())
        tx = self.world.initiator._load(view.transaction_id)
        other = self.world.initiator.submit(self.world.intent(amount="1.00", purpose_reference="X"))
        body = loads(tx["requests"])["EXEC_REQ"]
        env = self.world.initiator.build(MessageType.EXEC_REQ, MERCHANT_BANK, correlation(other, tx["idem_key"]), body)
        self.assertEqual(ack_code(self.world.acceptor.receive(env)), "APEX-014")

    def test_stranger_cannot_read_or_fence(self):
        view = self.world.initiator.pay(self.world.intent())
        body = {"query_transaction_id": view.transaction_id, "query_idempotency_key": "ab" * 32,
                "reason": "AUDIT", "fence": True}
        env = self.world.initiator.build(MessageType.STATE_QRY, ISSUER, correlation(view.transaction_id, None), body)
        reply = self.world.custodian.receive(env)
        self.assertEqual(reply["response"]["body"]["participant_state"], "NO_RECORD")
        self.assertEqual(reply["response"]["body"]["attestations"], [])
        self.assertEqual(self.world.custodian.lock(view.transaction_id)["state"], "COMMITTED")


if __name__ == "__main__":
    unittest.main()

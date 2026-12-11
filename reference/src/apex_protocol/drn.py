"""Dispute Resolution Node: arbitrates ESCALATED transactions with signed rulings (spec §3.2, §8.3)."""

from __future__ import annotations

from typing import Any

from .clock import format_ts
from .crypto import attestation_hash, verify_attestation
from .errors import DeliveryFailed, ProtocolRejected
from .messages import MessageType, Role, correlation
from .node import Node, Reply


class ArbitrationPending(Exception):
    """A party needed for the ruling is still unreachable; try again later."""


class DisputeResolutionNode(Node):
    """A trusted third party that settles transactions automatic resolution could not."""

    role = Role.DRN

    def arbitrate(self, package: dict[str, Any]) -> dict[str, Any]:
        """Investigate, perform the required corrective action, and return a signed ``RULING``.

        Args:
            package: From :meth:`Initiator.escalation_package`.

        Raises:
            ArbitrationPending: if a needed participant is unreachable.
        """
        txn = package["transaction_id"]
        key = package["idempotency_key"]
        custodian, acceptor = package["custodian"], package["acceptor"]
        evidence: list[dict[str, Any]] = []

        c = self._query(custodian, txn, key)
        evidence.append(c["state_attestation"])
        c_state = c["participant_state"]

        if c_state == "COMMITTED":
            return self._ruling(txn, "COMMITTED", "custodian holds a valid commit", evidence + c["attestations"])
        if c_state in ("NO_RECORD", "FENCED", "REJECTED"):
            return self._ruling(txn, "ROLLED_BACK", f"no lock ({c_state}); custodian fenced", evidence)

        a = self._query(acceptor, txn, key)
        evidence.append(a["state_attestation"])
        a_state = a["participant_state"]
        proof = next((x for x in a["attestations"] if x.get("claims", {}).get("type") == "EXECUTION"), None)

        if c_state == "LOCKED":
            if a_state == "EXECUTED" and proof is not None:
                reply = self._send(MessageType.CONFIRM_REQ, custodian, txn, key, {
                    "lock_reference": proof["claims"]["lock_reference"],
                    "execution_proof": proof,
                    "final_amount": proof["claims"]["amount"],
                })
                if reply.response_type is MessageType.COMMIT_RCPT:
                    return self._ruling(txn, "COMMITTED", "DRN completed confirm with acceptor's proof",
                                        evidence + [proof, reply.body["commit_attestation"]])
                c_state = "EXPIRED"  # lock vanished between query and confirm; fall through to reversal
            else:
                reply = self._send(MessageType.COMP_REQ, custodian, txn, key, self._comp_body("LOCK_RELEASE", c))
                return self._ruling(txn, "ROLLED_BACK", f"no execution ({a_state}); DRN released lock", evidence)

        if c_state in ("RELEASED", "EXPIRED"):
            if a_state == "EXECUTED":
                reply = self._send(MessageType.COMP_REQ, acceptor, txn, key, self._comp_body("CREDIT_REVERSAL", c))
                if reply.body.get("result") == "FAILED":
                    return self._ruling(txn, "ROLLED_BACK",
                                        "payer not charged; credit unrecoverable - booked as acceptor loss", evidence)
                return self._ruling(txn, "ROLLED_BACK", "DRN reversed orphaned credit", evidence)
            return self._ruling(txn, "ROLLED_BACK", f"lock {c_state}, acceptor {a_state}", evidence)

        raise ArbitrationPending(f"unexpected custodian state {c_state}")

    def _comp_body(self, kind: str, custodian_rsp: dict[str, Any]) -> dict[str, Any]:
        lock = next((x for x in custodian_rsp["attestations"] if x.get("claims", {}).get("type") == "LOCK"), None)
        amount = lock["claims"]["amount"] if lock else {"value": "0.00", "currency": "USD"}
        return {
            "compensation_type": kind,
            "compensation_reason": "DRN_RULING",
            "lock_reference": lock["claims"]["lock_reference"] if lock else None,
            "execution_reference": None,
            "original_amount": amount,
            "saga_context": None,
        }

    def _query(self, recipient: str, txn: str, key: str) -> dict[str, Any]:
        reply = self._send(MessageType.STATE_QRY, recipient, txn, key, {
            "query_transaction_id": txn, "query_idempotency_key": key, "reason": "DISPUTE", "fence": True,
        })
        if reply.response_type is not MessageType.STATE_RSP:
            raise ArbitrationPending(f"{recipient} did not answer STATE_QRY")
        return reply.body

    def _send(self, message_type: MessageType, recipient: str, txn: str, key: str, body: dict[str, Any]) -> Reply:
        try:
            return self.send(self.build(message_type, recipient, correlation(txn, key), body))
        except (DeliveryFailed, ProtocolRejected) as exc:
            raise ArbitrationPending(f"{recipient}: {exc}") from exc

    def _ruling(self, txn: str, outcome: str, reason: str, evidence: list[dict[str, Any]]) -> dict[str, Any]:
        return self.attest({
            "type": "RULING",
            "transaction_id": txn,
            "drn_institution_id": self.institution_id,
            "outcome": outcome,
            "reason": reason,
            "ruled_at": format_ts(self.clock.now()),
            "evidence": [attestation_hash(e) for e in evidence if isinstance(e, dict)],
        })

    def verify_ruling(self, ruling: dict[str, Any]) -> dict[str, Any] | None:
        """Check a ruling's signature (any party may do this)."""
        return verify_attestation(self.registry, ruling, expected_type="RULING", institution_field="drn_institution_id")

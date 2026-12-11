"""End-of-day reconciliation between an acceptor and its custodians (spec §13.3)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from .acceptor import Acceptor
from .errors import DeliveryFailed, ErrorCode, ProtocolRejected
from .ids import uuid7
from .messages import MessageType, correlation
from .money import Amount


@dataclass(frozen=True)
class Discrepancy:
    """One reconciliation finding."""

    code: ErrorCode
    transaction_id: str
    detail: str


def reconcile(acceptor: Acceptor, settlement_date: str) -> list[Discrepancy]:
    """Exchange RECON_REQ/RSP with every custodian the acceptor dealt with and compare.

    Raises:
        DeliveryFailed: if a custodian cannot be reached.
    """
    local = {r["transaction_id"]: r for r in acceptor.executions() if r["custodian"]}
    by_custodian: dict[str, list[str]] = defaultdict(list)
    for txn, record in local.items():
        by_custodian[record["custodian"]].append(txn)

    findings: list[Discrepancy] = []
    for custodian, txns in sorted(by_custodian.items()):
        envelope = acceptor.build(
            MessageType.RECON_REQ,
            custodian,
            correlation(uuid7(acceptor.clock.now()), None),  # type: ignore[arg-type]
            {"settlement_date": settlement_date, "transaction_ids": sorted(txns)},
        )
        try:
            reply = acceptor.send(envelope)
        except ProtocolRejected as exc:
            raise DeliveryFailed(exc.code) from exc
        remote = {item["transaction_id"]: item for item in reply.body["items"]}

        for txn in txns:
            mine = local[txn]
            theirs = remote.get(txn)
            credited = mine["state"] == "EXECUTED"
            if theirs is None:
                if credited:
                    findings.append(Discrepancy(ErrorCode.MISSING_COUNTERPARTY_RECORD, txn,
                                                "credit executed but custodian has no lock"))
                continue
            if credited and theirs["local_state"] in ("RELEASED", "EXPIRED"):
                findings.append(Discrepancy(ErrorCode.MISSING_COUNTERPARTY_RECORD, txn,
                                            f"credit stands but lock {theirs['local_state']}"))
            if credited and theirs["local_state"] == "COMMITTED":
                mine_amount = Amount(mine["currency"], mine["amount_minor"])
                if Amount.from_wire(theirs["amount"]) != mine_amount:
                    findings.append(Discrepancy(ErrorCode.AMOUNT_DISCREPANCY, txn,
                                                f"debited {theirs['amount']['value']} vs credited {mine_amount.value_str()}"))
            if not credited and theirs["local_state"] == "COMMITTED":
                findings.append(Discrepancy(ErrorCode.MISSING_COUNTERPARTY_RECORD, txn,
                                            f"debit committed but credit is {mine['state']}"))
        for txn, item in remote.items():
            if txn not in local and item["local_state"] == "COMMITTED":
                findings.append(Discrepancy(ErrorCode.MISSING_COUNTERPARTY_RECORD, txn,
                                            "debit committed naming this acceptor, no credit record"))
    return findings

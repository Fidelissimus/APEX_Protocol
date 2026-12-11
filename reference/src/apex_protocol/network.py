"""Deterministic simulated network with fault injection.

Every fault class of spec §2 can be produced:

* ``DROP_REQUEST``  — F1/F2: the message never reaches the receiver.
* ``CRASH``         — F3: the receiver processes, then crashes before commit.
* ``DROP_RESPONSE`` — F4: processed and persisted, the reply is lost.
* ``DELAY``         — F9: delivered late, after the sender has given up.
* partitions        — F5: a participant is unreachable for a period.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any

from .clock import SimClock, format_ts
from .errors import SimulatedCrash
from .messages import MessageType, wire_roundtrip

if TYPE_CHECKING:  # pragma: no cover
    from .node import Node


class NoAck(Exception):
    """No reply arrived (from the sender's point of view: a CDP timeout)."""


class FaultAction(str, Enum):
    """Kinds of injected fault."""

    DROP_REQUEST = "DROP_REQUEST"
    DROP_RESPONSE = "DROP_RESPONSE"
    CRASH = "CRASH"
    DELAY = "DELAY"


@dataclass
class FaultRule:
    """Apply ``action`` to matching messages.

    Attributes:
        action: What to do.
        message_type: Only match this type (``None`` = any).
        recipient: Only match this recipient institution.
        sender: Only match this sender institution.
        skip: Let the first ``skip`` matching messages through untouched.
        times: Apply to this many matches after skipping (``-1`` = forever).
        delay_s: For ``DELAY``, how late the message arrives.
    """

    action: FaultAction
    message_type: MessageType | None = None
    recipient: str | None = None
    sender: str | None = None
    skip: int = 0
    times: int = 1
    delay_s: float = 0.0
    seen: int = field(default=0, init=False)
    applied: int = field(default=0, init=False)

    def matches(self, envelope: dict[str, Any]) -> bool:
        """Whether this rule fires for ``envelope`` (updates counters)."""
        if self.message_type is not None and envelope["message_type"] != self.message_type.value:
            return False
        if self.recipient is not None and envelope["recipient"]["institution_id"] != self.recipient:
            return False
        if self.sender is not None and envelope["sender"]["institution_id"] != self.sender:
            return False
        self.seen += 1
        if self.seen <= self.skip:
            return False
        if self.times >= 0 and self.applied >= self.times:
            return False
        self.applied += 1
        return True


class SimNetwork:
    """Routes envelopes between registered nodes, applying faults and partitions."""

    def __init__(self, clock: SimClock, latency_s: float = 0.01) -> None:
        self.clock = clock
        self.latency_s = latency_s
        self.nodes: dict[str, Node] = {}
        self.faults: list[FaultRule] = []
        self.partitions: dict[str, datetime] = {}
        self.delayed: list[tuple[datetime, dict[str, Any]]] = []
        self.events: list[str] = []
        clock.on_advance(self._pump)

    def register(self, node: "Node") -> "Node":
        """Attach ``node`` so it can send and receive."""
        self.nodes[node.institution_id] = node
        node.network = self
        return node

    def add_fault(self, rule: FaultRule) -> FaultRule:
        """Install a fault rule."""
        self.faults.append(rule)
        return rule

    def clear_faults(self) -> None:
        """Remove all fault rules."""
        self.faults.clear()

    def partition(self, institution_id: str, seconds: float) -> None:
        """Make ``institution_id`` unreachable for ``seconds`` of simulated time."""
        self.partitions[institution_id] = self.clock.now() + timedelta(seconds=seconds)
        self._log(f"PARTITION {institution_id} for {seconds:.0f}s")

    def heal(self, institution_id: str) -> None:
        """End a partition immediately."""
        self.partitions.pop(institution_id, None)

    def is_partitioned(self, institution_id: str) -> bool:
        """Whether ``institution_id`` is currently unreachable."""
        until = self.partitions.get(institution_id)
        return until is not None and self.clock.now() < until

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Deliver one envelope and return the raw reply, or raise :class:`NoAck`."""
        envelope = wire_roundtrip(envelope)
        sender = envelope["sender"]["institution_id"]
        recipient = envelope["recipient"]["institution_id"]
        label = f"{sender} -> {recipient} {envelope['message_type']}"
        self.clock.advance(self.latency_s)
        if self.is_partitioned(recipient) or self.is_partitioned(sender):
            self._log(f"{label}  [UNREACHABLE]")
            raise NoAck
        node = self.nodes.get(recipient)
        if node is None:
            self._log(f"{label}  [NO SUCH NODE]")
            raise NoAck
        for rule in self.faults:
            if not rule.matches(envelope):
                continue
            if rule.action is FaultAction.DROP_REQUEST:
                self._log(f"{label}  [REQUEST LOST]")
                raise NoAck
            if rule.action is FaultAction.DELAY:
                self.delayed.append((self.clock.now() + timedelta(seconds=rule.delay_s), envelope))
                self._log(f"{label}  [DELAYED {rule.delay_s:.0f}s]")
                raise NoAck
            if rule.action is FaultAction.CRASH:
                node.crash_during_next_message()
                try:
                    node.receive(envelope)
                except SimulatedCrash:
                    self._log(f"{label}  [RECEIVER CRASHED BEFORE COMMIT]")
                    raise NoAck from None
            if rule.action is FaultAction.DROP_RESPONSE:
                reply = node.receive(envelope)
                self._log(f"{label}  [PROCESSED, RESPONSE LOST: {reply['response']['message_type']}]")
                raise NoAck
        reply = wire_roundtrip(node.receive(envelope))
        self.clock.advance(self.latency_s)
        response = reply.get("response") or {}
        outcome = response.get("message_type", "-")
        if reply["cdp_ack"]["body"]["processing_result"] == "DUPLICATE_DETECTED":
            outcome += " (duplicate: cached)"
        self._log(f"{label}  -> {outcome}")
        return reply

    def _pump(self, now: datetime) -> None:
        due = [item for item in self.delayed if item[0] <= now]
        if not due:
            return
        self.delayed = [item for item in self.delayed if item[0] > now]
        for _, envelope in due:
            recipient = envelope["recipient"]["institution_id"]
            node = self.nodes.get(recipient)
            label = f"{envelope['sender']['institution_id']} -> {recipient} {envelope['message_type']}"
            if node is None or self.is_partitioned(recipient):
                continue
            reply = node.receive(envelope)
            response = reply.get("response") or {}
            detail = response.get("message_type", "-")
            if detail in ("APEX_ERROR", "LOCK_REJ", "EXEC_REJ"):
                detail += f" {response['body'].get('error_code')}"
            self._log(f"{label}  [LATE ARRIVAL] -> {detail}")

    def _log(self, text: str) -> None:
        self.events.append(f"{format_ts(self.clock.now())[11:23]}  {text}")

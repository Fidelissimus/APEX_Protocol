"""A complete simulated APEX world, scenario library and chaos runner.

Every scenario reproduces one failure class from spec §2 and then checks the
global invariants that APEX promises:

* **Definite resolution** — every transaction ends COMMITTED or ROLLED_BACK.
* **Atomicity** — for each transaction, amount debited == amount credited,
  and both equal the payment amount if COMMITTED, zero if ROLLED_BACK.
* **Conservation** — total money across all institutions never changes.
* **No stranded holds** — no funds remain locked once everything is final.
* **Tamper-evidence** — every node's audit chain verifies.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable

from .acceptor import Acceptor
from .audit import Witness, verify_chain
from .clock import SimClock, format_ts
from .config import TimingProfile
from .crypto import KeyRegistry, SigningKey
from .custodian import Custodian
from .drn import ArbitrationPending, DisputeResolutionNode
from .errors import ErrorCode
from .initiator import Initiator, InitiatorCrash, PaymentIntent, TransactionView
from .messages import MessageType
from .money import Amount
from .network import FaultAction, FaultRule, SimNetwork
from .recon import reconcile
from .saga import LedgerBank, SagaCoordinator
from .states import TxState
from .storage import Database, loads

ACQUIRER = "ACQRUS33"
ISSUER = "ISSRUS44"
MERCHANT_BANK = "MERCGB22"
DRN_ID = "DRNXCH01"
WITNESS_ID = "WITNESS1"
PAYER = "US64SVBKUS6S3300958879"
MERCHANT = "GB33BUKB20201555555555"


class World:
    """Initiator (acquirer), custodian (issuer), acceptor (merchant bank), DRN and witness."""

    def __init__(self, *, seed: int = 7, timing: TimingProfile | None = None,
                 payer_balance: str = "5000.00", currency: str = "USD") -> None:
        self.timing = (timing or TimingProfile()).validate()
        self.clock = SimClock()
        self.registry = KeyRegistry()
        self.network = SimNetwork(self.clock, latency_s=self.timing.network_latency_s)
        self.currency = currency
        self.keys = {name: SigningKey.generate() for name in (ACQUIRER, ISSUER, MERCHANT_BANK, DRN_ID, WITNESS_ID)}
        for name, key in self.keys.items():
            self.registry.register(name, key)
        drns = frozenset({DRN_ID})
        common = dict(registry=self.registry, clock=self.clock, timing=self.timing, trusted_drns=drns)
        self.custodian = Custodian(ISSUER, key=self.keys[ISSUER], seed=seed + 1, **common)
        self.acceptor = Acceptor(MERCHANT_BANK, key=self.keys[MERCHANT_BANK], seed=seed + 2, **common)
        self._initiator_db = Database()
        self.initiator = self._make_initiator(seed)
        self.drn = DisputeResolutionNode(DRN_ID, key=self.keys[DRN_ID], seed=seed + 3, **common)
        self.witness = Witness(WITNESS_ID, self.keys[WITNESS_ID], self.registry)
        for node in (self.custodian, self.acceptor, self.initiator, self.drn):
            self.network.register(node)
        self.custodian.ledger.open_account(PAYER, currency, Amount.parse(payer_balance, currency).minor)
        self.acceptor.ledger.open_account(MERCHANT, currency, 0)
        self.initial_total = self.total_money()
        self.write_offs: set[str] = set()
        self._seed = seed

    def _make_initiator(self, seed: int) -> Initiator:
        return Initiator(ACQUIRER, key=self.keys[ACQUIRER], registry=self.registry, clock=self.clock,
                         timing=self.timing, db=self._initiator_db, trusted_drns=frozenset({DRN_ID}), seed=seed)

    def restart_initiator(self) -> Initiator:
        """Emulate a process restart: a new Initiator object over the same durable database."""
        self._seed += 100
        self.initiator = self._make_initiator(self._seed)
        self.network.register(self.initiator)
        return self.initiator

    def intent(self, amount: str = "150.00", **overrides) -> PaymentIntent:
        """A card-present purchase from PAYER to MERCHANT."""
        fields = dict(
            debiting_account=PAYER, custodian=ISSUER, crediting_account=MERCHANT, acceptor=MERCHANT_BANK,
            amount=Amount.parse(amount, self.currency), purpose_reference="ORDER-7781",
            terminal_id="T-0042", merchant_name="Acme Electronics",
        )
        fields.update(overrides)
        return PaymentIntent(**fields)

    # ------------------------------------------------------------------ #
    # Observation
    # ------------------------------------------------------------------ #

    def total_money(self) -> int:
        """Sum of all balances at all institutions (minor units)."""
        return sum(a.balance_minor for a in self.custodian.ledger.all()) + \
            sum(a.balance_minor for a in self.acceptor.ledger.all())

    def balances(self) -> dict[str, str]:
        """Human-readable balances."""
        out = {}
        for ledger in (self.custodian.ledger, self.acceptor.ledger):
            for account in ledger.all():
                out[account.account_id] = (
                    f"{Amount(account.currency, account.balance_minor)}"
                    + (f" (held {Amount(account.currency, account.held_minor)})" if account.held_minor else "")
                )
        return out

    def settle_everything(self) -> None:
        """Let the world converge: recover, sweep, expire locks and arbitrate escalations."""
        for _ in range(4):
            self.network.partitions.clear()
            self.network.clear_faults()
            try:
                self.initiator.recover()
            except InitiatorCrash:
                self.restart_initiator()
                continue
            self.clock.advance(self.timing.phase_timeout_s + 1)
            self.acceptor.sweep()
            for view in self.initiator.transactions():
                if view.state is TxState.ESCALATED:
                    try:
                        ruling = self.drn.arbitrate(self.initiator.escalation_package(view.transaction_id))
                    except ArbitrationPending:
                        continue
                    if "unrecoverable" in ruling["claims"]["reason"]:
                        self.write_offs.add(view.transaction_id)
                    self.initiator.apply_ruling(ruling)
        self.clock.advance(self.timing.lock_duration_s + 1)
        self.custodian.expire_locks()
        self.acceptor.sweep()

    def check_invariants(self) -> list[str]:
        """Return a list of violated invariants (empty = all good)."""
        problems: list[str] = []
        for view in self.initiator.transactions():
            txn = view.transaction_id
            if not view.terminal:
                problems.append(f"{txn}: not terminal ({view.state.value})")
                continue
            lock = self.custodian.lock(txn)
            execution = self.acceptor.execution(txn)
            debited = lock["final_minor"] if lock and lock["state"] == "COMMITTED" else 0
            credited = execution["amount_minor"] if execution and execution["state"] == "EXECUTED" else 0
            expected = view.amount.minor if view.state is TxState.COMMITTED else 0
            if lock is not None and lock["state"] == "LOCKED":
                problems.append(f"{txn}: {view.state.value} but funds still held by a live lock")
            if txn in self.write_offs:
                continue
            if debited != expected or credited != expected:
                problems.append(
                    f"{txn}: {view.state.value} but debited={debited} credited={credited} expected={expected}"
                )
        locked = [l for l in self.custodian.locks() if l["state"] == "LOCKED"]
        held = self.custodian.held_total()
        if held != sum(l["amount_minor"] for l in locked):
            problems.append(f"held total {held} does not match live locks")
        if not self.write_offs and self.total_money() != self.initial_total:
            problems.append(f"money not conserved: {self.initial_total} -> {self.total_money()}")
        for node in (self.custodian, self.acceptor, self.initiator, self.drn):
            result = verify_chain(node.audit.entries(), self.registry, node.institution_id)
            problems.extend(f"{node.institution_id} audit: {p}" for p in result.problems)
        return problems


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


@dataclass
class ScenarioReport:
    """Result of one scenario run."""

    key: str
    title: str
    failure_class: str
    story: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    views: list[TransactionView] = field(default_factory=list)
    balances: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    checks: list[tuple[str, bool]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """All invariants hold and all scenario-specific checks passed."""
        return not self.problems and all(ok for _, ok in self.checks)


def _finish(world: World, report: ScenarioReport, *views: TransactionView) -> ScenarioReport:
    report.views = [world.initiator.view(v.transaction_id) for v in views]
    report.events = list(world.network.events)
    report.balances = world.balances()
    report.problems = world.check_invariants()
    return report


def scenario_happy_path(world: World) -> ScenarioReport:
    r = ScenarioReport("happy", "Normal purchase", "-")
    view = world.initiator.pay(world.intent())
    r.checks.append(("COMMITTED", view.state is TxState.COMMITTED))
    r.checks.append(("receipt printed from COMMIT_RCPT", view.receipt is not None))
    return _finish(world, r, view)


def scenario_request_lost(world: World) -> ScenarioReport:
    r = ScenarioReport("f2", "LOCK_REQ lost in transit; CDP retransmits the identical envelope", "F1/F2")
    world.network.add_fault(FaultRule(FaultAction.DROP_REQUEST, MessageType.LOCK_REQ))
    view = world.initiator.pay(world.intent())
    r.checks.append(("COMMITTED after retransmission", view.state is TxState.COMMITTED))
    return _finish(world, r, view)


def scenario_receiver_crash(world: World) -> ScenarioReport:
    r = ScenarioReport("f3", "Acceptor crashes mid-processing EXEC_REQ; atomic commit turns F3 into F2", "F3")
    world.network.add_fault(FaultRule(FaultAction.CRASH, MessageType.EXEC_REQ))
    view = world.initiator.pay(world.intent())
    credits = [e for e in world.acceptor.audit.entries() if e["state_to"] == "EXECUTED"]
    r.checks.append(("COMMITTED", view.state is TxState.COMMITTED))
    r.checks.append(("exactly one credit applied", len(credits) == 1))
    return _finish(world, r, view)


def scenario_response_lost(world: World) -> ScenarioReport:
    r = ScenarioReport(
        "f4",
        "COMMIT_RCPT lost: the classic 'bank debited, POS says declined'. Retransmission returns the cached receipt",
        "F4",
    )
    world.network.add_fault(FaultRule(FaultAction.DROP_RESPONSE, MessageType.CONFIRM_REQ))
    view = world.initiator.pay(world.intent())
    debits = [e for e in world.custodian.audit.entries() if e["state_to"] == "COMMITTED"]
    r.checks.append(("COMMITTED (never shown as declined)", view.state is TxState.COMMITTED))
    r.checks.append(("customer debited exactly once", len(debits) == 1))
    return _finish(world, r, view)


def scenario_exec_response_lost(world: World) -> ScenarioReport:
    r = ScenarioReport("f5a", "Every EXEC_ACK lost; resolution recovers the signed execution proof via STATE_QRY",
                       "F4/F5")
    world.network.add_fault(FaultRule(FaultAction.DROP_RESPONSE, MessageType.EXEC_REQ, times=-1))
    view = world.initiator.pay(world.intent())
    r.checks.append(("COMMITTED", view.state is TxState.COMMITTED))
    return _finish(world, r, view)


def scenario_partition(world: World) -> ScenarioReport:
    r = ScenarioReport("f5b", "Acceptor unreachable for 60s; UNCERTAIN, then forward recovery re-sends EXEC_REQ",
                       "F5")
    world.network.partition(MERCHANT_BANK, 60)
    view = world.initiator.pay(world.intent())
    r.checks.append(("COMMITTED after partition heals", view.state is TxState.COMMITTED))
    r.checks.append(("passed through UNCERTAIN", any("UNCERTAIN" in h for h in view.history)))
    return _finish(world, r, view)


def scenario_double_tap(world: World) -> ScenarioReport:
    r = ScenarioReport("f7", "Customer taps twice; business fingerprint stops the second debit", "F7")
    first = world.initiator.pay(world.intent())
    second = world.initiator.pay(world.intent())
    world.clock.advance(1)
    third = world.initiator.pay(world.intent(duplicate_override="CUSTOMER_CONFIRMED_REPEAT"))
    r.checks.append(("first COMMITTED", first.state is TxState.COMMITTED))
    r.checks.append(("second refused APEX-011", second.outcome_code == ErrorCode.DUPLICATE_BUSINESS_TRANSACTION.value))
    r.checks.append(("explicit override allowed", third.state is TxState.COMMITTED))
    return _finish(world, r, first, second, third)


def scenario_late_arrival(world: World) -> ScenarioReport:
    r = ScenarioReport("f9", "LOCK_REQ delayed 40s; initiator fences custodian and rolls back; late copy refused",
                       "F9")
    world.network.add_fault(FaultRule(FaultAction.DELAY, MessageType.LOCK_REQ, delay_s=40))
    # The DELAY rule consumes the first copy; every retransmission is lost.
    world.network.add_fault(FaultRule(FaultAction.DROP_REQUEST, MessageType.LOCK_REQ, times=-1))
    view = world.initiator.pay(world.intent())
    world.clock.advance(30)  # the delayed original now arrives
    record = world.custodian.lock(view.transaction_id)
    r.checks.append(("ROLLED_BACK", view.state is TxState.ROLLED_BACK))
    r.checks.append(("custodian record is FENCED, no hold", record is not None and record["state"] == "FENCED"
                     and world.custodian.held_total() == 0))
    r.checks.append(("late arrival refused APEX-072", any("LATE ARRIVAL" in e and "APEX-072" in e
                                                         for e in world.network.events)))
    return _finish(world, r, view)


def scenario_initiator_crash(world: World) -> ScenarioReport:
    r = ScenarioReport("f10", "Initiator dies after EXECUTED; acceptor-side confirm settles; restart is idempotent",
                       "F10")
    world.initiator.crash_points.add("after:EXECUTED")
    txn = world.initiator.submit(world.intent())
    try:
        world.initiator.drive(txn)
    except InitiatorCrash:
        r.story.append("initiator crashed holding the execution proof")
    world.clock.advance(world.timing.phase_timeout_s + 1)
    swept = world.acceptor.sweep()
    r.story.append(f"acceptor sweep: {swept}")
    initiator = world.restart_initiator()
    view = initiator.recover()[0]
    r.checks.append(("acceptor settled it", swept and swept[0][1] == "SETTLED"))
    r.checks.append(("restarted initiator reaches COMMITTED", view.state is TxState.COMMITTED))
    return _finish(world, r, view)


def scenario_lock_expiry(world: World) -> ScenarioReport:
    r = ScenarioReport("f8", "Initiator down past lock expiry; confirm rejected; credit reversed", "F8")
    world.initiator.crash_points.add("after:EXECUTED")
    txn = world.initiator.submit(world.intent())
    try:
        world.initiator.drive(txn)
    except InitiatorCrash:
        r.story.append("initiator crashed; nobody confirms (acceptor sweep disabled)")
    world.clock.advance(world.timing.lock_duration_s + 1)
    world.custodian.expire_locks()
    view = world.restart_initiator().recover()[0]
    r.checks.append(("ROLLED_BACK", view.state is TxState.ROLLED_BACK))
    r.checks.append(("credit reversed", world.acceptor.execution(txn)["state"] == "REVERSED"))
    return _finish(world, r, view)


def scenario_insufficient_funds(world: World) -> ScenarioReport:
    r = ScenarioReport("nsf", "Insufficient funds; LOCK_REJ; balances not disclosed", "-")
    view = world.initiator.pay(world.intent(amount="999999.00"))
    r.checks.append(("ROLLED_BACK with APEX-020", view.outcome_code == ErrorCode.INSUFFICIENT_FUNDS.value))
    return _finish(world, r, view)


def scenario_exec_rejected(world: World) -> ScenarioReport:
    r = ScenarioReport("exec-rej", "Unknown beneficiary; EXEC_REJ; lock released by compensation", "-")
    view = world.initiator.pay(world.intent(crediting_account="GB00NOPE00000000000000"))
    r.checks.append(("ROLLED_BACK via LOCK_RELEASE", view.state is TxState.ROLLED_BACK
                     and view.compensation == "LOCK_RELEASE"))
    r.checks.append(("hold released", world.custodian.held_total() == 0))
    return _finish(world, r, view)


def scenario_escalation(world: World) -> ScenarioReport:
    r = ScenarioReport("drn", "Custodian unreachable beyond the resolution window; ESCALATED; DRN rules", "F5")
    world.initiator.crash_points.add("after:EXECUTED")
    txn = world.initiator.submit(world.intent())
    try:
        world.initiator.drive(txn)
    except InitiatorCrash:
        pass
    world.network.partition(ISSUER, 400)
    escalated = world.restart_initiator().recover()[0]
    r.story.append(f"after resolution window: {escalated.state.value} ({escalated.outcome_code})")
    world.network.heal(ISSUER)
    ruling = world.drn.arbitrate(world.initiator.escalation_package(txn))
    r.story.append(f"DRN ruling: {ruling['claims']['outcome']} - {ruling['claims']['reason']}")
    view = world.initiator.apply_ruling(ruling)
    r.checks.append(("was ESCALATED", escalated.state is TxState.ESCALATED))
    r.checks.append(("DRN ruling COMMITTED", view.state is TxState.COMMITTED))
    return _finish(world, r, view)


def scenario_saga(world: World) -> ScenarioReport:
    r = ScenarioReport("f6", "3-leg cross-border wire; beneficiary account closed at leg 3; reverse compensation",
                       "F6")
    origin = LedgerBank("ORIGIN", {"originator": 100_000, "nostro-corr": 0})
    corr = LedgerBank("CORRESP", {"vostro-origin": 500_000, "vostro-benef": 0})
    benef = LedgerBank("BENEF", {"nostro-corr": 500_000, "beneficiary": 0})
    benef.closed.add("beneficiary")
    corr.transient_failures = 2  # leg 2 needs retries
    db = Database()
    from .audit import AuditLog
    audit = AuditLog(db, ACQUIRER, "saga-1", world.keys[ACQUIRER], world.clock)
    coordinator = SagaCoordinator(db=db, audit=audit, clock=world.clock, timing=world.timing)
    before = (dict(origin.accounts), dict(corr.accounts), dict(benef.accounts))
    result = coordinator.run([
        origin.leg("debit originator", "originator", "nostro-corr", 25_000),
        corr.leg("correspondent transfer", "vostro-origin", "vostro-benef", 25_000),
        benef.leg("credit beneficiary", "nostro-corr", "beneficiary", 25_000),
    ])
    r.story.extend(result.log)
    r.story.append(f"saga state: {result.state.value}")
    after = (origin.accounts, corr.accounts, benef.accounts)
    r.checks.append(("ROLLED_BACK", result.state.value == "ROLLED_BACK"))
    r.checks.append(("all balances restored", before == after))
    r.events = []
    r.balances = {f"{b.name}:{k}": str(v) for b in (origin, corr, benef) for k, v in b.accounts.items()}
    return r


def scenario_security(world: World) -> ScenarioReport:
    r = ScenarioReport("security", "Forgery, retargeting, expiry, key reuse and audit tampering are all detected", "-")
    view = world.initiator.pay(world.intent())
    tx = world.initiator._load(view.transaction_id)
    body = {"query_transaction_id": view.transaction_id, "query_idempotency_key": tx["idem_key"],
            "reason": "AUDIT", "fence": False}
    from .messages import correlation
    env = world.initiator.build(MessageType.STATE_QRY, ISSUER, correlation(view.transaction_id, tx["idem_key"]), body)

    def code_of(reply: dict) -> str:
        return reply["cdp_ack"]["body"]["error_code"] or "OK"

    tampered = {**env, "body": {**body, "fence": True}}
    r.checks.append(("tampered body -> APEX-003", code_of(world.custodian.receive(tampered)) == "APEX-003"))
    r.checks.append(("replayed to another institution -> APEX-005",
                     code_of(world.acceptor.receive(env)) == "APEX-005"))
    world.clock.advance(world.timing.envelope_lifetime_s + 10)
    r.checks.append(("expired envelope -> APEX-002", code_of(world.custodian.receive(env)) == "APEX-002"))

    lock_body = dict(loads(tx["requests"])["LOCK_REQ"])
    lock_body["amount"] = {"value": "1.00", "currency": "USD"}
    reuse = world.initiator.build(MessageType.LOCK_REQ, ISSUER, correlation(view.transaction_id, tx["idem_key"]),
                                  lock_body)
    r.checks.append(("same idempotency key, different payload -> APEX-014",
                     code_of(world.custodian.receive(reuse)) == "APEX-014"))

    checkpoint = world.custodian.audit.checkpoint()
    world.witness.cosign(checkpoint)
    entries = world.custodian.audit.entries()
    forged = [dict(e) for e in entries]
    forged[1]["financial_effect"] = {"account": PAYER, "direction": "HOLD", "amount": {"value": "1.00", "currency": "USD"}}
    r.checks.append(("edited audit entry detected", not verify_chain(forged, world.registry, ISSUER).ok))
    r.checks.append(("truncated log detected by witness",
                     bool(world.witness.check_log(entries[:-1], checkpoint["log_id"]))))
    r.checks.append(("intact log accepted by witness", not world.witness.check_log(entries, checkpoint["log_id"])))
    return _finish(world, r, view)


def scenario_reconciliation(world: World) -> ScenarioReport:
    r = ScenarioReport("recon", "End-of-day reconciliation finds an orphaned credit nobody resolved", "F8/F10")
    good = world.initiator.pay(world.intent(amount="10.00"))
    world.initiator.crash_points.add("after:EXECUTED")
    txn = world.initiator.submit(world.intent(amount="20.00", purpose_reference="ORDER-2"))
    try:
        world.initiator.drive(txn)
    except InitiatorCrash:
        pass
    world.clock.advance(world.timing.lock_duration_s + 1)
    world.custodian.expire_locks()
    findings = reconcile(world.acceptor, format_ts(world.clock.now())[:10])
    r.story.extend(f"{f.code.value} {f.transaction_id[:8]}: {f.detail}" for f in findings)
    r.checks.append(("orphaned credit flagged APEX-081",
                     [f.transaction_id for f in findings] == [txn]
                     and findings[0].code is ErrorCode.MISSING_COUNTERPARTY_RECORD))
    world.restart_initiator().recover()
    r.checks.append(("clean after recovery", not reconcile(world.acceptor, "x")))
    return _finish(world, r, good, world.initiator.view(txn))


SCENARIOS: dict[str, Callable[[World], ScenarioReport]] = {
    "happy": scenario_happy_path,
    "f2": scenario_request_lost,
    "f3": scenario_receiver_crash,
    "f4": scenario_response_lost,
    "f5a": scenario_exec_response_lost,
    "f5b": scenario_partition,
    "f6": scenario_saga,
    "f7": scenario_double_tap,
    "f8": scenario_lock_expiry,
    "f9": scenario_late_arrival,
    "f10": scenario_initiator_crash,
    "nsf": scenario_insufficient_funds,
    "exec-rej": scenario_exec_rejected,
    "drn": scenario_escalation,
    "recon": scenario_reconciliation,
    "security": scenario_security,
}


def run_scenario(key: str, seed: int = 7) -> ScenarioReport:
    """Run one named scenario in a fresh world."""
    return SCENARIOS[key](World(seed=seed))


# --------------------------------------------------------------------------- #
# Chaos testing
# --------------------------------------------------------------------------- #


@dataclass
class ChaosReport:
    """Aggregate result of :func:`run_chaos`."""

    seed: int
    payments: int
    outcomes: dict[str, int]
    faults_injected: int
    problems: list[str]


_FAULTABLE = [MessageType.LOCK_REQ, MessageType.EXEC_REQ, MessageType.CONFIRM_REQ,
              MessageType.STATE_QRY, MessageType.COMP_REQ]


def run_chaos(seed: int, payments: int = 25) -> ChaosReport:
    """Run ``payments`` purchases under random faults and check every invariant."""
    rng = random.Random(seed)
    world = World(seed=seed, payer_balance="100000.00")
    faults = 0
    for index in range(payments):
        world.network.clear_faults()
        world.network.partitions.clear()
        for _ in range(rng.randint(0, 3)):
            action = rng.choice(list(FaultAction))
            world.network.add_fault(FaultRule(
                action, rng.choice(_FAULTABLE), skip=rng.randint(0, 2), times=rng.choice([1, 2, 4, -1]),
                delay_s=rng.choice([5, 20, 45]),
            ))
            faults += 1
        if rng.random() < 0.15:
            world.network.partition(rng.choice([ISSUER, MERCHANT_BANK]), rng.choice([20, 90, 400]))
            faults += 1
        if rng.random() < 0.1:
            world.initiator.crash_points.add(rng.choice(
                ["after:LOCK_PENDING", "after:LOCKED", "after:EXECUTE_PENDING", "after:EXECUTED",
                 "after:CONFIRM_PENDING", "after:UNCERTAIN"]))
            faults += 1
        amount = f"{rng.randint(1, 400)}.{rng.randint(0, 99):02d}"
        try:
            world.initiator.pay(world.intent(amount=amount, purpose_reference=f"ORDER-{index}"))
        except InitiatorCrash:
            world.restart_initiator()
        world.initiator.crash_points.clear()
        world.clock.advance(rng.choice([0.5, 5, 60]))
    world.settle_everything()
    outcomes: dict[str, int] = {}
    for view in world.initiator.transactions():
        outcomes[view.state.value] = outcomes.get(view.state.value, 0) + 1
    return ChaosReport(seed, payments, outcomes, faults, world.check_invariants())

# APEX Reference Implementation

This is a Python implementation of the [APEX Protocol specification v1.1.0](../APEX_SPECIFICATION.md). It includes a deterministic simulator with fault injection that recreates every failure class in spec §2 and checks after each run that the protocol's guarantees still hold.

It is reference code: it shows the specified behaviour precisely and can be tested. It is not production banking software. In particular, it has no real transport, HSM, PKI or clearing integration.

## Quick start

```bash
cd reference
pip install -e .                 # or: pip install cryptography; export PYTHONPATH=src
python -m apex_protocol demo     # run every failure-class scenario
python -m apex_protocol demo f4 --events     # the "debited but POS says declined" case, step by step
python -m apex_protocol chaos --seeds 50     # random faults, check every invariant
python -m apex_protocol timing   # default timers, checked against the spec §8.2 inequalities
python -m unittest discover -s tests          # conformance and unit tests
```

Using it as a library:

```python
from apex_protocol.simulation import World

world = World()
view = world.initiator.pay(world.intent("150.00"))
print(view.state, view.receipt["auth_code"], view.terminal_display())
```

## What the simulator proves

After every scenario and every chaos run, `World.check_invariants()` checks:

| Invariant | Spec |
|---|---|
| Every transaction ends `COMMITTED` or `ROLLED_BACK` | Axiom I |
| Debit and credit are equal for every transaction: the full amount if committed, zero if rolled back | Atomicity |
| No rolled-back or committed transaction leaves a live hold | §4.3, §9.2 |
| Total money across all institutions is unchanged | Conservation |
| Every node's audit hash chain and signatures verify | Axiom VI |

`AblationTests` turns off fencing (§8.4) and shows that the F9 scenario then **fails** these checks. So the checks catch real violations rather than passing by default.

## Scenarios

| Key | Failure class | What happens |
|---|---|---|
| `happy` | — | Normal Lock → Execute → Confirm |
| `f2` | F1/F2 | `LOCK_REQ` lost; CDP retransmits the identical envelope |
| `f3` | F3 | Acceptor crashes mid-processing; the atomic commit means nothing half-applied |
| `f4` | F4 | `COMMIT_RCPT` lost; the retransmission returns the cached receipt and the customer is debited once |
| `f5a` | F4/F5 | Every `EXEC_ACK` lost; the signed execution proof is recovered via `STATE_QRY` |
| `f5b` | F5 | Acceptor partitioned for 60 s; `UNCERTAIN`, then forward recovery |
| `f6` | F6 | 3-leg wire, leg 3 fails; reverse-order saga compensation |
| `f7` | F7 | Double tap; business fingerprint refuses the second payment (`APEX-011`) unless overridden |
| `f8` | F8 | Initiator down past lock expiry; confirm rejected; credit reversed |
| `f9` | F9 | Delayed `LOCK_REQ`; custodian fenced; the late copy is refused (`APEX-072`) |
| `f10` | F10 | Initiator dies after `EXECUTED`; acceptor-side confirm settles it; restart is idempotent |
| `nsf` | — | Insufficient funds; no balance disclosed |
| `exec-rej` | — | Unknown beneficiary; lock released by compensation |
| `drn` | F5 | Custodian unreachable past the resolution window; `ESCALATED`; signed DRN ruling |
| `recon` | F8/F10 | End-of-day reconciliation flags an orphaned credit (`APEX-081`) |
| `security` | — | Forged, retargeted, expired and key-reused messages rejected; audit tampering detected |

## Layout

| Module | Responsibility | Spec |
|---|---|---|
| `canonical.py` | RFC 8785 JCS (floats rejected) | §5.1 |
| `crypto.py` | SHA3-256, Ed25519, key IDs, attestations, key registry | §5.3, §14 |
| `messages.py` | Envelope building/signing, envelope and body validation | §5 |
| `node.py` | Receive pipeline, idempotency store, CDP sender | §6, §7 |
| `custodian.py` | Locks, confirm guarantee, release, expiry, fencing | §4.3, §9.2 |
| `acceptor.py` | Credit execution, reversal, acceptor-side confirm | §4.4, §9.2 |
| `initiator.py` | Write-ahead orchestration, §8.3 decision table, compensation | §3.4, §4.2, §8 |
| `drn.py` | Arbitration and signed rulings | §3.2 |
| `saga.py` | Multi-leg sagas | §9.4 |
| `audit.py` | Hash-chained signed log, witness checkpoints | §13.1–13.2 |
| `recon.py` | End-of-day reconciliation | §13.3 |
| `network.py` | Simulated network: drop, crash, lose response, delay, partition | §2 |
| `simulation.py` | World, scenarios, chaos runner, invariants | — |

The only dependency is `cryptography`, for Ed25519. Everything else uses the standard library: SQLite provides the atomic, durable commits that §6.2 requires.

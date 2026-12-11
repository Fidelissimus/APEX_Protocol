# APEX Protocol — Atomic Payment EXchange Protocol

> A behavioural payment protocol. Every transaction ends in exactly one outcome, `COMMITTED` or `ROLLED_BACK`, that every party agrees on and can prove, however messages are lost, delayed, duplicated or interrupted.

[Specification v1.1.0](./APEX_SPECIFICATION.md) · [Reference implementation](./reference/) · [Changelog](./CHANGELOG.md)

---

## Why APEX Exists

ISO 20022 and ISO 8583 define what payment messages *contain*. They say little about what each party must *do* when a reply never arrives. The result is a familiar set of problems:

- A customer debited while the POS terminal shows "DECLINED", who then pays again
- Duplicate charges from retries
- Funds stuck at an intermediary after a partial multi-bank failure
- Locks that are never released, or credits that are never matched by a debit

APEX defines how every participant behaves under uncertainty, so these outcomes cannot happen in a conforming implementation.

## Core Ideas

| Idea | In one line | Spec |
|---|---|---|
| **Definite resolution** | Only `COMMITTED` and `ROLLED_BACK` are terminal. Unknown outcomes are resolved by querying the parties, never by guessing. | §1.2, §8 |
| **Lock → Execute → Confirm** | Funds are reserved under a signed guarantee before any credit; the debit is final only with signed proof of the credit. | §9 |
| **Idempotency + CDP** | Every retry is safe. Application-level ACKs confirm that the receiver *persisted* the message, not just that the bytes arrived. | §6, §7 |
| **Fencing** | When a party reports "no record", it also blocks late-arriving messages for that transaction, so the answer cannot be overtaken. | §8.4 |
| **Portable attestations** | Locks, executions, commits and rulings are signed statements that any party can verify. | §5.3 |
| **Tamper-evident audit** | Hash-chained, signed logs with witness-cosigned checkpoints. | §13 |

## Transaction Flow

```
Initiator ──LOCK_REQ──► Custodian (payer's bank)    reserve funds, sign LOCK guarantee
Initiator ──EXEC_REQ──► Acceptor  (payee's bank)    verify guarantee offline, credit, sign EXECUTION proof
Initiator ──CONFIRM──►  Custodian                   verify proof, debit, sign COMMIT
```

If any step times out, the transaction enters `UNCERTAIN`. The initiator then queries the participants (fencing where needed) and moves either forward to `COMMITTED` or back to `ROLLED_BACK`. If that cannot be done within the resolution window, the transaction is `ESCALATED` to a Dispute Resolution Node, whose signed ruling makes it terminal.

## Conformance Levels

| Level | Adds |
|---|---|
| **L1 Core** | Envelope validation, JCS + Ed25519 signatures on every message, receive pipeline, idempotency store, CDP |
| **L2 Transactional** | State machines, write-ahead rule, timeout inequalities, uncertainty resolution with fencing, lock guarantee, business fingerprint |
| **L3 Full** | Sagas, signed audit chain, end-of-day reconciliation |
| **L4 Enterprise** | HSM attestation keys, witness checkpoints, real-time checks, DRN integration |
| **Profile C** | Crypto-asset finality and on-chain compensation (combinable with L2+) |

## Try It

```bash
cd reference
pip install -e .
python -m apex_protocol demo            # one scenario per failure class F1–F10
python -m apex_protocol demo f4 --events
python -m apex_protocol chaos --seeds 50
python -m unittest discover -s tests
```

## Repository Layout

| Path | Contents |
|---|---|
| [`APEX_SPECIFICATION.md`](./APEX_SPECIFICATION.md) | The normative specification |
| [`reference/`](./reference/) | Python reference implementation, simulator and conformance tests |
| [`CHANGELOG.md`](./CHANGELOG.md) | Version history |

## Status

**Version:** 1.1.0 (draft standard proposal) · **Specification licence:** CC BY 4.0

Feedback, formal review and independent implementations are welcome. Open an issue that cites the section number.

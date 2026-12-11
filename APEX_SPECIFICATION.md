# APEX Protocol — Atomic Payment EXchange Protocol
## Technical Specification v1.1.0

**Status:** Draft standard proposal. **Supersedes:** v1.0.0 (see [CHANGELOG](./CHANGELOG.md)).
**Reference implementation:** [`reference/`](./reference/) (Python).

---

> *"A transaction is not merely an exchange of value; it is a covenant between parties, bound by the immutable laws of atomicity, consistency, isolation, and durability — extended now across every network boundary, every institutional interface, and every temporal constraint that the modern financial ecosystem imposes."*

---

## Table of Contents

0. [Conventions](#0-conventions)
1. [Preamble & Design Philosophy](#1-preamble--design-philosophy)
2. [Fundamental Failure Taxonomy](#2-fundamental-failure-taxonomy)
3. [Core Architectural Principles](#3-core-architectural-principles)
4. [State Machines](#4-state-machines)
5. [Message Specification](#5-message-specification)
6. [Idempotency & Deduplication](#6-idempotency--deduplication)
7. [Confirmed Delivery Protocol (CDP)](#7-confirmed-delivery-protocol-cdp)
8. [Timeouts & Uncertainty Resolution](#8-timeouts--uncertainty-resolution)
9. [Hybrid Atomicity: Lock-Execute-Confirm and Sagas](#9-hybrid-atomicity-lock-execute-confirm-and-sagas)
10. [Network Resilience & Connectivity Degradation](#10-network-resilience--connectivity-degradation)
11. [POS & ATM Terminal Requirements](#11-pos--atm-terminal-requirements)
12. [Crypto-Asset Settlement Profile](#12-crypto-asset-settlement-profile)
13. [Reconciliation & Audit Trail](#13-reconciliation--audit-trail)
14. [Security Architecture](#14-security-architecture)
15. [Interoperability with ISO 20022, ISO 8583 & Legacy Systems](#15-interoperability-with-iso-20022-iso-8583--legacy-systems)
16. [Conformance Levels](#16-conformance-levels)
17. [Error Codes Reference](#17-error-codes-reference)
18. [Glossary](#18-glossary)

---

## 0. Conventions

The key words **MUST**, **MUST NOT**, **REQUIRED**, **SHALL**, **SHALL NOT**, **SHOULD**, **SHOULD NOT**, **RECOMMENDED**, **MAY** and **OPTIONAL** are to be interpreted as described in BCP 14 ([RFC 2119], [RFC 8174]) when, and only when, they appear in all capitals.

Normative references:

| Reference | Used for |
|---|---|
| RFC 3339 | Timestamps |
| RFC 4648 §5 | base64url encoding (no padding) |
| RFC 8032 | Ed25519 signatures |
| RFC 8446 | TLS 1.3 |
| RFC 8785 | JSON Canonicalization Scheme (JCS) |
| RFC 9180 | Hybrid Public Key Encryption (HPKE) |
| RFC 9562 | UUID version 7 |
| FIPS 202 | SHA3-256 |
| ISO 4217 | Currency codes and minor units |

Notation: `JCS(x)` is the RFC 8785 canonical UTF-8 serialisation of JSON value `x`. `H(x)` is the lowercase hexadecimal SHA3-256 digest of byte string `x`. `Sign(k, x)` is an Ed25519 signature by key `k` over byte string `x`, encoded base64url without padding.

---

## 1. Preamble & Design Philosophy

### 1.1 Motivation

The ISO 20022 standard, whilst representing a commendable advancement in financial messaging interoperability, was architected primarily as a *data format specification* rather than a *behavioral protocol*. It prescribes the *shape* of messages admirably, yet remains conspicuously silent upon the *choreography* of what transpires when those messages traverse unreliable networks, encounter unresponsive endpoints, or arrive in ambiguous terminal states. (The UETR and SWIFT gpi tracking address a portion of this for cross-border credit transfers; they do not define a general state machine.)

The consequences of this silence are well-documented in operational practice: a customer's account is debited at the acquiring bank, yet the POS terminal — having received no confirmation within its configured timeout window — displays "TRANSACTION DECLINED" and invites the customer to attempt the transaction anew. The customer obliges. The amount is debited twice. The reconciliation process, conducted hours later, discovers the discrepancy. The customer is aggrieved. The merchant is confused. The acquiring institution bears the burden of manual remediation.

APEX Protocol (Atomic Payment EXchange Protocol) addresses precisely these lacunae. It is a *behavioral*, *state-machine-driven*, *cryptographically-attested* protocol that defines not merely what messages shall contain, but *how participants shall behave* when certainty is absent, when networks fail, when time runs out, and when the atomicity of financial operations must be preserved across heterogeneous institutional boundaries.

### 1.2 Design Axioms

**Axiom I — Definite Resolution.** Every transaction SHALL eventually reach exactly one of two terminal states: `COMMITTED` or `ROLLED_BACK`. `UNCERTAIN` and `ESCALATED` are transient. A transaction that cannot be confirmed `COMMITTED` SHALL be compensated to `ROLLED_BACK`, either automatically or by a signed Dispute Resolution Node (DRN) ruling.

**Axiom II — Idempotent Execution.** A message delivered more than once — because of retransmission, timeout or application retry — SHALL have the same effect as a message delivered once.

**Axiom III — Cryptographic Non-Repudiation.** Every APEX message and every attestation SHALL be signed by its sender and verifiable by every other participant. No party can later deny that it sent a message it signed.

**Axiom IV — Hierarchical Timeout.** Timeouts SHALL be nested: message acknowledgement < phase < transaction < resolution < lock hold < settlement. When a timeout fires at one level, a defined action SHALL follow at the next level. The required inequalities are given in §8.2.

**Axiom V — Lock Before Movement.** Funds SHALL be locked at the debiting custodian *before* any credit is executed anywhere. A lock is released only after a confirmed rollback, and turned into a debit only after a confirmed execution. The only permitted exception is the bounded offline mode of §10.2.

**Axiom VI — Tamper-Evident Audit.** Every state transition SHALL be recorded in an append-only, hash-chained, signed audit log. The log head SHALL be periodically co-signed by Witness nodes, so any rewriting or truncation of the log can be detected.

### 1.3 Scope

APEX governs value transfer between: retail banks; central banks, RTGS and clearing houses; card networks, acquirers and issuers; POS terminals and merchant systems; ATM networks; crypto-asset exchanges and custodians; mobile and embedded-finance platforms; corporate treasury systems; and money-transfer operators.

### 1.4 Relationship to Existing Standards

APEX does not replace ISO 20022 or ISO 8583 data definitions. Instead it:

1. **Wraps** legacy payloads in signed APEX envelopes where coexistence is required (§15);
2. **Adds** behaviour (states, timeouts, resolution) that those standards leave to bilateral agreements;
3. **Extends** transport-level acknowledgements (TCP, HTTP 2xx) with application-level persistence guarantees (§7).

---

## 2. Fundamental Failure Taxonomy

| Class | Name | What happened | Effect | Resolution |
|---|---|---|---|---|
| **F1** | Pre-transmission | The message never left the sender | Nothing moved | Retransmit the identical envelope |
| **F2** | Outbound loss | Sent, but never reached the receiver | Nothing moved | Retransmit; idempotency absorbs any partial delivery |
| **F3** | Receiver crash | Received; the receiver failed mid-processing | Atomic persistence (§6.2) guarantees *all or nothing*: either F2 (nothing persisted) or F4 (fully persisted) | Retransmit; if CDP budget exhausted → §8.3 |
| **F4** | Response loss | Processed and persisted; the response was lost | Effect applied; the sender does not know | Retransmit: the receiver returns the cached response (§6.3) |
| **F5** | Timeout without knowledge | The sender cannot tell F2, F3 or F4 apart | Indeterminate | `UNCERTAIN` → active resolution (§8.3) |
| **F6** | Partial multi-leg | Some saga legs completed, a later leg failed | Value held at an intermediary | Reverse-order saga compensation (§9.4) |
| **F7** | Business duplicate | A *new* transaction with the same business content (human re-try, double tap) | Possible double debit | Business-fingerprint check (§6.4) |
| **F8** | Abandoned lock | Lock granted, the confirm never arrives | Funds held | Lock expiry, protected by the guarantees in §9.2 |
| **F9** | Late arrival | A message arrives after the sender has already resolved the transaction without it | Orphaned lock or credit | Fencing (§8.4) plus `expires_at` (§14.4) |
| **F10** | Initiator loss | The orchestrating initiator crashes or disappears mid-transaction | Locks or credits left pending | Write-ahead initiator state (§3.4) plus acceptor-side confirm (§9.2) |

---

## 3. Core Architectural Principles

### 3.1 The APEX Stack

```
┌─────────────────────────────────────────────────────────┐
│                   APPLICATION LAYER                      │
│          Business logic, UI, merchant systems            │
├─────────────────────────────────────────────────────────┤
│                  APEX PROTOCOL LAYER                     │
│  State machines │ Idempotency │ Resolution │ Saga │ Audit│
├─────────────────────────────────────────────────────────┤
│             CONFIRMED DELIVERY PROTOCOL (CDP)            │
│   Application-level ACK with signed persistence proof    │
├─────────────────────────────────────────────────────────┤
│                MESSAGE SECURITY LAYER                    │
│   Ed25519 envelope signatures │ optional HPKE encryption │
├─────────────────────────────────────────────────────────┤
│               TRANSPORT SECURITY LAYER                   │
│        mTLS 1.3 │ certificate pinning (terminals)        │
├─────────────────────────────────────────────────────────┤
│                  TRANSPORT LAYER                         │
│               TCP/IP │ QUIC (optional)                   │
└─────────────────────────────────────────────────────────┘
```

### 3.2 Participant Roles

| Role | Responsibility |
|---|---|
| **Initiator** | Starts a transaction, generates `transaction_id` and `idempotency_key`, drives the transaction state machine, retries, resolves uncertainty, issues compensation. |
| **Custodian** | Holds the debited account. Grants, commits, releases and expires locks. Its lock attestation is a payment guarantee (§9.2). |
| **Acceptor** | Holds the credited account. Executes the credit and issues the execution proof. |
| **Intermediary** | Routes or clears one leg of a multi-leg (saga) transaction. |
| **Witness** | Receives signed audit checkpoints and counter-signs them. Never moves funds. |
| **DRN** | Dispute Resolution Node: a third party trusted by both sides. Arbitrates `ESCALATED` transactions with a signed ruling. |

### 3.3 Role Mapping (informative)

| Scenario | Initiator | Custodian | Acceptor |
|---|---|---|---|
| Card POS purchase | Acquirer (on behalf of terminal) | Card issuer | Acquirer (merchant account) |
| ATM withdrawal | ATM acquirer | Card issuer | The ATM itself (dispense = execute) |
| Domestic credit transfer | Payer's bank or PSP | Payer's bank | Payee's bank |
| Cross-border wire | Originating bank | Originating bank | Beneficiary bank (legs via intermediaries, §9.4) |
| Crypto withdrawal | Exchange | Exchange custody ledger | On-chain settlement agent |

One institution can hold several roles. Its messages to itself MAY then be internal function calls, but its state machines and audit entries MUST be the same as if the messages had been sent.

### 3.4 Write-Ahead Rule

A participant MUST durably persist each state change *before* sending any message caused by that change. In particular, the Initiator MUST persist the transaction record, `transaction_id` and `idempotency_key` before the first `LOCK_REQ` leaves the node. As a consequence, after a crash every participant can find out what it might already have sent, and recover by retransmitting identical messages or running resolution (§8.3).

---

## 4. State Machines

APEX defines three cooperating state machines: the **transaction** state machine run by the Initiator, the **lock** state machine run by the Custodian, and the **execution** state machine run by the Acceptor. `STATE_RSP` (§5.10) always reports the *responder's own* local state.

### 4.1 Transaction States (Initiator)

| State | Meaning | Terminal |
|---|---|---|
| `INITIATED` | Record and idempotency key persisted; nothing sent | No |
| `LOCK_PENDING` | `LOCK_REQ` in flight | No |
| `LOCKED` | Valid lock attestation held | No |
| `EXECUTE_PENDING` | `EXEC_REQ` in flight | No |
| `EXECUTED` | Valid execution proof held | No |
| `CONFIRM_PENDING` | `CONFIRM_REQ` in flight | No |
| `UNCERTAIN` | Outcome of an in-flight request unknown; resolution running | No |
| `COMPENSATING` | Undoing completed steps | No |
| `ESCALATED` | Automatic resolution failed; awaiting a DRN ruling | No |
| `COMMITTED` | Debit and credit both final | **Yes** |
| `ROLLED_BACK` | No net financial effect at any party | **Yes** |

### 4.2 Transaction Transitions

```
INITIATED        → LOCK_PENDING      (LOCK_REQ about to be sent)
INITIATED        → ROLLED_BACK       (aborted before sending: validation, duplicate, cancel)
LOCK_PENDING     → LOCKED            (LOCK_ACK with valid attestation)
LOCK_PENDING     → ROLLED_BACK       (LOCK_REJ)
LOCK_PENDING     → UNCERTAIN         (CDP budget exhausted / phase timeout)
LOCKED           → EXECUTE_PENDING   (EXEC_REQ about to be sent)
LOCKED           → COMPENSATING      (cancel, or lock too close to expiry; compensation = LOCK_RELEASE)
EXECUTE_PENDING  → EXECUTED          (EXEC_ACK with valid execution proof)
EXECUTE_PENDING  → COMPENSATING      (EXEC_REJ; compensation = LOCK_RELEASE)
EXECUTE_PENDING  → UNCERTAIN         (CDP budget exhausted / phase timeout)
EXECUTED         → CONFIRM_PENDING   (CONFIRM_REQ about to be sent)
CONFIRM_PENDING  → COMMITTED         (COMMIT_RCPT)
CONFIRM_PENDING  → COMPENSATING      (CONFIRM_REJ; compensation = CREDIT_REVERSAL)
CONFIRM_PENDING  → UNCERTAIN         (CDP budget exhausted / phase timeout)
UNCERTAIN        → LOCKED            (lock live, no execution; forward recovery)
UNCERTAIN        → EXECUTED          (execution proven, lock live; forward recovery)
UNCERTAIN        → COMMITTED         (custodian reports COMMITTED)
UNCERTAIN        → COMPENSATING      (partial effect must be undone)
UNCERTAIN        → ROLLED_BACK       (no effect anywhere, all relevant parties fenced)
UNCERTAIN        → ESCALATED         (resolution window elapsed)
COMPENSATING     → ROLLED_BACK       (all compensations acknowledged COMPENSATED)
COMPENSATING     → ESCALATED         (a compensation FAILED definitively)
ESCALATED        → COMMITTED         (signed DRN ruling)
ESCALATED        → ROLLED_BACK       (signed DRN ruling)
```

Any other transition is invalid and MUST be refused (`APEX-043`). `COMMITTED` and `ROLLED_BACK` have no outgoing transitions.

**Post-settlement disputes** (chargebacks, fraud claims) do not reopen a committed transaction. They are new transactions in the reverse direction, linked through `correlation.parent_transaction_id`.

### 4.3 Lock States (Custodian)

| State | Meaning | Terminal |
|---|---|---|
| `NO_RECORD` | Implicit: nothing known | — |
| `LOCKED` | Funds reserved until `lock_expires_at` | No |
| `REJECTED` | `LOCK_REQ` refused; record kept for idempotency | Yes |
| `COMMITTED` | Lock converted to a debit (`final_amount`); any remainder released | Yes |
| `RELEASED` | Lock released by `COMP_REQ(LOCK_RELEASE)` | Yes |
| `EXPIRED` | Lock reached `lock_expires_at` without a valid confirm | Yes |
| `FENCED` | Tombstone written by a fencing `STATE_QRY` while `NO_RECORD` (§8.4) | Yes |

Transitions: `NO_RECORD → LOCKED | REJECTED | FENCED`; `LOCKED → COMMITTED | RELEASED | EXPIRED`.

### 4.4 Execution States (Acceptor)

| State | Meaning | Terminal |
|---|---|---|
| `NO_RECORD` | Implicit | — |
| `EXECUTED` | Credit applied; execution proof issued | No |
| `REJECTED` | `EXEC_REQ` refused | Yes |
| `REVERSED` | Credit reversed by `COMP_REQ(CREDIT_REVERSAL)` | Yes |
| `FENCED` | Tombstone written by a fencing `STATE_QRY` while `NO_RECORD` | Yes |

Transitions: `NO_RECORD → EXECUTED | REJECTED | FENCED`; `EXECUTED → REVERSED`.

An `EXECUTED` record is *settled* once the acceptor learns the matching lock is `COMMITTED` (via `COMMIT_RCPT` relay, `STATE_QRY`, or reconciliation). After that, it MUST refuse `CREDIT_REVERSAL` (`APEX-052`).

---

## 5. Message Specification

### 5.1 General Rules

1. Every APEX message is a JSON object in the envelope format of §5.2, encoded in UTF-8.
2. Signed content MUST NOT contain non-integer JSON numbers. Integers MUST be in the range ±(2⁵³−1). Decimal quantities (amounts, scores, coordinates) are strings.
3. **Amounts** are objects `{"value": "<decimal>", "currency": "<code>"}`. `value` MUST match `^(0|[1-9][0-9]*)(\.[0-9]+)?$`, MUST be non-negative, and MUST have exactly the number of fractional digits defined for the currency (ISO 4217 exponent, or the registered exponent for crypto-assets). Examples: `"1500.00"` USD, `"1500"` JPY, `"0.00150000"` BTC.
4. **Timestamps** are RFC 3339 in UTC with exactly six fractional digits and a `Z` suffix: `2026-03-15T14:23:45.123456Z`.
5. **Identifiers**: `envelope_id`, `transaction_id` and every `*_reference` are lowercase hyphenated UUIDv7 (RFC 9562). `idempotency_key` is 64 lowercase hex characters (§6.1).
6. Receivers MUST ignore unknown fields inside `body` (forward compatibility). However, those fields remain covered by the signature.

### 5.2 Envelope

```json
{
  "apex_version": "1.1.0",
  "envelope_id": "0193a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b",
  "message_type": "LOCK_REQ",
  "created_at": "2026-03-15T14:23:45.123456Z",
  "expires_at": "2026-03-15T14:24:45.123456Z",
  "sender": {
    "institution_id": "ACQRUS33",
    "node_id": "acq-node-1",
    "participant_role": "INITIATOR"
  },
  "recipient": {
    "institution_id": "ISSRUS44",
    "node_id": null
  },
  "routing": {
    "priority": "NORMAL",
    "network_path": ["ACQRUS33", "ISSRUS44"],
    "max_hops": 8
  },
  "delivery": {
    "requires_cdp_ack": true,
    "cdp_ack_timeout_ms": 5000,
    "retry_policy": {
      "max_attempts": 4,
      "backoff_strategy": "EXPONENTIAL_JITTER",
      "initial_delay_ms": 500,
      "max_delay_ms": 4000,
      "jitter_factor": "0.3"
    }
  },
  "correlation": {
    "transaction_id": "0193a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a50",
    "idempotency_key": "9f2c…64 hex chars…",
    "business_fingerprint": "41ab…64 hex chars…",
    "saga_id": null,
    "leg_sequence": null,
    "parent_transaction_id": null,
    "batch_id": null
  },
  "security": {
    "signature_algorithm": "Ed25519",
    "signing_key_id": "3f9a0c6e1d2b4a5f8e7d6c5b4a392817",
    "signature": "<base64url Ed25519 signature>",
    "encryption": null
  },
  "body": { }
}
```

| Field | Rule |
|---|---|
| `apex_version` | Semantic version. A receiver MUST accept the same MAJOR and a MINOR ≤ its own, and otherwise reply `APEX-006`. |
| `expires_at` | `created_at` < `expires_at` ≤ `created_at` + 300 s. It MUST also be at least the full CDP budget (§8.2), so that every retransmission of the same envelope is still valid. |
| `recipient.institution_id` | MUST equal the receiver's own ID, otherwise `APEX-005`. |
| `correlation.business_fingerprint` | Present on `LOCK_REQ` (§6.4); OPTIONAL elsewhere. |
| `security.signing_key_id` | Lowercase hex of the first 16 bytes of `SHA3-256(raw 32-byte Ed25519 public key)`. |
| `security.signature` | `Sign(k, JCS(envelope with the security.signature member removed))`. The signature covers *every other field*, including `recipient`, `expires_at` and `correlation`. |
| `security.encryption` | `null`, or an HPKE descriptor (§14.2). When present, `body` is replaced by `{"ciphertext": "...", "enc": "..."}`. The signature is computed over the *plaintext* envelope before encryption (sign-then-encrypt). The receiver decrypts first and then verifies (§14.2). |

### 5.3 Attestations

An *attestation* is a portable signed statement. A third party can verify it without trusting whoever relays it, because it signs only its claims and is not tied to any envelope:

```json
{
  "claims": { "type": "LOCK", "...": "..." },
  "signing_key_id": "<key id>",
  "signature": "<Sign(k, JCS(claims))>"
}
```

| Attestation | Issuer | `claims` members |
|---|---|---|
| `LOCK` | Custodian | `type`, `transaction_id`, `lock_reference`, `custodian_institution_id`, `debiting_account`, `amount`, `lock_expires_at` |
| `EXECUTION` | Acceptor | `type`, `transaction_id`, `lock_reference`, `execution_reference`, `acceptor_institution_id`, `crediting_account`, `amount`, `executed_at`, `proof_type`, `proof_data` |
| `COMMIT` | Custodian | `type`, `transaction_id`, `lock_reference`, `execution_reference`, `commit_reference`, `final_amount`, `committed_at` |
| `STATE` | Any | `type`, `transaction_id`, `participant_role`, `participant_state`, `observed_at` |
| `RULING` | DRN | `type`, `transaction_id`, `outcome`, `reason`, `ruled_at`, `evidence` (list of attestation hashes) |

### 5.4 LOCK_REQ (Initiator → Custodian)

```json
{
  "debiting_account": {
    "account_identifier": "US64SVBKUS6S3300958879",
    "account_type": "IBAN | BBAN | PAN_TOKEN | CRYPTO | VIRTUAL",
    "institution_id": "ISSRUS44"
  },
  "amount": { "value": "1500.00", "currency": "USD" },
  "lock_duration_seconds": 900,
  "purpose": {
    "code": "GDDS",
    "reference": "ORDER-7781",
    "regulatory_purpose_code": null
  },
  "merchant": {
    "id": "M-001",
    "name": "Acme Electronics",
    "category_code": "5734",
    "terminal_id": "T-0042",
    "location": { "country": "US", "city": "New York", "lat": "40.7128", "lon": "-74.0060" }
  },
  "risk_signals": {
    "device_fingerprint": "<hash>",
    "velocity_check_passed": true,
    "fraud_score": "0.02"
  },
  "offline_authorization": null
}
```

`lock_duration_seconds` MUST satisfy inequality (3) of §8.2 and MUST NOT exceed 7200. `merchant`, `risk_signals` and `offline_authorization` are OPTIONAL. Raw IP addresses SHOULD NOT be sent. If they are, they fall under the data-minimisation rules of §14.6.

### 5.5 LOCK_ACK (Custodian → Initiator)

```json
{
  "lock_reference": "<UUIDv7>",
  "locked_amount": { "value": "1500.00", "currency": "USD" },
  "lock_expires_at": "2026-03-15T14:38:45.123456Z",
  "lock_attestation": { "claims": { "type": "LOCK", "...": "..." }, "signing_key_id": "...", "signature": "..." }
}
```

A `LOCK_ACK` always means the lock was granted in full. Balances MUST NOT be disclosed (§14.6).

### 5.6 LOCK_REJ (Custodian → Initiator)

```json
{
  "error_code": "APEX-020",
  "reason": "INSUFFICIENT_FUNDS",
  "message": "Human-readable text without balance figures",
  "retry_permitted": false,
  "retry_after_seconds": null
}
```

### 5.7 EXEC_REQ (Initiator → Acceptor)

```json
{
  "lock_attestation": { "claims": { "type": "LOCK", "...": "..." }, "signing_key_id": "...", "signature": "..." },
  "crediting_account": {
    "account_identifier": "GB33BUKB20201555555555",
    "account_type": "IBAN",
    "institution_id": "MERCGB22"
  },
  "amount": { "value": "1500.00", "currency": "USD" },
  "fx_lock_reference": null,
  "settlement_instruction": {
    "settlement_method": "RTGS | DNS | CRYPTO_ON_CHAIN | INTERNAL",
    "settlement_date": "2026-03-15",
    "settlement_window": "IMMEDIATE | SAME_DAY | T1 | T2"
  },
  "remittance_information": {
    "structured": { "creditor_reference_type": "SCOR", "creditor_reference": "INV-2026-001234" },
    "unstructured": "Payment for invoice INV-2026-001234"
  }
}
```

Before executing, the Acceptor MUST check all of the following:
(a) the lock attestation's signature is valid under the custodian's registered key (offline check; no round trip needed);
(b) `claims.transaction_id` equals the envelope's `transaction_id`;
(c) `amount` ≤ `claims.amount` and is in the same currency;
(d) `claims.lock_expires_at − now ≥ exec_safety_margin` (§8.2), otherwise `APEX-027`;
(e) the record is not `FENCED` (`APEX-072`).

### 5.8 EXEC_ACK / EXEC_REJ (Acceptor → Initiator)

```json
{
  "execution_reference": "<UUIDv7>",
  "credited_amount": { "value": "1500.00", "currency": "USD" },
  "executed_at": "2026-03-15T14:23:46.789012Z",
  "execution_proof": {
    "claims": {
      "type": "EXECUTION",
      "proof_type": "LEDGER_ENTRY | BLOCKCHAIN_TX_HASH | SETTLEMENT_RECEIPT",
      "proof_data": "<ledger entry hash or chain tx hash>",
      "...": "..."
    },
    "signing_key_id": "...",
    "signature": "..."
  }
}
```

`EXEC_REJ` has the same shape as `LOCK_REJ` (§5.6). Beneficiary balances MUST NOT be disclosed.

### 5.9 CONFIRM_REQ → COMMIT_RCPT / CONFIRM_REJ (→ Custodian)

`CONFIRM_REQ` body:

```json
{
  "lock_reference": "<UUIDv7>",
  "execution_proof": { "claims": { "type": "EXECUTION", "...": "..." }, "signing_key_id": "...", "signature": "..." },
  "final_amount": { "value": "1500.00", "currency": "USD" }
}
```

The custodian MUST verify the execution proof signature against the acceptor's registered key. It MUST check that `claims.lock_reference` and `claims.transaction_id` match the lock (`APEX-040`) and that `final_amount` equals `claims.amount` and does not exceed the locked amount (`APEX-042`). If the lock is `LOCKED` and unexpired, the custodian debits `final_amount`, releases any remainder, and replies with `COMMIT_RCPT`:

```json
{
  "commit_reference": "<UUIDv7>",
  "committed_at": "2026-03-15T14:23:47.001234Z",
  "settlement_reference": "<clearing reference or null>",
  "commit_attestation": { "claims": { "type": "COMMIT", "...": "..." }, "signing_key_id": "...", "signature": "..." },
  "receipt_for_customer": {
    "transaction_id": "<UUIDv7>",
    "amount": { "value": "1500.00", "currency": "USD" },
    "merchant": "Acme Electronics",
    "timestamp": "2026-03-15T14:23:47.001234Z",
    "auth_code": "A1B2C3",
    "masked_account": "****4242"
  }
}
```

If the lock is already `COMMITTED` with the same `execution_reference`, the custodian returns the original `COMMIT_RCPT`, whoever the sender is (§9.2). If the lock is `RELEASED` or `EXPIRED`, it replies `CONFIRM_REJ` with `APEX-026` or `APEX-025`.

### 5.10 STATE_QRY / STATE_RSP

`STATE_QRY` body:

```json
{
  "query_transaction_id": "<UUIDv7>",
  "query_idempotency_key": "<64 hex>",
  "reason": "TIMEOUT_RESOLUTION | RECONCILIATION | DISPUTE | AUDIT",
  "fence": true
}
```

`STATE_RSP` body:

```json
{
  "queried_transaction_id": "<UUIDv7>",
  "participant_role": "CUSTODIAN",
  "participant_state": "LOCKED",
  "fenced_now": false,
  "lock_expires_at": "2026-03-15T14:38:45.123456Z",
  "attestations": [ { "claims": { "type": "LOCK", "...": "..." }, "signing_key_id": "...", "signature": "..." } ],
  "state_attestation": { "claims": { "type": "STATE", "...": "..." }, "signing_key_id": "...", "signature": "..." }
}
```

`attestations` contains every attestation the responder has issued or received for the transaction: lock, execution, commit. A responder MUST answer only parties named in the transaction record, a registered DRN, or a querier that presents the matching `query_idempotency_key`. For anyone else it MUST reply `NO_RECORD`, so that the existence of a transaction does not leak.

### 5.11 COMP_REQ / COMP_ACK

`COMP_REQ` body:

```json
{
  "compensation_type": "LOCK_RELEASE | CREDIT_REVERSAL",
  "compensation_reason": "EXECUTION_REJECTED | CONFIRM_REJECTED | UNCERTAIN_RESOLUTION | SAGA_PARTIAL_FAILURE | CUSTOMER_CANCEL | FRAUD_DETECTED",
  "lock_reference": "<UUIDv7 or null>",
  "execution_reference": "<UUIDv7 or null>",
  "original_amount": { "value": "1500.00", "currency": "USD" },
  "saga_context": null
}
```

`COMP_ACK` body:

```json
{
  "result": "COMPENSATED | NOT_APPLICABLE | FAILED",
  "participant_state": "RELEASED",
  "error_code": null,
  "compensated_at": "2026-03-15T14:24:10.000000Z"
}
```

`COMPENSATED` means the effect has been undone, now or by an earlier request. `NOT_APPLICABLE` means there was nothing to undo (`NO_RECORD` → the responder MUST fence). `FAILED` is definitive; it is never transient, because transient faults show up as CDP failures and are retried. `FAILED` covers cases such as a settled credit or a beneficiary account that has been closed.

### 5.12 CDP_ACK

```json
{
  "acknowledged_envelope_id": "<UUIDv7>",
  "acknowledged_message_type": "LOCK_REQ",
  "acknowledgement_type": "PERSISTED | REJECTED | RECEIVED | PROCESSED",
  "processing_result": "SUCCESS | DUPLICATE_DETECTED | QUEUED | VALIDATION_FAILED",
  "persisted_at": "2026-03-15T14:23:44.200000Z",
  "error_code": null
}
```

### 5.13 Other Messages

| Type | Direction | Body (summary) |
|---|---|---|
| `APEX_ERROR` | any → any | `error_code`, `message`, `offending_envelope_id` — protocol-level failure (paired with `CDP_ACK REJECTED`) |
| `STATUS_PING` / `STATUS_PONG` | any ↔ any | `nonce` / `nonce`, `node_time`, `connectivity` — health and clock check |
| `FX_LOCK_REQ` / `FX_LOCK_ACK` | Initiator ↔ FX provider | source/target currency, amount; `fx_lock_reference`, `rate` (string), `rate_expires_at`, FX attestation |
| `RECON_REQ` / `RECON_RSP` | peer ↔ peer | `settlement_date`; list of `{transaction_id, local_state, amount, reference}` |
| `DRN_RULING` | DRN → parties | `RULING` attestation plus the required compensation instructions |
| `AUDIT_CHECKPOINT` / `AUDIT_COSIGN` | node ↔ Witness | `log_id`, `entry_count`, `head_hash` / witness signature over the same |

---

## 6. Idempotency & Deduplication

APEX separates two problems that v1.0 conflated:

| Mechanism | Detects | Key | Result on repeat |
|---|---|---|---|
| **Idempotency key** | The *same* transaction retried by a system (F1–F5) | Random, persisted by the initiator | The cached response, silently |
| **Business fingerprint** | A *new* transaction with the same business content (F7) | Deterministic hash | `APEX-011` unless explicitly overridden |

### 6.1 Idempotency Key

The idempotency key is 32 bytes from a CSPRNG, encoded as 64 lowercase hex characters. The Initiator generates it once per transaction, persists it before first use (§3.4), and sends it unchanged on every message of that transaction. This includes compensations and confirms relayed by the Acceptor (§9.2).

Being unguessable, the key also acts as a capability: a party that holds it is party to the transaction. This is why `STATE_QRY` and fencing depend on it (§5.10, §8.4).

### 6.2 Idempotency Store Requirements

A receiver MUST:

1. **Scope** records by `(sender.institution_id, idempotency_key, message_type)`.
2. **Store** with each record: `H(JCS(body))` (the payload hash), `transaction_id`, and the response body.
3. **Write atomically**: the idempotency record, the business effect (ledger entries, lock records) and the audit entry MUST be committed in *one* durable database transaction before `CDP_ACK PERSISTED` is sent. This is what turns F3 into either F2 or F4.
4. **Retain** records for at least 72 hours after the transaction reaches a terminal local state, and never for less than the longest lock plus 24 hours.
5. **Look up** by key in O(1) average time.

### 6.3 Behaviour on a Repeated Key

| Condition | Response |
|---|---|
| Same scope, *different* payload hash | `APEX-014`; nothing processed |
| Same scope, same payload, and the local record has not since advanced past this message's effect | Cached response body; `CDP_ACK` with `DUPLICATE_DETECTED` |
| Same scope, same payload, but the record has since reached a terminal state *caused by a later message* | `APEX-012` (committed) or `APEX-013` (released / expired / reversed), with the current state |
| Key is known but the `transaction_id` differs | `APEX-014` |

Example: if a `LOCK_REQ` is repeated while the lock is `LOCKED`, the custodian returns the cached `LOCK_ACK`. If the same `LOCK_REQ` arrives after the lock has been `RELEASED`, it gets `APEX-013`. It must not get a stale `LOCK_ACK`, because that would lead the initiator to execute against a dead lock.

### 6.4 Business Fingerprint (F7)

```
business_fingerprint = H( JCS({
  "initiator":          <initiator institution_id>,
  "debiting_account":   <account_identifier>,
  "crediting_account":  <account_identifier>,
  "amount":             {"value": ..., "currency": ...},
  "purpose_reference":  <purpose.reference or "">,
  "terminal_id":        <merchant.terminal_id or "">
}) )
```

* The Initiator MUST check the fingerprint against its own non-`ROLLED_BACK` transactions within the *dedup window* before sending `LOCK_REQ`. The default window is 120 s for card-present payments and 24 h for credit transfers; an institution MAY configure other values.
* Custodians MAY run the same check on `LOCK_REQ`.
* On a match, the payment is refused with `APEX-011`. The response names the original `transaction_id` and its state. It does **not** refuse silently, because legitimate repeats (two identical coffees) exist. The Initiator MAY resubmit with `body.duplicate_override = {"reason": "CUSTOMER_CONFIRMED_REPEAT", "original_transaction_id": "..."}`. Every override MUST be audit-logged for fraud analysis.

---

## 7. Confirmed Delivery Protocol (CDP)

A TCP ACK only shows that bytes reached a socket buffer. A CDP_ACK shows that the *application* validated the message and durably persisted its effect.

### 7.1 Receive Pipeline

A receiver MUST process every inbound envelope in this order. The first failing step decides the outcome.

| # | Check | On failure |
|---|---|---|
| 1 | JSON parses; envelope schema valid | `APEX-001` |
| 2 | `apex_version` compatible | `APEX-006` |
| 3 | `message_type` known | `APEX-004` |
| 4 | `recipient.institution_id` is self | `APEX-005` |
| 5 | `now ≤ expires_at + skew` | `APEX-002` |
| 6 | `created_at ≤ now + skew` | `APEX-007` |
| 7 | Signature valid; `signing_key_id` registered to `sender.institution_id`, unexpired, unrevoked | `APEX-003` |
| 8 | Envelope cache: unseen ID → continue; seen ID with identical signature → **replay cached CDP_ACK and response**; seen ID with a different signature → `APEX-008` | as stated |
| 9 | Body schema valid | `APEX-009` |
| 10 | Idempotency (§6.3) | as stated |
| 11 | Business processing + atomic persistence (§6.2) | business rejection messages |

Failures at steps 1–9 return `CDP_ACK REJECTED` plus `APEX_ERROR`. Nothing is persisted except the envelope-cache entry at step 8, so retransmitting the same envelope cannot fix them. Business rejections (`LOCK_REJ`, `EXEC_REJ`, `CONFIRM_REJ`) are *successful* processing: they are persisted, cached and acknowledged `PERSISTED`.

The envelope cache MUST keep each entry until `expires_at + skew`.

### 7.2 Flow

```
Sender                                         Receiver
  │── APEX envelope (envelope_id X) ──────────────►│
  │◄── TCP ACK (kernel) ───────────────────────────│   not sufficient
  │                                                │   steps 1–10, then
  │                                                │   one atomic DB commit
  │◄── CDP_ACK(PERSISTED) + business response ─────│   required
  │  [stop retransmitting X; advance state machine]│
```

### 7.3 Retransmission

If no final CDP_ACK (`PERSISTED` or `REJECTED`) arrives within `cdp_ack_timeout_ms`, the sender:

1. Retransmits the **byte-identical** envelope (same `envelope_id`, same signature) after a delay of `min(max_delay_ms, initial_delay_ms × 2^(attempt−1)) × (1 ± jitter_factor)`.
2. Stops when `max_attempts` is reached or `expires_at` would pass. The transaction then moves to `UNCERTAIN` (`APEX-061`).

`RECEIVED` and `PROCESSED` are OPTIONAL progress hints (for example over a streaming transport). They do not stop retransmission.

### 7.4 No Acknowledgement Regress

`CDP_ACK`, `APEX_ERROR` and business *responses* (`*_ACK`, `*_REJ`, `COMMIT_RCPT`, `STATE_RSP`, `COMP_ACK`) are never themselves CDP-acknowledged. If a response is lost, the sender recovers it by retransmitting the request, which returns the cached response (§6.3), or with `STATE_QRY`.

### 7.5 Duplicate Acknowledgement

A receiver MUST answer *every* copy of a retransmitted message, because the sender may have missed the previous CDP_ACK. Copies after the first carry `processing_result: DUPLICATE_DETECTED` together with the original business response.

### 7.6 HTTP Binding (normative for HTTP transports)

* `POST /apex/v1/messages`, `Content-Type: application/apex+json`, body = the envelope.
* Synchronous response `200 OK` with body `{"cdp_ack": <envelope>, "response": <envelope or null>}`.
* `202 Accepted` with `processing_result: QUEUED`: the business response will arrive later by `POST` to the sender's own endpoint.
* HTTP status codes other than 200/202 are treated as *no CDP_ACK* (retransmit). They are never treated as a rejection.

---

## 8. Timeouts & Uncertainty Resolution

### 8.1 Timeout Tiers

| Tier | Parameter | Default | Range |
|---|---|---|---|
| T1 | Terminal "processing" indicator | 200 ms | ≤ 200 ms |
| T2 | `cdp_ack_timeout` (per attempt) | 5 s | 1 – 30 s |
| T3 | `phase_timeout` (LOCK, EXECUTE or CONFIRM) | 30 s | 10 – 120 s |
| T4 | `transaction_completion_timeout` | 120 s | 30 – 300 s |
| T4′ | `customer_wait_limit` (terminals, §11.1) | 60 s | 15 – 120 s |
| T5 | `resolution_window` (before `ESCALATED`) | 300 s | 60 s – 1 h |
| T6 | `exec_safety_margin` | 60 s | ≥ 30 s |
| T7 | `lock_duration` | 900 s | 480 s – 2 h |
| T8 | Settlement window | scheme-defined | hours – 2 days |
| — | Clock skew tolerance | 5 s | ≤ 5 s |

### 8.2 Required Inequalities

Let `B = max_attempts × cdp_ack_timeout + Σ_{i=1}^{max_attempts−1} min(max_delay, initial_delay × 2^(i−1)) × (1 + jitter_factor)` (the worst-case CDP budget). Every configuration MUST satisfy:

```
(1)  B ≤ phase_timeout
(2)  3 × phase_timeout ≤ transaction_completion_timeout
(3)  transaction_completion_timeout + resolution_window + exec_safety_margin ≤ lock_duration
(4)  B ≤ envelope lifetime (expires_at − created_at) ≤ 300 s
```

With the defaults, B = 4×5 + (0.5+1+2)×1.3 = 24.55 s. Checking each inequality: (1) 24.55 ≤ 30; (2) 90 ≤ 120; (3) 120+300+60 = 480 ≤ 900; (4) 24.55 ≤ 60 ≤ 300. Implementations MUST refuse to start with a configuration that violates any of these.

Inequality (3) guarantees that a lock outlives every forward-recovery attempt. It is the precondition for the confirm guarantee of §9.2.

### 8.3 Uncertainty Resolution Procedure

When it enters `UNCERTAIN`, the Initiator MUST:

1. **Query** the custodian with `STATE_QRY(fence=true)` and, if an `EXEC_REQ` may have been sent, the acceptor with `STATE_QRY(fence=false)`. Queries are independent and SHOULD be sent in parallel.
2. **Decide** using the table below. Attestations returned in `STATE_RSP` MUST be verified before they are relied on.
3. **Repeat** with backoff while any required party is unreachable. If `resolution_window` elapses, move to `ESCALATED` and hand the transaction to the DRN.

| Custodian | Acceptor | Decision |
|---|---|---|
| `NO_RECORD` → now `FENCED` | (not needed — without a lock no valid execution can exist) | → `ROLLED_BACK` |
| `REJECTED` | — | → `ROLLED_BACK` |
| `COMMITTED` | any | → `COMMITTED` (store the commit attestation) |
| `LOCKED` | `EXECUTED` | → `EXECUTED`, then confirm |
| `LOCKED` | `NO_RECORD` | If `lock_expires_at − now > exec_safety_margin` → `LOCKED` (re-send an `EXEC_REQ` with the identical body and idempotency key; if the original already arrived, the cached result is returned). Otherwise re-query the acceptor with `fence=true`: `FENCED` → `COMPENSATING(LOCK_RELEASE)`; `EXECUTED` → `EXECUTED` |
| `LOCKED` | `REJECTED`, `REVERSED`, `FENCED` | → `COMPENSATING(LOCK_RELEASE)` |
| `RELEASED`, `EXPIRED` | `EXECUTED` | → `COMPENSATING(CREDIT_REVERSAL)` |
| `RELEASED`, `EXPIRED` | `NO_RECORD` (re-query with `fence=true`), `REJECTED`, `REVERSED`, `FENCED` | → `ROLLED_BACK` |
| `FENCED` | — | → `ROLLED_BACK` |
| unreachable | any | Retry; on `resolution_window` → `ESCALATED` |
| reachable | unreachable, and the decision depends on it | Retry; on `resolution_window` → `ESCALATED` |

Responses that conflict with each other or with held attestations (for example, a custodian reporting `NO_RECORD` while the initiator holds a valid lock attestation) MUST be escalated immediately with `APEX-071`.

### 8.4 Fencing

A `STATE_QRY` with `fence=true` that finds `NO_RECORD` MUST atomically create a `FENCED` tombstone for `(transaction_id, idempotency_key)`. Any later message for that transaction (a late `LOCK_REQ` or `EXEC_REQ`) is then refused with `APEX-072`. Fencing is what makes a `NO_RECORD` answer *final* (F9). Without it, a delayed request could create a lock after the initiator has decided the transaction rolled back.

A fence only takes effect when the `query_idempotency_key` matches the transaction's key. Because the key is unguessable, a third party cannot fence other people's transactions (§6.1).

---

## 9. Hybrid Atomicity: Lock-Execute-Confirm and Sagas

### 9.1 Lock-Execute-Confirm

A single-hop payment is a Try-Confirm/Cancel protocol across two institutions:

```
PHASE 1 LOCK     Initiator ──LOCK_REQ────► Custodian  reserves funds, signs LOCK attestation
PHASE 2 EXECUTE  Initiator ──EXEC_REQ────► Acceptor   verifies attestation offline, credits, signs EXECUTION proof
PHASE 3 CONFIRM  Initiator ──CONFIRM_REQ─► Custodian  verifies proof, debits, signs COMMIT attestation
```

Pure two-phase commit is not used between institutions, because holding cross-institution database locks causes blocking and deadlocks. Each institution commits locally and atomically (§6.2), and the protocol coordinates the results.

### 9.2 The Lock Guarantee and Acceptor-Side Confirm

These two rules close the F8/F10 gap, where a credit is executed and the lock then expires before anyone confirms it:

1. **A lock attestation is a payment guarantee.** A custodian that signs a `LOCK` attestation MUST honour a valid `CONFIRM_REQ` (§5.9) for it that arrives before `lock_expires_at`, from *any* sender. It MUST NOT release or expire the lock early for any reason other than a valid `COMP_REQ(LOCK_RELEASE)` carrying the transaction's idempotency key.
2. **Any holder of an execution proof may confirm.** If an acceptor has held an `EXECUTED` record for longer than `phase_timeout` without seeing a commit, it SHOULD send `CONFIRM_REQ` itself, reusing the transaction's idempotency key. If the confirm is rejected because the lock is `EXPIRED` or `RELEASED`, the acceptor MUST reverse its own credit (→ `REVERSED`).

Inequality (3) of §8.2 means the lock is still live throughout the initiator's own recovery period. The acceptor-side confirm covers the case where the initiator never recovers.

### 9.3 Partial Capture

`final_amount` MAY be less than the locked amount. Examples are an ATM partial dispense, fuel pre-authorisation, or a hotel incidentals hold. The custodian debits `final_amount` and releases the rest in the same atomic commit. The execution proof amount MUST equal `final_amount`.

### 9.4 Multi-Leg Sagas

A *saga* is an ordered list of legs. Each leg is a local, atomic, idempotent step at one institution, paired with a compensating step.

```
Saga: international wire (originator → beneficiary via one correspondent)
Leg 1  Originating bank:  debit originator account, credit correspondent nostro
       compensate:        reverse both entries
Leg 2  Correspondent:     debit originating bank vostro, credit beneficiary bank vostro
       compensate:        reverse both entries
Leg 3  Beneficiary bank:  debit correspondent nostro, credit beneficiary account
       compensate:        reverse both entries (fails definitively if the beneficiary account is closed)
```

Rules:

1. Each leg's messages carry `saga_id` and `leg_sequence`. Every leg uses the saga's idempotency key, extended per leg as `H(idempotency_key ‖ ":" ‖ leg_sequence)`.
2. If leg *n* fails definitively, legs *n−1 … 1* are compensated in **reverse order**. A compensation is idempotent and MUST be retried through transient failures until it returns a definitive `COMPENSATED`, `NOT_APPLICABLE` or `FAILED`.
3. A leg whose outcome is unknown MUST first be resolved with `STATE_QRY(fence=true)` (§8.3). It is then treated as completed, and compensated, or as never executed.
4. A definitive `FAILED` compensation moves the saga to `ESCALATED` (`APEX-050`).
5. The saga timeout is `Σ leg_timeout_i + n × coordination_buffer`. When it expires (`APEX-051`), every pending leg is fenced and resolved per rule 3, and then completed legs are compensated per rule 2.

---

## 10. Network Resilience & Connectivity Degradation

### 10.1 Connectivity States

| State | Detection | Behaviour |
|---|---|---|
| `FULL` | RTT ≤ 500 ms, loss ≤ 1 % | Normal |
| `DEGRADED` | RTT > 500 ms or loss > 1 % | §10.3 |
| `INTERMITTENT` | ≥ 2 connection failures in 60 s | Retransmission per §7.3; no new transactions while a `STATUS_PING` is failing |
| `OFFLINE` | `STATUS_PING` fails for ≥ 2 × `cdp_ack_timeout` | §10.2 |

### 10.2 Offline Authorisation (declared exception to Axiom V)

Offline authorisation breaks Axiom V on purpose. The *acquirer* accepts the credit risk, within strict bounds:

* The terminal holds a valid offline certificate from its acquirer. The certificate sets `offline_limit` (per transaction), `offline_batch_limit` (count and total) and `offline_max_duration` (≤ 4 h from the first offline transaction).
* For each offline payment the terminal creates and signs an `offline_authorization` record (`transaction_id`, `idempotency_key`, amount, account token, local timestamp, a monotonic counter) and stores it durably. The customer gets a receipt marked **"OFFLINE — SUBJECT TO AUTHORISATION"**.
* On reconnection the records are sent in counter order as normal `LOCK_REQ` messages with `offline_authorization` attached, and then run through the full flow.
* If a custodian rejects an offline transaction, the loss falls on the merchant or acquirer under scheme rules, and the merchant is notified. The customer is never debited twice: the idempotency key was fixed offline.
* Once any limit is reached, the terminal MUST display **"ONLINE REQUIRED"** and refuse further offline payments.

### 10.3 Degraded Connections

1. The CDP ACK timeout MAY be stretched to observed RTT × 4, up to the T2 maximum. Inequalities (1)–(4) MUST still hold. If they would not, the node MUST stop starting new transactions instead.
2. Payloads MAY be compressed at the transport layer (for example HTTP `Content-Encoding`). Signatures always cover the uncompressed canonical form. Compression MUST NOT be applied inside an encrypted body.
3. Transactions MAY be flagged `routing.priority: HIGH`.
4. Phases MUST NOT be pipelined. `EXEC_REQ` is never sent before a valid `LOCK_ACK` has been received (Axiom V).

---

## 11. POS & ATM Terminal Requirements

### 11.1 POS

**Before a transaction:** the clock MUST be within 5 s of trusted NTP; the node certificate MUST be valid and not within 24 h of expiry; a `STATUS_PING` MUST have succeeded within the last 60 s or immediately before the payment prompt.

**During a transaction:**
* Show "PROCESSING" within 200 ms (T1) of the customer's payment gesture.
* Show "PLEASE WAIT — DO NOT REMOVE CARD" (contact) or "PLEASE WAIT" (contactless/mobile) until an outcome is known. The terminal MUST NOT show any outcome before then.
* Ignore and log any further payment gesture for 5 s after one is accepted, and for the whole time a transaction is non-terminal on that terminal.

**Outcomes:**

| Transaction state | Display | Receipt |
|---|---|---|
| `COMMITTED` | "PAYMENT APPROVED" | From `COMMIT_RCPT.receipt_for_customer` only |
| `ROLLED_BACK` | "PAYMENT NOT PROCESSED — YOU HAVE NOT BEEN CHARGED" | Optional decline slip |
| `UNCERTAIN` (up to T4′) | "PLEASE WAIT — VERIFYING PAYMENT" — never "DECLINED" | None |
| Still non-terminal after T4′ | "PAYMENT PENDING — DO NOT PAY AGAIN" | **Pending slip** with `transaction_id` and a lookup URL or phone number |

After a pending slip, resolution continues in the background and the outcome is pushed to the merchant system. The terminal MUST refuse to start a payment with the same business fingerprint until the pending one is terminal, unless the merchant operator explicitly overrides (§6.4).

A new idempotency key is generated only for a *new* transaction. A transaction is never "restarted".

### 11.2 ATM

The ATM is the **Acceptor**. Dispensing cash is the EXECUTE step.

1. `LOCK_REQ` → issuer (custodian) → `LOCK_ACK`.
2. The ATM *executes locally*: it stages the notes, presents them, and reads the dispenser's hardware-signed count. It persists an `EXECUTED` record with `proof_type: SETTLEMENT_RECEIPT` and the hardware count as `proof_data`.
3. `CONFIRM_REQ` with `final_amount` = the amount actually dispensed (§9.3 partial capture).

| Event | Handling |
|---|---|
| Jam before any note is presented | Record `REJECTED` → `COMP_REQ(LOCK_RELEASE)` → `ROLLED_BACK` |
| Partial dispense | Confirm the dispensed amount; the custodian releases the remainder; the receipt shows requested vs dispensed |
| Notes presented, network down | Keep the signed dispense record; confirm through the §9.2 acceptor-side path on reconnection, within `lock_duration`. If not connected within 15 minutes, raise an operations alert. |
| Notes retracted (customer did not take them) | Treat as a partial dispense of the amount not retracted, per the hardware count |

---

## 12. Crypto-Asset Settlement Profile

### 12.1 On-Chain Execution

`EXECUTION` proofs carry `proof_type: BLOCKCHAIN_TX_HASH`. The acceptor MUST NOT sign an `EXECUTION` attestation until the on-chain transfer satisfies the asset's finality policy. As a result, inequality (3) MUST budget for that finality time inside `lock_duration`.

Default policies (informative — custodians MUST publish their own):

| Asset / network | Finality criterion | Typical time |
|---|---|---|
| Bitcoin | 6 confirmations (≥ 3 for low value) | ~60 min |
| Ethereum and ERC-20 | Block included in a *finalized* checkpoint | ~13 min |
| Solana and SPL | `finalized` commitment | ~13 s |
| Lightning Network | HTLC preimage received (payment settled) | seconds |
| Other chains / L2s | Custodian-published policy (L2s: finality on the L1) | — |

### 12.2 Compensation Is a New Transfer

On-chain transfers cannot be undone. `CREDIT_REVERSAL` for an on-chain execution is a new transfer in the opposite direction, which needs its own fees and its own finality. Acceptors in this profile MUST NOT treat a reversal as `COMPENSATED` until that transfer is final.

### 12.3 Custodial and Off-Chain Transfers

Transfers between accounts held by APEX-registered custodians use `account_type: VIRTUAL` and the normal flow.

### 12.4 Cross-Asset Conversion

Conversions (fiat↔crypto, crypto↔crypto, cross-currency fiat) need an `FX_LOCK_REQ` / `FX_LOCK_ACK` before `LOCK_REQ`. The FX lock MUST outlive `lock_duration`. Its reference is carried in `EXEC_REQ.fx_lock_reference`. If the FX lock has expired, the execution is rejected with `APEX-032`.

---

## 13. Reconciliation & Audit Trail

### 13.1 Audit Log

Every participant MUST keep an append-only audit log per node. Each entry has this form:

```json
{
  "sequence": 1042,
  "entry_id": "<UUIDv7>",
  "prev_entry_hash": "<hash of entry 1041, or 64 zeros for sequence 0>",
  "transaction_id": "<UUIDv7>",
  "state_machine": "TRANSACTION | LOCK | EXECUTION | SAGA",
  "state_from": "EXECUTE_PENDING",
  "state_to": "EXECUTED",
  "transition_at": "2026-03-15T14:23:46.789012Z",
  "actor_institution": "ACQRUS33",
  "actor_node": "acq-node-1",
  "trigger_envelope_id": "<UUIDv7 or null>",
  "trigger_message_type": "EXEC_ACK",
  "financial_effect": { "account": "...", "direction": "CREDIT", "amount": { "value": "1500.00", "currency": "USD" } },
  "signing_key_id": "<key id>",
  "entry_hash": "<H(JCS(entry without entry_hash and entry_signature))>",
  "entry_signature": "<Sign(k, entry_hash as ASCII)>"
}
```

A verifier recomputes every `entry_hash`, checks each `prev_entry_hash` link and checks every signature.

### 13.2 Witness Checkpoints

At least every 10 minutes, and at end of day, a node MUST send `AUDIT_CHECKPOINT {log_id, entry_count, head_hash}` to one or more Witnesses. Each Witness counter-signs it and keeps it. Later, a log can be checked against any co-signed checkpoint: a rewrite changes `head_hash`, and a truncation lowers `entry_count`. Either is caught. (Without an external anchor, a hash chain proves only internal consistency.)

### 13.3 End-of-Day Reconciliation

1. Each pair of counterparties exchanges `RECON_REQ` / `RECON_RSP` covering every transaction that reached a terminal local state on the settlement date.
2. These conditions are discrepancies:
   * a custodian `COMMITTED` lock with no matching acceptor `EXECUTED` record (`APEX-081`);
   * an acceptor `EXECUTED` record whose lock is `RELEASED`/`EXPIRED` and which has not been `REVERSED` (`APEX-081`);
   * amounts that differ by any amount (`APEX-080`).
3. Discrepancies MUST be escalated to the DRN within 2 hours. Net positions are then submitted to the clearing or settlement system.

### 13.4 Real-Time Checks

When a party receives `COMMIT_RCPT`, it MUST compare `final_amount` with its own record. Any difference starts a dispute immediately (`APEX-080`).

---

## 14. Security Architecture

### 14.1 Transport

* TLS 1.3 (RFC 8446) only. Recommended cipher suites: `TLS_AES_256_GCM_SHA384`, `TLS_CHACHA20_POLY1305_SHA256`.
* mTLS is REQUIRED between institutions. Terminals MUST pin the acquirer's certificates or CA.

### 14.2 Message Security

* **Signatures:** Ed25519 (RFC 8032) over `JCS(envelope minus security.signature)`. Signatures are REQUIRED at every conformance level.
* **Encryption (OPTIONAL):** HPKE (RFC 9180) with suite `DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, ChaCha20Poly1305`. The sender signs the plaintext envelope, encrypts the *signed* body under the recipient's key, and sets `security.encryption = {"scheme": "HPKE-X25519-CHACHA20POLY1305", "recipient_key_id": "..."}`. After decrypting, the receiver verifies the inner signature.

### 14.3 Key Management (APEX-PKI)

* Every signing key is registered to an institution, with `not_before`, `not_after` (≤ 1 year) and a usage (`MESSAGE`, `ATTESTATION`, `AUDIT`, `OFFLINE_TERMINAL`).
* Revocations MUST reach every participant within 1 hour. Messages signed with a revoked key after its revocation time are refused (`APEX-003`). Attestations signed *before* revocation remain valid evidence.
* Custodian `LOCK`/`COMMIT` attestation keys and DRN keys MUST be held in HSMs (L4).

### 14.4 Replay Protection

Replays are prevented by the combination of: a signed `expires_at` (≤ 300 s), a signed `recipient`, the envelope cache (§7.1 step 8) and the idempotency store (§6). An attacker who captures an envelope cannot use it at another institution, cannot use it after it expires, and gains nothing by replaying it before then, because the replay returns the cached result.

### 14.5 Clock Discipline

Nodes MUST stay within 5 s of UTC (NTP or PTP) and SHOULD treat a peer whose `STATUS_PONG.node_time` differs by more than 5 s as `DEGRADED`.

### 14.6 Data Minimisation

* Account balances MUST NOT appear in interbank or merchant-facing messages.
* PANs MUST be tokenised (`account_type: PAN_TOKEN`). Receipts show masked identifiers only.
* Personal data in `risk_signals` MUST be limited to what fraud prevention requires, and kept no longer than the applicable regulation allows.

---

## 15. Interoperability with ISO 20022, ISO 8583 & Legacy Systems

### 15.1 Gateways

A gateway translates between APEX and a non-APEX counterparty. It runs the APEX state machines itself, using the legacy side's status messages as triggers. It MUST:

* persist a mapping between APEX `transaction_id` and the legacy identifier (UETR, ISO 8583 STAN+RRN, MT field 20);
* enforce APEX idempotency on behalf of the legacy side;
* translate legacy timeouts into `UNCERTAIN` and resolve them with legacy status inquiries.

### 15.2 ISO 20022 Mapping

| APEX | ISO 20022 (interbank) | ISO 20022 (customer-to-bank) |
|---|---|---|
| `LOCK_REQ` / `EXEC_REQ` | `pacs.008` FI-to-FI Customer Credit Transfer | `pain.001` Customer Credit Transfer Initiation |
| `LOCK_ACK` / `EXEC_ACK` / `*_REJ` | `pacs.002` FI-to-FI Payment Status Report | `pain.002` Customer Payment Status Report |
| `COMMIT_RCPT` | `pacs.002` (ACSC) + `camt.054` notification | `camt.054` |
| `COMP_REQ(CREDIT_REVERSAL)` | `camt.056` Payment Cancellation Request → `pacs.004` Payment Return | — |
| `COMP_ACK` | `camt.029` Resolution of Investigation / `pacs.004` | — |
| `STATE_QRY` / `STATE_RSP` | `pacs.028` FI-to-FI Payment Status Request / `pacs.002` | — |
| `RECON_REQ` / `RSP` | `camt.052` / `camt.053` statements | — |

ISO 20022's **UETR** is a UUIDv4 and cannot be reused as a UUIDv7 `transaction_id`. Gateways MUST store the pair and include the UETR in `body.legacy_reference`.

### 15.3 ISO 8583 Mapping (cards, POS, ATM)

| APEX | ISO 8583 (1987 MTI) |
|---|---|
| `LOCK_REQ` / `LOCK_ACK` / `LOCK_REJ` | `0100` / `0110` authorisation request / response |
| `CONFIRM_REQ` / `COMMIT_RCPT` | `0220` / `0230` completion advice, or clearing record |
| `COMP_REQ(LOCK_RELEASE)` | `0400` / `0420` reversal (advice) |
| `STATE_QRY` | Scheme-specific status inquiry, or replay of the `0420` advice |
| Single-message (`0200`) | `LOCK_REQ` + immediate local `CONFIRM` at the issuer |

### 15.4 SWIFT MT

The MT/MX coexistence period for cross-border payment instructions ended in November 2025. New implementations SHOULD use ISO 20022 for those flows. For MT messages that remain in use, the translation layer wraps the MT text in `body.legacy_payload` and supplies the idempotency and state handling that MT lacks.

---

## 16. Conformance Levels

| Level | Name | Requirements |
|---|---|---|
| **L1** | Core | Envelope and body validation; JCS + Ed25519 signatures on every message; receive pipeline (§7.1); idempotency store (§6.2–6.3); CDP and retransmission (§7) |
| **L2** | Transactional | L1 + all three state machines (§4); write-ahead rule (§3.4); timeout inequalities (§8.2); uncertainty resolution and fencing (§8.3–8.4); lock guarantee and acceptor-side confirm (§9.2); business fingerprint (§6.4) |
| **L3** | Full | L2 + sagas (§9.4); hash-chained signed audit log (§13.1); end-of-day reconciliation (§13.3) |
| **L4** | Enterprise | L3 + HSM-held attestation keys (§14.3); witness checkpoints (§13.2); real-time checks (§13.4); DRN integration |
| **Profile C** | Crypto | Combinable with L2+: the finality policies and on-chain compensation of §12 |

A conformance claim MUST name the level, any profiles, and the APEX version, for example `APEX 1.1 L3 + C`. The executable conformance suite in `reference/tests/` exercises L1–L3.

---

## 17. Error Codes Reference

| Code | Category | Description |
|---|---|---|
| `APEX-001` | Protocol | Invalid envelope structure |
| `APEX-002` | Protocol | Message expired (past `expires_at` + skew) |
| `APEX-003` | Protocol | Invalid signature, or unknown / expired / revoked key |
| `APEX-004` | Protocol | Unknown message type |
| `APEX-005` | Protocol | Recipient mismatch |
| `APEX-006` | Protocol | Unsupported `apex_version` |
| `APEX-007` | Protocol | `created_at` in the future beyond skew |
| `APEX-008` | Protocol | Envelope ID reused with different content |
| `APEX-009` | Protocol | Invalid message body |
| `APEX-010` | Idempotency | Duplicate — cached response returned (informational) |
| `APEX-011` | Idempotency | Duplicate business transaction; override required |
| `APEX-012` | Idempotency | Transaction already COMMITTED |
| `APEX-013` | Idempotency | Transaction already ROLLED_BACK / released / expired / reversed |
| `APEX-014` | Idempotency | Idempotency key reused with different payload or transaction |
| `APEX-020` | Lock | Insufficient funds |
| `APEX-021` | Lock | Account frozen |
| `APEX-022` | Lock | Daily limit exceeded |
| `APEX-023` | Lock | AML hold |
| `APEX-024` | Lock | Lock reference not found |
| `APEX-025` | Lock | Lock expired |
| `APEX-026` | Lock | Lock already released or finalised |
| `APEX-027` | Lock | Insufficient remaining lock time for execution |
| `APEX-028` | Lock | Debiting account not found |
| `APEX-029` | Lock | Currency mismatch on debiting account |
| `APEX-030` | Execution | Crediting account not found |
| `APEX-031` | Execution | Currency mismatch on crediting account |
| `APEX-032` | Execution | FX lock expired |
| `APEX-033` | Execution | Execution proof invalid |
| `APEX-034` | Execution | Lock attestation invalid |
| `APEX-035` | Execution | Crediting account cannot receive (frozen / closed) |
| `APEX-040` | Confirmation | Lock reference or transaction mismatch |
| `APEX-041` | Confirmation | Execution reference mismatch |
| `APEX-042` | Confirmation | Amount mismatch |
| `APEX-043` | Confirmation | Invalid state transition |
| `APEX-050` | Saga | Compensation failed — manual intervention required |
| `APEX-051` | Saga | Saga timeout exceeded |
| `APEX-052` | Saga | Compensation not permitted (effect already settled) |
| `APEX-060` | Network | CDP_ACK timeout |
| `APEX-061` | Network | Max retransmissions exceeded |
| `APEX-062` | Network | Participant unreachable |
| `APEX-070` | Uncertainty | Resolution window elapsed — escalated |
| `APEX-071` | Uncertainty | Conflicting state evidence |
| `APEX-072` | Uncertainty | Transaction fenced |
| `APEX-080` | Reconciliation | Amount discrepancy |
| `APEX-081` | Reconciliation | Missing or unmatched counterparty record |

---

## 18. Glossary

**Acceptor:** The party that credits the destination account and issues the execution proof.
**Attestation:** A signed, portable claims object (§5.3).
**CDP:** Confirmed Delivery Protocol. Application-level acknowledgement that a message was persisted.
**Compensation:** A step that semantically undoes an earlier completed step.
**Custodian:** The party holding the debited account. It issues lock guarantees.
**DRN:** Dispute Resolution Node. Issues binding, signed rulings for `ESCALATED` transactions.
**Fence:** A tombstone that makes `NO_RECORD` final by refusing late messages (§8.4).
**Idempotency key:** A random 256-bit identifier that makes retries safe (§6.1).
**Business fingerprint:** A deterministic hash used to catch human duplicates (§6.4).
**JCS:** JSON Canonicalization Scheme, RFC 8785.
**Lock:** A time-bounded reservation of funds, backed by a signed guarantee.
**Saga:** An ordered list of local steps with compensations, used across institutions.
**UETR:** Unique End-to-end Transaction Reference (ISO 20022).
**Witness:** A node that counter-signs audit-log checkpoints.
**Write-ahead:** Persisting a state change before sending the messages it causes.

---

*APEX Protocol Specification v1.1.0. Released under Creative Commons Attribution 4.0 International (CC BY 4.0).*

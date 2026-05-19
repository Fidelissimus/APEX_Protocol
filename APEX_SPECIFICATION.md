# APEX Protocol — Atomic Payment EXchange Protocol
## Technical Specification v1.0.0

---

> *"A transaction is not merely an exchange of value; it is a covenant between parties, bound by the immutable laws of atomicity, consistency, isolation, and durability — extended now across every network boundary, every institutional interface, and every temporal constraint that the modern financial ecosystem imposes."*

---

## Table of Contents

1. [Preamble & Design Philosophy](#1-preamble--design-philosophy)
2. [Fundamental Failure Taxonomy](#2-fundamental-failure-taxonomy)
3. [Core Architectural Principles](#3-core-architectural-principles)
4. [Transaction Lifecycle State Machine](#4-transaction-lifecycle-state-machine)
5. [Message Schema Specification (JSON)](#5-message-schema-specification-json)
6. [Idempotency & Deduplication Engine](#6-idempotency--deduplication-engine)
7. [Confirmed Delivery Protocol (CDP)](#7-confirmed-delivery-protocol-cdp)
8. [Timeout & Uncertainty Resolution Framework](#8-timeout--uncertainty-resolution-framework)
9. [Two-Phase Commit with Saga Compensation](#9-two-phase-commit-with-saga-compensation)
10. [Network Resilience & Connectivity Degradation](#10-network-resilience--connectivity-degradation)
11. [POS & ATM Terminal Specifics](#11-pos--atm-terminal-specifics)
12. [Cryptographic Asset Integration](#12-cryptographic-asset-integration)
13. [Reconciliation & Audit Trail](#13-reconciliation--audit-trail)
14. [Security Architecture](#14-security-architecture)
15. [Interoperability with ISO 20022 & Legacy Systems](#15-interoperability-with-iso-20022--legacy-systems)
16. [Conformance Levels](#16-conformance-levels)
17. [Error Codes Reference](#17-error-codes-reference)
18. [Glossary](#18-glossary)

---

## 1. Preamble & Design Philosophy

### 1.1 Motivation

The ISO 20022 standard, whilst representing a commendable advancement in financial messaging interoperability, was architected primarily as a *data format specification* rather than a *behavioral protocol*. It prescribes the *shape* of messages admirably, yet remains conspicuously silent upon the *choreography* of what transpires when those messages traverse unreliable networks, encounter unresponsive endpoints, or arrive in ambiguous terminal states.

The consequences of this silence are well-documented in operational practice: a customer's account is debited at the acquiring bank, yet the POS terminal — having received no confirmation within its configured timeout window — displays "TRANSACTION DECLINED" and invites the customer to attempt the transaction anew. The customer obliges. The amount is debited twice. The reconciliation process, conducted hours later, discovers the discrepancy. The customer is aggrieved. The merchant is confused. The acquiring institution bears the burden of manual remediation.

APEX Protocol (Atomic Payment EXchange Protocol) addresses precisely these lacunae. It is a *behavioral*, *state-machine-driven*, *cryptographically-attested* protocol that defines not merely what messages shall contain, but *how participants shall behave* when certainty is absent, when networks fail, when time runs out, and when the atomicity of financial operations must be preserved across heterogeneous institutional boundaries.

### 1.2 Design Axioms

The following axioms are inviolable throughout this specification:

**Axiom I — The Principle of Definite Resolution:**
Every transaction SHALL eventually arrive at one of precisely two terminal states: `COMMITTED` or `ROLLED_BACK`. The state `UNKNOWN` is a *transient* condition, never a terminal one. A transaction that cannot be confirmed committed SHALL be compensated to rolled-back.

**Axiom II — The Principle of Idempotent Execution:**
Any message, when delivered multiple times due to network retransmission, timeout-induced retry, or application-level retry logic, SHALL produce the same observable effect as if delivered exactly once. The financial system is a pure function with respect to transaction identifiers.

**Axiom III — The Principle of Cryptographic Non-Repudiation:**
Every state transition, every acknowledgement, every compensation instruction SHALL be cryptographically signed by the initiating party and verifiable by all participants. No party may retrospectively deny having committed, acknowledged, or declined a transaction.

**Axiom IV — The Principle of Hierarchical Timeout:**
Timeouts SHALL be structured in a strict hierarchy such that terminal-level timeouts are shorter than network-level timeouts, which are shorter than protocol-level timeouts, which are shorter than settlement-level timeouts. A timeout at any level SHALL trigger a defined compensating action at the next level.

**Axiom V — The Principle of Optimistic Debit Locking:**
Funds SHALL be *locked* (reserved) before any network transmission occurs and *released* only upon confirmed rollback or *committed* only upon confirmed settlement. The window between lock and resolution SHALL be bounded by protocol-defined maximum durations.

**Axiom VI — The Principle of Audit Immutability:**
The audit log of every state transition, timestamped and cryptographically chained, SHALL be append-only, tamper-evident, and distributed across all participating institutions. Retroactive modification of audit records is architecturally impossible in a conformant implementation.

### 1.3 Scope

APEX Protocol governs transactions between and among the following participant categories:

- **Retail Banking Institutions** — current accounts, savings accounts, overdraft facilities
- **Central Banks & Clearing Houses** — RTGS systems, net settlement systems
- **Payment Card Networks** — authorization, clearing, and settlement flows
- **POS Terminals & Merchant Systems** — physical and virtual point-of-sale
- **ATM Networks** — cash dispensing, deposit, and balance inquiry
- **Cryptocurrency Exchanges & Custodians** — on-chain and off-chain settlement
- **Mobile Payment Platforms** — NFC, QR, in-app payment flows
- **Corporate Treasury Systems** — bulk transfers, payroll, B2B payments
- **Money Transfer Operators** — cross-border remittance
- **Embedded Finance Platforms** — API-first financial services

### 1.4 Relationship to Existing Standards

APEX Protocol does not replace ISO 20022 data schemas. Rather, it:

1. **Wraps** ISO 20022 message payloads within APEX envelopes where backward compatibility is required
2. **Extends** ISO 20022 with behavioral semantics that the base standard omits
3. **Supersedes** ISO 20022 message choreography patterns where they are demonstrably insufficient
4. **Augments** TCP/IP acknowledgement semantics with application-layer financial certainty guarantees

---

## 2. Fundamental Failure Taxonomy

Before prescribing remedies, one must precisely categorize the maladies. APEX recognizes eight canonical failure classes:

### 2.1 Class F1 — Pre-Transmission Failure
The message fails to depart the originating node entirely. The initiating system has constructed the message but network transmission has not commenced. **Effect:** No funds movement has occurred at any party. **Resolution:** Safe to retry immediately with identical transaction ID.

### 2.2 Class F2 — In-Flight Failure (Outbound)
The message has been transmitted but has not been received by the destination. The network link was severed mid-transmission. **Effect:** No funds movement. The destination node has no record. **Resolution:** Safe to retry with identical transaction ID (idempotency key prevents any duplicate effect if partial delivery occurred).

### 2.3 Class F3 — Recipient Processing Failure
The message was received by the destination, processing commenced, but the destination node failed mid-processing. **Effect:** *Indeterminate* — funds may or may not have moved. This is the most dangerous class. **Resolution:** Requires active state query against the destination; resolution by the Uncertainty Resolution Framework (§8).

### 2.4 Class F4 — In-Flight Failure (Inbound — Response Lost)
The destination processed the transaction successfully and transmitted a response, but the response was lost in transit. The origin never received confirmation. **Effect:** The transaction *succeeded* at the destination, but the origin believes it is uncertain. This is the canonical "bank debited, POS shows rejection" scenario. **Resolution:** Idempotency-safe retry will return the cached result of the already-completed operation. The origin MUST query before retrying a debit.

### 2.5 Class F5 — Timeout Without State Knowledge
The origin transmitted a request and a configured timeout elapsed without any response. The origin does not know whether F2, F3, or F4 occurred. **Effect:** Indeterminate. **Resolution:** Mandatory uncertainty resolution query before any compensating action.

### 2.6 Class F6 — Partial Multi-Leg Failure
In a multi-party transaction (e.g., cross-border transfer involving correspondent banks), one or more intermediate legs succeeded whilst others failed. **Effect:** Funds are in transit at an intermediate party; neither the origin nor the destination holds them. **Resolution:** Saga compensation (§9) unwinds the completed legs in reverse chronological order.

### 2.7 Class F7 — Duplicate Submission
The origin, mistakenly believing a previous submission failed, submits an identical transaction with a *different* transaction ID. **Effect:** Double deduction if not caught. **Resolution:** Content-based deduplication using a deterministic business-key hash independent of transaction ID (§6.4).

### 2.8 Class F8 — Settlement Failure Post-Authorization
Authorization was granted (funds locked), but the settlement instruction was never received within the settlement window. **Effect:** Funds remain locked indefinitely. **Resolution:** Automatic lock expiry and release after protocol-defined maximum hold duration.

---

## 3. Core Architectural Principles

### 3.1 The APEX Stack

```
┌─────────────────────────────────────────────────────────┐
│                   APPLICATION LAYER                      │
│          Business Logic, UI, Merchant Systems            │
├─────────────────────────────────────────────────────────┤
│                  APEX PROTOCOL LAYER                     │
│   State Machine │ Idempotency │ Saga │ Reconciliation    │
├─────────────────────────────────────────────────────────┤
│             CONFIRMED DELIVERY PROTOCOL (CDP)            │
│   Application-level ACK/NACK with cryptographic proof    │
├─────────────────────────────────────────────────────────┤
│               TRANSPORT SECURITY LAYER                   │
│         mTLS 1.3 │ Certificate Pinning │ HSTS            │
├─────────────────────────────────────────────────────────┤
│                  TRANSPORT LAYER                         │
│              TCP/IP │ QUIC (optional)                    │
└─────────────────────────────────────────────────────────┘
```

### 3.2 Participant Roles

**Initiator:** The party that originates a payment instruction. Bears responsibility for idempotency key generation and retry orchestration.

**Acceptor:** The party that receives and processes the payment instruction. Bears responsibility for idempotency enforcement and state persistence.

**Intermediary:** Any party that routes, clears, or partially processes a multi-leg transaction. Bears responsibility for leg-level atomicity and saga participation.

**Custodian:** The institution that holds funds on behalf of an account holder. Bears responsibility for lock/release/commit semantics.

**Witness:** A cryptographic audit node that receives attestations of state transitions but does not participate in fund movement. Bears responsibility for audit log integrity.

### 3.3 The Lock-Execute-Confirm Paradigm

All fund movements in APEX follow this inviolable three-phase paradigm:

```
PHASE 1: LOCK
  Initiator generates transaction ID (UUID v7 — time-ordered)
  Initiator generates idempotency key (deterministic hash of business parameters)
  Custodian of debiting account locks (reserves) the specified amount
  Lock record persisted with expiry timestamp
  Lock ACK returned to Initiator with cryptographic proof

PHASE 2: EXECUTE
  Initiator transmits execute instruction to Acceptor with Lock Reference
  Acceptor validates lock reference against Custodian
  Acceptor executes credit to destination account
  Acceptor returns execution proof to Initiator

PHASE 3: CONFIRM
  Initiator sends confirmation instruction to Custodian with execution proof
  Custodian converts lock to permanent debit
  Custodian returns commit receipt
  Commit receipt distributed to all participants and Witness nodes
  All parties advance state machine to COMMITTED
```

---

## 4. Transaction Lifecycle State Machine

### 4.1 States

| State | Description | Terminal? |
|---|---|---|
| `INITIATED` | Transaction record created, idempotency key registered | No |
| `LOCK_PENDING` | Lock request transmitted to debiting custodian | No |
| `LOCKED` | Funds successfully locked; lock proof received | No |
| `EXECUTE_PENDING` | Execution instruction transmitted to acceptor | No |
| `EXECUTED` | Acceptor confirmed credit; execution proof received | No |
| `CONFIRM_PENDING` | Confirmation instruction transmitted to debiting custodian | No |
| `COMMITTED` | All parties confirmed; transaction permanently settled | **Yes** |
| `UNCERTAIN` | Timeout without state knowledge; resolution in progress | No |
| `COMPENSATING` | Saga compensation underway; reversals being executed | No |
| `ROLLED_BACK` | All legs reversed; funds returned to origin | **Yes** |
| `DISPUTED` | Post-settlement dispute raised; under investigation | No |
| `EXPIRED` | Lock held beyond maximum duration; auto-released | **Yes** |

### 4.2 Valid Transitions

```
INITIATED       → LOCK_PENDING
LOCK_PENDING    → LOCKED          (lock ACK received)
LOCK_PENDING    → UNCERTAIN       (timeout elapsed)
LOCK_PENDING    → ROLLED_BACK     (lock rejected by custodian)
LOCKED          → EXECUTE_PENDING
EXECUTE_PENDING → EXECUTED        (execution proof received)
EXECUTE_PENDING → UNCERTAIN       (timeout elapsed)
EXECUTE_PENDING → COMPENSATING    (explicit rejection received)
EXECUTED        → CONFIRM_PENDING
CONFIRM_PENDING → COMMITTED       (commit receipt received)
CONFIRM_PENDING → UNCERTAIN       (timeout elapsed)
UNCERTAIN       → LOCKED          (resolution: lock exists, execute not sent)
UNCERTAIN       → EXECUTED        (resolution: execution succeeded)
UNCERTAIN       → ROLLED_BACK     (resolution: nothing was executed)
UNCERTAIN       → COMPENSATING    (resolution: partial execution occurred)
COMPENSATING    → ROLLED_BACK     (all compensation legs succeeded)
COMPENSATING    → DISPUTED        (compensation leg failed; requires manual intervention)
COMMITTED       → DISPUTED        (post-settlement dispute)
EXPIRED         (terminal — no further transitions)
ROLLED_BACK     (terminal — no further transitions)
COMMITTED       (terminal — only via DISPUTED, which is administrative)
```

---

## 5. Message Schema Specification (JSON)

All APEX messages are JSON objects conforming to the following schemas. All timestamps are RFC 3339 with microsecond precision and explicit UTC offset. All monetary amounts are strings representing decimal values to avoid floating-point imprecision.

### 5.1 APEX Envelope (all messages)

```json
{
  "$schema": "https://apex-protocol.org/schemas/v1/envelope.json",
  "apex_version": "1.0.0",
  "envelope_id": "<UUID v7>",
  "message_type": "<see §5.x>",
  "created_at": "2024-11-15T14:23:45.123456Z",
  "expires_at": "2024-11-15T14:24:15.123456Z",
  "sender": {
    "institution_id": "<BIC or APEX-registered identifier>",
    "node_id": "<specific processing node within institution>",
    "participant_role": "INITIATOR | ACCEPTOR | INTERMEDIARY | CUSTODIAN | WITNESS"
  },
  "recipient": {
    "institution_id": "<BIC or APEX-registered identifier>",
    "node_id": "<specific processing node, or null for institution-wide routing>"
  },
  "routing": {
    "priority": "URGENT | HIGH | NORMAL | BATCH",
    "network_path": ["<institution_id>", "..."],
    "max_hops": 8
  },
  "security": {
    "signature_algorithm": "Ed25519",
    "signature": "<base64url-encoded signature over canonical JSON body>",
    "signing_key_id": "<key fingerprint>",
    "encryption_algorithm": "X25519-ChaCha20-Poly1305",
    "encrypted": false
  },
  "delivery": {
    "requires_cdp_ack": true,
    "cdp_ack_timeout_ms": 30000,
    "cdp_ack_endpoint": "https://node.institution.example/apex/cdp/ack",
    "retry_policy": {
      "max_attempts": 5,
      "backoff_strategy": "EXPONENTIAL_JITTER",
      "initial_delay_ms": 500,
      "max_delay_ms": 30000,
      "jitter_factor": 0.3
    }
  },
  "correlation": {
    "transaction_id": "<UUID v7 — primary transaction identifier>",
    "idempotency_key": "<SHA3-256 of deterministic business parameters>",
    "saga_id": "<UUID v7 — null for single-leg transactions>",
    "leg_sequence": 1,
    "parent_transaction_id": "<UUID v7 or null>",
    "batch_id": "<UUID v7 or null>"
  },
  "body": { }
}
```

### 5.2 Lock Request (LOCK_REQ)

```json
{
  "message_type": "LOCK_REQ",
  "body": {
    "debiting_account": {
      "account_identifier": "<IBAN | account_number | crypto_address>",
      "account_type": "IBAN | BBAN | CRYPTO | VIRTUAL",
      "currency": "<ISO 4217 or crypto ticker>",
      "institution_id": "<BIC>"
    },
    "amount": {
      "value": "1500.00",
      "currency": "USD",
      "minor_units": 2
    },
    "lock_duration_seconds": 120,
    "purpose": {
      "code": "GDDS | SVCS | TRFD | CDDP | LOAN | ...",
      "reference": "<merchant or payee reference string>",
      "regulatory_purpose_code": "<jurisdiction-specific code or null>"
    },
    "merchant": {
      "id": "<merchant_id>",
      "name": "Acme Electronics",
      "category_code": "5734",
      "terminal_id": "<terminal_id>",
      "location": {
        "country": "US",
        "city": "New York",
        "coordinates": { "lat": 40.7128, "lon": -74.0060 }
      }
    },
    "risk_signals": {
      "device_fingerprint": "<hash>",
      "ip_address": "<client IP or null for POS>",
      "velocity_check_passed": true,
      "fraud_score": 0.02
    }
  }
}
```

### 5.3 Lock Acknowledgement (LOCK_ACK)

```json
{
  "message_type": "LOCK_ACK",
  "body": {
    "lock_reference": "<UUID v7 — unique reference for this specific lock>",
    "locked_amount": {
      "value": "1500.00",
      "currency": "USD"
    },
    "available_balance_after_lock": "3240.50",
    "lock_expires_at": "2024-11-15T14:25:45.123456Z",
    "lock_status": "GRANTED | PARTIAL | DENIED",
    "partial_lock_reason": null,
    "custodian_attestation": {
      "attestation_id": "<UUID v7>",
      "signature": "<Ed25519 signature over lock_reference + locked_amount + lock_expires_at>",
      "signing_key_id": "<key fingerprint>"
    }
  }
}
```

### 5.4 Lock Rejection (LOCK_REJ)

```json
{
  "message_type": "LOCK_REJ",
  "body": {
    "rejection_code": "INSUFFICIENT_FUNDS | ACCOUNT_FROZEN | DAILY_LIMIT_EXCEEDED | AML_HOLD | ACCOUNT_NOT_FOUND | CURRENCY_MISMATCH | ...",
    "rejection_message": "Human-readable description",
    "retry_permitted": false,
    "retry_after_seconds": null,
    "available_balance": "230.00",
    "daily_limit_remaining": null
  }
}
```

### 5.5 Execute Request (EXEC_REQ)

```json
{
  "message_type": "EXEC_REQ",
  "body": {
    "lock_reference": "<UUID v7 — from LOCK_ACK>",
    "lock_attestation": "<custodian_attestation from LOCK_ACK>",
    "crediting_account": {
      "account_identifier": "<IBAN | account_number | crypto_address>",
      "account_type": "IBAN | BBAN | CRYPTO | VIRTUAL",
      "currency": "<ISO 4217 or crypto ticker>",
      "institution_id": "<BIC>"
    },
    "amount": {
      "value": "1500.00",
      "currency": "USD"
    },
    "fx_conversion": null,
    "settlement_instruction": {
      "settlement_method": "RTGS | DNS | CRYPTO_ON_CHAIN | INTERNAL",
      "settlement_date": "2024-11-15",
      "settlement_window": "IMMEDIATE | SAME_DAY | T1 | T2"
    },
    "remittance_information": {
      "structured": {
        "creditor_reference_type": "SCOR | RADM | ...",
        "creditor_reference": "INV-2024-001234"
      },
      "unstructured": "Payment for invoice INV-2024-001234"
    }
  }
}
```

### 5.6 Execute Acknowledgement (EXEC_ACK)

```json
{
  "message_type": "EXEC_ACK",
  "body": {
    "execution_reference": "<UUID v7>",
    "credited_amount": {
      "value": "1500.00",
      "currency": "USD"
    },
    "creditor_balance_after": "5750.00",
    "executed_at": "2024-11-15T14:23:46.789012Z",
    "execution_proof": {
      "proof_id": "<UUID v7>",
      "proof_type": "LEDGER_ENTRY | BLOCKCHAIN_TX_HASH | SETTLEMENT_RECEIPT",
      "proof_data": "<ledger entry hash or blockchain tx hash>",
      "signature": "<Ed25519 signature over execution_reference + credited_amount + executed_at>",
      "signing_key_id": "<key fingerprint>"
    }
  }
}
```

### 5.7 Confirm Request (CONFIRM_REQ)

```json
{
  "message_type": "CONFIRM_REQ",
  "body": {
    "lock_reference": "<UUID v7>",
    "execution_reference": "<UUID v7>",
    "execution_proof": "<from EXEC_ACK>",
    "commit_instruction": "COMMIT_DEBIT",
    "final_amount": {
      "value": "1500.00",
      "currency": "USD"
    }
  }
}
```

### 5.8 Commit Receipt (COMMIT_RCPT)

```json
{
  "message_type": "COMMIT_RCPT",
  "body": {
    "commit_reference": "<UUID v7>",
    "committed_at": "2024-11-15T14:23:47.001234Z",
    "debitor_balance_after": "3240.50",
    "settlement_reference": "<clearing house reference>",
    "commit_attestation": {
      "attestation_id": "<UUID v7>",
      "signature": "<Ed25519 signature over all references + committed_at>",
      "signing_key_id": "<key fingerprint>"
    },
    "receipt_for_customer": {
      "transaction_id": "<UUID v7>",
      "amount": "1500.00",
      "currency": "USD",
      "merchant": "Acme Electronics",
      "timestamp": "2024-11-15T14:23:47.001234Z",
      "auth_code": "<6-char alphanumeric>",
      "last_four": "4242"
    }
  }
}
```

### 5.9 State Query (STATE_QRY)

```json
{
  "message_type": "STATE_QRY",
  "body": {
    "query_transaction_id": "<UUID v7>",
    "query_idempotency_key": "<SHA3-256>",
    "querying_institution": "<BIC>",
    "reason": "TIMEOUT_RESOLUTION | RECONCILIATION | DISPUTE | AUDIT",
    "known_last_state": "EXECUTE_PENDING",
    "known_last_state_at": "2024-11-15T14:23:45.000000Z"
  }
}
```

### 5.10 State Response (STATE_RSP)

```json
{
  "message_type": "STATE_RSP",
  "body": {
    "queried_transaction_id": "<UUID v7>",
    "current_state": "EXECUTED",
    "state_history": [
      {
        "state": "INITIATED",
        "entered_at": "2024-11-15T14:23:44.000000Z",
        "actor": "<institution_id>"
      },
      {
        "state": "LOCKED",
        "entered_at": "2024-11-15T14:23:44.500000Z",
        "actor": "<institution_id>"
      },
      {
        "state": "EXECUTED",
        "entered_at": "2024-11-15T14:23:46.789012Z",
        "actor": "<institution_id>"
      }
    ],
    "execution_proof": "<from EXEC_ACK if applicable>",
    "response_attestation": {
      "signature": "<Ed25519 over current_state + queried_transaction_id>",
      "signing_key_id": "<key fingerprint>"
    }
  }
}
```

### 5.11 Compensation Request (COMP_REQ)

```json
{
  "message_type": "COMP_REQ",
  "body": {
    "compensation_reason": "TIMEOUT_NO_EXECUTION | EXECUTION_FAILED | SAGA_PARTIAL_FAILURE | CUSTOMER_CANCEL | FRAUD_DETECTED",
    "compensation_type": "LOCK_RELEASE | CREDIT_REVERSAL | FULL_UNWIND",
    "lock_reference": "<UUID v7 or null>",
    "execution_reference": "<UUID v7 or null>",
    "original_amount": {
      "value": "1500.00",
      "currency": "USD"
    },
    "compensation_deadline": "2024-11-15T14:30:00.000000Z",
    "saga_context": {
      "saga_id": "<UUID v7>",
      "completed_legs": [1, 2],
      "failed_leg": 3,
      "total_legs": 4
    }
  }
}
```

### 5.12 CDP Acknowledgement (CDP_ACK)

This is the application-level acknowledgement that goes beyond TCP ACK. It confirms that the message was not merely received at the network layer, but was *processed and persisted* by the application.

```json
{
  "message_type": "CDP_ACK",
  "body": {
    "acknowledged_envelope_id": "<UUID v7>",
    "acknowledged_message_type": "LOCK_REQ",
    "acknowledgement_type": "RECEIVED | PROCESSED | PERSISTED | REJECTED",
    "persistence_confirmation": {
      "database_commit_id": "<UUID v7>",
      "persisted_at": "2024-11-15T14:23:44.200000Z"
    },
    "processing_result": "SUCCESS | QUEUED | DUPLICATE_DETECTED | VALIDATION_FAILED",
    "duplicate_info": null,
    "acknowledgement_signature": "<Ed25519 signature>",
    "signing_key_id": "<key fingerprint>"
  }
}
```

---

## 6. Idempotency & Deduplication Engine

### 6.1 The Idempotency Key

The idempotency key is a SHA3-256 hash computed deterministically from the *business parameters* of the transaction, independent of any assigned transaction ID. This ensures that even if the initiating system assigns a different UUID on retry (due to system restart or state loss), the acceptor can still detect the duplicate.

**Components of the Idempotency Key Input (ordered, pipe-delimited):**

```
SHA3-256(
  debiting_account_identifier    |
  crediting_account_identifier   |
  amount_value                   |
  amount_currency                |
  purpose_reference              |
  initiating_institution_id      |
  date_bucket                    |  <- YYYY-MM-DD, prevents cross-day collisions for recurring payments
  merchant_terminal_id           |  <- or empty string if absent
  customer_initiated_at_truncated_to_minute  <- truncated to minute to allow for clock drift
)
```

### 6.2 Idempotency Store Requirements

All APEX-conformant acceptors MUST maintain an idempotency store with the following characteristics:

1. **Durability:** The store MUST be written to durable storage (WAL-committed) before returning CDP_ACK with `PERSISTED`
2. **Retention:** Idempotency records MUST be retained for a minimum of 72 hours from the transaction's terminal state
3. **Lookup:** O(1) average lookup time by idempotency key
4. **Atomicity:** The idempotency record and the transaction record MUST be written in the same atomic database transaction

### 6.3 Idempotency Response Behavior

When an acceptor receives a message whose idempotency key matches an existing record:

| Existing State | Incoming Message Type | Required Response |
|---|---|---|
| `INITIATED` → `LOCKED` | `LOCK_REQ` | Return cached `LOCK_ACK` immediately |
| `LOCKED` → `EXECUTED` | `EXEC_REQ` | Return cached `EXEC_ACK` immediately |
| `EXECUTED` → `COMMITTED` | `CONFIRM_REQ` | Return cached `COMMIT_RCPT` immediately |
| `ROLLED_BACK` | Any | Return `IDEMPOTENCY_TERMINAL_ROLLBACK` error |
| `COMMITTED` | Any non-query | Return `IDEMPOTENCY_TERMINAL_COMMIT` error |
| In-progress | Same message | Return current state; do not re-process |

### 6.4 Content-Based Deduplication

Beyond idempotency keys, APEX mandates a content-based deduplication check for a trailing window of 24 hours. This catches the failure mode (Class F7) where a retry system assigns a *new* UUID but the business parameters are identical, indicating a user-initiated duplicate rather than a system retry.

When content-based deduplication detects a match:
- Return `DUPLICATE_BUSINESS_TRANSACTION` error with reference to the original transaction
- Include the original transaction's state and partial receipt data
- Log the duplicate attempt with full forensic detail for fraud analysis

---

## 7. Confirmed Delivery Protocol (CDP)

TCP guarantees delivery to the socket buffer. It offers no guarantee that the receiving *application* has processed, validated, or persisted the message. APEX CDP extends acknowledgement semantics to the application layer.

### 7.1 CDP Flow

```
Sender                                    Receiver
  │                                          │
  │──── [TCP SYN, TLS Handshake] ──────────►│
  │◄─── [TCP ACK, TLS Complete] ────────────│
  │                                          │
  │──── APEX Message (envelope_id: X) ─────►│
  │◄─── TCP ACK (kernel-level only) ────────│  ← NOT sufficient
  │                                          │
  │                                          │ [Application validates]
  │                                          │ [Database WAL commit]
  │◄─── CDP_ACK (ack_type: PERSISTED) ──────│  ← Required
  │                                          │
  │ [Sender removes from retry queue]        │
  │ [Advances local state machine]           │
```

### 7.2 CDP Timeout and Re-send

If a CDP_ACK is not received within `cdp_ack_timeout_ms` (as specified in the envelope's `delivery` block):

1. The sender re-transmits the *identical* message (same `envelope_id`, same `transaction_id`, same `idempotency_key`)
2. Re-transmission follows the `retry_policy` backoff schedule
3. After `max_attempts` without CDP_ACK, the transaction is placed into `UNCERTAIN` state
4. The Uncertainty Resolution Framework (§8) is invoked

### 7.3 CDP_ACK Types

| Type | Meaning | Sender Action |
|---|---|---|
| `RECEIVED` | Message arrived at application layer; processing not yet begun | Await `PROCESSED` or timeout |
| `PROCESSED` | Message validated and accepted; persistence in progress | Await `PERSISTED` or timeout |
| `PERSISTED` | Message durably written; processing complete | Advance state machine; no retry needed |
| `REJECTED` | Message rejected for protocol or validation reasons | Do NOT retry same message; examine rejection reason |

### 7.4 CDP_ACK Deduplication

The receiver MUST respond with CDP_ACK to *every* copy of a re-transmitted message, even if the idempotency store already holds the result. This is critical: the sender may have missed a previous CDP_ACK. The CDP_ACK for a duplicate MUST return `processing_result: DUPLICATE_DETECTED` and MUST include the original processing result.

---

## 8. Timeout & Uncertainty Resolution Framework

### 8.1 Hierarchical Timeout Tiers

```
┌─────────────────────────────────────────────────────────────┐
│  TIER 1: TERMINAL DISPLAY TIMEOUT          500 ms - 2 s     │
│  POS/ATM local display; no network yet                       │
├─────────────────────────────────────────────────────────────┤
│  TIER 2: CDP ACK TIMEOUT                   2 s - 30 s       │
│  Per-message application acknowledgement                     │
├─────────────────────────────────────────────────────────────┤
│  TIER 3: PHASE COMPLETION TIMEOUT          30 s - 120 s     │
│  Complete phase (LOCK, EXECUTE, CONFIRM) must finish         │
├─────────────────────────────────────────────────────────────┤
│  TIER 4: TRANSACTION COMPLETION TIMEOUT    120 s - 300 s    │
│  Entire transaction (all phases) must reach terminal state   │
├─────────────────────────────────────────────────────────────┤
│  TIER 5: LOCK HOLD MAXIMUM                 15 min - 2 hr    │
│  Maximum duration a fund lock may be held                    │
├─────────────────────────────────────────────────────────────┤
│  TIER 6: SETTLEMENT WINDOW                 hours - 2 days   │
│  Time from authorization to settlement clearing              │
└─────────────────────────────────────────────────────────────┘
```

### 8.2 The UNCERTAIN State Protocol

Upon entering `UNCERTAIN` state, the following procedure is MANDATORY:

**Step 1 — Query All Known Participants (T+0)**
Send `STATE_QRY` to every institution that was addressed during the transaction. Queries are sent in parallel. Maximum query timeout: 60 seconds.

**Step 2 — Evaluate Responses**

| Scenario | Action |
|---|---|
| All parties report `NO_RECORD` | Transaction never started at any party → safe to retry |
| Debiting custodian reports `LOCKED`; acceptor reports `NO_RECORD` | Execute instruction was never received → re-send EXEC_REQ with original idempotency key |
| Debiting custodian reports `LOCKED`; acceptor reports `EXECUTED` | Confirmation was lost → re-send CONFIRM_REQ |
| Debiting custodian reports `COMMITTED`; receipt exists | Transaction succeeded → return success; no retry |
| Partial responses (some parties unreachable) | Escalate to Tier-2 resolution after 60-second wait |

**Step 3 — Tier-2 Resolution (if Step 2 inconclusive)**
Engage a designated Dispute Resolution Node (DRN) — a mutually-trusted third party registered with both institutions. The DRN queries all parties and issues a binding resolution instruction.

**Step 4 — Fail-Safe Compensation**
If resolution cannot be achieved within `transaction_completion_timeout`, issue `COMP_REQ` with reason `TIMEOUT_NO_EXECUTION`. The principle of Definite Resolution (Axiom I) requires eventual `ROLLED_BACK` if `COMMITTED` cannot be confirmed.

---

## 9. Two-Phase Commit with Saga Compensation

### 9.1 Why Pure 2PC Is Insufficient for Distributed Finance

Traditional Two-Phase Commit (2PC) requires all participants to hold locks during the prepare phase. In financial systems spanning multiple institutions, holding cross-institutional locks for more than a few hundred milliseconds creates unacceptable latency and deadlock risk. APEX employs a *hybrid* approach: 2PC within a single institution's domain, and Saga compensation across institutional boundaries.

### 9.2 The APEX Saga Pattern

A saga is a sequence of local transactions, each of which publishes events or sends messages that trigger the next step. Each step has a corresponding *compensating transaction* that semantically (though not always technically) undoes the effect of the forward transaction.

```
Saga: International Wire Transfer
─────────────────────────────────
Leg 1: Debit originator account (Originating Bank)
  Compensating: Credit originator account

Leg 2: Debit correspondent account (Originating Bank → Correspondent)
  Compensating: Credit correspondent account

Leg 3: Credit correspondent account (Correspondent → Beneficiary Bank)
  Compensating: Debit correspondent account

Leg 4: Credit beneficiary account (Beneficiary Bank)
  Compensating: Debit beneficiary account
```

### 9.3 Saga Rollback Ordering

When leg N fails, legs N-1, N-2, ... 1 are compensated in *reverse order*. Each compensation MUST complete successfully before the preceding leg is compensated. A compensation failure enters `DISPUTED` state and requires human intervention or DRN arbitration.

### 9.4 Saga Timeout Management

Each leg carries its own timeout tier. The saga-level timeout is the sum of all leg timeouts plus a coordination buffer:

```
saga_timeout = Σ(leg_i_timeout) + (n_legs × coordination_buffer_seconds)
```

If the saga-level timeout expires, all completed legs are compensated immediately regardless of pending legs.

---

## 10. Network Resilience & Connectivity Degradation

### 10.1 Connectivity States

APEX recognizes four connectivity states that POS/ATM/mobile clients may experience:

| State | Description | Maximum Transaction Age for Offline Auth |
|---|---|---|
| `FULL` | Bidirectional, low-latency connection | N/A — online always |
| `DEGRADED` | High latency (>500ms) or packet loss (>1%) | N/A — online with retries |
| `INTERMITTENT` | Connection drops and recovers | N/A — buffer and retry |
| `OFFLINE` | No connectivity | See §10.2 |

### 10.2 Offline Authorization (Store-and-Forward)

For scenarios where a terminal loses connectivity entirely (e.g., network outage, infrastructure failure), APEX permits limited offline authorization subject to strict constraints:

**Permitted Conditions:**
- Terminal has a valid, unexpired offline authorization certificate from the acquiring institution
- Transaction amount does not exceed the terminal's offline limit
- Transaction is not flagged as high-risk by local fraud models
- Terminal's offline transaction counter does not exceed the batch limit

**Offline Transaction Record:**
The terminal creates a fully-formed APEX message (LOCK_REQ through CONFIRM_REQ) locally, signing it with its offline certificate, and queues it for transmission.

**Reconnection Behavior:**
Upon reconnection, the terminal transmits all queued transactions in chronological order. Each is processed with idempotency semantics. If a queued transaction is rejected upon reconnection (e.g., insufficient funds that have since been depleted), the rejection is logged and the merchant is notified. The customer receives a post-authorization chargeback notice.

**Maximum Offline Duration:** 4 hours from first offline transaction. After this period, the terminal MUST refuse further offline transactions and display "ONLINE REQUIRED."

### 10.3 Slow Connection Adaptive Behavior

When connectivity is in `DEGRADED` state:

1. **CDP ACK timeout is extended** proportionally to observed RTT (up to 4× normal)
2. **Message payload is compressed** using LZ4 before transmission
3. **Phase confirmations are pipelined** — EXECUTE may be sent before LOCK_ACK CDP_ACK is received, with rollback preparation pre-loaded
4. **Priority escalation** — degraded-connection transactions are flagged `priority: HIGH` to receive preferential queuing at receiving nodes

---

## 11. POS & ATM Terminal Specifics

### 11.1 POS Terminal Behavioral Requirements

**Pre-transaction:**
- Terminal MUST verify its clock is synchronized within 5 seconds of a trusted NTP source
- Terminal MUST verify its APEX node certificate is valid and not within 24 hours of expiry
- Terminal MUST perform a connectivity health-check (synthetic STATUS_PING) before displaying the payment prompt

**During transaction:**
- Terminal MUST display a "PROCESSING" indicator within 200ms of customer payment gesture
- Terminal MUST NOT allow the customer to remove card/phone/wrist until CDP_ACK `PERSISTED` is received
- Terminal MUST display a non-dismissible "PLEASE WAIT — DO NOT REMOVE CARD" message during processing

**Upon COMMITTED:**
- Terminal MUST print/display receipt only upon receipt of COMMIT_RCPT
- Receipt MUST include auth_code, amount, timestamp, and last-four digits

**Upon UNCERTAIN or timeout:**
- Terminal MUST display "PLEASE WAIT — VERIFYING TRANSACTION" (NOT "DECLINED")
- Terminal MUST NOT prompt customer to retry until uncertainty is resolved
- Terminal MUST NOT display any amount-related message until resolution
- Terminal MUST attempt active state resolution (§8) before displaying any outcome
- Only upon confirmed ROLLED_BACK: display "PAYMENT NOT PROCESSED — PLEASE TRY AGAIN"
- Only upon confirmed COMMITTED: display "PAYMENT APPROVED"

**Prevention of Double-Tap:**
- Terminal MUST maintain a 5-second lockout after any payment gesture
- During lockout, any additional payment gesture is silently ignored and logged
- Terminal MUST generate new idempotency key only if explicitly restarting the transaction after confirmed ROLLED_BACK

### 11.2 ATM Behavioral Requirements

**Cash Dispensing:**
The uniquely destructive failure mode of ATMs is dispensing cash without receiving confirmation — or receiving confirmation without dispensing cash.

**Pre-dispense lock:**
Cash shall be locked in the dispense mechanism BEFORE the COMMIT_RCPT is sent. The dispense completion signal from the physical mechanism is incorporated into the COMMIT_RCPT generation. If the mechanism jams, ROLLED_BACK is issued and no debit occurs.

**Post-dispense failure:**
If the physical mechanism reports dispense success but the network is unavailable to confirm, the terminal stores the dispense record with a hardware-signed attestation and transmits upon reconnection within maximum 15 minutes. If unable to transmit within 15 minutes, the terminal initiates an alert to the acquiring institution's operations center.

**Partial dispense:**
If the mechanism dispenses a partial amount (hardware fault), the terminal issues a COMP_REQ for the undispensed portion and provides a receipt noting the dispensed amount versus the requested amount.

---

## 12. Cryptographic Asset Integration

### 12.1 On-Chain Settlement

For transactions settled on public blockchains, APEX extends the standard flow:

The `execution_proof` in EXEC_ACK carries `proof_type: BLOCKCHAIN_TX_HASH` with the transaction hash as `proof_data`. The CONFIRM_REQ cannot be sent until the blockchain transaction has received a minimum number of confirmations as specified by the asset's confirmation policy:

| Asset Class | Minimum Confirmations | Estimated Wait |
|---|---|---|
| Bitcoin (BTC) | 3 | ~30 minutes |
| Ethereum (ETH) | 12 | ~2.5 minutes |
| Stablecoins (ERC-20) | 12 | ~2.5 minutes |
| Lightning Network | 0 (instant finality) | <1 second |
| Solana | 1 (finality) | ~0.4 seconds |

### 12.2 Off-Chain / Custodial Crypto Transfers

For transfers between custodied wallets within the same institution or between APEX-registered crypto custodians, the flow is identical to traditional transfers. The `account_identifier` uses the custodian's internal account ID, and the `account_type` is `VIRTUAL`.

### 12.3 Cross-Asset Conversion

When a transaction involves currency conversion (fiat-to-crypto, crypto-to-fiat, or crypto-to-crypto), an additional `FX_LOCK_REQ`/`FX_LOCK_ACK` phase precedes the standard LOCK phase. The FX rate is locked for the duration of the transaction, and the rate lock reference is included in subsequent messages.

---

## 13. Reconciliation & Audit Trail

### 13.1 The Append-Only Audit Log

Every APEX participant MUST maintain an append-only audit log in which every state transition is recorded as an immutable entry. The log is a hash chain: each entry contains the SHA3-256 of the previous entry, creating a tamper-evident sequence.

**Audit Log Entry Schema:**

```json
{
  "entry_id": "<UUID v7>",
  "prev_entry_hash": "<SHA3-256 of previous entry>",
  "entry_hash": "<SHA3-256 of this entry's content + prev_entry_hash>",
  "transaction_id": "<UUID v7>",
  "state_from": "EXECUTE_PENDING",
  "state_to": "EXECUTED",
  "transition_at": "2024-11-15T14:23:46.789012Z",
  "actor_institution": "<BIC>",
  "actor_node": "<node_id>",
  "trigger_message_envelope_id": "<UUID v7>",
  "trigger_message_type": "EXEC_ACK",
  "financial_effect": {
    "account": "<account_identifier>",
    "direction": "CREDIT",
    "amount": "1500.00",
    "currency": "USD"
  },
  "entry_signature": "<Ed25519 signature over all fields>",
  "signing_key_id": "<key fingerprint>"
}
```

### 13.2 End-of-Day Reconciliation

APEX mandates an automated end-of-day reconciliation process between each pair of transacting institutions:

1. Each institution generates a reconciliation report covering all transactions in terminal states within the settlement day
2. Reports are exchanged via `RECON_REQ`/`RECON_RSP` messages
3. Discrepancies are flagged and escalated to the DRN within 2 hours
4. Net settlement amounts are computed and submitted to the clearing house

### 13.3 Real-Time Discrepancy Detection

In addition to end-of-day reconciliation, APEX requires *real-time discrepancy detection* for transactions involving amounts exceeding jurisdiction-specific thresholds. Upon each `COMMIT_RCPT`, both parties immediately compare their recorded amounts and confirm mathematical consistency. Any variance of more than 1 minor unit triggers an automatic dispute.

---

## 14. Security Architecture

### 14.1 Transport Security

All APEX communications MUST use TLS 1.3 or higher with the following cipher suite preferences:
- `TLS_AES_256_GCM_SHA384` (primary)
- `TLS_CHACHA20_POLY1305_SHA256` (fallback)

Mutual TLS (mTLS) is MANDATORY for all inter-institutional communications. Certificate pinning is REQUIRED for POS and ATM terminals.

### 14.2 Message-Level Signatures

Independent of transport-level security, every APEX message MUST be signed at the application layer using Ed25519. This ensures that messages cannot be forged or altered even if transport security is compromised (e.g., by a malicious intermediary or a TLS inspection proxy).

### 14.3 Key Management

- All APEX signing keys are registered in the APEX Public Key Infrastructure (APEX-PKI)
- Keys have a maximum validity of 1 year
- Key revocation MUST be propagated to all registered participants within 1 hour
- Hardware Security Modules (HSMs) are REQUIRED for custodian-level signing operations

### 14.4 Replay Attack Prevention

The combination of `envelope_id` (UUID v7, time-ordered) and `expires_at` (maximum 5 minutes in the future) prevents replay attacks. Receivers MUST reject any message whose `expires_at` is in the past.

---

## 15. Interoperability with ISO 20022 & Legacy Systems

### 15.1 APEX-to-ISO 20022 Gateway

For institutions that have implemented ISO 20022 but not APEX, a gateway component translates between the two:

- APEX `LOCK_REQ` → ISO 20022 `pain.001` (Payment Initiation)
- APEX `LOCK_ACK` → ISO 20022 `pain.002` (Payment Status Report)
- APEX `COMMIT_RCPT` → ISO 20022 `camt.054` (Bank-to-Customer Debit/Credit Notification)

The gateway MUST maintain APEX state machine semantics internally, even when communicating with ISO 20022 endpoints that are stateless.

### 15.2 SWIFT MT Message Support

Legacy SWIFT MT messages (MT103, MT202, etc.) are supported via a translation layer that wraps MT message content within APEX envelopes. The translation layer is responsible for idempotency enforcement and state management, as MT messages carry no native idempotency semantics.

---

## 16. Conformance Levels

| Level | Name | Requirements |
|---|---|---|
| **L1** | Basic | JSON schema validation; idempotency keys; CDP_ACK |
| **L2** | Standard | L1 + State machine; timeout hierarchy; uncertainty resolution |
| **L3** | Full | L2 + Saga compensation; cryptographic signatures; audit chain |
| **L4** | Enterprise | L3 + HSM signing; real-time reconciliation; DRN integration |
| **L4-Crypto** | Crypto | L3 + on-chain settlement; multi-signature wallet integration |

---

## 17. Error Codes Reference

| Code | Category | Description |
|---|---|---|
| `APEX-001` | Protocol | Invalid envelope structure |
| `APEX-002` | Protocol | Message expired (past expires_at) |
| `APEX-003` | Protocol | Invalid signature |
| `APEX-004` | Protocol | Unknown message type |
| `APEX-010` | Idempotency | Duplicate idempotency key — returning cached response |
| `APEX-011` | Idempotency | Duplicate business transaction detected |
| `APEX-012` | Idempotency | Transaction in terminal COMMITTED state — no further operations |
| `APEX-013` | Idempotency | Transaction in terminal ROLLED_BACK state — no further operations |
| `APEX-020` | Lock | Insufficient funds |
| `APEX-021` | Lock | Account frozen |
| `APEX-022` | Lock | Daily limit exceeded |
| `APEX-023` | Lock | AML hold applied |
| `APEX-024` | Lock | Lock reference not found |
| `APEX-025` | Lock | Lock expired |
| `APEX-030` | Execution | Crediting account not found |
| `APEX-031` | Execution | Currency mismatch |
| `APEX-032` | Execution | FX lock expired |
| `APEX-033` | Execution | Execution proof invalid |
| `APEX-040` | Confirmation | Lock reference mismatch |
| `APEX-041` | Confirmation | Execution reference mismatch |
| `APEX-042` | Confirmation | Amount mismatch between lock and execution |
| `APEX-050` | Saga | Compensation failed — manual intervention required |
| `APEX-051` | Saga | Saga timeout exceeded |
| `APEX-060` | Network | CDP_ACK timeout |
| `APEX-061` | Network | Max retries exceeded |
| `APEX-062` | Network | Participant unreachable |
| `APEX-070` | Uncertainty | Resolution query failed — no responses |
| `APEX-071` | Uncertainty | Conflicting state responses from participants |
| `APEX-080` | Reconciliation | Amount discrepancy detected |
| `APEX-081` | Reconciliation | Missing transaction in counterparty report |

---

## 18. Glossary

**Atomicity:** The property whereby a transaction either fully completes or has no effect. There is no partial execution.

**CDP:** Confirmed Delivery Protocol. APEX's application-layer acknowledgement mechanism that extends beyond TCP ACK.

**Compensation:** The reverse of a forward transaction step, used in saga patterns to undo completed work when a later step fails.

**DRN:** Dispute Resolution Node. A mutually-trusted third party that arbitrates uncertain or disputed transactions.

**Idempotency:** The property whereby executing an operation multiple times produces the same result as executing it once.

**Lock:** A reservation of funds that prevents them from being used for other purposes while a transaction is in progress.

**Saga:** A sequence of local transactions with corresponding compensating transactions, used for distributed operations that cannot use traditional locking.

**Settlement:** The final transfer of funds between institutions, as distinct from authorization (locking).

**State Machine:** A formal model of computation consisting of states, transitions, and guards that precisely defines all valid behaviors.

**UNCERTAIN:** A transient state in which the outcome of a transaction cannot be determined without active querying of participants.

**WAL:** Write-Ahead Log. A database technique ensuring durability by writing changes to a log before applying them to the main data store.

---

*APEX Protocol Specification v1.0.0 — End of Document*
*This specification is released under Creative Commons Attribution 4.0 International (CC BY 4.0)*

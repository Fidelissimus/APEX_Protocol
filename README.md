# APEX Protocol — Atomic Payment EXchange Protocol

> A behavioral financial transaction protocol designed to eliminate ambiguity in distributed payment systems through deterministic state transitions, cryptographic verification, and application-layer delivery guarantees.

---

## Overview

APEX (Atomic Payment EXchange Protocol) is a distributed transaction protocol that defines **how financial systems behave under failure, uncertainty, and partial network conditions**.

Unlike traditional standards such as ISO 20022, which primarily define message formats, APEX defines:

- Transaction **state machine semantics**
- **Idempotency and deduplication rules**
- Application-level **delivery confirmation (CDP)**
- Formal **failure classification**
- Cross-institution **saga-based compensation**
- Cryptographically verifiable **audit trails**

The goal of APEX is to ensure that every transaction deterministically resolves to either:

- `COMMITTED` (success), or  
- `ROLLED_BACK` (no effect)

No transaction remains permanently in an unknown state.

---

## Why APEX Exists

Modern financial systems suffer from a well-known class of issues:

- Double charging due to retry ambiguity
- Lost confirmations causing inconsistent UI states (e.g., POS "declined" while funds are debited)
- Partial failures across institutions
- Lack of deterministic rollback behavior
- Weak application-layer delivery guarantees beyond TCP acknowledgements

APEX addresses these by introducing a **strict behavioral contract across all participating systems**.

---

## Core Principles

APEX is built on the following foundational principles:

- **Deterministic resolution** — every transaction must end in a known terminal state
- **Idempotent execution** — retries must never create duplicate effects
- **Cryptographic accountability** — all state transitions are signed and verifiable
- **Hierarchical timeout handling** — uncertainty is explicitly modeled and resolved
- **Lock–Execute–Confirm lifecycle** — structured financial execution pipeline
- **Audit immutability** — all actions are append-only and tamper-evident

---

## Key Features

- Transaction state machine with formal transitions
- Confirmed Delivery Protocol (CDP) beyond TCP-level ACKs
- Idempotency key system based on deterministic business parameters
- Saga-based compensation for multi-institution workflows
- Distributed reconciliation and audit chain
- Support for legacy systems (ISO 20022, SWIFT MT)
- Crypto and fiat interoperability

---

## High-Level Transaction Flow

1. **Lock** — funds are reserved at the debiting institution  
2. **Execute** — funds are credited at the receiving institution  
3. **Confirm** — transaction is permanently committed  

If any step fails or times out, APEX enters a controlled **uncertainty resolution phase**, ensuring eventual convergence to a terminal state.

---

## Specification

The full technical specification is available here:

👉 [APEX_SPECIFICATION.md](./APEX_SPECIFICATION.md)

It includes:

- Full state machine definition
- JSON message schemas
- CDP protocol design
- Failure taxonomy
- Idempotency engine
- Saga compensation model
- Security and cryptography layer
- POS / ATM behavior rules
- Interoperability with ISO 20022

---

## Conformance Levels

| Level | Description |
|------|------------|
| L1 | Basic schema + idempotency |
| L2 | State machine + CDP |
| L3 | Full protocol + cryptographic signing |
| L4 | Enterprise + reconciliation + DRN |
| L4-Crypto | Blockchain settlement support |

---

## Use Cases

- Card payment processing systems
- Banking backend transaction engines
- Cross-border remittance platforms
- ATM / POS infrastructure
- Digital wallet systems
- Crypto custodial settlement layers

---

## Status

**Version:** 1.0.0  
**Maturity:** Technical specification (pre-implementation standard proposal)  
**License:** CC BY 4.0  

---

## Contributing

This protocol is currently in specification stage. Discussion, feedback, and formal review are welcome.

---

## License

This project is licensed under the Creative Commons Attribution 4.0 International (CC BY 4.0).

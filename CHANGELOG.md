# Changelog

All notable changes to the APEX specification and its reference implementation. Versions follow [Semantic Versioning](https://semver.org/).

## [1.1.0] — 2026-12-11

This release fixes defects found in a technical review of v1.0.0. APEX is still a pre-implementation proposal, so some changes are breaking on purpose.

### Breaking
- **State machine:** removed `EXPIRED` (now a custodian lock state) and `DISPUTED` (replaced by `ESCALATED`, which always leaves through a signed DRN ruling). `COMMITTED` and `ROLLED_BACK` are now the only terminal states and have no outgoing transitions.
- **Idempotency key:** now a random 256-bit value persisted by the initiator, not a hash of business fields. Duplicate detection for business content moved to a separate `business_fingerprint` with an explicit override.
- **Signatures:** cover the whole envelope (RFC 8785 JCS), not only the body. Non-integer JSON numbers are forbidden in signed content.
- **Messages:** removed balance disclosures (`available_balance*`, `creditor_balance_after`, `debitor_balance_after`). Removed `LOCK_ACK.lock_status`; a `LOCK_ACK` now always means the lock was granted.
- **Network resilience:** removed the pipelining of EXECUTE before the lock is acknowledged (§10.3), because it violated Axiom V.

### Added
- Separate custodian (lock) and acceptor (execution) state machines (§4.3–4.4).
- Transitions `UNCERTAIN → COMMITTED`, `CONFIRM_PENDING → COMPENSATING`, `LOCKED → COMPENSATING`, `INITIATED → ROLLED_BACK`.
- Fencing `STATE_QRY` (§8.4) and failure classes F9 (late arrival) and F10 (initiator loss).
- Lock guarantee and acceptor-side confirm (§9.2); partial capture (§9.3).
- Write-ahead rule (§3.4) and the receive pipeline order (§7.1).
- Normative timeout inequalities (§8.2), with defaults that satisfy them.
- Messages `EXEC_REJ`, `CONFIRM_REJ`, `COMP_ACK`, `APEX_ERROR`, `STATUS_PING/PONG`, `RECON_REQ/RSP`, `DRN_RULING`, `AUDIT_CHECKPOINT/COSIGN`, and portable signed attestations (§5.3).
- Error codes `APEX-005…009`, `APEX-014`, `APEX-026…029`, `APEX-034/035`, `APEX-043`, `APEX-052`, `APEX-072`.
- Witness-cosigned audit checkpoints (§13.2), HTTP binding (§7.6), HPKE encryption profile (§14.2), data-minimisation rules (§14.6).
- ISO 8583 mapping. ISO 20022 mapping corrected to `pacs.*` for interbank flows, plus the UETR rule.
- POS pending-slip behaviour so the customer's wait is bounded; ATM role mapping.
- `reference/`: Python reference implementation, fault-injection simulator, chaos runner and conformance tests.

### Changed
- Crypto finality table is now based on finality and non-normative. Custodians publish their own policies.
- Offline authorisation is restated as a declared, bounded exception to Axiom V.
- Conformance levels aligned between README and spec. Signatures are required at every level.

## [1.0.0]
- Initial specification.

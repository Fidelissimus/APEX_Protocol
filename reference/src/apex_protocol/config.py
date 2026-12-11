"""Timing profile and the timeout inequalities of spec §8.2."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import ConfigurationError

MAX_ENVELOPE_LIFETIME_S = 300.0
MAX_LOCK_DURATION_S = 7200.0


@dataclass(frozen=True)
class TimingProfile:
    """All protocol timers (spec §8.1). Defaults satisfy §8.2."""

    cdp_ack_timeout_s: float = 5.0
    max_attempts: int = 4
    initial_delay_s: float = 0.5
    max_delay_s: float = 4.0
    jitter_factor: float = 0.3
    phase_timeout_s: float = 30.0
    transaction_completion_timeout_s: float = 120.0
    customer_wait_limit_s: float = 60.0
    resolution_window_s: float = 300.0
    exec_safety_margin_s: float = 60.0
    lock_duration_s: float = 900.0
    envelope_lifetime_s: float = 60.0
    clock_skew_s: float = 5.0
    dedup_window_s: float = 120.0
    network_latency_s: float = 0.01

    def backoff_delay(self, attempt: int) -> float:
        """Nominal (pre-jitter) delay after failed attempt number ``attempt`` (1-based)."""
        return min(self.max_delay_s, self.initial_delay_s * (2 ** (attempt - 1)))

    def cdp_budget(self) -> float:
        """Worst-case time ``B`` the CDP retransmission loop can take (spec §8.2)."""
        delays = sum(self.backoff_delay(i) for i in range(1, self.max_attempts))
        return self.max_attempts * self.cdp_ack_timeout_s + delays * (1 + self.jitter_factor)

    def violations(self) -> list[str]:
        """Return a human-readable list of violated constraints (empty if valid)."""
        problems: list[str] = []
        budget = self.cdp_budget()
        if budget > self.phase_timeout_s:
            problems.append(f"(1) CDP budget {budget:.2f}s > phase_timeout {self.phase_timeout_s}s")
        if 3 * self.phase_timeout_s > self.transaction_completion_timeout_s:
            problems.append("(2) 3 x phase_timeout > transaction_completion_timeout")
        needed = self.transaction_completion_timeout_s + self.resolution_window_s + self.exec_safety_margin_s
        if needed > self.lock_duration_s:
            problems.append(f"(3) completion + resolution + margin = {needed}s > lock_duration {self.lock_duration_s}s")
        if not budget <= self.envelope_lifetime_s <= MAX_ENVELOPE_LIFETIME_S:
            problems.append(f"(4) need CDP budget {budget:.2f}s <= envelope lifetime {self.envelope_lifetime_s}s <= 300s")
        if self.lock_duration_s > MAX_LOCK_DURATION_S:
            problems.append("lock_duration exceeds 7200s")
        if self.clock_skew_s > 5.0:
            problems.append("clock skew tolerance exceeds 5s")
        if self.max_attempts < 1:
            problems.append("max_attempts must be >= 1")
        return problems

    def validate(self) -> "TimingProfile":
        """Raise :class:`ConfigurationError` if any §8.2 inequality fails; return self."""
        problems = self.violations()
        if problems:
            raise ConfigurationError("; ".join(problems))
        return self

    @property
    def min_lock_duration_s(self) -> float:
        """Smallest lock duration a custodian accepts under inequality (3)."""
        return self.transaction_completion_timeout_s + self.resolution_window_s + self.exec_safety_margin_s

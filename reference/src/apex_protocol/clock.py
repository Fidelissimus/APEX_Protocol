"""Clocks and RFC 3339 timestamp handling (spec §5.1 rule 4).

All protocol code reads time through a :class:`Clock` so that the simulator
can run hours of protocol time deterministically in milliseconds.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


def format_ts(moment: datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` in UTC."""
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(text: str) -> datetime:
    """Parse a strict APEX timestamp; raises ``ValueError`` if malformed."""
    if not isinstance(text, str) or not _TS_RE.match(text):
        raise ValueError(f"invalid APEX timestamp: {text!r}")
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


class Clock(Protocol):
    """Source of the current time, plus a way to wait."""

    def now(self) -> datetime:
        """Return the current aware UTC time."""

    def sleep(self, seconds: float) -> None:
        """Block (or, in simulation, advance time) for ``seconds``."""


class SystemClock:
    """Wall-clock time."""

    def now(self) -> datetime:
        """Return the real current UTC time."""
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        """Really sleep."""
        if seconds > 0:
            time.sleep(seconds)


class SimClock:
    """Deterministic simulated clock. ``sleep`` advances time instantly.

    Listeners registered with :meth:`on_advance` are called after every
    advance; the simulated network uses this to deliver delayed messages.
    """

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 3, 15, 14, 0, 0, tzinfo=timezone.utc)
        self._listeners: list[Callable[[datetime], None]] = []
        self._advancing = False

    def now(self) -> datetime:
        """Return the simulated time."""
        return self._now

    def sleep(self, seconds: float) -> None:
        """Advance simulated time by ``seconds``."""
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        """Move time forward and notify listeners (re-entrant advances are not re-notified)."""
        if seconds < 0:
            raise ValueError("time cannot go backwards")
        self._now += timedelta(seconds=seconds)
        if self._advancing:
            return
        self._advancing = True
        try:
            for listener in list(self._listeners):
                listener(self._now)
        finally:
            self._advancing = False

    def on_advance(self, listener: Callable[[datetime], None]) -> None:
        """Register a callback invoked with the new time after each advance."""
        self._listeners.append(listener)

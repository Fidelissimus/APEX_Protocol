"""Exact monetary amounts (spec §5.1 rule 3).

Amounts travel as ``{"value": "<decimal string>", "currency": "<code>"}`` and
are held internally as integer minor units, so no floating point is ever used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: ISO 4217 exponents for common fiat currencies plus registered crypto-assets.
CURRENCY_EXPONENTS: dict[str, int] = {
    "USD": 2, "EUR": 2, "GBP": 2, "CHF": 2, "CAD": 2, "AUD": 2, "CNY": 2,
    "INR": 2, "SAR": 2, "AED": 2, "EGP": 2, "SGD": 2, "HKD": 2, "SEK": 2,
    "NOK": 2, "DKK": 2, "ZAR": 2, "BRL": 2, "MXN": 2, "TRY": 2,
    "JPY": 0, "KRW": 0, "CLP": 0, "ISK": 0,
    "BHD": 3, "KWD": 3, "OMR": 3, "JOD": 3, "TND": 3,
    "BTC": 8, "ETH": 18, "USDC": 6, "USDT": 6, "SOL": 9,
}

_VALUE_RE = re.compile(r"^(0|[1-9][0-9]*)(\.[0-9]+)?$")


class AmountError(ValueError):
    """Raised for malformed amounts or unsupported currencies."""


@dataclass(frozen=True, order=True)
class Amount:
    """A non-negative amount in integer minor units of ``currency``."""

    currency: str
    minor: int

    def __post_init__(self) -> None:
        if self.currency not in CURRENCY_EXPONENTS:
            raise AmountError(f"unsupported currency {self.currency!r}")
        if not isinstance(self.minor, int) or self.minor < 0:
            raise AmountError("amount must be a non-negative integer of minor units")

    @property
    def exponent(self) -> int:
        """Number of fractional digits for this currency."""
        return CURRENCY_EXPONENTS[self.currency]

    @classmethod
    def parse(cls, value: str, currency: str) -> "Amount":
        """Parse a decimal string that has exactly the currency's fractional digits."""
        if currency not in CURRENCY_EXPONENTS:
            raise AmountError(f"unsupported currency {currency!r}")
        if not isinstance(value, str) or not _VALUE_RE.match(value):
            raise AmountError(f"malformed amount value {value!r}")
        exponent = CURRENCY_EXPONENTS[currency]
        whole, _, fraction = value.partition(".")
        if len(fraction) != exponent:
            raise AmountError(f"{currency} amounts need exactly {exponent} fractional digits, got {value!r}")
        return cls(currency, int(whole + fraction) if exponent else int(whole))

    @classmethod
    def from_wire(cls, data: Any) -> "Amount":
        """Build from the wire object ``{"value", "currency"}``."""
        if not isinstance(data, dict):
            raise AmountError("amount must be an object")
        return cls.parse(data.get("value"), data.get("currency"))

    def to_wire(self) -> dict[str, str]:
        """Return the wire object."""
        return {"value": self.value_str(), "currency": self.currency}

    def value_str(self) -> str:
        """Decimal string with exactly ``exponent`` fractional digits."""
        if self.exponent == 0:
            return str(self.minor)
        digits = str(self.minor).rjust(self.exponent + 1, "0")
        return f"{digits[:-self.exponent]}.{digits[-self.exponent:]}"

    def __add__(self, other: "Amount") -> "Amount":
        self._same(other)
        return Amount(self.currency, self.minor + other.minor)

    def __sub__(self, other: "Amount") -> "Amount":
        self._same(other)
        return Amount(self.currency, self.minor - other.minor)

    def _same(self, other: "Amount") -> None:
        if other.currency != self.currency:
            raise AmountError("currency mismatch")

    def __str__(self) -> str:
        return f"{self.value_str()} {self.currency}"

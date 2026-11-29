"""Currency pairs: how they are written, and the few facts about one the platform needs.

A pair is written ``EUR/USD``: one unit of the **base** currency (EUR) priced in the **quote**
currency (USD). Buying the pair buys the base and sells the quote. Quantities are whole units
of the base currency.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

_PAIR = re.compile(r"^([A-Z]{3})[/.]([A-Z]{3})$")
VENUE = "IDEALPRO"  # IBKR's spot forex venue, and the venue name in instrument IDs


class PairError(ValueError):
    """Not a currency pair the platform can use."""


@dataclass(frozen=True, order=True)
class Pair:
    base: str
    quote: str

    @classmethod
    def parse(cls, text: str) -> Pair:
        m = _PAIR.match(str(text).strip().upper())
        if not m or m.group(1) == m.group(2):
            raise PairError(f"{text!r} isn't a currency pair: write it like EUR/USD")
        return cls(m.group(1), m.group(2))

    @property
    def symbol(self) -> str:
        """``EUR/USD``: how the platform and NautilusTrader write it."""
        return f"{self.base}/{self.quote}"

    @property
    def slug(self) -> str:
        """``EURUSD``: for file names."""
        return f"{self.base}{self.quote}"

    @property
    def currencies(self) -> tuple[str, str]:
        return (self.base, self.quote)

    @property
    def price_precision(self) -> int:
        """Decimal places the pair is quoted to: 5, or 3 when the quote currency is yen."""
        return 3 if self.quote == "JPY" else 5

    @property
    def pip(self) -> Decimal:
        """One pip: 0.0001 for most pairs, 0.01 for yen pairs. For display only: the smallest
        price step comes from the venue's contract (IBKR's is half a pip for the majors)."""
        return Decimal(1).scaleb(-(self.price_precision - 1))

    def __str__(self) -> str:
        return self.symbol


def is_pair(text: str) -> bool:
    return bool(_PAIR.match(str(text).strip().upper()))

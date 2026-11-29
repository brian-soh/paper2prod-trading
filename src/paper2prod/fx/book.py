"""The forex book: what the account holds in each currency.

Spot forex is an exchange of two currencies, so a fill moves two balances: buying 100,000
EUR/USD at 1.10 adds 100,000 euros and takes away 110,000 US dollars. The balances are the
truth. A "position" in a pair is only a tally of the units bought and sold in it, kept so the
platform knows what an exit may close; it is never added to the balances.

**Flat** means every pair's tally is zero. A flat book can still hold a balance in a currency
that is not the account's base currency: a closed EUR/USD round trip leaves its profit or loss
in US dollars. That is the **residue**. It is reported and measured in the base currency at the
platform's latest rates; nothing here converts it.

Everything is ``Decimal``. The book knows nothing about NautilusTrader.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import Rates

ZERO = Decimal(0)


@dataclass
class FxBook:
    base: str  # the account's base currency
    balances: dict[str, Decimal] = field(default_factory=dict)
    positions: dict[str, int] = field(default_factory=dict)  # pair -> units, signed
    commission_paid: Decimal = ZERO  # in the base currency

    @classmethod
    def starting(cls, base: str, cash: Decimal) -> FxBook:
        return cls(base, {base: Decimal(cash)})

    def position(self, pair: Pair | str) -> int:
        return self.positions.get(str(pair), 0)

    def on_fill(
        self,
        pair: Pair,
        side: str,
        units: int,
        price: Decimal,
        cost: Decimal,
        cost_currency: str | None = None,
        cost_in_base: Decimal | None = None,
    ) -> None:
        """Apply one fill. ``cost`` is what it was charged, in ``cost_currency`` (the base
        currency unless the broker says otherwise); ``cost_in_base`` is that amount in the
        base currency, for the running total."""
        if side not in ("buy", "sell") or units <= 0 or price <= 0:
            raise ValueError("a fill needs a side, positive units and a positive price")
        sign = 1 if side == "buy" else -1
        self._move(pair.base, sign * Decimal(units))
        self._move(pair.quote, -sign * Decimal(units) * price)
        self._move(cost_currency or self.base, -cost)
        in_base = cost if cost_currency in (None, self.base) else cost_in_base
        self.commission_paid += in_base if in_base is not None else ZERO
        left = self.position(pair) + sign * units
        if left:
            self.positions[pair.symbol] = left
        else:
            self.positions.pop(pair.symbol, None)

    def _move(self, currency: str, amount: Decimal) -> None:
        self.balances[currency] = self.balances.get(currency, ZERO) + amount

    @property
    def flat(self) -> bool:
        return not self.positions

    def residue(self) -> dict[str, Decimal]:
        """Balances in currencies other than the base, when flat. Empty while a position is
        open: then a non-base balance is part of that position, not a leftover."""
        if not self.flat:
            return {}
        return {c: v for c, v in sorted(self.balances.items()) if c != self.base and v != 0}

    def equity(self, rates: Rates) -> Decimal:
        """Every balance, measured in the base currency at the latest mids."""
        return sum(
            (rates.convert(v, c, self.base) for c, v in self.balances.items() if v != 0), ZERO
        )

    def exposure(self, rates: Rates) -> dict[str, Decimal]:
        """Each non-base balance's value in the base currency (signed)."""
        return {
            c: rates.convert(v, c, self.base)
            for c, v in sorted(self.balances.items())
            if c != self.base and v != 0
        }

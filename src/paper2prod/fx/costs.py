"""Forex commission and the odd-lot penalty, in ``Decimal``, from ``costs.yaml``'s ``forex:``.

This module knows nothing about NautilusTrader; backtests use it through ``paper2prod.fx.fees``.

- **Commission:** ``max(commission_rate x trade value, min_per_order)``, per order. At small
  sizes the minimum is the whole cost, so it is always charged.
- **Odd lot:** an order whose trade value is under ``odd_lot_below`` doesn't reach the venue's
  main book and fills at a worse price. That is charged as ``odd_lot_penalty_bps`` of the trade
  value. A paper account's simulated fills don't show it, so the model must.

Both are worked out in ``forex.currency`` (the currency your broker states them in) and charged
in the account's base currency. Every number is yours to fill; none is a default in code.

**Cost levels** (the same three as stocks):

- ``none``: no commission, no odd-lot penalty, and market orders fill at the midpoint.
- ``1x``: commission with its minimum, the odd-lot penalty, and the spread from the quotes.
- ``2x``: double commission, double the penalty, another half spread on every fill (limit
  orders included), plus a one-tick slip on market orders (set in the fill model).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from paper2prod.config import ForexCosts
from paper2prod.costs import CostLevel, CostsError

ZERO = Decimal(0)
BPS = Decimal(10_000)


@dataclass(frozen=True)
class FxOrderCost:
    """One order's cost so far, in ``forex.currency``."""

    commission: Decimal = ZERO
    odd_lot: Decimal = ZERO

    @property
    def total(self) -> Decimal:
        return self.commission + self.odd_lot


class FxCommissionModel:
    def __init__(self, costs: ForexCosts) -> None:
        missing = costs.missing()
        if missing:
            raise CostsError(
                "costs.yaml: " + ", ".join(missing) + " not set. Fill them in from your "
                "broker's forex commission page, or run at --costs none."
            )
        self.costs = costs
        self.currency: str = costs.currency

    def is_odd_lot(self, value: Decimal) -> bool:
        return value < self.costs.odd_lot_below

    def order_cost(self, value: Decimal, level: CostLevel) -> FxOrderCost:
        """The cost of an order with this trade value (in ``forex.currency``)."""
        if level == "none" or value <= 0:
            return FxOrderCost()
        if level not in ("1x", "2x"):
            raise ValueError(f"unknown cost level {level!r}")
        c = self.costs
        times = 2 if level == "2x" else 1
        commission = max(c.commission_rate * value, c.min_per_order)
        odd = value * c.odd_lot_penalty_bps / BPS if self.is_odd_lot(value) else ZERO
        return FxOrderCost(commission * times, odd * times)

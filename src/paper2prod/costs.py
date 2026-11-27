"""IBKR commissions and fees, in ``Decimal``, from ``config/costs.yaml``.

This module knows nothing about NautilusTrader. Backtests use it through
``paper2prod.backtest.fees``; Gate 3 will compare live commissions against the same numbers.

**Fixed:** ``min(max(per_share x shares, min_per_order), max_pct_of_trade x trade value)``.
The cap applies last, so a tiny order of a cheap stock pays the percentage cap, not the minimum.

**Tiered:** the per-share rate comes from the tier your month-to-date share volume is in
*before* the order (counted within the backtest run). The same minimum and cap apply, and
``pass_through_per_share`` (exchange and clearing fees) is added after the cap.

**Sell fees** (SEC fee and FINRA TAF) apply to sales only, and are rounded up to the cent.

Commissions are rounded to the cent, half up. Check both formulas against your own IBKR
commission page: the numbers in ``costs.yaml`` are yours to fill, never defaults in code.

**Cost levels** (for the Gate 1 cost-stress test):

- ``none``: no commission or fees, and market orders fill at the midpoint (the half spread
  is credited back).
- ``1x``: the model above; market orders pay the spread by filling at the bid or ask.
- ``2x``: double commission and fees, plus another half spread on market orders (so twice the
  spread), plus Nautilus's one-tick slippage (set in the fill model, not here).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Literal

from paper2prod.config import CostsConfig

CostLevel = Literal["none", "1x", "2x"]
COST_LEVELS: tuple[str, ...] = ("none", "1x", "2x")
CENT = Decimal("0.01")
ZERO = Decimal(0)


class CostsError(Exception):
    """costs.yaml is missing a value the backtest needs."""


def _cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _cents_up(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class FillCost:
    """The cost of one order (or the part filled so far), split by kind."""

    commission: Decimal = ZERO  # IBKR commission, pass-through fees included
    sell_fees: Decimal = ZERO  # SEC fee + FINRA TAF
    spread: Decimal = ZERO  # half-spread credit (none) or extra half spread (2x)

    @property
    def total(self) -> Decimal:
        return self.commission + self.sell_fees + self.spread


class CommissionModel:
    """Commission and fees for one order, per ``costs.yaml``."""

    def __init__(self, costs: CostsConfig) -> None:
        self.costs = costs
        self.schedule = costs.schedule
        if costs.currency != "USD":
            raise CostsError(f"costs.yaml currency is {costs.currency}; only USD is supported")
        if self.schedule == "fixed":
            f = costs.fixed
            self._require(f.per_share, "fixed.per_share")
            self._require(f.min_per_order, "fixed.min_per_order")
        else:
            t = costs.tiered
            if not t.tiers:
                raise CostsError("costs.yaml: tiered.tiers is empty; copy the tiers from IBKR")
            if t.tiers[-1].up_to_shares_per_month is not None:
                raise CostsError("costs.yaml: the last tier needs up_to_shares_per_month: null")
            self._require(t.min_per_order, "tiered.min_per_order")

    @staticmethod
    def _require(value, name: str) -> None:
        if value is None:
            raise CostsError(
                f"costs.yaml: {name} is not set. Fill it in from IBKR's commission page for "
                "your account, or run at --costs none."
            )

    @property
    def sell_fees_configured(self) -> bool:
        s = self.costs.sell_fees
        return s.sec_fee_rate is not None or s.finra_taf_per_share is not None

    def tier_rate(self, month_shares_before: int) -> Decimal:
        for tier in self.costs.tiered.tiers:
            bound = tier.up_to_shares_per_month
            if bound is None or month_shares_before < bound:
                return tier.per_share
        raise AssertionError("unreachable: the last tier is open-ended")

    def commission(self, shares: int, price: Decimal, *, month_shares_before: int = 0) -> Decimal:
        """IBKR commission for one order of ``shares`` at average ``price``."""
        if shares <= 0:
            return ZERO
        value = price * shares
        if self.schedule == "fixed":
            f = self.costs.fixed
            raw = max(f.per_share * shares, f.min_per_order)
            if f.max_pct_of_trade is not None:
                raw = min(raw, f.max_pct_of_trade * value)
            return _cents(raw)
        t = self.costs.tiered
        raw = max(self.tier_rate(month_shares_before) * shares, t.min_per_order)
        if t.max_pct_of_trade is not None:
            raw = min(raw, t.max_pct_of_trade * value)
        if t.pass_through_per_share is not None:
            raw += t.pass_through_per_share * shares
        return _cents(raw)

    def sell_fees(self, shares: int, price: Decimal) -> Decimal:
        """SEC fee and FINRA TAF on a sale, each rounded up to the cent."""
        if shares <= 0:
            return ZERO
        s = self.costs.sell_fees
        total = ZERO
        if s.sec_fee_rate is not None:
            total += _cents_up(s.sec_fee_rate * price * shares)
        if s.finra_taf_per_share is not None:
            taf = s.finra_taf_per_share * shares
            if s.finra_taf_max_per_trade is not None:
                taf = min(taf, s.finra_taf_max_per_trade)
            total += _cents_up(taf)
        return total

    def order_cost(
        self,
        *,
        shares: int,
        price: Decimal,
        is_sell: bool,
        level: CostLevel,
        half_spread: Decimal = ZERO,
        crosses_spread: bool = True,
        month_shares_before: int = 0,
    ) -> FillCost:
        """The full cost of an order (or its filled part) at a cost level.

        ``half_spread`` is half the quoted spread when the order filled; ``crosses_spread`` is
        True for market orders, which pay the spread, and False for resting limit orders.
        """
        if level == "none":
            credit = -(half_spread * shares) if crosses_spread else ZERO
            return FillCost(spread=_cents(credit))
        if level not in ("1x", "2x"):
            raise ValueError(f"unknown cost level {level!r}")
        commission = self.commission(shares, price, month_shares_before=month_shares_before)
        fees = self.sell_fees(shares, price) if is_sell else ZERO
        if level == "1x":
            return FillCost(commission=commission, sell_fees=fees)
        extra = half_spread * shares if crosses_spread else ZERO
        return FillCost(commission=commission * 2, sell_fees=fees * 2, spread=_cents(extra))


def requires_costs(level: str) -> bool:
    """Whether a cost level needs costs.yaml filled in."""
    return level != "none"

"""Run metrics from the daily equity rows and the fills.

Money stays ``Decimal`` and is stored as a string. Ratios (Sharpe, drawdown, win rate) are
floats: they're statistics, not amounts. Sharpe is computed on daily returns, annualised by
√252, with no risk-free rate.

A *trade* is a round trip: from flat, through any number of fills, back to flat. Its return is
its profit after every cost divided by what it bought.
"""

from __future__ import annotations

import math
from decimal import Decimal
from itertools import pairwise
from typing import Any

ZERO = Decimal(0)
TRADING_DAYS = 252


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def round_trips(fills: list[dict]) -> list[dict]:
    """Each trip from flat back to flat, long or short.

    A fill that takes the position through zero (long to short in one order, in replication
    mode) ends one trip and starts the next: its value and cost are split by shares.
    """
    trips, position = [], 0
    bought = sold = costs = ZERO
    opened = None

    def add(side: str, value: Decimal, cost: Decimal) -> None:
        nonlocal bought, sold, costs
        if side == "buy":
            bought += value
        else:
            sold += value
        costs += cost

    for f in fills:
        shares, side = f["shares"], f["side"]
        signed = shares if side == "buy" else -shares
        value, cost = f["value"], f["total_cost"]
        closing = min(shares, abs(position)) if position * signed < 0 else 0
        if closing:
            part_value, part_cost = value * closing / shares, cost * closing / shares
            add(side, part_value, part_cost)
            position += closing if side == "buy" else -closing
            value, cost, shares = value - part_value, cost - part_cost, shares - closing
            if position == 0:
                trips.append(
                    {
                        "opened": opened,
                        "closed": f["session"],
                        "bought": bought,
                        "pnl": sold - bought - costs,
                    }
                )
        if shares:  # opens a trip, or adds to the open one
            if position == 0:
                bought = sold = costs = ZERO
                opened = f["session"]
            add(side, value, cost)
            position += shares if side == "buy" else -shares
    return trips


def compute(
    daily: list[dict],
    fills: list[dict],
    *,
    starting_cash: Decimal,
    blocked: dict[str, int],
    forced_flattens: int,
    not_flat_sessions: int,
) -> dict[str, Any]:
    equity = [starting_cash] + [d["equity"] for d in daily]
    end = equity[-1]
    returns = [float(b / a - 1) for a, b in pairwise(equity) if a != 0]
    sharpe = None
    if len(returns) >= 2:
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        if var > 0:
            sharpe = mean / math.sqrt(var) * math.sqrt(TRADING_DAYS)

    peak, max_dd = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            max_dd = min(max_dd, float(e / peak - 1))

    trips = round_trips(fills)
    wins = [t for t in trips if t["pnl"] > 0]
    trade_returns = [float(t["pnl"] / t["bought"]) for t in trips if t["bought"] > 0]
    traded = sum((f["value"] for f in fills), ZERO)
    commission = sum((f["commission"] for f in fills), ZERO)
    sell_fees = sum((f["sell_fees"] for f in fills), ZERO)
    spread = sum((f["spread"] for f in fills), ZERO)
    total_costs = sum((f["total_cost"] for f in fills), ZERO)
    sessions_traded = len({f["session"] for f in fills})

    return {
        "sessions": len(daily),
        "starting_cash": _money(starting_cash),
        "ending_equity": _money(end),
        "pnl": _money(end - starting_cash),
        "total_return": float(end / starting_cash - 1) if starting_cash else None,
        "sharpe": sharpe,
        "max_drawdown": max_dd,
        "trades": len(trips),
        "win_rate": len(wins) / len(trips) if trips else None,
        "avg_trade_bps": (sum(trade_returns) / len(trade_returns) * 1e4) if trade_returns else None,
        "fills": len(fills),
        "traded_value": _money(traded),
        "commission": _money(commission),
        "sell_fees": _money(sell_fees),
        "spread_adjustment": _money(spread),
        "total_costs": _money(total_costs),
        "commission_pct_of_traded": float(commission / traded) if traded else None,
        "sessions_traded": sessions_traded,
        "blocked_orders": dict(blocked),
        "forced_flattens": forced_flattens,
        "not_flat_sessions": not_flat_sessions,
    }

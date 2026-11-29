"""Auto-pause: block a strategy's new entries once its drawdown passes its promoted band.

The band is the trade-reshuffle test's auto-pause depth (a negative fraction, e.g. -0.086),
copied into the promotion record as ``setup.auto_pause_drawdown``. Drawdown here is measured
the same way: the fall from the highest equity so far, as a fraction of that peak, where the
strategy's equity is its budget (cash share x sizing capital) plus its result so far.

This module only measures and says "pause". Resuming is the user's decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.node.state import read_json, write_json

ZERO = Decimal(0)


@dataclass
class Curve:
    base: Decimal  # the strategy's budget when tracking started
    pnl: Decimal = ZERO  # result after costs, over every finished session
    peak: Decimal = ZERO  # the highest pnl reached (never below zero)

    def depth(self, today: Decimal = ZERO) -> Decimal:
        """The current drawdown as a negative fraction of the peak equity (0 at a new high)."""
        equity = self.base + self.pnl + today
        peak_equity = self.base + max(self.peak, self.pnl + today)
        if peak_equity <= 0:
            return ZERO
        return (equity - peak_equity) / peak_equity

    def close_day(self, today: Decimal) -> None:
        self.pnl += today
        self.peak = max(self.peak, self.pnl)

    def restart_from_here(self) -> None:
        """After the user resumes an auto-paused strategy, the band is measured from now."""
        self.peak = self.pnl


def band_of(promotion: dict[str, Any]) -> Decimal | None:
    """The promoted auto-pause depth as a negative Decimal fraction, or None if there is none."""
    raw = (promotion.get("setup") or {}).get("auto_pause_drawdown")
    if raw is None:
        return None
    band = Decimal(str(raw))
    return -abs(band) if band != 0 else None


def breached(depth: Decimal, band: Decimal | None) -> bool:
    return band is not None and depth <= band


def day_result(fills: list[dict], position: int = 0, mark: Decimal | None = None) -> Decimal:
    """One strategy's result for the session after costs, from its own fills.

    Shares still held are valued at ``mark``; a strategy is meant to be flat at the close.
    """
    total = ZERO
    for f in fills:
        value, cost = Decimal(str(f["value"])), Decimal(str(f["total_cost"]))
        total += (value if f["side"] == "sell" else -value) - cost
    if position and mark is not None:
        total += mark * position
    return total


def load_curves(path: Path) -> dict[str, Curve]:
    data = read_json(path) or {}
    return {
        sid: Curve(Decimal(c["base"]), Decimal(c["pnl"]), Decimal(c["peak"]))
        for sid, c in data.items()
    }


def save_curves(path: Path, curves: dict[str, Curve]) -> None:
    write_json(
        path,
        {
            sid: {"base": str(c.base), "pnl": str(c.pnl), "peak": str(c.peak)}
            for sid, c in curves.items()
        },
    )

"""What a run's page shows beyond the run's own record: its trades, its filled orders, its log
and what to check before trusting the numbers.

Read-only, from the files the run saved. The metrics themselves are never recomputed: a trade's
result comes from the same ``round_trips`` the run's metrics were made with.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.backtest.metrics import round_trips
from paper2prod.backtest.runs import Run

ZERO = Decimal(0)
NS = 1_000_000_000
PER_PAGE = 100
TABS = ("trades", "orders", "session", "logs", "figures", "code")
_MONEY = ("price", "value", "commission", "sell_fees", "odd_lot", "spread", "total_cost")


@dataclass
class Part:
    """The part of one fill that belongs to a trade (all of it, unless the fill crossed zero)."""

    fill: dict[str, Any]
    shares: int


@dataclass
class Trade:
    opened: str
    closed: str
    entered: datetime
    left: datetime
    side: str  # long | short
    shares: int
    entry: Decimal
    exit: Decimal
    costs: Decimal
    pnl: Decimal
    bps: float | None
    parts: list[Part] = field(default_factory=list)


@dataclass
class Order:
    at: datetime
    side: str
    shares: int
    price: Decimal
    value: Decimal
    costs: Decimal
    placed_by: str
    fills: int = 1


@dataclass
class Page:
    """One page of a long list."""

    rows: list
    total: int
    number: int
    pages: int


def paged(rows: list, number: int, size: int = PER_PAGE) -> Page:
    pages = max(1, -(-len(rows) // size))
    number = min(max(1, number), pages)
    return Page(rows[(number - 1) * size : number * size], len(rows), number, pages)


def _day(value: Any) -> str:
    return str(value)[:10]


def _when(ns: Any) -> datetime:
    return datetime.fromtimestamp(int(ns) / NS, tz=UTC)


def placed_by(tag: str) -> str:
    return "platform (flatten time)" if tag == "forced_flatten" else tag


def fills_of(frame) -> list[dict[str, Any]]:
    """The saved fills with their money as exact decimals again."""
    rows = frame.to_dict("records") if len(frame) else []
    for r in rows:
        r["shares"] = int(r["shares"])
        r["at"] = _when(r["ts"])
        r["placed_by"] = placed_by(r["tag"])
        for k in _MONEY:
            if k in r:
                r[k] = Decimal(str(r[k]))
    return rows


def _parts(fills: list[dict[str, Any]]) -> list[list[Part]]:
    """Which fills made each trade, split at zero exactly as ``round_trips`` splits them."""
    done: list[list[Part]] = []
    current: list[Part] = []
    position = 0
    for f in fills:
        shares = f["shares"]
        sign = 1 if f["side"] == "buy" else -1
        closing = min(shares, abs(position)) if position * sign < 0 else 0
        if closing:
            current.append(Part(f, closing))
            position += sign * closing
            if position == 0:
                done.append(current)
                current = []
        if shares - closing:
            current.append(Part(f, shares - closing))
            position += sign * (shares - closing)
    return done


def _average(parts: list[Part]) -> Decimal:
    n = sum(p.shares for p in parts)
    return sum((p.fill["price"] * p.shares for p in parts), ZERO) / n if n else ZERO


def trades_of(fills: list[dict[str, Any]]) -> list[Trade]:
    """Every trade, from flat back to flat, newest first."""
    out = []
    for trip, parts in zip(round_trips(fills), _parts(fills), strict=True):
        side = "long" if parts[0].fill["side"] == "buy" else "short"
        into = [p for p in parts if (p.fill["side"] == "buy") == (side == "long")]
        away = [p for p in parts if (p.fill["side"] == "buy") != (side == "long")]
        out.append(
            Trade(
                opened=_day(trip["opened"]),
                closed=_day(trip["closed"]),
                entered=parts[0].fill["at"],
                left=parts[-1].fill["at"],
                side=side,
                shares=sum(p.shares for p in into),
                entry=_average(into),
                exit=_average(away),
                costs=sum(
                    (p.fill["total_cost"] * p.shares / p.fill["shares"] for p in parts), ZERO
                ),
                pnl=trip["pnl"],
                bps=float(trip["pnl"] / trip["bought"]) * 1e4 if trip["bought"] > 0 else None,
                parts=parts,
            )
        )
    return out[::-1]


def orders_of(fills: list[dict[str, Any]]) -> list[Order]:
    """Every order that filled, newest first; an order filled in parts is one line."""
    by_order: dict[Any, list[dict[str, Any]]] = {}
    for n, f in enumerate(fills):
        by_order.setdefault(f.get("order_id") or n, []).append(f)
    out = []
    for group in by_order.values():
        n = sum(f["shares"] for f in group)
        out.append(
            Order(
                at=group[-1]["at"],
                side=group[0]["side"],
                shares=n,
                price=_average([Part(f, f["shares"]) for f in group]),
                value=sum((f["value"] for f in group), ZERO),
                costs=sum((f["total_cost"] for f in group), ZERO),
                placed_by=group[0]["placed_by"],
                fills=len(group),
            )
        )
    return out[::-1]


def risk_events(folder: Path) -> tuple[list[dict[str, Any]], str | None]:
    """The risk layer's events, newest first. Only runs made with ``--with-risk`` have a file."""
    path = folder / "risk_events.json"
    if not path.exists():
        return [], None
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        for r in rows:
            r["at"] = datetime.fromisoformat(r["at"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [], f"{path} can't be read ({type(exc).__name__})"
    return rows[::-1], None


@dataclass
class Check:
    state: str  # ok | warn | bad | info
    text: str
    href: str = ""
    link: str = ""


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def checks(run: Run, *, n_trials: int | None, validation=None) -> list[Check]:
    """What to know before trusting the numbers, problems first. Every warning the run recorded
    is here too, word for word."""
    out: list[Check] = []
    m = run.metrics or {}
    fx = run.asset_class == "fx"
    day = "forex day" if fx else "session"
    if run.synthetic:
        out.append(Check("warn", "SYNTHETIC data: generated bars, not market data"))
    if run.demo:
        out.append(Check("warn", "Demo strategy: it can never be promoted"))
    for w in run.warnings:
        if not (run.synthetic and w.startswith("SYNTHETIC")):
            out.append(Check("warn", w))
    if n_trials is not None and n_trials > 1:
        out.append(Check("warn", f"{n_trials} variants tried. The deflated Sharpe counts them all"))
    if run.status == "failed":
        out.append(Check("fail", "This run failed, so it has no results"))
    elif not run.metrics:
        out.append(Check("info", "Nothing to judge until it finishes"))
    if run.metrics:
        if not run.synthetic:
            out.append(Check("ok", "Real data"))
        if not run.bars_only:
            out.append(Check("ok", "Filled on bid and ask quotes"))
        if not run.replication_mode and not fx:
            out.append(Check("ok", "Long only, settled cash only"))
        if not m.get("blocked_orders"):
            out.append(Check("ok", "No orders blocked"))
        if not m.get("not_flat_sessions"):
            out.append(Check("ok", f"Flat at the end of every {day}"))
        if not run.git_dirty and not run.strategy_dirty:
            out.append(Check("ok", "Ran on committed code"))
    if validation is not None:
        r = validation.result or {}
        out.append(
            Check(
                "info",
                "A Gate 1 validation was judged on this run:",
                f"/reports/{validation.id}",
                f"{r.get('passed')} of {r.get('of')} rules met",
            )
        )
    return out


def variants_tried(run: Run, runs: list[Run], variants: int) -> int:
    """How many versions the deflated Sharpe would count, on this run's kind of data."""
    from paper2prod.validation.run import trials

    return trials(runs, data_kind=run.data_kind, n_variants=variants)["n_trials"]


def shade_from(published: str | None) -> str | None:
    """The day after which results count as after publication, as the validation reads it."""
    from paper2prod.research.overlap import period_end

    try:
        end: date | None = period_end(published)
    except ValueError:  # an impossible date typed in by hand
        return None
    return end.isoformat() if end else None

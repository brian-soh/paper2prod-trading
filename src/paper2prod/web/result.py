"""What a run's page shows beyond the run's own record: its trades, its filled orders, its log
and what to check before trusting the numbers.

Read-only, from the files the run saved. The metrics themselves are never recomputed: a trade's
result comes from the same ``round_trips`` the run's metrics were made with, and the returns by
year and month come from its saved daily equity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.backtest.metrics import TRADING_DAYS, round_trips
from paper2prod.backtest.runs import Run

ZERO = Decimal(0)
SHORTEST_YEAR = 250  # sessions in the shortest calendar years, such as 2023 and 2025
NS = 1_000_000_000
PER_PAGE = 100
TABS = ("trades", "orders", "session", "logs", "figures", "code")
SORTS = {"": "Newest first", "wins": "Biggest wins first", "losses": "Biggest losses first"}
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


def sorted_trades(trades: list[Trade], by: str) -> list[Trade]:
    """In the order asked for; trades with the same result stay newest first."""
    if by not in ("wins", "losses"):
        return trades
    return sorted(trades, key=lambda t: -t.pnl if by == "wins" else t.pnl)


@dataclass
class TradeFigures:
    wins: int
    losses: int
    avg_win: Decimal | None
    avg_loss: Decimal | None
    avg_win_bps: float | None
    avg_loss_bps: float | None
    profit_factor: Decimal | None  # None when no trade lost
    best: Trade
    worst: Trade
    losing_streak: int
    held: str


def _mean(values: list):
    return sum(values[1:], values[0]) / len(values) if values else None


def _held(t: timedelta) -> str:
    minutes = round(t.total_seconds() / 60)
    if minutes < 60:
        return f"{minutes} min" if minutes else "under a minute"
    if minutes < 24 * 60:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes / 1440:.1f} days"


def trade_figures(trades: list[Trade]) -> TradeFigures | None:
    """What the win rate alone doesn't say: how large the wins and losses were."""
    if not trades:
        return None
    won, lost = [t for t in trades if t.pnl > 0], [t for t in trades if t.pnl < 0]
    gross_loss = -sum((t.pnl for t in lost), ZERO)
    streak = longest = 0
    for t in reversed(trades):  # oldest first
        streak = streak + 1 if t.pnl < 0 else 0
        longest = max(longest, streak)
    return TradeFigures(
        wins=len(won),
        losses=len(lost),
        avg_win=_mean([t.pnl for t in won]),
        avg_loss=_mean([t.pnl for t in lost]),
        avg_win_bps=_mean([t.bps for t in won if t.bps is not None]),
        avg_loss_bps=_mean([t.bps for t in lost if t.bps is not None]),
        profit_factor=sum((t.pnl for t in won), ZERO) / gross_loss if gross_loss else None,
        best=max(trades, key=lambda t: t.pnl),
        worst=min(trades, key=lambda t: t.pnl),
        losing_streak=longest,
        held=_held(_mean([t.left - t.entered for t in trades])),
    )


def annual(total: float | None, sessions: int | None) -> float | None:
    """A whole run's return as a rate a year, compounded. The Gate 1 report uses this one too."""
    if total is None or not sessions or total <= -1:
        return None
    return (1 + total) ** (TRADING_DAYS / sessions) - 1


def a_year(metrics: dict[str, Any] | None) -> float | None:
    """The rate a year, for a run of a year or more. From a few weeks it would only mislead."""
    m = metrics or {}
    n = m.get("sessions") or 0
    return annual(m.get("total_return"), n) if n >= SHORTEST_YEAR else None


@dataclass
class Year:
    year: int
    total: float | None
    part: str  # "" for a whole year, else the dates it covers: "from May 1"
    months: list[float | None]  # January first; None where the run has no day


def _date(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%b} {d.day}"


def years_of(daily, starting_cash: str) -> list[Year]:
    """The return of each calendar year and month, from the equity at the end of each day."""
    days = [str(d)[:10] for d in daily.get("session", [])]
    equity = zip(days, daily.get("equity", []), strict=True)
    ends = {(int(d[:4]), int(d[5:7])): float(e) for d, e in equity}  # each month's last day
    out, before = [], float(starting_cash)
    for year in sorted({y for y, _ in ends}):
        opened, months = before, [None] * 12
        for m in range(12):
            if (year, m + 1) in ends:
                now = ends[year, m + 1]
                months[m] = now / before - 1 if before > 0 else None
                before = now
        # A year that only misses the holidays at either end is a whole one.
        part = []
        if days[0][:4] == str(year) and days[0][5:] > "01-07":
            part.append(f"from {_date(days[0])}")
        if days[-1][:4] == str(year) and days[-1][5:] < "12-24":
            part.append(f"to {_date(days[-1])}")
        out.append(Year(year, before / opened - 1 if opened > 0 else None, " ".join(part), months))
    return out


_SAME = (
    *("strategy", "symbol", "code_hash", "params", "start", "end", "snapshot_id", "synthetic"),
    *("starting_cash", "currency", "replication_mode", "bars_only"),
    *("git_commit", "git_diff_hash", "nautilus_version"),  # the platform's own code
)


def cost_levels(run: Run, runs: list[Run]) -> list[Run]:
    """This run and its twins at the other cost levels, cheapest first: everything else the same,
    the newest where a level has several. Empty when it has no twin, or no results of its own."""
    if run.status != "ok" or not run.metrics:
        return []

    def key(r: Run) -> list:
        # The risk layer's warning carries the hash of the limits it used.
        limits = next((w for w in r.warnings if "RISK LAYER ON" in w), None)
        return [*(getattr(r, k) for k in _SAME), limits]

    same = [r for r in runs if r.status == "ok" and r.metrics and key(r) == key(run)]
    # Two versions of costs.yaml are two different sets of costs. Level "none" uses neither.
    costs = run.costs_hash or next((r.costs_hash for r in same if r.costs_hash), None)
    same = [r for r in same if r.costs_hash in (None, costs) and r.cost_level != run.cost_level]
    out = [next((r for r in same if r.cost_level == lv), None) for lv in ("none", "1x", "2x")]
    twins = [r for r in out if r is not None]
    order = ("none", "1x", "2x").index
    return sorted([*twins, run], key=lambda r: order(r.cost_level)) if twins else []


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


def checks(run: Run, *, n_trials: int | None, validation=None, made_by=None) -> list[Check]:
    """What to know before trusting the numbers, problems first. Every warning the run recorded
    is here too, word for word. ``validation`` judged this run; ``made_by`` only ran it."""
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
    elif made_by is not None:
        text = "A Gate 1 validation made this run, but judged another one:"
        out.append(Check("info", text, f"/validations/{made_by.id}", "that validation"))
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

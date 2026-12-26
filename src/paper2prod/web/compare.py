"""Two or three runs side by side: which settings differ, their own figures, and their growth on
the days they share.

A run's figures are the ones it saved. Nothing here ranks runs or picks one: every variant tried
counts at Gate 1 whichever you prefer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.backtest.chart import ChartError, load_frames
from paper2prod.backtest.runs import Run
from paper2prod.web.result import a_year

MOST = 3
LETTERS = "ABC"
SAME = "same"


@dataclass
class Row:
    label: str
    cells: list[str]
    deltas: list[str]  # "" where there is nothing to say


@dataclass
class Comparison:
    runs: list[Run]
    base: int
    blocker: str | None = None  # why these runs can't share a chart or be subtracted
    notes: list[str] = field(default_factory=list)
    differ: list[Row] = field(default_factory=list)
    match: list[Row] = field(default_factory=list)
    result: list[Row] = field(default_factory=list)
    trading: list[Row] = field(default_factory=list)
    dates: tuple[str, str, int] | None = None  # the shared days
    chart: dict[str, Any] | None = None


def _returns(run: Run, folder: Path) -> dict[str, float]:
    """Each session's return, from the run's own daily equity."""
    daily = load_frames(run, folder).daily
    out: dict[str, float] = {}
    before = float(run.starting_cash)
    for day, equity in zip(daily.get("session", []), daily.get("equity", []), strict=True):
        now = float(equity)
        out[str(day)[:10]] = now / before - 1 if before else 0.0
        before = now
    return out


def _yes(v: bool) -> str:
    return "yes" if v else "no"


def _settings(run: Run) -> dict[str, str]:
    out = {f"{k}": str(v) for k, v in run.params.items()}
    return out | {
        "Strategy": run.strategy,
        "Symbol": run.symbol or "not recorded",
        "Dates": f"{run.start} → {run.end}",
        "Cost level": run.cost_level,
        "Commission plan": run.commission_plan or "—",
        "costs.yaml": run.costs_hash or "—",
        "Starting cash": f"{run.currency} {Decimal(run.starting_cash):,.2f}",
        "Data": "synthetic" if run.synthetic else "real",
        "Data snapshot": run.snapshot_id,
        "Filled on": "bars only" if run.bars_only else "quotes",
        "Replication mode": _yes(run.replication_mode),
        "Risk layer": _yes(bool((run.metrics or {}).get("risk"))),
        "Strategy code": run.code_hash,
        "Repo commit": (run.git_commit or "no git")[:12],
        "Uncommitted changes": _yes(run.git_dirty or run.strategy_dirty),
        "Paper2Prod": run.p2p_version,
        "NautilusTrader": run.nautilus_version,
    }


def telling_settings(runs_by: dict[str, list[Run]]) -> dict[str, str]:
    """For each run, the settings that tell it apart from the same strategy's other runs: those
    whose values differ, or that another run doesn't have."""
    out = {}
    for runs in runs_by.values():
        names = dict.fromkeys(k for r in runs for k in r.params)
        telling = [k for k in names if len({str(r.params.get(k, "\0")) for r in runs}) > 1]
        for r in runs:
            out[r.id] = ", ".join(f"{k}={r.params[k]}" for k in telling if k in r.params)
    return out


def _blocker(runs: list[Run]) -> str | None:
    if len({r.synthetic for r in runs}) > 1:
        return "one ran on real data and another on synthetic data"
    if len({r.asset_class for r in runs}) > 1:
        return "one is a stock run and another a forex run"
    return None


def _pct(v: float | None, signed: bool = True) -> str:
    return "—" if v is None else f"{v * 100:+.2f}%" if signed else f"{v * 100:.1f}%"


def _pts(d: float) -> str:
    return f"{d * 100:+.2f} pts"


def _figures(c: Comparison, comparable: bool) -> None:
    ms = [(r.metrics or {}) | {"a_year": a_year(r.metrics)} for r in c.runs]
    money = len({r.currency for r in c.runs}) == 1
    base = ms[c.base]

    def row(out: list[Row], label: str, key: str, show, delta=None) -> None:
        cells = [show(m.get(key), r) for m, r in zip(ms, c.runs, strict=True)]
        deltas = [""] * len(ms)
        if comparable and delta is not None and base.get(key) is not None:
            for i, m in enumerate(ms):
                if i != c.base and m.get(key) is not None:
                    d = float(m[key]) - float(base[key])
                    deltas[i] = SAME if abs(d) < 1e-12 else delta(d)
        out.append(Row(label, cells, deltas))

    def cash(v, r: Run) -> str:
        unit = "US$" if r.currency == "USD" else f"{r.currency} "
        return "—" if v is None else f"{unit}{Decimal(v):,.2f}"

    def number(v, _r) -> str:
        return "—" if v is None else f"{v:,}"

    in_money = (lambda d: f"{d:+,.2f}") if money else None
    count = lambda d: f"{d:+,.0f}"  # noqa: E731
    row(
        c.result,
        "Sharpe",
        "sharpe",
        lambda v, _: "—" if v is None else f"{v:.2f}",
        lambda d: f"{d:+.2f}",
    )
    row(c.result, "Return", "total_return", lambda v, _: _pct(v), _pts)
    if any(m["a_year"] is not None for m in ms):
        row(
            c.result,
            "Return a year",
            "a_year",
            lambda v, _: "under a year" if v is None else _pct(v),
            _pts,
        )
    row(c.result, "Max drawdown", "max_drawdown", lambda v, _: _pct(v), _pts)
    row(c.result, "Ending equity", "ending_equity", cash, in_money)
    row(c.result, "Sessions", "sessions", number, count)
    row(c.trading, "Trades", "trades", number, count)
    row(c.trading, "Win rate", "win_rate", lambda v, _: _pct(v, False), _pts)
    row(
        c.trading,
        "Average trade",
        "avg_trade_bps",
        lambda v, _: "—" if v is None else f"{v:+.1f} bps",
        lambda d: f"{d:+.1f}",
    )
    row(c.trading, "Total costs", "total_costs", cash, in_money)
    row(
        c.trading,
        "Orders blocked",
        "blocked_orders",
        lambda v, _: ", ".join(f"{k} \u00d7{n}" for k, n in v.items()) if v else "none",
    )
    row(c.trading, "Forced flattens", "forced_flattens", number, count)
    row(c.trading, "Not flat at the close", "not_flat_sessions", number, count)


def compare(runs: list[Run], runs_dir: Path, base: int = 0) -> Comparison:
    c = Comparison(runs, base if 0 <= base < len(runs) else 0)
    tables = [_settings(r) for r in runs]
    for label in dict.fromkeys(k for t in tables for k in t):
        cells = [t.get(label, "not set") for t in tables]
        same = len(set(cells)) == 1
        marks = [SAME if i != c.base and v == cells[c.base] else "" for i, v in enumerate(cells)]
        (c.match if same else c.differ).append(Row(label, cells, marks))

    c.blocker = _blocker(runs)
    days: list[dict[str, float]] = []
    if c.blocker is None:
        try:
            days = [_returns(r, runs_dir / r.id) for r in runs]
        except ChartError as exc:
            c.notes.append(f"No chart: {exc}.")
    shared = sorted(set.intersection(*(set(d) for d in days))) if days else []
    identical = bool(days) and all(set(d) == set(days[0]) for d in days)
    if days and not shared:
        c.notes.append("These runs share no day, so there is no chart: only their settings.")
    if shared:
        c.dates = (shared[0], shared[-1], len(shared))
        series = []
        for d in days:
            value, line = 1.0, []
            for day in shared:
                value *= 1 + d[day]
                line.append(round(value, 6))
            series.append(line)
        c.chart = {"days": shared, "series": series}
        if not identical:
            c.notes.append(
                "These runs cover different days. The charts use only the days they share; each "
                "figure is still that run's own, so no differences are shown."
            )
    _figures(c, comparable=identical)
    return c

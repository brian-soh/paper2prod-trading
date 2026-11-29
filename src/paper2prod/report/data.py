"""Everything the Gate 1 report shows, gathered from what a validation saved. Nothing is re-run.

Sources: the validation's row and its folder (``data/validations/<id>/``: ``real.json``,
``returns.parquet``, ``perms.jsonl``), the runs log and run folders, the paper and spec in the
library, and the catalog (only for the buy-and-hold line).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd

from paper2prod.backtest.runner import Paths, load_market_data
from paper2prod.backtest.runs import RunStore
from paper2prod.backtest.strategies import WINDOW_EDGE_RE, discover
from paper2prod.calendar import TradingCalendar
from paper2prod.validation import stats
from paper2prod.validation.store import ValidationStore
from paper2prod.web.pipeline import TEST_NAMES, paper_label

NS = 1_000_000_000


class ReportError(Exception):
    """There's no report to make: no such validation, or it hasn't finished."""


@dataclass
class Series:
    name: str
    dates: list[date]
    values: list[float]  # growth of $1
    css: str  # the CSS class that colours it
    dashed: bool = False


def _growth(returns) -> list[float]:
    return np.cumprod(1.0 + np.asarray(returns, dtype=float)).tolist()


def _annual(total: float | None, sessions: int) -> float | None:
    if total is None or not sessions or total <= -1:
        return None
    return (1 + total) ** (stats.TRADING_DAYS / sessions) - 1


def _edge(text: str) -> tuple[str, int]:
    m = WINDOW_EDGE_RE.fullmatch(text)
    sign = 1 if m.group(2) == "+" else -1
    return m.group(1), sign * int(m.group(3))


def infer_window(fills: pd.DataFrame, cal: TradingCalendar) -> tuple[str, str] | None:
    """The strategy's typical holding window, from its fills: ('close-30', 'close-6').

    Each edge is measured from the open or from the close, whichever it's nearer in a typical
    session, so early closes move a late-day window with the close.
    """
    if fills.empty:
        return None
    entries, exits = [], []
    for row in fills.itertuples():
        session = pd.Timestamp(row.session).date()
        open_, close = cal.open_close(session)
        ts = pd.Timestamp(int(row.ts), tz="UTC").to_pydatetime()
        mins = ((ts - open_).total_seconds() / 60, (close - ts).total_seconds() / 60)
        (entries if row.side == "buy" else exits).append(mins)
    if not entries or not exits:
        return None

    def edge(pairs) -> str:
        from_open = median(p[0] for p in pairs)
        from_close = median(p[1] for p in pairs)
        return (
            f"open+{round(from_open)}" if from_open <= from_close else f"close-{round(from_close)}"
        )

    return edge(entries), edge(exits)


def benchmark_returns(
    catalog: Path, symbol: str, cal: TradingCalendar, sessions: list[date], window: tuple[str, str]
) -> list[float]:
    """Buy at the window's start and sell at its end every session, before costs."""
    data = load_market_data(catalog, symbol, cal, sessions, bars_only=True)
    ts = np.fromiter((b.ts_event for b in data.bars), dtype=np.int64, count=len(data.bars))
    close = np.array([float(b.close) for b in data.bars])
    out = []
    for s in sessions:
        open_, end = cal.open_close(s)
        points = []
        for text in window:
            base, minutes = _edge(text)
            at = (open_ if base == "open" else end) + timedelta(minutes=minutes)
            i = int(np.searchsorted(ts, int(at.timestamp()) * NS, side="right")) - 1
            points.append(close[i] if i >= 0 and ts[i] >= int(open_.timestamp()) * NS else None)
        a, b = points
        out.append(b / a - 1 if a and b else 0.0)
    return out


def _window_label(window: tuple[str, str]) -> str:
    def one(t):
        base, m = _edge(t)
        return base if m == 0 else f"{base} {'+' if m > 0 else '\u2212'} {abs(m)} min"

    return f"{one(window[0])} to {one(window[1])}"


def _read_daily(folder: Path, starting_cash: str) -> tuple[list[date], np.ndarray] | None:
    path = folder / "daily.parquet"
    if not path.exists():
        return None
    daily = pd.read_parquet(path)
    if daily.empty:
        return None
    eq = np.concatenate(([float(starting_cash)], daily["equity"].astype(float).to_numpy()))
    return [pd.Timestamp(s).date() for s in daily["session"]], eq[1:] / eq[:-1] - 1


def _params_diff(params: dict, base: dict) -> str:
    changed = {k: v for k, v in params.items() if base.get(k) != v}
    return ", ".join(f"{k}={v}" for k, v in changed.items()) or "as chosen"


def build(
    validation_id: str,
    settings,
    *,
    base_dir: Path | None = None,
    library=None,
    gates_version_now: str | None = None,
) -> dict[str, Any]:
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    runs = RunStore(paths.db)
    v = ValidationStore(runs).get(validation_id)
    if v is None:
        raise ReportError(f"no validation {validation_id!r}")
    if v.status != "ok" or not v.result:
        raise ReportError(f"validation {validation_id} hasn't finished ({v.status})")
    folder = paths.db.parent / "validations" / v.id
    real_path = folder / "real.json"
    if not real_path.exists():
        raise ReportError(f"{real_path} is missing")
    real = json.loads(real_path.read_text())
    result = v.result
    cal = TradingCalendar.from_settings(settings)

    found, _ = discover(paths.strategy_roots)
    strat = found.get(v.strategy)
    d = strat.definition if strat else None
    paper = spec = None
    if library is not None and v.paper_id:
        try:
            paper = library.get(v.paper_id)
            spec = library.get_spec(v.paper_id)
        except Exception:
            paper = spec = None

    chosen = runs.get(result["chosen_run_id"])
    fx = chosen is not None and chosen.asset_class == "fx"
    if fx:  # a forex run's sessions are forex days, from settings
        from paper2prod.config import ConfigError
        from paper2prod.fx.calendar import FxCalendar

        try:
            cal = FxCalendar.from_settings(settings)
        except ConfigError as exc:
            raise ReportError(str(exc)) from exc
    version = "Long and short" if fx else "Long-only"
    sessions = [date.fromisoformat(s) for s in real["sessions"]]
    chosen_r = np.asarray(real["returns"][real["evaluation"]["best"]], dtype=float)

    # --- growth of $1 -------------------------------------------------------------------------
    series = [Series(f"{version}, after costs", sessions, _growth(chosen_r), "s-strategy")]
    rep = real.get("replication") or {}
    if rep.get("run_id"):
        r = runs.get(rep["run_id"])
        got = _read_daily(paths.runs_dir / rep["run_id"], r.starting_cash) if r else None
        if got:
            basis = "before costs" if rep.get("costs", "none") == "none" else "after costs"
            label = "Paper's version" + (" (long-short)" if rep.get("paper_version") else "")
            series.append(Series(f"{label}, {basis}", got[0], _growth(got[1]), "s-paper"))
    window = None
    benchmark_note = None
    if fx and d is not None and d.window is not None:
        # Forex: holding the pair over the strategy's own window each forex day, before costs.
        from paper2prod.fx.backtest import fx_hold_returns

        try:
            bh = fx_hold_returns(
                Path(real["catalog"]), chosen.symbol, cal, sessions, (d.window.start, d.window.end)
            )
            series.append(
                Series(
                    f"Holding {chosen.symbol}, same window",
                    sessions,
                    _growth(bh),
                    "s-hold",
                    dashed=True,
                )
            )
            benchmark_note = f"{d.window.start} to {d.window.end}, {settings.forex.timezone}"
        except Exception as exc:  # the line is context, never worth failing the report
            benchmark_note = f"not drawn: {exc}"
    elif d is not None and d.benchmark_window is not None:
        window = (d.benchmark_window.start, d.benchmark_window.end)
    elif chosen is not None:
        fills_path = paths.runs_dir / chosen.id / "fills.parquet"
        if fills_path.exists():
            window = infer_window(pd.read_parquet(fills_path), cal)
    if window is not None and chosen is not None:
        try:
            bh = benchmark_returns(
                Path(real["catalog"]), chosen.symbol or "SPY", cal, sessions, window
            )
            series.append(
                Series(
                    f"Buy and hold {chosen.symbol or ''}, same window".replace("  ", " "),
                    sessions,
                    _growth(bh),
                    "s-hold",
                    dashed=True,
                )
            )
            benchmark_note = _window_label(window)
        except Exception as exc:  # the line is context, never worth failing the report
            benchmark_note = f"not drawn: {exc}"

    # --- the tests' details -------------------------------------------------------------------
    tests = result["tests"]
    perm = tests["in_sample_permutation"]["detail"]
    wf_perm = tests["walk_forward_permutation"]["detail"]
    wf = tests["walk_forward"]["detail"]

    cost_rows = []
    for level, label in (
        ("none", "None"),
        ("1x", "1\u00d7 (IBKR + spread)"),
        ("2x", "2\u00d7 + slippage"),
    ):
        row = real["cost_table"].get(level)
        r = runs.get(row["run_id"]) if row else None
        m = (r.metrics or {}) if r else {}
        cost_rows.append(
            {
                "label": label,
                "run_id": row["run_id"] if row else None,
                "sharpe": m.get("sharpe"),
                "annual": _annual(m.get("total_return"), m.get("sessions", 0)),
                "avg_trade_bps": m.get("avg_trade_bps"),
                "trades": m.get("trades"),
            }
        )

    # --- every variant tried: the latest run of each distinct param set ----------------------
    base = v.chosen_params or {}
    variants: dict[str, Any] = {}
    paper_rows = []
    for r in runs.list(strategy=v.strategy):
        if r.status != "ok" or not r.metrics:
            continue
        if r.replication_mode:
            paper_rows.append(r)
            continue
        key = json.dumps(r.params, sort_keys=True)
        prev = variants.get(key)
        if prev is None or (r.cost_level == "1x" and prev.cost_level != "1x"):
            variants[key] = r
    variant_rows = sorted(
        (
            {
                "run_id": r.id,
                "chosen": json.dumps(r.params, sort_keys=True) == json.dumps(base, sort_keys=True),
                "version": version,
                "params": _params_diff(r.params, base),
                "sharpe": r.metrics.get("sharpe"),
                "cost_level": r.cost_level,
                "date": r.created_at,
                "synthetic": r.synthetic,
            }
            for r in variants.values()
        ),
        key=lambda x: (not x["chosen"], -(x["sharpe"] if x["sharpe"] is not None else -math.inf)),
    )
    for r in sorted(paper_rows, key=lambda r: r.created_at, reverse=True):
        variant_rows.append(
            {
                "run_id": r.id,
                "chosen": False,
                "version": "Paper's version · research only, not counted",
                "params": _params_diff(r.params, base),
                "sharpe": r.metrics.get("sharpe"),
                "cost_level": r.cost_level,
                "date": r.created_at,
                "synthetic": r.synthetic,
            }
        )

    deviations = []
    if spec is not None:
        from paper2prod.research.spec import FIELD_DEFS

        for fd in FIELD_DEFS:
            text = spec.fields[fd.key].deviation.strip()
            if text:
                deviations.append({"field": fd.label, "text": text})
        if spec.replication.explanation.strip():
            deviations.append(
                {"field": "Replication", "text": spec.replication.explanation.strip()}
            )

    title = (
        (d.description.removesuffix(".") if d and d.description else v.strategy)
        if d
        else v.strategy
    )
    non_pass = [
        {"name": TEST_NAMES[k], "state": c["state"], "result": c["result"]}
        for k, c in tests.items()
        if c["state"] in ("fail", "partial")
    ]
    partial = sum(1 for k, c in tests.items() if c["state"] == "partial")
    commit = (chosen.git_commit or "")[:7] if chosen else ""
    if chosen is not None and chosen.git_dirty:
        commit += " + uncommitted changes"

    from paper2prod.promotion import log_for

    standing = log_for(paths).shown().get(v.strategy)
    return {
        "v": v,
        "promotion": standing if standing and standing.get("validation_id") == v.id else None,
        "title": title,
        "strategy_id": v.strategy,
        "fx": fx,
        "side": version,
        "currency": chosen.currency if chosen is not None else "USD",
        "paper": paper,
        "paper_label": paper_label(paper) if paper else (v.paper_id or ""),
        "result": result,
        "tests": tests,
        "test_names": TEST_NAMES,
        "non_pass": non_pass,
        "partial": partial,
        "start": real["sessions"][0],
        "end": real["sessions"][-1],
        "commit": commit or "no git",
        "snapshot_id": real.get("snapshot_id"),
        "gates_version": v.gates_version,
        "gates_version_now": gates_version_now,
        "series": series,
        "benchmark_note": benchmark_note,
        "perm": {
            "real": perm.get("real"),
            "values": perm.get("permuted") or [],
            "p": perm.get("p"),
        },
        "wf_windows": wf.get("windows") or [],
        "wf_p": wf_perm.get("p"),
        "wf_total": tests["walk_forward"]["result"],
        "cost_rows": cost_rows,
        "band": real["trade_reshuffle"],
        "dsr": real["deflated_sharpe"],
        "variant_rows": variant_rows,
        "n_variants": len(variants),
        "deviations": deviations,
        "synthetic": v.synthetic,
        "demo": v.demo,
        "quick": v.quick,
        # Belt and braces: synthetic, demo and quick never count, whatever the row says.
        "gate_eligible": v.gate_eligible and not (v.synthetic or v.demo or v.quick),
    }


_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def report_path(paths: Paths, validation_id: str) -> Path:
    return paths.db.parent / "reports" / f"{_SAFE.sub('_', validation_id)}.html"

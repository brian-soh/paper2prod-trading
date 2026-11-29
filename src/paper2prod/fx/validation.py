"""The forex side of a Gate 1 validation's permutation phase.

``paper2prod.validation.run`` runs the eight tests for any strategy. The real-data runs go
through ``run_backtest``, which sends a forex strategy to ``paper2prod.fx.backtest``, so the
fit, the walk-forward, the cost stress (commission minimum and odd-lot penalty included, at 1x
and doubled at 2x) and the rest need nothing special. Only the permutations differ: they shuffle
forex quotes (``paper2prod.fx.shuffle``) and simulate on a margin account. This module is that
worker.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

_W: dict[str, Any] = {}


def fx_job(settings, strat, real, costs_path, variants) -> dict[str, Any]:
    """What a worker process needs, as plain data."""
    return {
        "asset_class": "fx",
        "settings": settings.model_dump(mode="json"),
        "sessions": real["sessions"],
        "definition": strat.definition.model_dump(),
        "folder": str(strat.folder),
        "catalog": real["catalog"],
        "costs_path": str(costs_path) if Path(costs_path).exists() else None,
        "variants": variants,
        "windows": real["windows"],
        "starting_cash": real["starting_cash"],
    }


def worker_init(job: dict) -> None:
    """Load the quotes once per worker process, ready to shuffle."""
    from paper2prod.backtest.runner import _session_windows
    from paper2prod.backtest.strategies import Found, StrategyDef, load_classes
    from paper2prod.config import Settings, load_costs
    from paper2prod.fx.backtest import load_fx_data
    from paper2prod.fx.calendar import FxCalendar
    from paper2prod.fx.costs import FxCommissionModel
    from paper2prod.fx.pairs import Pair
    from paper2prod.fx.shuffle import prepare_fx

    settings = Settings.model_validate(job["settings"])
    cal = FxCalendar.from_settings(settings)
    sessions = [date.fromisoformat(s) for s in job["sessions"]]
    found = Found(StrategyDef.model_validate(job["definition"]), Path(job["folder"]))
    model = (
        FxCommissionModel(load_costs(Path(job["costs_path"])).forex) if job["costs_path"] else None
    )
    base = settings.base_currency
    data = load_fx_data(
        Path(job["catalog"]),
        Pair.parse(found.definition.symbol),
        cal,
        sessions,
        base=base,
        model=model,
    )
    opens, _ = _session_windows(cal, sessions)
    _W.clear()
    _W.update(
        cal=cal,
        sessions=sessions,
        found=found,
        classes=load_classes(found),
        prepared=prepare_fx(data, opens),
        model=model,
        variants=job["variants"],
        windows=[(slice(*a), slice(*b)) for a, b in job["windows"]],
        starting_cash=Decimal(job["starting_cash"]),
        base=base,
        margin_rate=settings.forex.margin_rate,
    )


def worker_task(seed: int) -> dict[str, Any]:
    from paper2prod.backtest.runner import BacktestError
    from paper2prod.fx.backtest import simulate_fx
    from paper2prod.fx.shuffle import permute_fx
    from paper2prod.validation.run import daily_returns, evaluate

    w = _W
    data = permute_fx(w["prepared"], seed)
    strategy_cls, config_cls = w["classes"]
    returns = []
    for params in w["variants"]:
        try:
            res = simulate_fx(
                data,
                cal=w["cal"],
                sessions=w["sessions"],
                strategy_cls=strategy_cls,
                config_cls=config_cls,
                definition=w["found"].definition,
                params=params,
                model=w["model"],
                cost_level="1x",
                starting_cash=w["starting_cash"],
                base_currency=w["base"],
                margin_rate=w["margin_rate"],
            )
            returns.append(daily_returns(res.daily, w["starting_cash"]))
        except BacktestError as exc:
            return {"seed": seed, "error": str(exc)}
    ev = evaluate(returns, w["windows"])
    return {"seed": seed, "is_sharpe": ev["is_sharpe"], "wf_sharpe": ev["wf_sharpe"]}

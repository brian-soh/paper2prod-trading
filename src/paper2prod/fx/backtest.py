"""Forex backtests: a strategy on a forex catalog, on a margin account, with forex costs.

What differs from a stock backtest (``paper2prod.backtest.runner``, which calls this for a
strategy whose ``asset_class`` is ``fx``):

- The data is **quotes only**. The strategy's 1-minute bid and ask bars are built from them by
  the platform, as they are live. Orders fill against the quotes: buys at the ask, sells at
  the bid.
- The account is a **margin** account holding a balance per currency, starting with
  ``forex.starting_cash`` in the account's ``base_currency``. Results are measured in that
  base currency, at the platform's own latest mid quotes; when the pair's quote currency is
  not the base currency, the pair that links them is loaded too.
- Costs come from ``costs.yaml``'s ``forex:`` section: commission with its per-order minimum,
  and the odd-lot penalty for small orders.
- The session is a forex day from your ``forex:`` settings, and the strategy trades inside its
  own ``window``.

The stock rules (settled cash, long only) are not involved, and nothing here changes them.
"""

from __future__ import annotations

import hashlib
import json
import traceback
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.config import ConfigError, Settings, load_costs
from paper2prod.costs import COST_LEVELS, CostLevel, CostsError
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.costs import FxCommissionModel
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import NoRate, Rates, conversion_pairs

ZERO = Decimal(0)


@dataclass
class FxMarketData:
    """The strategy's pair and the pairs its results are converted with, ready for the engine."""

    pair: Pair
    venue: str
    instruments: dict[str, Any]  # pair symbol -> instrument
    quotes: dict[str, list]  # pair symbol -> quote ticks inside forex days


def fx_costs(level: CostLevel, costs_path: Path):
    """The forex commission model and a hash of costs.yaml (None at level none)."""
    from paper2prod.backtest.runner import BacktestError

    if level not in COST_LEVELS:
        raise BacktestError(f"cost level must be one of {', '.join(COST_LEVELS)}")
    if level == "none":
        return None, None
    try:
        model = FxCommissionModel(load_costs(costs_path).forex)
    except (ConfigError, CostsError) as exc:
        raise BacktestError(str(exc)) from exc
    digest = hashlib.sha256(costs_path.read_bytes()).hexdigest()[:16]
    return model, f"sha256:{digest}"


def needed_conversions(pair: Pair, base: str, model: FxCommissionModel | None):
    needs = [(pair.quote, base), (pair.base, base)]
    if model is not None:
        needs += [(pair.quote, model.currency), (model.currency, base)]
    return needs


def load_fx_data(
    catalog_path: Path,
    pair: Pair,
    cal: FxCalendar,
    sessions: list[date],
    *,
    base: str,
    model: FxCommissionModel | None,
    say=None,
) -> FxMarketData:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    from paper2prod.backtest.runner import BacktestError, _in_session, _session_windows

    say = say or (lambda _msg: None)
    catalog = ParquetDataCatalog(str(catalog_path))
    held = {}
    for inst in catalog.instruments():
        try:
            held[Pair.parse(inst.id.symbol.value).symbol] = inst
        except ValueError:
            continue
    if pair.symbol not in held:
        raise BacktestError(f"{pair} is not in {catalog_path}")
    try:
        others = conversion_pairs(
            needed_conversions(pair, base, model), [Pair.parse(s) for s in held]
        )
    except NoRate as exc:
        raise BacktestError(f"results are measured in {base}, and {exc}") from exc
    wanted = [pair, *(p for p in others if p != pair)]
    lo = cal.open_close(sessions[0])[0] - timedelta(hours=1)
    hi = cal.open_close(sessions[-1])[1] + timedelta(hours=1)
    opens, closes = _session_windows(cal, sessions)
    quotes = {}
    for p in wanted:
        say(f"Loading {p} quotes {sessions[0]} -> {sessions[-1]} ...")
        ticks = catalog.quote_ticks(instrument_ids=[str(held[p.symbol].id)], start=lo, end=hi)
        quotes[p.symbol] = _in_session(ticks, opens, closes, include_open=True)
        if not quotes[p.symbol]:
            raise BacktestError(f"the catalog has no {p} quotes inside forex days for that range")
        say(f"  {len(quotes[p.symbol]):,} quotes")
    venue = held[pair.symbol].id.venue.value
    return FxMarketData(pair, venue, {p.symbol: held[p.symbol] for p in wanted}, quotes)


def simulate_fx(
    data: FxMarketData,
    *,
    cal: FxCalendar,
    sessions: list[date],
    strategy_cls,
    config_cls,
    definition,
    params: dict[str, Any],
    model: FxCommissionModel | None,
    cost_level: CostLevel,
    starting_cash: Decimal,
    base_currency: str,
    margin_rate: Decimal,
    risk_config=None,
):
    """Run one forex strategy on loaded data, in memory. Records nothing."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.backtest.models import FillModel
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import Currency
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    from paper2prod.backtest.metrics import compute
    from paper2prod.backtest.runner import BacktestError, SimResult
    from paper2prod.fx.book import FxBook
    from paper2prod.fx.data import fx_instrument_id
    from paper2prod.fx.fees import FxFeeModel, estimate_cost
    from paper2prod.fx.strategy import FxContext

    warnings: list[str] = []
    pair, venue = data.pair, data.venue
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR", bypass_logging=True))
    )

    def lookup(p: Pair):
        tick = engine.cache.quote_tick(fx_instrument_id(p, venue))
        if tick is None:
            return None
        return tick.bid_price.as_decimal(), tick.ask_price.as_decimal()

    rates = Rates([Pair.parse(s) for s in data.instruments], lookup)
    fee_model = FxFeeModel(model, cost_level, base=base_currency, rates=rates)
    engine.add_venue(
        Venue(venue),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,  # a balance per currency, as the broker keeps them
        # Every currency the run can touch starts with a balance, zero but for the base
        # currency: NautilusTrader drops a fill's whole balance update when a loss lands in a
        # currency the account has no balance in yet.
        starting_balances=[
            Money(starting_cash if c == base_currency else 0, Currency.from_str(c))
            for c in sorted(
                {base_currency} | {c for s in data.instruments for c in Pair.parse(s).currencies}
            )
        ],
        fee_model=fee_model,
        # Limit orders fill only when the quote crosses them, not when it touches. At 2x every
        # market order also slips one price step.
        fill_model=FillModel(
            prob_fill_on_limit=0.0,
            prob_slippage=1.0 if cost_level == "2x" else 0.0,
            random_seed=0,
        ),
    )
    for inst in data.instruments.values():
        engine.add_instrument(inst)
    for ticks in data.quotes.values():
        engine.add_data(ticks)

    book = FxBook.starting(base_currency, starting_cash)
    risk_layer = None
    if risk_config is not None:
        from paper2prod.fx.risk import FxRiskLayer

        risk_layer = FxRiskLayer(risk_config, book=book, rates=rates)
    ctx = FxContext(
        calendar=cal,
        sessions=sessions,
        window=(definition.window.start, definition.window.end),
        book=book,
        rates=rates,
        margin_rate=margin_rate,
        estimate_fees=lambda units, price, half: estimate_cost(
            model, cost_level, rates, pair, base_currency, units, price, half
        ),
        fill_costs=fee_model.last_fill,
        risk=risk_layer,
        strategy_id=definition.id,
    )
    try:
        config = config_cls(pair=pair.symbol, venue=venue, **params)
    except TypeError as exc:
        raise BacktestError(f"strategy params don't fit {definition.config}: {exc}") from exc
    strategy = strategy_cls(config)
    strategy.attach(ctx)
    engine.add_strategy(strategy)

    first_open = cal.open_close(sessions[0])[0]
    last_close = cal.open_close(sessions[-1])[1]
    try:
        engine.run(start=first_open - timedelta(minutes=1), end=last_close + timedelta(minutes=1))
        if len(ctx.daily) != len(sessions):
            last = ctx.daily[-1]["session"] if ctx.daily else "none"
            raise BacktestError(
                f"the engine stopped early: {len(ctx.daily)} of {len(sessions)} forex days "
                f"completed (last: {last})"
            )
        if book.flat:
            # The book and NautilusTrader's account are kept separately; flat, they must agree
            # in every currency (to the cent a fill, which is how NautilusTrader rounds).
            account = engine.cache.account_for_venue(Venue(venue))
            theirs = {c.code: b.total.as_decimal() for c, b in account.balances().items()}
            slack = Decimal("0.01") * (len(ctx.fills) + 1)
            for ccy in sorted(set(theirs) | set(book.balances)):
                mine, other = book.balances.get(ccy, ZERO), theirs.get(ccy, ZERO)
                if abs(mine - other) > slack:
                    raise BacktestError(
                        f"the forex book's {ccy} balance {mine} doesn't match the Nautilus "
                        f"account's {other}; if the strategy overrides handle_event, it must "
                        "call super().handle_event(event)"
                    )
    finally:
        engine.dispose()

    if ctx.blocked:
        warnings.append(
            "orders blocked: " + ", ".join(f"{k} x{v}" for k, v in sorted(ctx.blocked.items()))
        )
    if ctx.forced_flattens:
        warnings.append(
            f"flattened by the platform at flatten time in {ctx.forced_flattens} forex days"
        )
    if ctx.not_flat_sessions:
        warnings.append(f"not flat at the close in {len(ctx.not_flat_sessions)} forex days")
    residue = book.residue()
    if residue:
        warnings.append(
            f"balances left in other currencies, counted in the result at the last rates and "
            f"not converted: {', '.join(f'{c} {v:.2f}' for c, v in residue.items())}"
        )
    metrics = compute(
        ctx.daily,
        ctx.fills,
        starting_cash=starting_cash,
        blocked=dict(ctx.blocked),
        forced_flattens=ctx.forced_flattens,
        not_flat_sessions=len(ctx.not_flat_sessions),
    )
    odd = [f for f in ctx.fills if f["odd_lot"] != 0]
    metrics |= {
        "currency": base_currency,
        "asset_class": "fx",
        "odd_lot_penalty": str(
            sum((f["odd_lot"] for f in ctx.fills), ZERO).quantize(Decimal("0.01"))
        ),
        "odd_lot_fills": len(odd),
        "residue": {c: str(v) for c, v in residue.items()},
    }
    events = []
    if risk_layer is not None:
        from paper2prod.backtest.runner import _risk_counts, _risk_summary

        warnings.extend(_risk_summary(risk_layer, ctx.risk_shrinks))
        metrics["risk"] = _risk_counts(risk_layer, ctx.risk_shrinks)
        events = risk_layer.events
    return SimResult(
        ctx.fills, ctx.daily, ctx.signals, ctx.signal_on_price, metrics, warnings, events
    )


def fx_hold_returns(
    catalog_path: Path, symbol: str, cal: FxCalendar, sessions: list[date], window: tuple[str, str]
) -> list[float]:
    """For the report: holding the pair from the window's start to its end each forex day, at
    the mid, before costs and in the pair's own terms."""
    import numpy as np
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    from paper2prod.fx.data import fx_instrument_id

    pair = Pair.parse(symbol)
    catalog = ParquetDataCatalog(str(catalog_path))
    ticks = catalog.quote_ticks(
        instrument_ids=[str(fx_instrument_id(pair))],
        start=cal.open_close(sessions[0])[0],
        end=cal.open_close(sessions[-1])[1],
    )
    ts = np.fromiter((t.ts_event for t in ticks), dtype=np.int64, count=len(ticks))
    mid = np.array([(float(t.bid_price) + float(t.ask_price)) / 2 for t in ticks])
    out = []
    for s in sessions:
        open_ns = int(cal.open_close(s)[0].timestamp()) * 1_000_000_000
        points = []
        for clock in window:
            at = int(cal.at(s, clock).timestamp()) * 1_000_000_000
            i = int(np.searchsorted(ts, at, side="right")) - 1
            points.append(mid[i] if i >= 0 and ts[i] >= open_ns else None)
        a, b = points
        out.append(b / a - 1 if a and b else 0.0)
    return out


def fx_requirements(settings: Settings):
    """The forex calendar and the settings a forex backtest needs, or a BacktestError naming
    what is unset."""
    from paper2prod.backtest.runner import BacktestError

    fx = settings.forex
    missing = [m for m in fx.missing() if m != "forex.pairs"]
    missing += [f"forex.{n}" for n in ("starting_cash", "margin_rate") if getattr(fx, n) is None]
    if missing:
        raise BacktestError(
            "set these in config/settings.yaml before a forex backtest: " + ", ".join(missing)
        )
    if not (ZERO < fx.margin_rate <= 1):
        raise BacktestError("forex.margin_rate must be more than 0 and at most 1")
    return FxCalendar.from_settings(settings)


def run_fx_backtest(req, settings: Settings, paths, strat, *, costs_path, risk_path, library, say):
    """Run and record one forex backtest. ``paper2prod.backtest.runner.run_backtest`` calls it."""
    import nautilus_trader

    from paper2prod import __version__
    from paper2prod.backtest.runner import BacktestError, RunResult, _write_frames, new_run_id
    from paper2prod.backtest.runs import Run, RunStore
    from paper2prod.backtest.strategies import (
        StrategyLoadError,
        code_hash,
        git_state,
        load_classes,
    )
    from paper2prod.data.manifest import compute_snapshot_id, load_manifest
    from paper2prod.fx.strategy import session_windows
    from paper2prod.strategy import StrategyError

    d = strat.definition
    if req.bars_only or req.replication_mode:
        raise BacktestError("--bars-only and replication mode are for stocks only")
    cal = fx_requirements(settings)
    fx = settings.forex
    pair = Pair.parse(d.symbol)
    base = settings.base_currency
    try:
        strategy_cls, config_cls = load_classes(strat)
    except StrategyLoadError as exc:
        raise BacktestError(str(exc)) from exc
    params = {**d.params, **req.params}
    model, costs_hash = fx_costs(req.costs, costs_path)
    risk_cfg, risk_hash = None, None
    if req.with_risk:
        from paper2prod.fx.risk import load_fx_risk_for

        risk_cfg, risk_hash = load_fx_risk_for(risk_path, d.id, pair)

    catalog_path = paths.resolve(
        fx.synthetic_catalog_path if req.data == "synthetic" else fx.catalog_path
    )
    manifest = load_manifest(catalog_path)
    if manifest is None:
        hint = "uv run p2p data fx-synth" if req.data == "synthetic" else "uv run p2p data fx-fetch"
        raise BacktestError(f"no forex catalog at {catalog_path}; create it with: {hint}")
    if manifest.synthetic != (req.data == "synthetic"):
        raise BacktestError(f"{catalog_path}'s manifest doesn't match --data {req.data}")
    say("Checking the catalog's files against its manifest ...")
    snapshot = compute_snapshot_id(catalog_path)
    if snapshot != manifest.snapshot_id:
        raise BacktestError(
            f"{catalog_path} changed since its manifest was written ({snapshot} vs "
            f"{manifest.snapshot_id}); rebuild it so runs can be traced to their data"
        )
    mine = [e for e in manifest.entries if pair.symbol in e.symbols]
    if not mine:
        raise BacktestError(f"{pair} is not in {catalog_path}")
    try:  # the result is measured in the base currency: the pairs to convert it must be there
        held = [Pair.parse(sym) for e in manifest.entries for sym in e.symbols]
        conversion_pairs(needed_conversions(pair, base, model), held)
    except NoRate as exc:
        raise BacktestError(f"results are measured in {base}, and {exc}") from exc
    covered = min(e.start for e in mine), max(e.end for e in mine)
    start = max(req.start or covered[0], covered[0])
    end = min(req.end or covered[1], covered[1])
    sessions = cal.sessions(start, end) if start <= end else []
    if not sessions:
        raise BacktestError(
            f"no forex days between {start} and {end} inside the catalog "
            f"({covered[0]} -> {covered[1]})"
        )
    try:
        session_windows(cal, sessions[:10], (d.window.start, d.window.end))
    except StrategyError as exc:
        raise BacktestError(str(exc)) from exc
    start, end = sessions[0], sessions[-1]

    repo = git_state(paths.base)
    strat_repo = git_state(strat.folder)
    run_id = new_run_id()
    run = Run(
        id=run_id,
        strategy=d.id,
        symbol=d.symbol,
        asset_class="fx",
        currency=base,
        paper_id=d.paper_id,
        demo=d.demo,
        status="running",
        created_at=datetime.now(UTC).replace(microsecond=0),
        data_kind=req.data,
        synthetic=manifest.synthetic,
        catalog=str(catalog_path),
        snapshot_id=snapshot,
        start=start.isoformat(),
        end=end.isoformat(),
        cost_level=req.costs,
        commission_plan="forex" if model else None,
        costs_hash=costs_hash,
        bars_only=False,
        replication_mode=False,
        starting_cash=str(fx.starting_cash),
        params=params,
        git_commit=repo.commit,
        git_dirty=repo.dirty,
        git_diff_hash=repo.diff_hash,
        code_hash=code_hash(strat.folder),
        strategy_commit=strat_repo.commit,
        strategy_dirty=strat_repo.dirty,
        nautilus_version=nautilus_trader.__version__,
        p2p_version=__version__,
    )
    store = RunStore(paths.db)
    store.start(run, strat.folder)
    folder = paths.runs_dir / run_id

    warnings: list[str] = []
    if manifest.synthetic:
        warnings.append("SYNTHETIC data: not evidence about any market")
    if repo.dirty:
        warnings.append("the repo had uncommitted changes")
    if strat_repo.dirty:
        warnings.append("the strategy folder had uncommitted changes")
    if risk_cfg is not None:
        warnings.append(f"FOREX RISK LAYER ON: limits from config/risk.yaml ({risk_hash})")
    try:
        data = load_fx_data(catalog_path, pair, cal, sessions, base=base, model=model, say=say)
        say("Running ...")
        result = simulate_fx(
            data,
            cal=cal,
            sessions=sessions,
            strategy_cls=strategy_cls,
            config_cls=config_cls,
            definition=d,
            params=params,
            model=model,
            cost_level=req.costs,
            starting_cash=fx.starting_cash,
            base_currency=base,
            margin_rate=fx.margin_rate,
            risk_config=risk_cfg,
        )
        warnings.extend(result.warnings)
        _write_frames(folder, result.fills, result.daily, result.signals, result.signal_on_price)
        if result.risk_events:
            (folder / "risk_events.json").write_text(
                json.dumps([e.to_dict() for e in result.risk_events], indent=1)
            )
    except Exception as exc:
        store.finish(
            run_id, status="failed", warnings=warnings, error=f"{type(exc).__name__}: {exc}"
        )
        say(traceback.format_exc())
        return RunResult(store.get(run_id), folder)

    store.finish(run_id, status="ok", metrics=result.metrics, warnings=warnings)
    if req.data == "real" and d.paper_id and not d.demo and library is not None:
        try:
            if library.mark_backtested(d.paper_id, run_id):
                say(f"Paper {d.paper_id} is now Backtested")
        except Exception as exc:  # a missing paper never fails the run itself
            store.finish(
                run_id,
                status="ok",
                metrics=result.metrics,
                warnings=[*warnings, f"couldn't update paper {d.paper_id}: {exc}"],
            )
    return RunResult(store.get(run_id), folder)

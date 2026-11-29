"""``run_backtest``: run a strategy on a catalog with IBKR costs, and record the run.

What a run does, in order:

1. Finds the strategy, and the catalog (real or synthetic) with its manifest. The catalog's
   files are re-hashed: a catalog that changed since its manifest is refused, so the recorded
   ``snapshot_id`` always names the data the run used.
2. Loads bars and quotes for the date range, regular session only (open to close, from the
   exchange calendar).
3. Builds a Nautilus cash account in USD with ``backtest.starting_cash``, the IBKR fee model at
   the chosen cost level, and the fill model. Signals come from bars; orders fill against the
   1-minute quotes (buys at the ask, sells at the bid). With ``bars_only`` they fill on bars,
   and the run is flagged.
4. Records the run as ``running``, runs it, then saves metrics, ``fills.parquet``,
   ``daily.parquet`` and ``signals.parquet`` (what the strategy passed to ``record``) under
   ``data/runs/<run-id>/`` and marks it ``ok`` or ``failed``.

No look-ahead: a quote and a bar can carry the same timestamp (the minute's close). Quotes are
added to the engine first, so an order placed on a bar fills at that minute's closing quote,
never at an older one and never at a later one.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import traceback
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from paper2prod import __version__
from paper2prod.backtest.metrics import compute
from paper2prod.backtest.runs import Run, RunStore
from paper2prod.backtest.strategies import (
    StrategyLoadError,
    code_hash,
    discover,
    git_state,
    load_classes,
)
from paper2prod.calendar import TradingCalendar
from paper2prod.config import ConfigError, CostsConfig, Settings, config_dir, load_costs
from paper2prod.costs import COST_LEVELS, CommissionModel, CostLevel, CostsError

NS = 1_000_000_000
DataKind = Literal["real", "synthetic"]


class BacktestError(Exception):
    """The run can't start: a setting, the data or the strategy is missing or wrong."""


@dataclass
class RunRequest:
    strategy_id: str
    data: DataKind = "real"
    start: date | None = None
    end: date | None = None
    costs: CostLevel = "1x"
    params: dict[str, Any] = field(default_factory=dict)
    bars_only: bool = False
    # Research only: the paper's own version, shorts allowed (Replication test). Never tradable.
    replication_mode: bool = False
    # Apply the account-wide risk layer from config/risk.yaml (off by default, so research
    # backtests and Gate 1 validations stay sized from backtest.starting_cash).
    with_risk: bool = False


@dataclass
class RunResult:
    run: Run
    folder: Path


@dataclass
class Paths:
    base: Path
    settings: Settings

    def resolve(self, p: Path) -> Path:
        return p if p.is_absolute() else self.base / p

    @property
    def strategy_roots(self) -> list[Path]:
        return [self.resolve(self.settings.research.strategies_path), self.base / "examples"]

    @property
    def db(self) -> Path:
        return self.resolve(self.settings.research.db_path)

    @property
    def runs_dir(self) -> Path:
        return self.db.parent / "runs"

    def catalog(self, kind: DataKind) -> Path:
        d = self.settings.data
        return self.resolve(d.synthetic_catalog_path if kind == "synthetic" else d.catalog_path)


def new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def _costs(
    level: CostLevel, costs_path: Path
) -> tuple[CommissionModel | None, CostsConfig | None, str | None]:
    """The commission model, the config and a hash of costs.yaml (None at level none)."""
    if level not in COST_LEVELS:
        raise BacktestError(f"cost level must be one of {', '.join(COST_LEVELS)}")
    if level == "none":
        return None, None, None
    try:
        cfg = load_costs(costs_path)
        model = CommissionModel(cfg)
    except (ConfigError, CostsError) as exc:
        raise BacktestError(str(exc)) from exc
    digest = hashlib.sha256(costs_path.read_bytes()).hexdigest()[:16]
    return model, cfg, f"sha256:{digest}"


def _session_windows(cal: TradingCalendar, sessions: list[date]):
    import numpy as np

    opens = np.array([int(cal.open_close(s)[0].timestamp()) * NS for s in sessions], dtype=np.int64)
    closes = np.array(
        [int(cal.open_close(s)[1].timestamp()) * NS for s in sessions], dtype=np.int64
    )
    return opens, closes


def _in_session(items: list, opens, closes, *, include_open: bool) -> list:
    """Keep items stamped inside a session: (open, close] for bars, [open, close] for quotes."""
    import numpy as np

    if not items:
        return []
    ts = np.fromiter((x.ts_event for x in items), dtype=np.int64, count=len(items))
    i = np.searchsorted(opens, ts, side="right" if include_open else "left") - 1
    ok = i >= 0
    i = np.clip(i, 0, len(opens) - 1)
    ok &= ts <= closes[i]
    ok &= (ts >= opens[i]) if include_open else (ts > opens[i])
    return [x for x, keep in zip(items, ok, strict=True) if keep]


def _write_frames(
    folder: Path,
    fills: list[dict],
    daily: list[dict],
    signals: list[tuple[int, str, float]],
    signal_on_price: dict[str, bool],
) -> None:
    import pandas as pd

    folder.mkdir(parents=True, exist_ok=True)

    def frame(rows: list[dict]) -> pd.DataFrame:
        # Money as exact decimal strings; Parquet floats would round it.
        clean = [{k: (str(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]
        return pd.DataFrame(clean)

    frame(fills).to_parquet(folder / "fills.parquet", index=False)
    frame(daily).to_parquet(folder / "daily.parquet", index=False)
    sig = pd.DataFrame(signals, columns=["ts", "name", "value"]).astype(
        {"ts": "int64", "name": "string", "value": "float64"}
    )
    sig["on_price"] = sig["name"].map(signal_on_price).astype("bool")
    sig.to_parquet(folder / "signals.parquet", index=False)


def run_backtest(
    req: RunRequest,
    settings: Settings,
    *,
    base_dir: Path | None = None,
    costs_path: Path | None = None,
    risk_path: Path | None = None,
    library=None,
    progress=None,
) -> RunResult:
    """Run and record one backtest. Raises BacktestError if it can't start."""
    import nautilus_trader

    from paper2prod.data.manifest import compute_snapshot_id, load_manifest

    say = progress or (lambda _msg: None)
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    costs_path = costs_path or config_dir() / "costs.yaml"

    # --- what to run ------------------------------------------------------------------------
    found, problems = discover(paths.strategy_roots)
    if req.strategy_id not in found:
        hint = f" Problems found: {'; '.join(problems)}" if problems else ""
        known = ", ".join(sorted(found)) or "none"
        raise BacktestError(f"no strategy {req.strategy_id!r} (found: {known}).{hint}")
    strat = found[req.strategy_id]
    d = strat.definition
    if d.asset_class == "fx":  # forex has its own rules, account and costs: paper2prod.fx
        from paper2prod.fx.backtest import run_fx_backtest

        return run_fx_backtest(
            req,
            settings,
            paths,
            strat,
            costs_path=costs_path,
            risk_path=risk_path or config_dir() / "risk.yaml",
            library=library,
            say=say,
        )
    starting_cash = settings.backtest.starting_cash
    if starting_cash is None:
        raise BacktestError(
            "backtest.starting_cash is not set in settings.yaml; set the cash a backtest "
            'starts with, e.g. backtest: {starting_cash: "25000"}'
        )
    try:
        strategy_cls, config_cls = load_classes(strat)
    except StrategyLoadError as exc:
        raise BacktestError(str(exc)) from exc
    params = {**d.params, **req.params}

    model, costs_cfg, costs_hash = _costs(req.costs, costs_path)
    risk_cfg, risk_hash = None, None
    if req.with_risk:
        if req.replication_mode:
            raise BacktestError("the risk layer doesn't apply in replication mode")
        risk_cfg, risk_hash = _risk(risk_path or config_dir() / "risk.yaml", d.id)

    # --- the data ---------------------------------------------------------------------------
    catalog_path = paths.catalog(req.data)
    manifest = load_manifest(catalog_path)
    if manifest is None:
        hint = "uv run p2p data synth" if req.data == "synthetic" else "uv run p2p data fetch"
        raise BacktestError(f"no catalog at {catalog_path}; create it with: {hint}")
    if manifest.synthetic != (req.data == "synthetic"):
        raise BacktestError(f"{catalog_path}'s manifest doesn't match --data {req.data}")
    say("Checking the catalog's files against its manifest ...")
    snapshot = compute_snapshot_id(catalog_path)
    if snapshot != manifest.snapshot_id:
        raise BacktestError(
            f"{catalog_path} changed since its manifest was written ({snapshot} vs "
            f"{manifest.snapshot_id}); rebuild it so runs can be traced to their data"
        )
    coverage = manifest.coverage()
    if coverage is None:
        raise BacktestError(f"{catalog_path} is empty")
    start = max(req.start or coverage[0], coverage[0])
    end = min(req.end or coverage[1], coverage[1])
    cal = TradingCalendar.from_settings(settings)
    sessions = cal.sessions(start, end) if start <= end else []
    if not sessions:
        raise BacktestError(
            f"no sessions between {start} and {end} inside the catalog "
            f"({coverage[0]} -> {coverage[1]})"
        )
    start, end = sessions[0], sessions[-1]

    # --- record the run before anything can fail ----------------------------------------------
    repo = git_state(paths.base)
    strat_repo = git_state(strat.folder)
    run_id = new_run_id()
    run = Run(
        id=run_id,
        strategy=d.id,
        symbol=d.symbol,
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
        commission_plan=costs_cfg.schedule if costs_cfg else None,
        costs_hash=costs_hash,
        bars_only=req.bars_only,
        replication_mode=req.replication_mode,
        starting_cash=str(starting_cash),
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
        warnings.append(f"RISK LAYER ON: limits from config/risk.yaml ({risk_hash})")
    if model is not None and not model.sell_fees_configured:
        warnings.append("sell fees (SEC, FINRA TAF) are not set in costs.yaml: left out")

    try:
        metrics = _execute(
            req,
            settings,
            cal,
            sessions,
            catalog_path,
            strategy_cls,
            config_cls,
            d,
            params,
            model,
            starting_cash,
            warnings,
            say,
            folder,
            risk_cfg,
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        store.finish(run_id, status="failed", warnings=warnings, error=error)
        say(traceback.format_exc())
        return RunResult(store.get(run_id), folder)

    store.finish(run_id, status="ok", metrics=metrics, warnings=warnings)
    if (
        req.data == "real"
        and d.paper_id
        and not d.demo
        and not req.replication_mode
        and library is not None
    ):
        try:
            if library.mark_backtested(d.paper_id, run_id):
                say(f"Paper {d.paper_id} is now Backtested")
        except Exception as exc:  # a missing paper never fails the run itself
            store.finish(
                run_id,
                status="ok",
                metrics=metrics,
                warnings=[*warnings, f"couldn't update paper {d.paper_id}: {exc}"],
            )
    return RunResult(store.get(run_id), folder)


def _execute(
    req,
    settings,
    cal,
    sessions,
    catalog_path,
    strategy_cls,
    config_cls,
    d,
    params,
    model,
    starting_cash,
    warnings,
    say,
    folder,
    risk_cfg=None,
) -> dict[str, Any]:
    data = load_market_data(catalog_path, d.symbol, cal, sessions, bars_only=req.bars_only, say=say)
    if req.bars_only:
        warnings.append("bars only: fills at bar prices, no spread paid")
    say("Running ...")
    result = simulate(
        data,
        cal=cal,
        sessions=sessions,
        strategy_cls=strategy_cls,
        config_cls=config_cls,
        definition=d,
        params=params,
        model=model,
        cost_level=req.costs,
        starting_cash=starting_cash,
        bars_only=req.bars_only,
        replication_mode=req.replication_mode,
        risk_config=risk_cfg,
    )
    warnings.extend(result.warnings)
    _write_frames(folder, result.fills, result.daily, result.signals, result.signal_on_price)
    if result.risk_events:
        (folder / "risk_events.json").write_text(
            json.dumps([e.to_dict() for e in result.risk_events], indent=1)
        )
    return result.metrics


@dataclass
class MarketData:
    """One symbol's regular-session bars and quotes, ready for the engine."""

    instrument: Any
    venue: str
    bars: list
    quotes: list


def load_market_data(
    catalog_path: Path,
    symbol: str,
    cal: TradingCalendar,
    sessions: list[date],
    *,
    bars_only: bool = False,
    say=None,
) -> MarketData:
    """Load bars (and quotes) for ``sessions``, regular session only."""
    from paper2prod.data.catalog import bar_type, instrument_id, open_catalog

    say = say or (lambda _msg: None)
    catalog = open_catalog(catalog_path)
    instruments = [i for i in catalog.instruments() if i.id.symbol.value == symbol]
    if not instruments:
        raise BacktestError(f"{symbol} is not in {catalog_path}")
    instrument = instruments[0]
    venue = instrument.id.venue.value

    lo = datetime.combine(sessions[0], datetime.min.time(), tzinfo=UTC)
    hi = datetime.combine(sessions[-1], datetime.min.time(), tzinfo=UTC) + timedelta(days=2)
    say(f"Loading {symbol} bars and quotes {sessions[0]} -> {sessions[-1]} ...")
    bars = catalog.bars(bar_types=[str(bar_type(symbol, venue))], start=lo, end=hi)
    quotes = (
        []
        if bars_only
        else catalog.quote_ticks(
            instrument_ids=[str(instrument_id(symbol, venue))], start=lo, end=hi
        )
    )
    opens, closes = _session_windows(cal, sessions)
    bars = _in_session(bars, opens, closes, include_open=False)
    quotes = _in_session(quotes, opens, closes, include_open=True)
    if not bars:
        raise BacktestError("no bars inside regular sessions for that range")
    if not bars_only and not quotes:
        raise BacktestError(
            "the catalog has no quotes for that range, so fills can't pay the spread; load "
            "bbo-1m data, or pass --bars-only (the run is then flagged)"
        )
    say(f"  {len(bars):,} bars, {len(quotes):,} quotes in {len(sessions):,} sessions")
    return MarketData(instrument, venue, bars, quotes)


@dataclass
class SimResult:
    fills: list[dict]
    daily: list[dict]
    signals: list[tuple[int, str, float]]
    signal_on_price: dict[str, bool]
    metrics: dict[str, Any]
    warnings: list[str]
    risk_events: list = field(default_factory=list)


def simulate(
    data: MarketData,
    *,
    cal: TradingCalendar,
    sessions: list[date],
    strategy_cls,
    config_cls,
    definition,
    params: dict[str, Any],
    model: CommissionModel | None,
    cost_level: CostLevel,
    starting_cash: Decimal,
    bars_only: bool = False,
    replication_mode: bool = False,
    risk_config=None,
) -> SimResult:
    """Run one strategy on loaded data, in memory. Records nothing; ``run_backtest`` does.

    ``replication_mode`` is research only: the paper's own version, with shorts allowed, on a
    margin account with no settlement. It exists for the Replication test and is never tradable.
    """
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.backtest.models import FillModel
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    from paper2prod.backtest.fees import IbkrFeeModel
    from paper2prod.settlement import PlainCash, SettledCash
    from paper2prod.strategy import TradingContext

    warnings: list[str] = []
    venue = data.venue
    fee_model = IbkrFeeModel(model, cost_level, exchange_tz=cal.exchange_tz)
    risk_layer = None
    engine_kwargs: dict[str, Any] = {}
    if risk_config is not None:
        from nautilus_trader.config import RiskEngineConfig

        from paper2prod.risk import RiskLayer, nautilus_backstop

        risk_layer = RiskLayer(risk_config)
        # NautilusTrader's own risk engine: an independent order-rate and order-size cap.
        engine_kwargs["risk_engine"] = RiskEngineConfig(
            **nautilus_backstop(risk_config, [str(data.instrument.id)])
        )
    engine = BacktestEngine(
        BacktestEngineConfig(
            logging=LoggingConfig(log_level="ERROR", bypass_logging=True), **engine_kwargs
        )
    )
    engine.add_venue(
        Venue(venue),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN if replication_mode else AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(starting_cash, USD)],
        default_leverage=Decimal(1),
        fee_model=fee_model,
        # Limit orders fill only when the quote crosses them, not when it touches. At 2x every
        # market order also slips one tick.
        fill_model=FillModel(
            prob_fill_on_limit=0.0,
            prob_slippage=1.0 if cost_level == "2x" else 0.0,
            random_seed=0,
        ),
        bar_execution=bars_only,
    )
    fee_model.bind(engine.cache.quote_tick, engine.kernel.clock.timestamp_ns)
    engine.add_instrument(data.instrument)
    if data.quotes:
        engine.add_data(data.quotes)  # first: see the module docstring on look-ahead
    engine.add_data(data.bars)

    def estimate(shares: int, price: Decimal, is_sell: bool, half_spread: Decimal) -> Decimal:
        if model is None:
            return Decimal(0)
        cost = model.order_cost(
            shares=shares, price=price, is_sell=is_sell, level=cost_level, half_spread=half_spread
        )
        return cost.total

    ledger = PlainCash(starting_cash) if replication_mode else SettledCash(cal, starting_cash)
    ctx = TradingContext(
        calendar=cal,
        sessions=sessions,
        ledger=ledger,
        estimate_fees=estimate,
        slippage_ticks=1 if cost_level == "2x" else 0,
        fill_costs=fee_model.last_fill,
        replication_mode=replication_mode,
        risk=risk_layer,
        strategy_id=definition.id,
    )
    try:
        config = config_cls(symbol=definition.symbol, venue=venue, **params)
    except TypeError as exc:
        raise BacktestError(f"strategy params don't fit {definition.config}: {exc}") from exc
    strategy = strategy_cls(config)
    strategy.attach(ctx)
    engine.add_strategy(strategy)

    first_open = cal.open_close(sessions[0])[0]
    last_close = cal.open_close(sessions[-1])[1]
    try:
        engine.run(start=first_open - timedelta(minutes=1), end=last_close + timedelta(minutes=1))

        # Nautilus stops a backtest on its own (for example when the cash balance goes
        # negative) without raising, and its logger is off (it can start only once per
        # process), so a run only counts if every session reached its close.
        account = engine.cache.account_for_venue(Venue(venue))
        if len(ctx.daily) != len(sessions):
            last = ctx.daily[-1]["session"] if ctx.daily else "none"
            raise BacktestError(
                f"the engine stopped early: {len(ctx.daily)} of {len(sessions)} sessions "
                f"completed (last: {last}). NautilusTrader stops a run when the cash balance "
                "would go negative; the settled-cash guard is meant to prevent that, so please "
                "report it"
            )
        if not replication_mode:
            balance = account.balance_total(USD).as_decimal()
            if balance != ledger.total:
                raise BacktestError(
                    f"cash ledger {ledger.total} doesn't match the Nautilus account {balance}; "
                    "if the strategy overrides handle_event, it must call "
                    "super().handle_event(event)"
                )
    finally:
        engine.dispose()

    if replication_mode:
        warnings.append("REPLICATION MODE: the paper's own version, research only (shorts allowed)")
    if ctx.blocked:
        warnings.append(
            "orders blocked: " + ", ".join(f"{k} x{v}" for k, v in sorted(ctx.blocked.items()))
        )
    if ctx.forced_flattens:
        warnings.append(
            f"flattened by the platform at flatten time in {ctx.forced_flattens} sessions"
        )
    if ctx.not_flat_sessions:
        warnings.append(f"not flat at the close in {len(ctx.not_flat_sessions)} sessions")

    if risk_layer is not None:
        warnings.extend(_risk_summary(risk_layer, ctx.risk_shrinks))
    metrics = compute(
        ctx.daily,
        ctx.fills,
        starting_cash=starting_cash,
        blocked=dict(ctx.blocked),
        forced_flattens=ctx.forced_flattens,
        not_flat_sessions=len(ctx.not_flat_sessions),
    )
    if risk_layer is not None:
        metrics["risk"] = _risk_counts(risk_layer, ctx.risk_shrinks)
    return SimResult(
        ctx.fills,
        ctx.daily,
        ctx.signals,
        ctx.signal_on_price,
        metrics,
        warnings,
        risk_layer.events if risk_layer is not None else [],
    )


def _risk_counts(layer, shrinks: int) -> dict[str, Any]:
    out: dict[str, Any] = {"shrinks": shrinks, "blocks": {}, "halts": 0}
    for e in layer.events:
        if e.action == "block":
            out["blocks"][e.rule] = out["blocks"].get(e.rule, 0) + 1
        elif e.action == "halt":
            out["halts"] += 1
    return out


def _risk_summary(layer, shrinks: int) -> list[str]:
    c = _risk_counts(layer, shrinks)
    lines = []
    if c["shrinks"]:
        lines.append(f"risk layer shrank {c['shrinks']} buys")
    if c["halts"]:
        lines.append(f"risk layer halted new entries on {c['halts']} days (daily loss)")
    return lines


def _risk(path: Path, strategy_id: str):
    """config/risk.yaml, complete for this strategy, and a hash of it for the run's record."""
    from paper2prod.config import load_risk

    try:
        cfg = load_risk(path)
    except ConfigError as exc:
        raise BacktestError(str(exc)) from exc
    if cfg is None:
        raise BacktestError(
            f"--with-risk needs {path}: copy config/risk.example.yaml and set your own values"
        )
    missing = cfg.missing([strategy_id])
    if missing:
        raise BacktestError(f"set these in {path} first: {', '.join(missing)}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    return cfg, f"sha256:{digest}"

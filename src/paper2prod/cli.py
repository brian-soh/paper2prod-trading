"""The ``p2p`` command line. Command groups are added milestone by milestone."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer
import yaml

from paper2prod import __version__
from paper2prod.config import ConfigError, config_dir, load_costs, load_settings

app = typer.Typer(
    name="p2p",
    help="Paper2Prod: research papers to gated backtests, paper trading and live trading.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Check and show your configuration.", no_args_is_help=True)
app.add_typer(config_app, name="config")
data_app = typer.Typer(
    help="Market data: synthetic bars, Databento downloads and the catalogs.",
    no_args_is_help=True,
)
app.add_typer(data_app, name="data")
backtest_app = typer.Typer(
    help="Backtests with IBKR costs, and the log of every run.", no_args_is_help=True
)
app.add_typer(backtest_app, name="backtest")


def _version(value: bool) -> None:
    if value:
        typer.echo(f"paper2prod {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version, is_eager=True, help="Show the version."),
    ] = False,
) -> None:
    """Paper2Prod command line."""


def _paths(example: bool) -> tuple[Path, Path]:
    base = config_dir()
    if example:
        return base / "settings.example.yaml", base / "costs.example.yaml"
    return base / "settings.yaml", base / "costs.yaml"


@config_app.command("check")
def config_check(
    example: Annotated[
        bool, typer.Option("--example", help="Check the shipped *.example.yaml files instead.")
    ] = False,
) -> None:
    """Validate settings.yaml and costs.yaml. Exits non-zero on the first problem."""
    settings_path, costs_path = _paths(example)
    try:
        load_settings(settings_path)
        typer.echo(f"OK  {settings_path}")
        load_costs(costs_path)
        typer.echo(f"OK  {costs_path}")
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@config_app.command("show")
def config_show(
    example: Annotated[
        bool, typer.Option("--example", help="Show the shipped *.example.yaml files instead.")
    ] = False,
) -> None:
    """Print the settings as loaded, with defaults filled in."""
    settings_path, _ = _paths(example)
    try:
        settings = load_settings(settings_path)
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False).rstrip())


@app.command("app")
def run_app(
    port: Annotated[int, typer.Option(help="Port on 127.0.0.1 to serve on.")] = 8000,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the app in your browser.")
    ] = True,
) -> None:
    """Start the research app on this machine only (http://127.0.0.1:PORT)."""
    import threading
    import webbrowser

    import uvicorn

    from paper2prod.web.app import allowed_hosts_for, create_app

    try:
        settings = load_settings()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc

    application = create_app(settings, allowed_hosts=allowed_hosts_for(port))
    url = f"http://127.0.0.1:{port}/papers"
    typer.echo(f"Paper2Prod research app: {url}  (Ctrl+C to stop)")
    typer.echo(f"Library: {application.state.store.root}")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    # Bound to 127.0.0.1 only: the app is never reachable from other machines.
    uvicorn.run(application, host="127.0.0.1", port=port, log_level="warning")


# --- data -------------------------------------------------------------------------------------


def _settings_or_exit():
    try:
        return load_settings()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _calendar(settings):
    from paper2prod.calendar import TradingCalendar

    return TradingCalendar(
        settings.data.exchange_calendar,
        flatten_minutes_before_close=settings.flatten_minutes_before_close,
        display_timezone=settings.display_timezone,
    )


def _date(value: str, name: str):
    from datetime import date

    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter(f"{value!r} is not a YYYY-MM-DD date", param_hint=name) from exc


def _money(value) -> str:
    return f"US${value:,.2f}"


@data_app.command("synth")
def data_synth(
    seed: Annotated[int, typer.Option(help="Random seed. The same seed gives the same data.")] = 42,
    start: Annotated[
        str | None, typer.Option(help="First day (default: data.history_start).")
    ] = None,
    end: Annotated[
        str | None, typer.Option(help="Last day (default: last completed session).")
    ] = None,
    effect: Annotated[
        str, typer.Option(help="Planted last-half-hour momentum, e.g. 0.5. 0 means no edge.")
    ] = "0",
    quotes: Annotated[
        bool, typer.Option("--quotes/--no-quotes", help="Also make 1-minute quotes.")
    ] = True,
) -> None:
    """Generate seeded synthetic 1-minute SPY bars into the synthetic catalog. Free, no keys."""
    from decimal import Decimal, InvalidOperation

    from paper2prod.data.synthetic import SynthConfig, build_catalog

    settings = _settings_or_exit()
    cal = _calendar(settings)
    try:
        eff = Decimal(effect)
    except InvalidOperation as exc:
        raise typer.BadParameter(f"{effect!r} is not a number", param_hint="--effect") from exc
    if not Decimal(-5) <= eff <= Decimal(5):
        raise typer.BadParameter("keep --effect between -5 and 5", param_hint="--effect")
    cfg = SynthConfig(
        seed=seed,
        start=_date(start or settings.data.history_start, "--start"),
        end=_date(end, "--end") if end else cal.last_completed_session(),
        effect=eff,
        quotes=quotes,
        symbol=settings.data.symbols[0],
    )
    path = settings.data.synthetic_catalog_path
    typer.echo(
        f"Generating synthetic {cfg.symbol} bars {cfg.start} -> {cfg.end} "
        f"(seed {seed}, effect {eff})"
    )

    seen_years: set[int] = set()

    def progress(day, n):
        if day.year not in seen_years:  # one line per year
            seen_years.add(day.year)
            typer.echo(f"  ... {day.year}  ({n:,} bars so far)", err=True)

    manifest = build_catalog(cfg, cal, path, progress=progress)
    _print_manifest(path, manifest)


@data_app.command("info")
def data_info(
    synthetic: Annotated[
        bool, typer.Option("--synthetic", help="Show the synthetic catalog.")
    ] = False,
    verify: Annotated[
        bool, typer.Option(help="Re-hash the files and compare with the manifest.")
    ] = False,
) -> None:
    """Show what a catalog holds: coverage, records, cost, and whether it's synthetic."""
    from paper2prod.data.manifest import compute_snapshot_id, load_manifest

    settings = _settings_or_exit()
    path = settings.data.synthetic_catalog_path if synthetic else settings.data.catalog_path
    manifest = load_manifest(path)
    if manifest is None:
        hint = "uv run p2p data synth" if synthetic else "uv run p2p data estimate, then fetch"
        typer.echo(f"No catalog at {path} yet. Create one with: {hint}")
        raise typer.Exit(code=1)
    _print_manifest(path, manifest)
    if verify:
        actual = compute_snapshot_id(path)
        ok = actual == manifest.snapshot_id
        typer.echo(f"Verify    {'OK, files match the manifest' if ok else 'MISMATCH: ' + actual}")
        if not ok:
            raise typer.Exit(code=1)


def _print_manifest(path, manifest) -> None:
    cov = manifest.coverage()
    kind = "real market data"
    if manifest.synthetic and manifest.generator:
        g = manifest.generator
        kind = f"SYNTHETIC (not market data) · {g.model}, seed {g.seed}, effect {g.effect}"
    typer.echo(f"Catalog   {path}")
    typer.echo(f"Kind      {kind}")
    typer.echo(f"Snapshot  {manifest.snapshot_id}")
    typer.echo(f"Coverage  {cov[0]} -> {cov[1]}" if cov else "Coverage  empty")
    for e in manifest.entries:
        cost = "" if e.cost_usd is None else f"  {_money(e.cost_usd)}"
        dropped = f"  ({e.dropped:,} dropped: no valid price)" if e.dropped else ""
        typer.echo(
            f"  {e.schema_:<9} {','.join(e.symbols):<6} {e.dataset:<14} "
            f"{e.start} -> {e.end}  {e.records:>11,} records{cost}{dropped}"
        )
    if not manifest.synthetic:
        typer.echo(
            f"Spent     {_money(manifest.total_cost())} (Databento estimates at download time)"
        )


def _request(settings, symbols, schemas, start, end, dataset):
    from paper2prod.data.databento import Request

    cal = _calendar(settings)
    return Request(
        dataset=dataset or settings.data.dataset,
        symbols=tuple(symbols.split(",")) if symbols else tuple(settings.data.symbols),
        schemas=tuple(schemas.split(",")) if schemas else tuple(settings.data.schemas),
        start=_date(start or settings.data.history_start, "--start"),
        end=_date(end, "--end") if end else cal.last_completed_session(),
    )


def _plan_or_exit(settings, req):
    from paper2prod.data.databento import DataError, make_client, plan, read_api_key

    try:
        client = make_client(read_api_key())
        plans = plan(client, req, settings.data.raw_path)
    except DataError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    return client, plans


def _print_plan(req, plans) -> None:
    from paper2prod.data.databento import total

    typer.echo(f"Databento {req.dataset}  {req.start} -> {req.end}")
    for p in plans:
        what = "already downloaded, free" if p.cached else _money(p.cost)
        typer.echo(f"  {p.schema:<9} {p.symbol:<6} {what}")
    typer.echo(f"Total     {_money(total(plans))}")


SymbolsOpt = Annotated[
    str | None, typer.Option(help="Comma-separated symbols (default: data.symbols).")
]
SchemasOpt = Annotated[
    str | None, typer.Option(help="Comma-separated schemas (default: data.schemas).")
]
StartOpt = Annotated[
    str | None, typer.Option(help="First day, YYYY-MM-DD (default: data.history_start).")
]
EndOpt = Annotated[
    str | None, typer.Option(help="Last day, inclusive (default: last completed session).")
]
DatasetOpt = Annotated[str | None, typer.Option(help="Databento dataset (default: data.dataset).")]


@data_app.command("estimate")
def data_estimate(
    symbols: SymbolsOpt = None,
    schemas: SchemasOpt = None,
    start: StartOpt = None,
    end: EndOpt = None,
    dataset: DatasetOpt = None,
) -> None:
    """Show what a Databento download would cost. Downloads nothing, spends nothing."""
    settings = _settings_or_exit()
    req = _request(settings, symbols, schemas, start, end, dataset)
    _, plans = _plan_or_exit(settings, req)
    _print_plan(req, plans)


@data_app.command("fetch")
def data_fetch(
    symbols: SymbolsOpt = None,
    schemas: SchemasOpt = None,
    start: StartOpt = None,
    end: EndOpt = None,
    dataset: DatasetOpt = None,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation prompt.")] = False,
    max_cost: Annotated[
        str | None, typer.Option(help="Refuse if the estimate is above this many US$.")
    ] = None,
) -> None:
    """Download from Databento after showing the cost and asking you, then load the catalog."""
    import sys
    from decimal import Decimal

    from paper2prod.data.databento import DataError, download, load, total

    settings = _settings_or_exit()
    req = _request(settings, symbols, schemas, start, end, dataset)
    client, plans = _plan_or_exit(settings, req)
    _print_plan(req, plans)
    cost = total(plans)
    if max_cost is not None and cost > Decimal(max_cost):
        typer.echo(
            f"Refused: the estimate {_money(cost)} is above --max-cost {_money(Decimal(max_cost))}."
        )
        raise typer.Exit(code=1)
    if cost > 0 and not yes:
        if not sys.stdin.isatty():
            typer.echo(
                "Refused: this costs money and there's no terminal to confirm. Re-run with --yes."
            )
            raise typer.Exit(code=1)
        if not typer.confirm(
            f"Download for about {_money(cost)} of Databento credit?", default=False
        ):
            typer.echo("Nothing downloaded.")
            raise typer.Exit(code=1)
    try:
        download(client, req, plans)
        manifest = load(req, plans, settings.data.catalog_path)
    except DataError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _print_manifest(settings.data.catalog_path, manifest)


# --- backtest ---------------------------------------------------------------------------------


def _store(settings):
    from paper2prod.backtest.runner import Paths
    from paper2prod.backtest.runs import RunStore

    return RunStore(Paths(Path.cwd().resolve(), settings).db)


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:+.2f}%"


def _num(value, fmt="{:.2f}") -> str:
    return "n/a" if value is None else fmt.format(value)


def _print_run(run) -> None:
    m = run.metrics or {}
    kind = "SYNTHETIC" if run.synthetic else "real"
    typer.echo(f"Run       {run.id}  ({run.status})")
    typer.echo(f"Strategy  {run.strategy}" + (f"  paper {run.paper_id}" if run.paper_id else ""))
    typer.echo(f"Data      {kind} · {run.start} -> {run.end} · snapshot {run.snapshot_id}")
    plan = f" ({run.commission_plan})" if run.commission_plan else ""
    typer.echo(f"Costs     {run.cost_level}{plan}" + ("  BARS ONLY" if run.bars_only else ""))
    typer.echo(f"Params    {run.params}")
    dirty = " + uncommitted changes" if run.git_dirty else ""
    typer.echo(f"Code      {run.git_commit or 'no git'}{dirty} · strategy {run.code_hash}")
    if run.error:
        typer.echo(f"Error     {run.error}")
    if m:
        typer.echo(
            f"Result    {_money(Decimal(m['starting_cash']))} -> "
            f"{_money(Decimal(m['ending_equity']))}  ({_pct(m['total_return'])})"
        )
        typer.echo(
            f"          Sharpe {_num(m['sharpe'])} · max drawdown {_pct(m['max_drawdown'])} · "
            f"{m['trades']} trades · win rate {_pct(m['win_rate']).lstrip('+')} · "
            f"avg trade {_num(m['avg_trade_bps'], '{:+.1f}')} bps"
        )
        pct = m["commission_pct_of_traded"]
        typer.echo(
            f"          commission {_money(Decimal(m['commission']))}"
            + ("" if pct is None else f" ({pct * 100:.3f}% of traded value)")
            + f" · sell fees {_money(Decimal(m['sell_fees']))}"
            + f" · spread adj. {_money(Decimal(m['spread_adjustment']))}"
        )
    for w in run.warnings:
        typer.echo(f"Warning   {w}")


@backtest_app.command("run")
def backtest_run(
    strategy: Annotated[str, typer.Argument(help="Strategy ID, from its strategy.yaml.")],
    data: Annotated[
        str, typer.Option(help="real (Databento catalog) or synthetic (generated bars).")
    ] = "real",
    start: Annotated[str | None, typer.Option(help="First day (default: catalog start).")] = None,
    end: Annotated[str | None, typer.Option(help="Last day (default: catalog end).")] = None,
    costs: Annotated[str, typer.Option(help="Cost level: none, 1x or 2x.")] = "1x",
    param: Annotated[
        list[str] | None, typer.Option(help="Override a strategy param: name=value. Repeatable.")
    ] = None,
    bars_only: Annotated[
        bool, typer.Option("--bars-only", help="Fill on bars when there are no quotes (flagged).")
    ] = False,
) -> None:
    """Run a backtest and record it in the runs log (failed runs are recorded too)."""
    from paper2prod.backtest.runner import BacktestError, RunRequest, run_backtest
    from paper2prod.backtest.strategies import StrategyLoadError, parse_params
    from paper2prod.research.store import PaperStore

    settings = _settings_or_exit()
    if data not in ("real", "synthetic"):
        raise typer.BadParameter("use real or synthetic", param_hint="--data")
    try:
        params = parse_params(param or [])
    except StrategyLoadError as exc:
        raise typer.BadParameter(str(exc), param_hint="--param") from exc
    req = RunRequest(
        strategy_id=strategy,
        data=data,
        start=_date(start, "--start") if start else None,
        end=_date(end, "--end") if end else None,
        costs=costs,
        params=params,
        bars_only=bars_only,
    )
    library = PaperStore(settings.research.library_path)
    try:
        result = run_backtest(
            req, settings, library=library, progress=lambda m: typer.echo(m, err=True)
        )
    except BacktestError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _print_run(result.run)
    if result.run.status != "ok":
        raise typer.Exit(code=1)
    typer.echo(f"Files     {result.folder}")


@backtest_app.command("runs")
def backtest_runs(
    strategy: Annotated[str | None, typer.Option(help="Only this strategy.")] = None,
    paper: Annotated[str | None, typer.Option(help="Only this paper's strategies.")] = None,
    limit: Annotated[int, typer.Option(help="How many, newest first.")] = 30,
) -> None:
    """List recorded runs, newest first."""
    settings = _settings_or_exit()
    store = _store(settings)
    runs = store.list(strategy=strategy, paper_id=paper, limit=limit)
    if not runs:
        typer.echo("No runs yet. Start one with: uv run p2p backtest run <strategy-id>")
        return
    total = store.count(strategy=strategy, paper_id=paper)
    typer.echo(
        f"{'RUN':<22} {'STRATEGY':<20} {'DATA':<9} {'COSTS':<5} {'STATUS':<7} "
        f"{'RETURN':>8} {'SHARPE':>7} {'TRADES':>6}"
    )
    for r in runs:
        m = r.metrics or {}
        typer.echo(
            f"{r.id:<22} {r.strategy[:20]:<20} {'SYNTH' if r.synthetic else 'real':<9} "
            f"{r.cost_level:<5} {r.status:<7} {_pct(m.get('total_return')):>8} "
            f"{_num(m.get('sharpe')):>7} {m.get('trades', ''):>6}"
        )
    if total > len(runs):
        typer.echo(f"... {total - len(runs)} older runs not shown (--limit)")


@backtest_app.command("show")
def backtest_show(run_id: Annotated[str, typer.Argument(help="Run ID.")]) -> None:
    """Show one run: what it ran on, and its results."""
    settings = _settings_or_exit()
    run = _store(settings).get(run_id)
    if run is None:
        typer.echo(f"ERROR  no run {run_id!r}", err=True)
        raise typer.Exit(code=1)
    _print_run(run)


@backtest_app.command("strategies")
def backtest_strategies() -> None:
    """List the strategies found in research.strategies_path and examples/."""
    from paper2prod.backtest.runner import Paths
    from paper2prod.backtest.strategies import discover

    settings = _settings_or_exit()
    paths = Paths(Path.cwd().resolve(), settings)
    found, problems = discover(paths.strategy_roots)
    for f in found.values():
        d = f.definition
        flags = " (demo)" if d.demo else ""
        typer.echo(f"{d.id:<24} paper {d.paper_id or '-':<16} {f.folder}{flags}")
    if not found:
        typer.echo(f"No strategies in {', '.join(str(r) for r in paths.strategy_roots)}")
    for p in problems:
        typer.echo(f"ERROR  {p}", err=True)


if __name__ == "__main__":
    app()

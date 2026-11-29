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
spec_app = typer.Typer(help="Check a paper's spec against its PDF.", no_args_is_help=True)
app.add_typer(spec_app, name="spec")
strategy_app = typer.Typer(
    help="Create a strategy folder from a paper's spec (a template, never trading logic).",
    no_args_is_help=True,
)
app.add_typer(strategy_app, name="strategy")
gateway_app = typer.Typer(
    help="IB Gateway for the IBKR paper account: build, start, check. Paper only.",
    no_args_is_help=True,
)
app.add_typer(gateway_app, name="gateway")
risk_app = typer.Typer(
    help="Risk limits from config/risk.yaml: read-only here. They can only block or shrink.",
    no_args_is_help=True,
)
app.add_typer(risk_app, name="risk")
node_app = typer.Typer(
    help=(
        "The trading node on the IBKR paper account: promoted strategies only, shadow mode "
        "first. Paper only."
    ),
    no_args_is_help=True,
)
app.add_typer(node_app, name="node")
alerts_app = typer.Typer(
    help="Phone alerts through ntfy: a separate process that watches the node from outside.",
    no_args_is_help=True,
)
app.add_typer(alerts_app, name="alerts")
validate_app = typer.Typer(
    help="Gate 1: the eight tests that separate a real edge from luck and overfitting.",
    no_args_is_help=True,
)
app.add_typer(validate_app, name="validate")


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
    """Validate settings.yaml, costs.yaml and gates.yaml. Exits non-zero on the first problem."""
    from paper2prod.config import load_gates

    settings_path, costs_path = _paths(example)
    gates_path = config_dir() / "gates.yaml"
    try:
        settings = load_settings(settings_path)
        typer.echo(f"OK  {settings_path}")
        if settings.backtest.starting_cash is None:
            typer.echo("--    backtests still need backtest.starting_cash (what a run starts with)")
        costs = load_costs(costs_path)
        typer.echo(f"OK  {costs_path}")
        try:
            from paper2prod.costs import CommissionModel, CostsError

            CommissionModel(costs)
        except CostsError as exc:
            need = str(exc).removeprefix("costs.yaml: ").split(". ")[0]
            typer.echo(f"--    cost levels 1x and 2x still need it filled in: {need}")
            typer.echo("--    until then, backtests run only with --costs none")
        gates = load_gates(gates_path)
        typer.echo(f"OK  {gates_path} (rules v{gates.version})")
        from paper2prod.config import load_risk

        risk_path = config_dir() / ("risk.example.yaml" if example else "risk.yaml")
        if load_risk(risk_path) is None:
            typer.echo(
                f"--  {risk_path} not created yet (needed to promote; see risk.example.yaml)"
            )
        else:
            typer.echo(f"OK  {risk_path}")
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
    url = f"http://127.0.0.1:{port}/"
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

    return TradingCalendar.from_settings(settings)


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
    fx = run.asset_class == "fx"
    money = (lambda v: f"{run.currency} {v:,.2f}") if fx else _money
    if fx:
        typer.echo(
            f"Forex     {run.symbol} · amounts in {run.currency}, the account's base currency"
        )
    if m:
        typer.echo(
            f"Result    {money(Decimal(m['starting_cash']))} -> "
            f"{money(Decimal(m['ending_equity']))}  ({_pct(m['total_return'])})"
        )
        typer.echo(
            f"          Sharpe {_num(m['sharpe'])} · max drawdown {_pct(m['max_drawdown'])} · "
            f"{m['trades']} trades · win rate {_pct(m['win_rate']).lstrip('+')} · "
            f"avg trade {_num(m['avg_trade_bps'], '{:+.1f}')} bps"
        )
        pct = m["commission_pct_of_traded"]
        typer.echo(
            f"          commission {money(Decimal(m['commission']))}"
            + ("" if pct is None else f" ({pct * 100:.3f}% of traded value)")
            + (
                f" · odd-lot penalty {money(Decimal(m['odd_lot_penalty']))}"
                if fx
                else f" · sell fees {money(Decimal(m['sell_fees']))}"
            )
            + f" · spread adj. {money(Decimal(m['spread_adjustment']))}"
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
    with_risk: Annotated[
        bool,
        typer.Option(
            "--with-risk", help="Apply the risk layer from config/risk.yaml, as paper trading will."
        ),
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
        with_risk=with_risk,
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


# --- spec and strategy template ---------------------------------------------------------------


def _paper_store(settings):
    from paper2prod.research.store import PaperStore

    root = settings.research.library_path
    return PaperStore(root if root.is_absolute() else Path.cwd().resolve() / root)


@spec_app.command("check")
def spec_check(
    paper_id: Annotated[
        str | None, typer.Argument(help="Paper ID in the library (or use --file).")
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", help="A spec.yaml outside the library, e.g. the demo's."),
    ] = None,
) -> None:
    """Check a spec: every field filled and cited, every quote on its page of the PDF.

    Exits 1 when there are errors. Spec written and the strategy template need no errors.
    """
    from paper2prod.research.spec import Spec
    from paper2prod.research.store import LibraryError, PaperNotFound
    from paper2prod.research.validate import check_paper, check_spec

    if (paper_id is None) == (file is None):
        typer.echo("ERROR  give a paper ID or --file, not both", err=True)
        raise typer.Exit(code=2)
    try:
        if file is not None:
            spec = Spec.model_validate(yaml.safe_load(file.read_text()) or {})
            pdf = file.parent / "paper.pdf"
            check = check_spec(spec, None, pdf if pdf.exists() else None)
            label = str(file)
        else:
            check = check_paper(_paper_store(_settings_or_exit()), paper_id)
            label = paper_id
    except (OSError, ValueError, LibraryError, PaperNotFound) as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    for i in check.errors:
        typer.echo(f"ERROR    {i.label}: {i.message}")
    for i in check.warnings:
        typer.echo(f"WARNING  {i.label}: {i.message}")
    typer.echo(f"{label}: {check.summary()}")
    if not check.ok:
        raise typer.Exit(code=1)


@strategy_app.command("new")
def strategy_new(
    paper_id: Annotated[str, typer.Argument(help="Paper ID in the library.")],
    symbol: Annotated[str, typer.Option("--symbol", help="The ticker it trades, e.g. SPY.")],
    strategy_id: Annotated[
        str | None, typer.Option("--id", help="Strategy ID (default: the paper ID).")
    ] = None,
) -> None:
    """Create research.strategies_path/<id>/ from the paper's spec. Never overwrites."""
    from paper2prod.backtest.runner import Paths
    from paper2prod.research.store import LibraryError
    from paper2prod.research.template import TemplateError, create_strategy

    settings = _settings_or_exit()
    root, *other_roots = Paths(Path.cwd().resolve(), settings).strategy_roots
    try:
        folder = create_strategy(
            _paper_store(settings),
            paper_id,
            root,
            strategy_id=strategy_id or paper_id,
            symbol=symbol,
            other_roots=other_roots,
        )
    except (TemplateError, LibraryError) as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Created {folder}/strategy.py and strategy.yaml")
    for line in _next_steps(folder.name, settings, Path.cwd().resolve()):
        typer.echo(line)


def _next_steps(strategy_id: str, settings, base: Path) -> list[str]:
    """What to do after `strategy new`, including what a first backtest still needs."""
    from paper2prod.backtest.runner import Paths
    from paper2prod.data.manifest import load_manifest

    lines = ["Next: write your signal in on_bar, then run it:"]
    if settings.backtest.starting_cash is None:
        lines.append("  (first set backtest.starting_cash in config/settings.yaml)")
    if load_manifest(Paths(base, settings).catalog("synthetic")) is None:
        lines.append("  uv run p2p data synth")
    lines.append(f"  uv run p2p backtest run {strategy_id} --data synthetic")
    return lines


# --- validate (Gate 1) ------------------------------------------------------------------------

_STATE = {"pass": "PASS", "fail": "FAIL", "partial": "PARTIAL", "info": "INFO"}
_TEST_NAMES = {
    "replication": "Replication",
    "in_sample_permutation": "In-sample permutation",
    "walk_forward": "Walk-forward",
    "walk_forward_permutation": "Walk-forward permutation",
    "post_publication": "Post-publication",
    "cost_stress": "Cost stress",
    "deflated_sharpe": "Deflated Sharpe",
    "trade_reshuffle": "Trade reshuffle",
}


def _print_validation(v) -> None:
    flags = []
    if v.synthetic:
        flags.append("SYNTHETIC")
    if v.demo:
        flags.append("DEMO")
    if v.quick:
        flags.append("QUICK")
    typer.echo(f"Validation {v.id}  {v.strategy}  {v.status.upper()}  {' '.join(flags)}")
    typer.echo(
        f"  data {v.data_kind} {v.start or '?'} -> {v.end or '?'} · rules v{v.gates_version} · "
        f"shuffles {v.permutations_done}/{v.n_permutations}"
    )
    if v.chosen_params is not None:
        typer.echo(f"  chosen params {v.chosen_params}")
    if v.error:
        typer.echo(f"  ERROR {v.error}")
    if v.result:
        r = v.result
        typer.echo(f"\n  {r['passed']} of {r['of']} pass rules met")
        for key, card in r["tests"].items():
            name = _TEST_NAMES.get(key, key)
            typer.echo(f"  {_STATE[card['state']]:<8} {name:<25} {card['result']}")
            typer.echo(f"  {'':<8} {'':<25} rule: {card['rule']}")
    if not v.gate_eligible:
        why = [
            w
            for w, f in (("synthetic data", v.synthetic), ("a demo", v.demo), ("--quick", v.quick))
            if f
        ]
        typer.echo(f"\n  Can't count toward Gate 1: {', '.join(why)}.")


@validate_app.command("run")
def validate_run(
    strategy: Annotated[
        str | None, typer.Argument(help="Strategy ID (omit with --resume).")
    ] = None,
    data: Annotated[str, typer.Option(help="real (Databento catalog) or synthetic.")] = "real",
    quick: Annotated[
        bool,
        typer.Option("--quick", help="Fewer shuffles, for iterating; never counts for a gate."),
    ] = False,
    start: Annotated[str | None, typer.Option(help="First day (default: catalog start).")] = None,
    end: Annotated[str | None, typer.Option(help="Last day (default: catalog end).")] = None,
    workers: Annotated[
        int | None, typer.Option(help="Processes for the shuffles (default: cores - 1).")
    ] = None,
    resume: Annotated[
        str | None, typer.Option(help="Carry on an interrupted validation by its ID.")
    ] = None,
) -> None:
    """Run the eight Gate 1 tests. Every run it makes is logged; shuffles are saved as they go."""
    from paper2prod.config import load_gates
    from paper2prod.validation.run import ValidationError, ValidationRequest, run_validation

    if (strategy is None) == (resume is None):
        typer.echo("ERROR  give a strategy ID, or --resume <validation-id>", err=True)
        raise typer.Exit(code=2)
    if data not in ("real", "synthetic"):
        typer.echo("ERROR  --data must be real or synthetic", err=True)
        raise typer.Exit(code=2)
    settings = _settings_or_exit()
    try:
        gates = load_gates()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    req = ValidationRequest(
        strategy_id=strategy or "",
        data=data,
        quick=quick,
        start=_date(start, "--start") if start else None,
        end=_date(end, "--end") if end else None,
        workers=workers,
        resume=resume,
    )
    try:
        v = run_validation(
            req, settings, gates, library=_paper_store(settings), progress=typer.echo
        )
    except ValidationError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo("")
    _print_validation(v)
    if v.status != "ok":
        typer.echo(f"Resume with: uv run p2p validate run --resume {v.id}")
        raise typer.Exit(code=1)


@validate_app.command("list")
def validate_list(
    strategy: Annotated[str | None, typer.Option(help="Only this strategy.")] = None,
) -> None:
    """List validations, newest first."""
    from paper2prod.validation.store import ValidationStore

    vs = ValidationStore(_store(_settings_or_exit())).list(strategy=strategy)
    if not vs:
        typer.echo("No validations yet. Start one with: uv run p2p validate run <strategy-id>")
        return
    for v in vs:
        score = f"{v.result['passed']}/{v.result['of']}" if v.result else "-"
        flags = " ".join(
            f for f, on in (("SYNTHETIC", v.synthetic), ("DEMO", v.demo), ("QUICK", v.quick)) if on
        )
        typer.echo(
            f"{v.id}  {v.strategy:<22} {v.status:<8} {score:>5}  rules v{v.gates_version}  {flags}"
        )


@validate_app.command("show")
def validate_show(validation_id: Annotated[str, typer.Argument(help="Validation ID.")]) -> None:
    """Show one validation's scorecard."""
    from paper2prod.validation.store import ValidationStore

    v = ValidationStore(_store(_settings_or_exit())).get(validation_id)
    if v is None:
        typer.echo(f"ERROR  no validation {validation_id!r}", err=True)
        raise typer.Exit(code=1)
    _print_validation(v)


@app.command("report")
def report_cmd(
    validation_id: Annotated[str, typer.Argument(help="A finished validation's ID.")],
    out: Annotated[
        Path | None, typer.Option(help="Where to write it (default: data/reports/<id>.html).")
    ] = None,
) -> None:
    """Write the Gate 1 report: one self-contained HTML file (inline CSS, fonts and charts)."""
    from paper2prod.report.data import ReportError
    from paper2prod.report.render import write_report

    settings = _settings_or_exit()
    try:
        path = write_report(validation_id, settings, library=_paper_store(settings), out=out)
    except ReportError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Wrote {path}")


# --- promote (Gate 1) -------------------------------------------------------------------------


@app.command("promote")
def promote_cmd(
    strategy: Annotated[str, typer.Argument(help="The strategy to move to IBKR paper trading.")],
    validation: Annotated[
        str | None, typer.Option(help="The validation to promote on (default: the latest).")
    ] = None,
    note: Annotated[str | None, typer.Option(help="Why you're promoting (or revoking) it.")] = None,
    ack: Annotated[
        list[str] | None,
        typer.Option(help="Acknowledge a test that didn't pass, by key. Repeatable."),
    ] = None,
    confirm: Annotated[str | None, typer.Option(help="The strategy ID, typed to confirm.")] = None,
    revoke: Annotated[
        bool, typer.Option("--revoke", help="Withdraw this strategy's promotion instead.")
    ] = False,
) -> None:
    """Gate 1: promote a strategy to IBKR paper trading. Only you pass a gate.

    Shows the evidence and the setup, then asks you to acknowledge every test that didn't pass,
    write a note and type the strategy ID. Refuses demos, synthetic or --quick validations,
    stale code and unset risk values. Logged to data/promotions.jsonl.
    """
    from paper2prod.config import load_gates, load_risk
    from paper2prod.promotion import PromotionError, review
    from paper2prod.promotion import promote as do_promote
    from paper2prod.promotion import revoke as do_revoke

    settings = _settings_or_exit()
    library = _paper_store(settings)
    if revoke:
        text = note or typer.prompt("Why are you revoking it? (saved with the decision)")
        try:
            rec = do_revoke(strategy, settings, note=text, library=library)
        except PromotionError as exc:
            typer.echo(f"ERROR  {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(
            f"Revoked {strategy}'s Gate 1 promotion ({rec['revokes']}). Logged as {rec['id']}."
        )
        return
    try:
        risk, gates = load_risk(), load_gates()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    rv = review(
        strategy, settings, validation_id=validation, library=library, risk=risk, gates=gates
    )
    v = rv.validation
    typer.echo(f"Gate 1 review · {strategy}" + (f" · validation {v.id}" if v else ""))
    for e in rv.evidence:
        mark = {"pass": "✓", "partial": "!", "fail": "\u00d7"}.get(e["state"], "·")
        typer.echo(f"  {mark} {e['title']}: {e['detail']}")
    if rv.setup:
        typer.echo("Setup")
        for row in rv.setup:
            typer.echo(f"  {row['k']:<32} {row['v']}")
    for w in rv.warnings:
        typer.echo(f"WARNING  {w}")
    if rv.refusals:
        for r in rv.refusals:
            typer.echo(f"REFUSED  {r}", err=True)
        raise typer.Exit(code=1)
    given = set(ack or [])
    for a in rv.acks:
        if a.key in given:
            continue
        if not typer.confirm(a.text, default=False):
            typer.echo("Not promoted: every result that didn't pass needs your acknowledgement.")
            raise typer.Exit(code=1)
        given.add(a.key)
    text = note or typer.prompt("Why you're promoting it (saved with the decision)")
    typed = confirm or typer.prompt(f"Type {strategy} to confirm")
    try:
        rec = do_promote(
            strategy,
            settings,
            note=text,
            typed_id=typed,
            acknowledged=given,
            validation_id=v.id,
            library=library,
            risk=risk,
            gates=gates,
        )
    except PromotionError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"Promoted {strategy} to IBKR paper trading (Gate 1). Logged as {rec['id']}, "
        f"commit {(rec.get('git_commit') or '')[:7]}, report {rec['report']}."
    )
    typer.echo("Nothing trades yet: the paper node arrives in phase 2.")


@app.command("promotions")
def promotions_cmd() -> None:
    """List every promotion and revoke, oldest first, and check the log hasn't been edited."""
    from paper2prod.backtest.runner import Paths
    from paper2prod.promotion import PromotionError, log_for

    log = log_for(Paths(Path.cwd().resolve(), _settings_or_exit()))
    try:
        records = log.records()
    except PromotionError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not records:
        typer.echo("No promotions yet. Promote with: uv run p2p promote <strategy-id>")
        return
    for r in records:
        what = f"{r['from_stage']} -> {r['to_stage']}"
        typer.echo(
            f"{r['at']}  {r['kind']:<8} {r['strategy']:<22} gate {r['gate']}  {what}  {r['id']}"
        )
        typer.echo(f"{'':<27}note: {r['note']}")
    try:
        log.verify()
        typer.echo(f"OK  {log.path}: {len(records)} records, history intact")
    except PromotionError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


# --- gateway (IBKR paper) ---------------------------------------------------------------------

PAPER = "PAPER"
MONITOR_BIND = "127.0.0.1"  # the monitor never listens on a network interface


def _gw(fn, *args, **kwargs):
    from paper2prod.gateway import GatewayError

    try:
        return fn(*args, **kwargs)
    except GatewayError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@gateway_app.command("pin")
def gateway_pin(
    ibc_version: Annotated[
        str | None, typer.Option(help="IBC release to pin (default: the lock's).")
    ] = None,
) -> None:
    """Pin what the image is built from: base image digest, Gateway installer, IBC zip.

    Downloads IBKR's stable Gateway installer and IBC's release zip to data/gateway/, shows
    each file's size and sha256, and writes docker/ib-gateway/versions.lock once you confirm.
    """
    from paper2prod import gateway as gw

    base = Path.cwd().resolve()
    lock = _gw(gw.read_lock, base)
    channel = lock.get("IBG_CHANNEL") or "stable"
    ibc_v = ibc_version or lock.get("IBC_VERSION") or ""
    ibg_url = gw.IBG_URL.format(channel=channel)
    ibc_url = gw.IBC_URL.format(v=ibc_v)
    typer.echo(f"{PAPER}  This downloads, to data/gateway/ (gitignored):")
    typer.echo(f"  IB Gateway ({channel}), from IBKR:  {ibg_url}")
    typer.echo(f"  IBC {ibc_v}, from GitHub:        {ibc_url}")
    typer.echo("  and looks up the debian:bookworm-slim image's current digest with Docker.")
    if not typer.confirm("Download them?", default=False):
        raise typer.Exit(code=1)
    dl = base / "data" / "gateway"
    base_image = _gw(gw.resolve_base_image)
    typer.echo(f"Base image: {base_image}")
    ibg = _gw(gw.download, ibg_url, dl / f"ibgateway-{channel}.sh", say=typer.echo)
    ibg_sha = gw.sha256_file(ibg)
    typer.echo(f"IB Gateway installer: {ibg.stat().st_size / 1e6:.1f} MB, sha256 {ibg_sha}")
    shown = typer.prompt(
        f"Which IB Gateway version is IBKR's {channel} download page showing (e.g. 10.37)?"
    )
    ibg_version = _gw(gw.ibg_version_number, shown)
    ibc = _gw(gw.download, ibc_url, dl / f"IBCLinux-{ibc_v}.zip", say=typer.echo)
    ibc_sha = gw.sha256_file(ibc)
    typer.echo(f"IBC {ibc_v}: {ibc.stat().st_size / 1e6:.1f} MB, sha256 {ibc_sha}")
    new = {
        "BASE_IMAGE": base_image,
        "IBG_CHANNEL": channel,
        "IBG_VERSION": ibg_version,
        "IBG_SHA256": ibg_sha,
        "IBC_VERSION": ibc_v,
        "IBC_SHA256": ibc_sha,
    }
    for k in gw.LOCK_KEYS:
        if lock.get(k, "") != new[k]:
            typer.echo(f"  {k}: {lock.get(k) or '(empty)'} -> {new[k]}")
    if not typer.confirm("Write these to docker/ib-gateway/versions.lock?", default=False):
        raise typer.Exit(code=1)
    gw.write_lock(base, new)
    typer.echo(f"{PAPER}  Pinned. Build with: uv run p2p gateway build")


@gateway_app.command("build")
def gateway_build() -> None:
    """Build the IB Gateway image from the pinned versions (checksums are verified)."""
    from paper2prod import gateway as gw

    settings = _settings_or_exit()
    proc = _gw(gw.compose, Path.cwd().resolve(), settings, "build", gw.SERVICE)
    raise typer.Exit(code=proc.returncode)


@gateway_app.command("up")
def gateway_up() -> None:
    """Start IB Gateway for the paper account, on 127.0.0.1:4002 only."""
    from paper2prod import gateway as gw

    settings = _settings_or_exit()
    base = Path.cwd().resolve()
    missing = gw.env_file_ready(base)
    if missing:
        typer.echo(
            f"{PAPER}  ERROR  .env needs {', '.join(missing)} (copy .env.example; your paper "
            "login, typed by you)",
            err=True,
        )
        raise typer.Exit(code=1)
    proc = _gw(gw.compose, base, settings, "up", "-d", gw.SERVICE)
    if proc.returncode == 0:
        typer.echo(
            f"{PAPER}  Starting. The first login takes a minute or two: uv run p2p gateway status"
        )
    raise typer.Exit(code=proc.returncode)


@gateway_app.command("down")
def gateway_down() -> None:
    """Stop IB Gateway."""
    from paper2prod import gateway as gw

    proc = _gw(gw.compose, Path.cwd().resolve(), _settings_or_exit(), "down")
    raise typer.Exit(code=proc.returncode)


@gateway_app.command("logs")
def gateway_logs(
    tail: Annotated[int, typer.Option(help="How many lines.")] = 100,
) -> None:
    """Show IB Gateway's and IBC's log (the login is never logged)."""
    from paper2prod import gateway as gw

    proc = _gw(
        gw.compose,
        Path.cwd().resolve(),
        _settings_or_exit(),
        "logs",
        "--tail",
        str(tail),
        gw.SERVICE,
    )
    raise typer.Exit(code=proc.returncode)


@gateway_app.command("status")
def gateway_status() -> None:
    """Is the container running and healthy, and does the paper port answer?"""
    from paper2prod import gateway as gw

    settings = _settings_or_exit()
    base = Path.cwd().resolve()
    p = settings.ibkr.paper
    lock = _gw(gw.read_lock, base)
    missing = gw.unpinned(lock)
    typer.echo(
        f"{PAPER}  versions.lock: "
        + (
            "not pinned yet (uv run p2p gateway pin)"
            if missing
            else f"IB Gateway {lock['IBG_VERSION']} ({lock['IBG_CHANNEL']}), "
            f"IBC {lock['IBC_VERSION']}"
        )
    )
    if not missing:
        proc = _gw(
            gw.compose,
            base,
            settings,
            "ps",
            "--format",
            "{{.Service}} {{.State}} {{.Status}}",
            capture=True,
        )
        typer.echo(f"{PAPER}  container: {(proc.stdout or '').strip() or 'not running'}")
    answers = gw.port_open(p.host, p.port)
    typer.echo(f"{PAPER}  {p.host}:{p.port}: {'answers' if answers else 'no answer'}")
    if not answers:
        raise typer.Exit(code=1)


def _last_close(settings):
    """The last completed session's close: where IBKR historical bars are asked to end."""
    cal = _calendar(settings)
    return cal.open_close(cal.last_completed_session())[1]


def _session(settings):
    from paper2prod import gateway as gw

    p = settings.ibkr.paper
    return _gw(gw.ib_session, p.host, p.port, p.client_ids.check)


@gateway_app.command("check")
def gateway_check(
    symbol: Annotated[str, typer.Option(help="The symbol to check.")] = "SPY",
) -> None:
    """Read-only: account, settled cash, positions, a contract, one day of bars, data type."""
    from paper2prod import gateway as gw

    settings = _settings_or_exit()
    session = _session(settings)
    try:
        rep = gw.run_check(
            session,
            symbol=symbol,
            expected_account=settings.ibkr.paper.account_id,
            bars_end=_last_close(settings),
        )
    finally:
        session.close()
    acct = ", ".join(rep.accounts) or "none"
    match = (
        ""
        if rep.account_ok is None
        else (" (matches settings)" if rep.account_ok else " (NOT the one in settings)")
    )
    typer.echo(f"{PAPER}  account: {acct}{match}")
    for currency, tags in sorted(rep.summary.items()):
        keys = ("NetLiquidation", "TotalCashValue", "CashBalance", "SettledCash", "AvailableFunds")
        shown = ", ".join(f"{k} {tags[k]}" for k in keys if k in tags)
        if shown:
            typer.echo(f"{PAPER}  {currency}: {shown}")
    typer.echo(
        f"{PAPER}  positions: {len(rep.positions)}"
        + "".join(f"\n          {s} {q} @ {c:.2f}" for _, s, q, c in rep.positions)
    )
    typer.echo(f"{PAPER}  open orders: {len(rep.open_orders)}")
    if rep.contract:
        c = rep.contract
        typer.echo(
            f"{PAPER}  {c['symbol']}: conId {c['con_id']}, {c['primary_exchange']}, "
            f"{c['currency']}, tick {c['min_tick']}"
        )
    if rep.bars:
        first, last = rep.bars[0], rep.bars[-1]
        typer.echo(
            f"{PAPER}  bars: {len(rep.bars)} x 1 min, {first['time']} -> {last['time']}, "
            f"last close {last['close']}"
        )
    price = f", last {rep.last_price:.2f}" if rep.last_price else ""
    typer.echo(f"{PAPER}  market data: {rep.data_type}{price}")
    if rep.data_type.startswith("delayed"):
        typer.echo(
            f"{PAPER}  (delayed: real-time data needs US$500+ equity, a subscription, "
            "and sharing it with paper)"
        )
    for note in rep.notes:
        typer.echo(f"{PAPER}  note: {note}")
    for prob in rep.problems:
        typer.echo(f"{PAPER}  PROBLEM  {prob}", err=True)
    if rep.problems:
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  OK: the paper gateway connects.")
    if rep.waiting:
        typer.echo(
            f"{PAPER}  Waiting on a market data subscription: {', '.join(rep.waiting)}. "
            "Research history comes from Databento, which doesn't need one."
        )


@gateway_app.command("order-test")
def gateway_order_test(
    symbol: Annotated[str, typer.Option(help="The symbol to test with.")] = "SPY",
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation.")] = False,
) -> None:
    """Paper only: place one 1-share limit buy at half the last price, then cancel it."""
    from paper2prod import gateway as gw

    settings = _settings_or_exit()
    if not yes and not typer.confirm(
        f"{PAPER}: place one 1-share {symbol} limit buy at half the last price on the paper "
        "account, then cancel it?",
        default=False,
    ):
        raise typer.Exit(code=1)
    session = _session(settings)
    try:
        rep = _gw(
            gw.run_order_test,
            session,
            symbol=symbol,
            expected_account=settings.ibkr.paper.account_id,
            bars_end=_last_close(settings),
        )
    finally:
        session.close()
    for step in rep.steps:
        typer.echo(f"{PAPER}  {step}")
    if not rep.ok:
        typer.echo(f"{PAPER}  FAILED: the order wasn't both acknowledged and cancelled", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  OK: orders reach IBKR and cancel cleanly.")


# --- data, forex --------------------------------------------------------------------------------


def _fx_calendar(settings):
    from paper2prod.fx.calendar import FxCalendar

    try:
        return FxCalendar.from_settings(settings)
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _fx_pairs_or_exit(settings, chosen: list[str] | None):
    """The pairs to act on: those named, which must be in forex.pairs, or all of forex.pairs."""
    allowed = settings.forex.pairs
    if not allowed:
        typer.echo("ERROR  set forex.pairs in config/settings.yaml first", err=True)
        raise typer.Exit(code=1)
    pairs = _pairs(chosen) if chosen else _pairs(allowed)
    unknown = [p.symbol for p in pairs if p.symbol not in allowed]
    if unknown:
        typer.echo(f"ERROR  {', '.join(unknown)} isn't in forex.pairs in settings", err=True)
        raise typer.Exit(code=1)
    return pairs


@data_app.command("fx-synth")
def data_fx_synth(
    start: Annotated[str, typer.Option(help="First day, YYYY-MM-DD.")],
    end: Annotated[str, typer.Option(help="Last day, YYYY-MM-DD.")],
    seed: Annotated[int, typer.Option(help="Random seed. The same seed gives the same data.")] = 42,
    effect: Annotated[
        str, typer.Option(help="Planted momentum for the demo, e.g. 0.5. 0 means no edge.")
    ] = "0",
    pair: Annotated[
        list[str] | None, typer.Option("--pair", help="A pair from forex.pairs. Default: all.")
    ] = None,
) -> None:
    """Generate seeded synthetic forex quotes into the synthetic forex catalog. Free, no keys.
    Not market data: every report built on it says SYNTHETIC."""
    from decimal import InvalidOperation

    from paper2prod.fx.data import FxSynthConfig, build_fx_catalog

    settings = _settings_or_exit()
    cal = _fx_calendar(settings)
    pairs = _fx_pairs_or_exit(settings, pair)
    try:
        eff = Decimal(effect)
    except InvalidOperation as exc:
        raise typer.BadParameter(f"{effect!r} is not a number", param_hint="--effect") from exc
    if not Decimal(-5) <= eff <= Decimal(5):
        raise typer.BadParameter("keep --effect between -5 and 5", param_hint="--effect")
    configs = [
        FxSynthConfig(
            p,
            seed=seed + n,
            start=_date(start, "--start"),
            end=_date(end, "--end"),
            effect=eff,
            # A plausible level for the walk to start from; synthetic, not a market price.
            start_price=Decimal("150.000") if p.quote == "JPY" else Decimal("1.10000"),
            tick=Decimal("0.005") if p.quote == "JPY" else Decimal("0.00005"),
        )
        for n, p in enumerate(pairs)
    ]
    path = settings.forex.synthetic_catalog_path
    typer.echo(
        f"Generating synthetic forex quotes for {', '.join(p.symbol for p in pairs)} "
        f"{start} -> {end} (seed {seed}, effect {eff})"
    )
    manifest = build_fx_catalog(configs, cal, path)
    for e in manifest.entries:
        typer.echo(f"  {e.symbols[0]}: {e.records:,} quotes, {e.start} -> {e.end}")
    typer.echo(f"SYNTHETIC forex catalog at {path} (snapshot {manifest.snapshot_id})")


@data_app.command("fx-fetch")
def data_fx_fetch(
    pair: Annotated[str, typer.Option(help="A pair from forex.pairs, e.g. EUR/USD.")],
    start: Annotated[str, typer.Option(help="First day, YYYY-MM-DD.")],
    end: Annotated[str, typer.Option(help="Last day, YYYY-MM-DD.")],
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask for confirmation.")] = False,
) -> None:
    """Download 1-minute bid and ask history for a pair from IBKR's paper gateway into the real
    forex catalog. Shows how many requests and how long first, and asks. Read-only at IBKR."""
    from paper2prod.fx.data import FxDataError, fetch_fx_history, plan_fetch

    settings = _settings_or_exit()
    cal = _fx_calendar(settings)
    (p,) = _fx_pairs_or_exit(settings, [pair])
    plan = plan_fetch(p, _date(start, "--start"), _date(end, "--end"), cal)
    if not plan.days:
        typer.echo("ERROR  no forex days in that range", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  {plan.describe()}")
    if not yes:
        typer.confirm(f"{PAPER}  Download it now?", abort=True)
    session = _session(settings)
    try:
        manifest = fetch_fx_history(
            session,
            p,
            plan,
            cal,
            settings.forex.catalog_path,
            progress=lambda day, n: typer.echo(f"{PAPER}    {day}: {n:,} quotes"),
        )
    except (FxDataError, _gateway_error()) as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        session.close()
    typer.echo(f"{PAPER}  forex catalog at {settings.forex.catalog_path} ({manifest.snapshot_id})")


def _gateway_error():
    from paper2prod.gateway import GatewayError

    return GatewayError


# --- gateway, forex -----------------------------------------------------------------------------


def _mask_account(account: str) -> str:
    return account[:2] + "•••" + account[-4:] if len(account) > 6 else account[:2] + "•••"


def _pairs(values: list[str]):
    from paper2prod.fx.pairs import Pair, PairError

    try:
        return [Pair.parse(v) for v in values]
    except PairError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@gateway_app.command("fx-check")
def gateway_fx_check(
    pair: Annotated[
        list[str], typer.Option("--pair", help="A currency pair, e.g. EUR/USD. Repeatable.")
    ],
    depth: Annotated[
        bool, typer.Option("--depth/--no-depth", help="Also probe how far back history goes.")
    ] = True,
    save: Annotated[
        Path | None, typer.Option(help="Also write the findings as JSON here (accounts masked).")
    ] = None,
) -> None:
    """Read-only: what the paper gateway offers for forex. Balances per currency, how a pair is
    reported, its quote, and how much 1-minute history there is. Places no order."""
    import json
    from dataclasses import asdict

    from paper2prod.fx import gateway as fxgw

    settings = _settings_or_exit()
    pairs = _pairs(pair)
    session = _session(settings)
    try:
        rep = _gw(
            fxgw.run_fx_check,
            session,
            pairs,
            expected_account=settings.ibkr.paper.account_id,
            depth=depth,
        )
    finally:
        session.close()
    shown = ", ".join(_mask_account(a) for a in rep.accounts) or "none"
    typer.echo(f"{PAPER}  accounts: {shown} (paper only: {'yes' if rep.paper_only else 'NO'})")
    for currency, tags in sorted(rep.summary.items()):
        cash = tags.get("TotalCashValue") or tags.get("CashBalance")
        if cash is not None:
            typer.echo(f"{PAPER}  cash {currency}: {cash}")
    fx_positions = [p for p in rep.positions if p.get("sec_type") == "CASH"]
    typer.echo(f"{PAPER}  forex positions reported: {len(fx_positions)}")
    for p in fx_positions:
        typer.echo(
            f"{PAPER}    {p['symbol']}.{p['currency']} {p['shares']} (contract {p['con_id']})"
        )
    for facts in rep.pairs:
        typer.echo(f"{PAPER}  {facts.pair}")
        if facts.contract:
            c = facts.contract
            typer.echo(
                f"{PAPER}    contract {c.get('con_id')} · {c.get('sec_type')} on "
                f"{c.get('exchange')} · tick {c.get('min_tick')} · min size {c.get('min_size')}"
            )
        if facts.quote:
            q = facts.quote
            typer.echo(f"{PAPER}    quote {q.get('bid')} / {q.get('ask')} · data: {q.get('kind')}")
        for what, head in facts.head.items():
            typer.echo(f"{PAPER}    earliest {what}: {head}")
        for what, d in facts.day.items():
            typer.echo(f"{PAPER}    1 day of 1-minute {what}: {d['bars']} bars in {d['seconds']}s")
        for d in facts.depth:
            result = f"{d['bars']} bars in {d.get('seconds')}s" if d["bars"] else d.get("error")
            typer.echo(f"{PAPER}    {d['days_back']} days back: {result}")
        for problem in facts.problems:
            typer.echo(f"{PAPER}    PROBLEM {problem}")
    for problem in rep.problems:
        typer.echo(f"{PAPER}  PROBLEM {problem}")
    if save is not None:
        data = asdict(rep)
        data["accounts"] = [_mask_account(a) for a in rep.accounts]
        for p in data["positions"]:
            p["account"] = _mask_account(str(p.get("account", "")))
        save.parent.mkdir(parents=True, exist_ok=True)
        save.write_text(json.dumps(data, indent=1, default=str))
        typer.echo(f"{PAPER}  saved to {save}")


@gateway_app.command("fx-order-test")
def gateway_fx_order_test(
    pair: Annotated[str, typer.Option(help="The pair to test, e.g. EUR/USD.")],
    units: Annotated[int, typer.Option(help="Units of the base currency in each test order.")],
    away: Annotated[
        str,
        typer.Option(help='How far from the market the limits sit, as a fraction, e.g. "0.05".'),
    ],
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask for confirmation.")] = False,
) -> None:
    """Place one limit buy far below and one limit sell far above the market in a pair on the
    PAPER account, and cancel both at once. Shows whether forex orders are accepted both ways."""
    from decimal import InvalidOperation

    from paper2prod.fx import gateway as fxgw

    settings = _settings_or_exit()
    (p,) = _pairs([pair])
    try:
        fraction = Decimal(away)
    except InvalidOperation as exc:
        typer.echo(f'{PAPER}  ERROR  --away is a fraction such as "0.05"', err=True)
        raise typer.Exit(code=1) from exc
    if not yes:
        typer.confirm(
            f"{PAPER}  Place a BUY and a SELL limit of {units} {p}, {fraction:.1%} from the "
            "market, on the paper account, and cancel both at once?",
            abort=True,
        )
    session = _session(settings)
    try:
        rep = _gw(
            fxgw.run_fx_order_test,
            session,
            p,
            units=units,
            away=fraction,
            expected_account=settings.ibkr.paper.account_id,
        )
    finally:
        session.close()
    for step in rep.steps:
        typer.echo(f"{PAPER}  {step}")
    if not rep.ok:
        typer.echo(
            f"{PAPER}  The paper account did NOT accept and cancel both forex test orders.",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  Both forex test orders were accepted and cancelled. Nothing filled.")


# --- risk ---------------------------------------------------------------------------------------


@risk_app.command("show")
def risk_show(
    forex: Annotated[
        bool, typer.Option("--forex", help="Show the forex limits instead of the stock ones.")
    ] = False,
) -> None:
    """Show your risk limits from config/risk.yaml (read-only) and what's still unset."""
    from paper2prod.config import load_risk

    try:
        risk = load_risk()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if risk is None:
        typer.echo(
            "config/risk.yaml doesn't exist yet: copy config/risk.example.yaml and set your "
            "own values. It ships blank; Paper2Prod never picks them."
        )
        raise typer.Exit(code=1)

    def show(v):
        return "not set" if v is None else str(v)

    if forex:
        fx = risk.forex
        base = _settings_or_exit().base_currency
        typer.echo(f"Forex limits (paper only). Every amount is in {base}, your base currency.")
        typer.echo("They can only block or shrink, and change no stock limit.")
        for name in type(fx).model_fields:
            if name != "strategies":
                typer.echo(f"  {name:<25} {show(getattr(fx, name))}")
        typer.echo("Forex strategies")
        if not fx.strategies:
            typer.echo("  none yet")
        for sid, s in sorted(fx.strategies.items()):
            typer.echo(f"  {sid:<25} max_notional {show(s.max_notional)}")
        unset = fx.missing(list(fx.strategies))
        if unset:
            typer.echo(f"Unset: {', '.join(unset)}. Forex paper trading won't start until set.")
            raise typer.Exit(code=1)
        typer.echo("All set.")
        return

    typer.echo("Account")
    typer.echo(f"  sizing_capital            {show(risk.account.sizing_capital)}")
    typer.echo("Limits (they can only block or shrink)")
    for name in type(risk.limits).model_fields:
        typer.echo(f"  {name:<25} {show(getattr(risk.limits, name))}")
    typer.echo("Strategies")
    if not risk.strategies:
        typer.echo("  none yet")
    for sid, s in sorted(risk.strategies.items()):
        typer.echo(f"  {sid:<25} cash_share {show(s.cash_share)}")
    missing = risk.missing(list(risk.strategies))
    if missing:
        typer.echo(f"Unset: {', '.join(missing)}. Paper trading won't start until they're set.")
        raise typer.Exit(code=1)
    typer.echo("All set.")


# --- node (IBKR paper) --------------------------------------------------------------------------


# Which node a `p2p node` command is about: the stock node or the forex node. They are
# separate processes with separate folders; every command acts on one of them.
_ASSET = {"value": "stock"}
AssetOpt = Annotated[
    str,
    typer.Option("--asset", help="Which node: stock (the default) or fx (the forex node)."),
]


def _use_asset(asset: str) -> bool:
    """Point this command at one node. Returns whether it is the forex node."""
    if asset not in ("stock", "fx"):
        raise typer.BadParameter("stock or fx", param_hint="--asset")
    _ASSET["value"] = asset
    return asset == "fx"


def _node_dirs(settings):
    if _ASSET["value"] == "fx":
        from paper2prod.fx.session import fx_node_dirs

        return fx_node_dirs(settings, Path.cwd())
    from paper2prod.node.session import node_dirs

    return node_dirs(settings, Path.cwd())


@node_app.callback()
def node_group(asset: AssetOpt = "stock") -> None:
    """The trading node (IBKR paper account). `--asset fx` goes before the command and points
    it at the forex node: `p2p node --asset fx check`."""
    _use_asset(asset)


def _node_calendar(settings):
    return _fx_calendar(settings) if _ASSET["value"] == "fx" else _calendar(settings)


def _print_checks(result) -> None:
    for c in result.checks:
        mark = "ok  " if c.ok else ("FAIL" if c.blocking else "note")
        typer.echo(f"{PAPER}  {mark}  {c.name}: {c.detail}")


def _print_refusals(refusals) -> None:
    for r in refusals:
        who = "every strategy" if r.strategy == "*" else r.strategy
        typer.echo(f"{PAPER}  refused  {who}:")
        for reason in r.reasons:
            typer.echo(f"{PAPER}             {reason}")


def _node_session(check_only: bool):
    from paper2prod.node.session import NodeError, run_session

    settings = _settings_or_exit()
    if _ASSET["value"] == "fx":
        from paper2prod.fx.session import run_fx_session as run_session
    try:
        return settings, run_session(
            settings,
            Path.cwd(),
            check_only=check_only,
            say=lambda m: typer.echo(f"{PAPER}  {m}"),
        )
    except NodeError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@node_app.command("check")
def node_check() -> None:
    """Read-only: which strategies may run, and the pre-open checks. Places no order."""
    _settings, out = _node_session(check_only=True)
    _print_refusals(out.refusals)
    _print_checks(out.checks)
    typer.echo(f"{PAPER}  market data: {out.data} · this session would run in {out.mode} mode")
    for why in out.shadow_because:
        typer.echo(f"{PAPER}    shadow because {why}")
    if not out.checks.ok:
        typer.echo(f"{PAPER}  Checks failed: the node would not start.")
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  All blocking checks passed.")


@node_app.command("run")
def node_run() -> None:
    """Run today's session, then reconcile and exit. Shadow mode unless config says otherwise."""
    fx = _ASSET["value"] == "fx"
    _settings, out = _node_session(check_only=False)
    _print_refusals(out.refusals)
    _print_checks(out.checks)
    if not out.started:
        typer.echo(f"{PAPER}  ERROR  nothing started: {out.problem}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{PAPER}  {out.mode} session finished on {out.data} data.")
    for sid, ran in (out.summary or {}).get("strategies", {}).items():
        unit = f"{(out.summary or {}).get('currency', '')} " if fx else "US$"
        typer.echo(
            f"{PAPER}    {sid}: result {unit}{ran['result']} · {ran['fills']} fills · "
            f"{'flat' if ran['flat'] else 'NOT FLAT'}"
        )
    for currency, amount in ((out.summary or {}).get("residue") or {}).items():
        typer.echo(f"{PAPER}    left in {currency}: {amount} (reported, not converted)")
    if out.recon is not None:
        typer.echo(f"{PAPER}  reconciliation: {'matched' if out.recon.ok else 'MISMATCH'}")
        for row in out.recon.rows:
            if not row.ok:
                typer.echo(f"{PAPER}    {row.item}: ours {row.ours} · IBKR {row.ibkr} {row.note}")
    if out.problem:
        typer.echo(f"{PAPER}  ERROR  {out.problem}", err=True)
    if not out.ok:
        raise typer.Exit(code=1)


@node_app.command("status")
def node_status() -> None:
    """What the node last recorded: heartbeat, halts, pauses, the last session."""
    from paper2prod.node import reconcile
    from paper2prod.node.state import heartbeat_age, load_state, node_running

    dirs = _node_dirs(_settings_or_exit())
    state = load_state(dirs.state)
    age = heartbeat_age(dirs.heartbeat)
    beat = "never" if age is None else f"{age:.0f}s ago"
    typer.echo(
        f"{PAPER}  node {'running' if node_running(dirs) else 'not running'} · heartbeat {beat}"
    )
    typer.echo(f"{PAPER}  last session {state.session or 'none'} · mode {state.mode or '-'}")
    if state.halt:
        typer.echo(f"{PAPER}  halted for {state.halt['session']}: {state.halt.get('reason')}")
    for sid, info in sorted(state.paused.items()):
        typer.echo(f"{PAPER}  paused {sid} (by hand, {info.get('at')}): {info.get('note') or '-'}")
    for sid, info in sorted(state.autopaused.items()):
        typer.echo(
            f"{PAPER}  auto-paused {sid}: drawdown {info.get('depth')} past {info.get('band')}"
        )
    waiting = reconcile.blocking(dirs)
    if waiting is not None:
        typer.echo(
            f"{PAPER}  reconciliation mismatch from {waiting.session} blocks the next session"
        )
    for day in sorted(state.sessions)[-5:]:
        s = state.sessions[day]
        clean = "clean" if s.get("clean") else "not clean"
        typer.echo(f"{PAPER}  {day}  {s.get('mode')} · {s.get('data')} · {clean}")


@node_app.command("events")
def node_events(
    session: Annotated[str | None, typer.Option(help="Session date, YYYY-MM-DD.")] = None,
    kind: Annotated[str | None, typer.Option(help="Only this kind of event.")] = None,
    last: Annotated[int, typer.Option(help="Show the last N events.", min=1)] = 40,
) -> None:
    """Print a session's event log (after checking it wasn't edited)."""
    from paper2prod.node.events import EventLogError, read_events, verify
    from paper2prod.node.state import load_state

    settings = _settings_or_exit()
    dirs = _node_dirs(settings)
    folder = dirs.root / "events"
    files = sorted(folder.glob("*.jsonl")) if folder.exists() else []
    if session is not None:
        files = [f for f in files if f.stem == session]
    if not files:
        typer.echo(f"{PAPER}  no event log{' for ' + session if session else ''} yet")
        raise typer.Exit(code=1)
    path = files[-1]
    recorded = load_state(dirs.state).sessions.get(path.stem, {})
    try:
        verify(path, head=recorded.get("head"), count=recorded.get("events"))
        events = read_events(path)
    except EventLogError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    cal = _node_calendar(settings)
    shown = [e for e in events if kind is None or e["kind"] == kind][-last:]
    import json
    from datetime import datetime as _dt

    for e in shown:
        at = cal.to_display(_dt.fromisoformat(e["ts"])).strftime("%H:%M:%S")
        who = f" {e['strategy']}" if e.get("strategy") else ""
        typer.echo(f"{PAPER}  {at}  {e['kind'].upper():<11}{who}  {json.dumps(e['payload'])}")
    typer.echo(f"{PAPER}  {path.stem}: {len(events)} events, chain verified ({e['mode']} mode)")


def _node_command(action: str, *, strategy=None, note: str = "", confirm=None) -> None:
    """Send a command to the running node; or, for a halt, pause or resume while it isn't
    running, record it in the node's state so the next session starts with it."""
    import time
    from datetime import UTC, datetime, timedelta

    from paper2prod.node import commands
    from paper2prod.node.state import load_state, node_running, save_state

    settings = _settings_or_exit()
    dirs = _node_dirs(settings)
    try:
        cmd = commands.new_command(
            action, user="cli", strategy=strategy, note=note, confirm=confirm
        )
    except commands.CommandError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if node_running(dirs):
        commands.send(dirs, cmd)
        ack = None
        for _ in range(50):
            ack = commands.read_ack(dirs, cmd["id"])
            if ack is not None:
                break
            time.sleep(0.2)
        if ack is None:
            typer.echo(
                f"{PAPER}  ERROR  the node didn't answer within 10s. The command is still queued; "
                "if the node is hung, run the kill script: uv run p2p kill",
                err=True,
            )
            raise typer.Exit(code=1)
        typer.echo(f"{PAPER}  {ack['result']}: {ack['reason']}")
        if ack["result"] != "ack":
            raise typer.Exit(code=1)
        return
    cal = _node_calendar(settings)
    now = datetime.now(UTC)
    forex = _ASSET["value"] == "fx"
    # A forex day is named by the date it closes on, so "today" is the day open now or next.
    today = cal.next_session(now) if forex else cal.to_exchange(now).date()
    state = load_state(dirs.state)
    # No fresh heartbeat. If a session was started today and never closed, the node may still
    # be alive (starting up, or stalled): queue the command so it acts on it at its next tick.
    maybe_alive = state.session == today.isoformat() and not state.closed
    if maybe_alive:
        commands.send(dirs, cmd)
    if action in commands.NEEDS_NODE:
        typer.echo(
            f"{PAPER}  ERROR  the node isn't answering"
            + (
                ": the command is queued in case it recovers, but don't rely on it."
                if maybe_alive
                else ", so there is nothing for it to cancel or flatten."
            )
            + " Check positions in IBKR.",
            err=True,
        )
        raise typer.Exit(code=1)
    # Record it in the node's state too, for the session it can still affect: today's if that
    # hasn't closed yet, otherwise the next trading day's.
    session = today
    while not forex and (not cal.is_session(session) or now >= cal.open_close(session)[1]):
        session += timedelta(days=1)
    outcome = commands.apply_to_state(state, cmd, session=session, now=now)
    if not outcome.ok:
        typer.echo(f"{PAPER}  ERROR  {outcome.reason}", err=True)
        raise typer.Exit(code=1)
    if action == "resume_autopaused":
        # The band is measured from the resume, as it is when a running node resumes.
        from paper2prod.node import autopause

        curves = autopause.load_curves(dirs.drawdown("orders"))
        if strategy in curves:
            curves[strategy].restart_from_here()
            autopause.save_curves(dirs.drawdown("orders"), curves)
    save_state(dirs.state, state)
    typer.echo(f"{PAPER}  recorded for the next start: {outcome.reason}")
    if maybe_alive:
        typer.echo(f"{PAPER}  also queued for the node, whose heartbeat is stale")


@node_app.command("halt")
def node_halt(
    note: Annotated[str, typer.Option(help="Why (kept in the log).")] = "",
) -> None:
    """Stop new entries for the rest of the session. Exits and the flatten still run."""
    _node_command("halt_entries", note=note)


@node_app.command("pause")
def node_pause(
    strategy: Annotated[str, typer.Argument(help="Strategy ID.")],
    note: Annotated[str, typer.Option(help="Why (kept in the log).")] = "",
) -> None:
    """Stop one strategy's new entries until you unpause it."""
    _node_command("pause", strategy=strategy, note=note)


@node_app.command("cancel-all")
def node_cancel_all() -> None:
    """Cancel every working order (running node only)."""
    _node_command("cancel_all")


@node_app.command("flatten-all")
def node_flatten_all(
    note: Annotated[str, typer.Option(help="Why (kept in the log).")] = "",
) -> None:
    """Halt entries, cancel every order and sell every position at market (running node only)."""
    _node_command("flatten_all", note=note)


@node_app.command("resume")
def node_resume(
    strategy: Annotated[str, typer.Argument(help="An auto-paused strategy's ID.")],
    note: Annotated[str, typer.Option(help="Why you are resuming it (required).")] = "",
    confirm: Annotated[str, typer.Option(help="The strategy ID again, typed out.")] = "",
) -> None:
    """Lift a strategy's auto-pause. Its drawdown band is then measured from today."""
    _node_command("resume_autopaused", strategy=strategy, note=note, confirm=confirm)


@node_app.command("unpause")
def node_unpause(
    strategy: Annotated[str, typer.Argument(help="A strategy you paused by hand.")],
    note: Annotated[str, typer.Option(help="Why (required).")] = "",
    confirm: Annotated[str, typer.Option(help="The strategy ID again, typed out.")] = "",
) -> None:
    """Lift a manual pause. Only while the node is stopped; it applies from the next start."""
    from paper2prod.node.state import load_state, node_running, save_state

    dirs = _node_dirs(_settings_or_exit())
    state = load_state(dirs.state)
    problem = None
    if node_running(dirs):
        problem = "the node is running: a pause can only be lifted between sessions"
    elif strategy not in state.paused:
        problem = f"{strategy} isn't paused by hand"
    elif confirm != strategy:
        problem = "type the strategy's ID with --confirm to lift its pause"
    elif not note.strip():
        problem = "lifting a pause needs a --note"
    if problem:
        typer.echo(f"{PAPER}  ERROR  {problem}", err=True)
        raise typer.Exit(code=1)
    state.paused.pop(strategy)
    save_state(dirs.state, state)
    typer.echo(f"{PAPER}  {strategy} is no longer paused by hand (from the next start).")


def _clear_forex(dirs, note: str, now) -> None:
    """Clear what blocks the forex node's next session: an uncleared reconciliation mismatch,
    a book that still records a position, or both. It needs a note, and it is kept.

    The forex book is the node's record of what it holds. It can be left showing a position
    the account no longer has: the kill script closed it, or you closed it in IBKR. Clearing
    says you have looked and the account holds no forex position of the node's, so each pair's
    tally starts again from zero. The balances are kept as they are.
    """
    import json

    from paper2prod.fx.node import book_path
    from paper2prod.node import reconcile
    from paper2prod.node.state import load_state, read_json, save_state, write_json

    if not note.strip():
        typer.echo(f"{PAPER}  ERROR  clearing needs a --note saying what you found", err=True)
        raise typer.Exit(code=1)
    did = False
    if reconcile.blocking(dirs) is not None:
        rec = reconcile.clear(dirs, note, now)
        typer.echo(f"{PAPER}  cleared the {rec.session} mismatch: {rec.cleared['note']}")
        did = True
    for mode in ("orders", "shadow"):
        path = book_path(dirs, mode)
        data = read_json(path)
        if not data or not data.get("positions"):
            continue
        record = {"at": now.isoformat(), "book": mode, "was": data["positions"], "note": note}
        with (dirs.root / "book-cleared.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        typer.echo(f"{PAPER}  forex book ({mode}): {data['positions']} set to flat")
        data["positions"] = {}
        write_json(path, data)
        did = True
    if not did:
        typer.echo(
            f"{PAPER}  ERROR  nothing to clear: no mismatch is waiting and the forex book is flat",
            err=True,
        )
        raise typer.Exit(code=1)
    state = load_state(dirs.state)
    state.positions = {}
    save_state(dirs.state, state)


@node_app.command("reconcile")
def node_reconcile(
    clear: Annotated[bool, typer.Option("--clear", help="Clear the blocking mismatch.")] = False,
    note: Annotated[str, typer.Option(help="What you found (required with --clear).")] = "",
) -> None:
    """Show the last reconciliation against IBKR; --clear a mismatch once you've looked into it."""
    fx = _ASSET["value"] == "fx"
    from datetime import UTC, datetime

    from paper2prod.node import reconcile
    from paper2prod.node.state import load_state, save_state

    dirs = _node_dirs(_settings_or_exit())
    if clear and fx:
        _clear_forex(dirs, note, datetime.now(UTC))
        return
    if clear:
        try:
            rec = reconcile.clear(dirs, note, datetime.now(UTC))
        except ValueError as exc:
            typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
            raise typer.Exit(code=1) from exc
        # Our record of the account's positions starts again from what IBKR reports at the
        # next pre-open check, which still refuses to start on a position in a traded symbol.
        state = load_state(dirs.state)
        state.positions = {}
        save_state(dirs.state, state)
        typer.echo(f"{PAPER}  cleared the {rec.session} mismatch: {rec.cleared['note']}")
        return
    rec = reconcile.blocking(dirs) or reconcile.latest(dirs)
    if rec is None:
        typer.echo(f"{PAPER}  no reconciliation yet")
        return
    verdict = (
        "matched" if rec.ok else ("cleared" if rec.cleared else "MISMATCH, blocks the next session")
    )
    typer.echo(f"{PAPER}  {rec.session} ({rec.mode}): {verdict}")
    for row in rec.rows:
        typer.echo(
            f"{PAPER}    {'ok  ' if row.ok else 'DIFF'}  {row.item}: "
            f"ours {row.ours} · IBKR {row.ibkr} {row.note}"
        )
    for line in rec.info:
        typer.echo(f"{PAPER}    {line}")
    if rec.blocking:
        raise typer.Exit(code=1)


# --- kill (IBKR paper) --------------------------------------------------------------------------


def _print_kill(rep) -> None:
    for step in rep.steps:
        typer.echo(f"{PAPER}  {'ok  ' if step.ok else 'FAIL'}  {step.step}: {step.detail}")
    for order in rep.still_open:
        typer.echo(
            f"{PAPER}    still open: {order.get('action')} {order.get('qty')} "
            f"{order.get('symbol')} ({order.get('status')})"
        )
    for c in rep.closed:
        result = c.problem or f"filled {c.filled} at {c.price}"
        typer.echo(f"{PAPER}    {c.action} {c.shares} {c.symbol}: {result}")
    for item in rep.left:
        typer.echo(f"{PAPER}    LEFT {item.get('symbol')} {item.get('shares', '')}: {item['why']}")


@app.command("kill")
def kill_command(
    cancel_only: Annotated[
        bool, typer.Option("--cancel-only", help="Cancel every order; close no position.")
    ] = False,
    close_all: Annotated[
        bool,
        typer.Option("--all", help="Close every stock position, not only the node's symbols."),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask for confirmation.")] = False,
    self_test: Annotated[
        bool, typer.Option("--self-test", help="Only check that the kill script can connect.")
    ] = False,
    last: Annotated[bool, typer.Option("--last", help="Show the last kill's report.")] = False,
) -> None:
    """Out-of-band kill on the paper account: cancel every order, then close the node's
    positions. Its own process and IBKR client ID; it doesn't need the trading node."""
    import json

    from paper2prod import gateway as gw
    from paper2prod import kill

    settings = _settings_or_exit()
    paper = settings.ibkr.paper
    root = kill.node_root(settings, Path.cwd())
    if last:
        files = sorted((root / "kills").glob("*.json")) if (root / "kills").exists() else []
        if not files:
            typer.echo(f"{PAPER}  the kill script hasn't run yet")
            return
        typer.echo(json.dumps(json.loads(files[-1].read_text()), indent=1, ensure_ascii=False))
        return
    if self_test:
        session = _gw(gw.ib_session, paper.host, paper.port, paper.client_ids.kill)
        try:
            ok, detail = kill.self_test(session, paper.account_id)
        finally:
            session.close()
        typer.echo(f"{PAPER}  {'ok  ' if ok else 'FAIL'}  kill-script self-test: {detail}")
        if not ok:
            raise typer.Exit(code=1)
        return
    if cancel_only and close_all:
        typer.echo(f"{PAPER}  ERROR  --cancel-only and --all can't be used together", err=True)
        raise typer.Exit(code=1)
    scope = (
        "close no position"
        if cancel_only
        else "close EVERY stock position in the paper account"
        if close_all
        else "close the positions in the node's symbols"
    )
    if not yes:
        typer.confirm(
            f"{PAPER}  Cancel every open order in the paper account and {scope}?", abort=True
        )

    try:
        rep = kill.kill(settings, Path.cwd(), close_all=close_all, cancel_only=cancel_only)
    except gw.GatewayError as exc:
        typer.echo(f"{PAPER}  ERROR  {exc}", err=True)
        manual = settings.ibkr.manual_username
        typer.echo(
            f"{PAPER}  The kill script can't reach IBKR. Use IBKR Mobile with your second "
            f"username{f' ({manual})' if manual else ''}; the bot's username would disconnect "
            "the gateway.",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    _print_kill(rep)
    marker_ok = rep.steps[0].ok
    node_seen = (root / "state.json").exists()
    typer.echo(f"{PAPER}  Kill {'complete' if rep.ok else 'INCOMPLETE: check IBKR'}.")
    if not node_seen:
        typer.echo(
            f"{PAPER}  WARNING  no node files under {root}. If a node is running from another "
            "folder, it has NOT been told to stop: run the kill from the project folder."
        )
    elif marker_ok:
        stops = "only stops buying, and still flattens" if cancel_only else "sends no more orders"
        typer.echo(f"{PAPER}  A node using {root} {stops} today.")
    # The report is on screen first; the phone alert is best effort and can't delay it.
    try:
        from paper2prod.alerts import rules
        from paper2prod.alerts.ntfy import Ntfy

        a = rules.kill_fired(rep.at)
        # Not the account step: nothing of the account ID leaves the machine.
        summary = "; ".join(f"{s.step}: {s.detail}" for s in rep.steps if s.step != "account")
        Ntfy.from_env().publish(a.level, a.title, summary, alert_id=a.id)
    except Exception:
        typer.echo(f"{PAPER}  (no phone alert was sent from here)")
    if not rep.ok:
        raise typer.Exit(code=1)


# --- alerts -------------------------------------------------------------------------------------


def _alerter():
    from paper2prod import gateway as gw
    from paper2prod import kill
    from paper2prod.alerts.ntfy import Ntfy, NtfyError
    from paper2prod.alerts.runner import Alerter, AlertError

    settings = _settings_or_exit()
    try:
        return Alerter(
            kill.node_root(settings, Path.cwd()),
            settings,
            Ntfy.from_env(),
            port_open=gw.port_open,
            # The forex node's folder, beside the stock node's: its events and heartbeat too.
            fx_root=kill.node_root(settings, Path.cwd()).parent / "paper-fx",
        )
    except (AlertError, NtfyError) as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@alerts_app.command("run")
def alerts_run() -> None:
    """Watch the node and send alerts until stopped (Ctrl-C). Run it beside the node."""
    import time

    alerter = _alerter()
    typer.echo("Alerts running: watching the paper node. Ctrl-C to stop.")
    try:
        while True:
            alerter.step()
            time.sleep(1)
    except KeyboardInterrupt:
        typer.echo("Alerts stopped.")


@alerts_app.command("test")
def alerts_test() -> None:
    """Send one test alert of each level, so you can check sound, priority and the button."""
    from paper2prod.alerts.ntfy import NtfyError

    alerter = _alerter()
    try:
        for level in ("info", "warning", "critical"):
            alerter.ntfy.publish(
                level,
                f"PAPER test alert ({level})",
                "A test from `p2p alerts test`. Nothing happened to the node.",
                alert_id=f"test-{level}",
            )
            typer.echo(f"sent: {level}")
    except NtfyError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@alerts_app.command("ack")
def alerts_ack(
    alert_id: Annotated[str, typer.Argument(help="An alert ID, or 'all'.")] = "all",
) -> None:
    """Acknowledge a critical alert so it stops repeating (the running alerter picks this up)."""
    from paper2prod import kill
    from paper2prod.alerts.runner import request_ack

    request_ack(kill.node_root(_settings_or_exit(), Path.cwd()), alert_id)
    typer.echo(f"Acknowledged: {alert_id}")


@alerts_app.command("status")
def alerts_status() -> None:
    """When the alerter last ran, and which critical alerts are still unacknowledged."""
    from paper2prod import kill
    from paper2prod.alerts.runner import status

    state = status(kill.node_root(_settings_or_exit(), Path.cwd()))
    if not state:
        typer.echo("The alerter hasn't run yet.")
        raise typer.Exit(code=1)
    typer.echo(f"last pass {state.get('last_pass')}")
    for alert_id, item in (state.get("open") or {}).items():
        typer.echo(
            f"UNACKNOWLEDGED  {alert_id}  {item['title']}  (sent {item['count']}x, "
            f"first {item['first']})"
        )
    for item in state.get("pending") or []:
        typer.echo(f"NOT YET DELIVERED  {item['id']}  {item['title']}")
    if not state.get("open") and not state.get("pending"):
        typer.echo("Nothing unacknowledged.")


# --- monitor ------------------------------------------------------------------------------------


@app.command("monitor")
def run_monitor(
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the monitor in your browser.")
    ] = False,
) -> None:
    """Start the monitor web app: PnL, positions, orders, halt and kill. This machine only;
    publish it to your phone inside your tailnet with `tailscale serve`."""
    import asyncio
    import threading
    import webbrowser

    import uvicorn

    from paper2prod import gateway as gw
    from paper2prod.monitor.app import create_app

    settings = _settings_or_exit()
    missing = settings.monitor.missing()
    if missing:
        typer.echo(f"ERROR  set these before the monitor can start: {', '.join(missing)}", err=True)
        raise typer.Exit(code=1)
    m = settings.monitor
    local = create_app(settings, port_open=gw.port_open)
    apps = [(local, m.port)]
    url = f"http://127.0.0.1:{m.port}/paper"
    typer.echo(f"{PAPER}  Paper2Prod monitor: {url}  (Ctrl+C to stop)")
    if m.hostname:
        # A second listener, only for tailscale serve: every request on it must carry an
        # allowed Tailscale user. Both share one reader and one set of actions.
        tailnet = create_app(
            settings, tailnet=True, reader=local.state.reader, actions=local.state.actions
        )
        apps.append((tailnet, m.serve_port))
        typer.echo(
            f"{PAPER}  On your tailnet: https://{m.hostname}/paper  "
            f"(after `tailscale serve --bg {m.serve_port}`), for {', '.join(m.allowed_users)}"
        )
    else:
        typer.echo(f"{PAPER}  This machine only: monitor.hostname isn't set.")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()

    async def serve() -> None:
        # Both bound to 127.0.0.1: tailscale serve is the one way in from another device.
        servers = [
            uvicorn.Server(uvicorn.Config(a, host=MONITOR_BIND, port=port, log_level="warning"))
            for a, port in apps
        ]
        await asyncio.gather(*(server.serve() for server in servers))

    asyncio.run(serve())


if __name__ == "__main__":
    app()

"""Runs: the backtest runs log, read-only. Runs start from the command line."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from paper2prod.backtest.chart import ChartError, load_frames, overview, session_chart
from paper2prod.config import ConfigError, load_costs
from paper2prod.costs import CommissionModel, CostsError
from paper2prod.web import compare as comparing
from paper2prod.web import result
from paper2prod.web.routes.papers import _render
from paper2prod.web.workspace import workspace

router = APIRouter()


def _run_or_404(request: Request, run_id: str):
    run = request.app.state.runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"No run {run_id}")
    return run


def _backtest_needs(settings) -> list[str]:
    """What config still keeps a backtest from starting, in the words of ``p2p config check``."""
    out = []
    if settings.backtest.starting_cash is None:
        out.append(
            "Backtests still need backtest.starting_cash in config/settings.yaml "
            "(what a run starts with)."
        )
    try:
        CommissionModel(load_costs())
    except CostsError as exc:
        need = str(exc).removeprefix("costs.yaml: ").split(". ")[0]
        out.append(
            f"Cost levels 1x and 2x still need costs.yaml filled in: {need}. "
            "Until then, backtests run only with --costs none."
        )
    except ConfigError as exc:
        out.append(f"Until costs.yaml can be read, backtests run only with --costs none: {exc}")
    return out


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, strategy: str = "") -> HTMLResponse:
    return _render(
        request,
        "runs.html",
        strategy_open=strategy or None,
        strategy_page="runs",
        runs=request.app.state.runs.list(strategy=strategy or None),
        strategy=strategy,
        needs=_backtest_needs(request.app.state.settings),
    )


# Before /runs/{run_id}, which would take "compare" for a run's ID.
@router.get("/runs/compare", response_class=HTMLResponse)
def compare_page(
    request: Request,
    run: Annotated[list[str], Query()] = [],  # noqa: B006 (FastAPI copies it)
    strategy: str = "",
    base: int = 0,
    choose: bool = False,
) -> HTMLResponse:
    """Two or three finished runs side by side, or the list to choose them from."""
    state, ws = request.app.state, workspace(request)
    problems, picked = [], []
    for run_id in dict.fromkeys(run):
        found = state.runs.get(run_id)
        if found is None:
            problems.append(f"There's no run {run_id}.")
        elif found.status != "ok":
            problems.append(f"Run {run_id} didn't finish, so it has nothing to compare.")
        else:
            picked.append(found)
    if len(picked) > comparing.MOST:
        problems.append(f"Choose at most {comparing.MOST} runs.")
    ready = 2 <= len(picked) <= comparing.MOST and not problems and not choose
    ids = {r.strategy for r in picked}
    one = ids.pop() if ready and len(ids) == 1 else None
    tried = None
    if one is not None:
        folder = ws.found.get(one)
        n = len(folder.definition.variants()) if folder else 1
        tried = result.variants_tried(picked[0], ws.runs_by.get(one, []), n)
    return _render(
        request,
        "compare.html",
        strategy_open=one or strategy or None,
        strategy_page="compare",
        c=comparing.compare(picked, state.runs_dir, base) if ready else None,
        strategy=one if ready else strategy,
        problems=problems,
        n_trials=tried,
        runs=[r for r in state.runs.list(strategy=strategy or None) if r.status == "ok"],
        ticked={r.id for r in picked},
    )


def _price(run) -> Callable[[Decimal], str]:
    """Prices as each market writes them: cents for stocks (more when a fill has them), five
    decimals for a currency pair and three when the yen is the quote."""
    if run.asset_class == "fx":
        return "{:,.3f}".format if (run.symbol or "").endswith("JPY") else "{:,.5f}".format

    def stock(value: Decimal) -> str:
        text = f"{value:,.4f}"
        return text[:-2] if text.endswith("00") else text

    return stock


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(
    request: Request,
    run_id: str,
    tab: str = "",
    page: int = 1,
    opage: int = 1,
    epage: int = 1,
    day: str = "",
) -> HTMLResponse:
    run = _run_or_404(request, run_id)
    ws = workspace(request)
    folder = request.app.state.runs_dir / run.id
    fills, frames_error = [], None
    if run.status == "ok":
        try:
            fills = result.fills_of(load_frames(run, folder).fills)
        except ChartError as exc:
            frames_error = str(exc)
    events, events_error = result.risk_events(folder)
    found = ws.found.get(run.strategy)
    tried = None
    if run.metrics:
        n = len(found.definition.variants()) if found else 1
        tried = result.variants_tried(run, ws.runs_by.get(run.strategy, []), n)
    judged = next(
        (
            v
            for v in ws.vals_by.get(run.strategy, [])
            if v.status == "ok" and (v.result or {}).get("chosen_run_id") == run.id
        ),
        None,
    )
    paper = ws.paper_by_id.get(run.paper_id)
    first = "trades" if run.status == "ok" else "logs"
    allowed = [
        t
        for t in result.TABS
        if (t not in ("trades", "orders", "session") or run.status == "ok")
        and (t != "figures" or run.metrics)
    ]
    item = ws.items.get(run.strategy)
    return _render(
        request,
        "run.html",
        strategy_open=run.strategy,
        strategy_page="result" if item and item.latest_run == run.id else "runs",
        run=run,
        item=item,
        paper=paper,
        shade_from=result.shade_from(paper.published) if paper else None,
        n_trials=tried,
        validation=judged,
        checks=result.checks(run, n_trials=tried, validation=judged),
        trades=result.paged(result.trades_of(fills), page),
        orders=result.paged(result.orders_of(fills), opage),
        events=result.paged(events, epage),
        n_logs=len(run.warnings) + bool(run.error) + len(events),
        frames_error=frames_error,
        events_error=events_error,
        price=_price(run),
        quote=(run.symbol or "")[-3:] if run.asset_class == "fx" else "",
        tab=tab if tab in allowed else first,
        day=day,
    )


def _error(message: str, status: int = 404) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@router.get("/runs/{run_id}/chart")
def run_chart(request: Request, run_id: str) -> JSONResponse:
    """The whole run: daily equity, sessions with trades, and the signals it recorded."""
    run = _run_or_404(request, run_id)
    try:
        frames = load_frames(run, request.app.state.runs_dir / run.id)
    except ChartError as exc:
        return _error(str(exc))
    tz = request.app.state.settings.display_timezone
    return JSONResponse(overview(run, frames, display_timezone=tz))


@router.get("/runs/{run_id}/chart/{session}")
def run_session_chart(request: Request, run_id: str, session: str) -> JSONResponse:
    """One session: the 1-minute close, the fills and the signals."""
    run = _run_or_404(request, run_id)
    try:
        day = date.fromisoformat(session)
    except ValueError:
        return _error(f"{session!r} is not a date (YYYY-MM-DD)", 400)
    try:
        frames = load_frames(run, request.app.state.runs_dir / run.id)
        symbol = run.symbol or request.app.state.strategy_symbol(run.strategy)
        cal = request.app.state.calendar
        if run.asset_class == "fx":  # a forex run's sessions are forex days, from settings
            from paper2prod.config import ConfigError
            from paper2prod.fx.calendar import FxCalendar

            try:
                cal = FxCalendar.from_settings(request.app.state.settings)
            except ConfigError as exc:
                raise ChartError(str(exc)) from exc
        data = session_chart(run, frames, cal, day, symbol=symbol)
    except ChartError as exc:
        return _error(str(exc))
    return JSONResponse(data)

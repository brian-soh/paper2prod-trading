"""Runs: the backtest runs log, read-only. Runs start from the command line."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from paper2prod.backtest.chart import ChartError, load_frames, overview, session_chart
from paper2prod.web.routes.papers import _render

router = APIRouter()


def _run_or_404(request: Request, run_id: str):
    run = request.app.state.runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"No run {run_id}")
    return run


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, strategy: str = "") -> HTMLResponse:
    runs = request.app.state.runs.list(strategy=strategy or None)
    return _render(request, "runs.html", runs=runs, strategy=strategy)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, run_id: str) -> HTMLResponse:
    return _render(request, "run.html", run=_run_or_404(request, run_id))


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

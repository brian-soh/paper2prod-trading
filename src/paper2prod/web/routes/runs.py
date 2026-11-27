"""Runs: the backtest runs log, read-only. Runs start from the command line."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from paper2prod.web.routes.papers import _render

router = APIRouter()


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, strategy: str = "") -> HTMLResponse:
    runs = request.app.state.runs.list(strategy=strategy or None)
    return _render(request, "runs.html", runs=runs, strategy=strategy)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, run_id: str) -> HTMLResponse:
    run = request.app.state.runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"No run {run_id}")
    return _render(request, "run.html", run=run)

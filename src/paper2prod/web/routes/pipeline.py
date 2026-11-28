"""The Pipeline (home page) and the validation page. Both read-only."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from paper2prod.web import pipeline
from paper2prod.web.routes.papers import _render

router = APIRouter()


def _gates_version() -> str | None:
    from paper2prod.config import ConfigError, load_gates

    try:
        return load_gates().version
    except ConfigError:
        return None


@router.get("/", response_class=HTMLResponse)
def pipeline_page(request: Request) -> HTMLResponse:
    from paper2prod.backtest.strategies import discover
    from paper2prod.research.store import LibraryError
    from paper2prod.research.validate import check_spec
    from paper2prod.validation.store import ValidationStore

    state = request.app.state
    store = state.store
    papers, _ = store.all()
    found, problems = discover(state.strategy_roots)

    def spec_status(paper_id: str):
        try:
            spec = store.get_spec(paper_id)
        except LibraryError:
            return 0, None
        return spec.filled_count, check_spec(spec, store.get(paper_id), store.pdf_path(paper_id))

    def folder_mtime(f) -> datetime:
        return datetime.fromtimestamp(f.folder.stat().st_mtime, tz=UTC)

    data = pipeline.build(
        papers=papers,
        strategies=found,
        runs=state.runs.list(),
        validations=ValidationStore(state.runs).list(),
        spec_status=spec_status,
        folder_mtime=folder_mtime,
        tz=ZoneInfo(state.settings.display_timezone),
    )
    return _render(
        request,
        "pipeline.html",
        gates_version=_gates_version(),
        problems=problems,
        **data,
    )


@router.get("/validations/{validation_id}", response_model=None)
def validation_page(request: Request, validation_id: str) -> Response:
    """A finished validation's page is its Gate 1 report; a running or failed one is shown here."""
    from paper2prod.validation.store import ValidationStore

    v = ValidationStore(request.app.state.runs).get(validation_id)
    if v is None:
        raise HTTPException(status_code=404, detail=f"No validation {validation_id}")
    if v.status == "ok" and v.result:
        return RedirectResponse(f"/reports/{v.id}", status_code=303)
    runs = [r for r in (request.app.state.runs.get(i) for i in v.run_ids) if r is not None]
    return _render(request, "validation.html", v=v, runs=runs, test_names=pipeline.TEST_NAMES)


@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, strategy: str = "") -> HTMLResponse:
    from paper2prod.validation.store import ValidationStore

    vs = ValidationStore(request.app.state.runs).list(strategy=strategy or None)
    return _render(request, "reports.html", validations=vs, strategy=strategy)


@router.get("/reports/{validation_id}", response_class=HTMLResponse)
def report_page(request: Request, validation_id: str) -> HTMLResponse:
    from paper2prod.report.data import ReportError, build
    from paper2prod.report.render import render_body

    state = request.app.state
    try:
        ctx = build(
            validation_id,
            state.settings,
            base_dir=state.base_dir,
            library=state.store,
            gates_version_now=_gates_version(),
        )
    except ReportError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    body = render_body(ctx, tz=ZoneInfo(state.settings.display_timezone), in_app=True)
    return _render(
        request,
        "report_page.html",
        body=body,
        title=ctx["title"],
        v=ctx["v"],
        synthetic=ctx["synthetic"],
    )

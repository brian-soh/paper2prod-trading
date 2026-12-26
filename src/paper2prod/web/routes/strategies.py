"""A strategy's path and sessions, and what would run on paper next. All read-only."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from paper2prod.web import deployment
from paper2prod.web import path as paths
from paper2prod.web.routes.papers import _render
from paper2prod.web.workspace import Workspace, workspace

router = APIRouter()


def _open(request: Request, strategy_id: str) -> Workspace:
    ws = workspace(request)
    if strategy_id not in ws.items:
        raise HTTPException(
            status_code=404,
            detail=f"No strategy {strategy_id} in research.strategies_path or examples/",
        )
    return ws


@router.get("/strategies/{strategy_id}", response_class=HTMLResponse)
def path_page(request: Request, strategy_id: str) -> HTMLResponse:
    ws = _open(request, strategy_id)
    return _render(
        request,
        "path.html",
        strategy_open=strategy_id,
        strategy_page="path",
        **paths.path(ws, strategy_id),
    )


@router.get("/strategies/{strategy_id}/checks", response_class=HTMLResponse)
def path_checks(request: Request, strategy_id: str) -> HTMLResponse:
    """Whether it could run, or be promoted, right now. Asks git, so the page loads it last."""
    ws = _open(request, strategy_id)
    ctx = {"promoted": strategy_id in ws.active, "refused": [], "next": {}, "acks": 0}
    if ctx["promoted"]:
        ctx["next"] = paths.next_session(ws, ws.node_of(strategy_id))
        ctx["refused"] = ctx["next"]["refused"].get(strategy_id, [])
    else:
        from paper2prod.web.routes.pipeline import _review

        report = ws.items[strategy_id].report
        if report is None:
            raise HTTPException(status_code=404, detail=f"{strategy_id} has no finished validation")
        rv, _, _ = _review(request, report)
        ctx["refused"], ctx["acks"] = rv.refusals, len(rv.acks)
        ctx["again"] = paths.validate_again(ws, strategy_id, rv) if rv.refusals else None
    return _render(request, "partials/path_checks.html", **ctx)


@router.get("/strategies/{strategy_id}/sessions", response_class=HTMLResponse)
def sessions_page(request: Request, strategy_id: str) -> HTMLResponse:
    ws = _open(request, strategy_id)
    item, prom, rows = ws.items[strategy_id], ws.active.get(strategy_id), ws.sessions(strategy_id)
    return _render(
        request,
        "sessions.html",
        strategy_open=strategy_id,
        strategy_page="sessions",
        item=item,
        prom=prom,
        node=ws.node_of(strategy_id),
        sessions=rows,
        counted=sum(1 for s in rows if s.counts),
        need=ws.need,
        left=max((ws.need or 0) - item.shadow_have, 0),
        pinned=paths.short_hash((prom or {}).get("code_hash")),
    )


@router.get("/deployment", response_class=HTMLResponse)
def deployment_page(request: Request) -> HTMLResponse:
    return _render(request, "deployment.html", **deployment.page(workspace(request)))


@router.get("/deployment/next", response_class=HTMLResponse)
def deployment_next(request: Request) -> HTMLResponse:
    """Each node's next session, by its own rules. Asks git, so the page loads it last."""
    return _render(request, "partials/next_run.html", **deployment.next_run(workspace(request)))

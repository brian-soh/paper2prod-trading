"""The Pipeline (home page) and the validation page. Both read-only."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from paper2prod.node.state import clean_shadow_sessions
from paper2prod.web import path as paths
from paper2prod.web import pipeline
from paper2prod.web.latest import cost_words, shuffles, unfinished_validations
from paper2prod.web.routes.papers import _render
from paper2prod.web.workspace import workspace

router = APIRouter()


def _gates_version() -> str | None:
    from paper2prod.config import ConfigError, load_gates

    try:
        return load_gates().version
    except ConfigError:
        return None


def _needs(ws, waiting) -> tuple[list[dict], list[dict]]:
    """What waits for the user, strategy by strategy, and what only needs a command run.

    Strategies that need the very same thing (one node's mismatch, one missing setting) share a
    row. A demo, a running validation and a rejected paper need nothing. Gate 1 reviews come first,
    then what is broken.
    """
    at_gate = {w.strategy_id: w for w in waiting}
    rows: dict[tuple, dict] = {}
    for sid, item in ws.items.items():
        n = paths.need(ws, sid)
        nothing = item.demo or n.who == "Wait" or (item.stage == "Rejected" and not n.tone)
        if nothing and sid not in at_gate:
            continue
        key = (n.title, n.why, tuple(n.commands), tuple(n.links), sid if sid in at_gate else "")
        row = rows.setdefault(key, {"need": n, "strategies": [], "waiting": at_gate.get(sid)})
        row["strategies"].append(sid)
    mine = [r for r in rows.values() if r["waiting"] or r["need"].who != "Run a command"]
    urgent = {"bad": 1, "warn": 2}
    mine.sort(key=lambda r: 0 if r["waiting"] else urgent.get(r["need"].tone, 3))
    return mine, [r for r in rows.values() if r not in mine]


@router.get("/", response_class=HTMLResponse)
def pipeline_page(request: Request) -> HTMLResponse:
    ws = workspace(request)
    data = ws.board(lambda pid: paths.spec_state(ws, ws.paper_by_id[pid]))
    mine, commands = _needs(ws, data["waiting"])
    if ws.log_problem:  # it comes first; the reviews still show, everything else waits for it
        mine, commands = [r for r in mine if r["waiting"]], []
    return _render(
        request,
        "pipeline.html",
        gates_version=_gates_version(),
        problems=ws.problems,
        log_problem=ws.log_problem,
        mine=mine,
        commands=commands,
        promoted=len(ws.active),
        **data,
    )


@router.get("/pipeline/refused", response_class=HTMLResponse)
def refused_rows(request: Request) -> HTMLResponse:
    """Promoted strategies the node would refuse now. Asks git, so the page loads it last."""
    ws = workspace(request)
    refused: dict[str, list[str]] = {}
    for node in ws.nodes.values():
        refused |= paths.next_session(ws, node)["refused"] if ws.active else {}
    rows = [(sid, why) for sid, why in sorted(refused.items()) if sid in ws.active]
    return _render(request, "partials/refused_rows.html", rows=rows, known=ws.items)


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
    ws = workspace(request)
    return _render(
        request,
        "validation.html",
        v=v,
        runs=runs,
        test_names=pipeline.TEST_NAMES,
        shuffles=shuffles(v, ws.validations_dir, ws.tz),
    )


@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, strategy: str = "") -> HTMLResponse:
    from paper2prod.validation.store import ValidationStore

    ws = workspace(request)
    return _render(
        request,
        "reports.html",
        strategy_open=strategy or None,
        strategy_page="reports",
        validations=ValidationStore(request.app.state.runs).list(strategy=strategy or None),
        unfinished={v.id for vals in ws.vals_by.values() for v in unfinished_validations(vals)},
        failed_tests=paths.failed_tests,
        strategy=strategy,
        standing={r.get("validation_id") for r in ws.active.values()},
        active=ws.active,
        known=set(ws.items),
        decisions=ws.decisions(strategy or None),
        n_records=len(ws.records),
        log_problem=ws.log_problem,
    )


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
    # A promotion shows its own banner (with Revoke), so only a revoke needs a message.
    done = {"revoked": "Promotion revoked. Logged in data/promotions.jsonl."}.get(
        request.query_params.get("done", ""), ""
    )
    return _render(
        request,
        "report_page.html",
        strategy_open=ctx["v"].strategy,
        strategy_page="reports",
        body=body,
        title=ctx["title"],
        v=ctx["v"],
        synthetic=ctx["synthetic"],
        promotion=ctx["promotion"],
        log_problem=workspace(request).log_problem,
        done=done,
    )


# --- Gate 1 review and promotion ---------------------------------------------------------------


def _review(request: Request, validation_id: str):
    from paper2prod.config import ConfigError, load_gates, load_risk
    from paper2prod.promotion import review
    from paper2prod.validation.store import ValidationStore

    state = request.app.state
    v = ValidationStore(state.runs).get(validation_id)
    if v is None:
        raise HTTPException(status_code=404, detail=f"No validation {validation_id}")
    config_error = None
    try:
        risk, gates = load_risk(), load_gates()
    except ConfigError as exc:
        risk = gates = None
        config_error = str(exc)
    rv = review(
        v.strategy,
        state.settings,
        validation_id=v.id,
        base_dir=state.base_dir,
        library=state.store,
        risk=risk,
        gates=gates,
    )
    if config_error:
        rv.refusals.insert(0, config_error)
    return rv, risk, gates


def _review_page(request: Request, validation_id: str, *, status: int = 200, **extra):
    from paper2prod.report.data import ReportError, build

    rv, _, _ = _review(request, validation_id)
    try:
        title = build(
            validation_id, request.app.state.settings, base_dir=request.app.state.base_dir
        )["title"]
    except ReportError:
        title = rv.strategy_id
    v = rv.validation
    ws = workspace(request)
    node = ws.node_of(rv.strategy_id)
    return _render(
        request,
        "promote.html",
        status,
        strategy_open=rv.strategy_id,
        strategy_page="gate1",
        rv=rv,
        v=v,
        title=title,
        tests=paths.scorecard(v),
        strip=_strip(request, v),
        need=ws.need,
        # The node counts sessions by the code they ran, not by the promotion.
        have=clean_shadow_sessions(node.state, rv.strategy_id, rv.pin.get("code_hash") or "")
        if node.state
        else 0,
        node=node,
        known=rv.strategy_id in ws.items,
        again=paths.validate_again(ws, rv.strategy_id, rv) if rv.refusals else None,
        form=extra.pop("form", {}),
        **extra,
    )


def _strip(request: Request, v) -> list[tuple[str, str, str]]:
    """The evidence in eight figures, each as the validation saved it."""
    if v is None or not v.result:
        return []
    r, pct = v.result, lambda x: "—" if x is None else f"{x * 100:+.2f}%"
    cards = {k: (c.get("detail") or {}) for k, c in r.get("tests", {}).items()}
    run = request.app.state.runs.get(r.get("chosen_run_id") or "")
    sharpe = ((run.metrics if run else None) or {}).get("sharpe")
    bad, part = paths.failed_tests(r, "fail"), paths.failed_tests(r, "partial")
    after = cards.get("post_publication", {}).get("total_return")
    twice = ((cards.get("cost_stress", {}).get("table") or {}).get("2x") or {}).get("total_return")
    dsr = cards.get("deflated_sharpe", {})
    pause = cards.get("trade_reshuffle", {}).get("auto_pause")
    tone = lambda x: "" if x is None else "gain" if x > 0 else "loss"  # noqa: E731
    return [
        ("Pass rules met", f"{r.get('passed')} of {r.get('of')}", ""),
        (
            "Failed, partial",
            f"{len(bad)}, {len(part)}",
            "bad-ink" if bad else "warn-ink" if part else "",
        ),
        (
            f"Sharpe, {cost_words(run.cost_level) if run else 'after costs'}",
            "—" if sharpe is None else f"{sharpe:.2f}",
            "",
        ),
        ("Deflated Sharpe", "—" if dsr.get("dsr") is None else f"{dsr['dsr']:.3f}", ""),
        ("After publication", pct(after), tone(after)),
        ("Return at 2x costs", pct(twice), tone(twice)),
        ("Auto-pause line", "none" if pause is None else f"{pause * 100:.1f}%", ""),
        ("Variants tried", str(dsr.get("n_trials", "—")), ""),
    ]


@router.get("/reports/{validation_id}/promote", response_class=HTMLResponse)
def promote_page(request: Request, validation_id: str) -> HTMLResponse:
    return _review_page(request, validation_id)


@router.post("/reports/{validation_id}/promote", response_model=None)
async def promote_submit(request: Request, validation_id: str) -> Response:
    from paper2prod.promotion import PromotionError, promote

    form = await request.form()
    rv, risk, gates = _review(request, validation_id)
    acks = {a for a in form.getlist("ack") if isinstance(a, str)}
    note = form.get("note") if isinstance(form.get("note"), str) else ""
    typed = form.get("confirm") if isinstance(form.get("confirm"), str) else ""
    state = request.app.state
    try:
        promote(
            rv.strategy_id,
            state.settings,
            note=note,
            typed_id=typed,
            acknowledged=acks,
            validation_id=validation_id,
            base_dir=state.base_dir,
            library=state.store,
            risk=risk,
            gates=gates,
        )
    except PromotionError as exc:
        return _review_page(
            request,
            validation_id,
            status=422,
            errors=[str(exc)],
            form={"ack": acks, "note": note, "confirm": typed},
        )
    return RedirectResponse(f"/reports/{validation_id}?done=promoted", status_code=303)


@router.post("/strategies/{strategy_id}/revoke", response_model=None)
async def revoke_submit(request: Request, strategy_id: str) -> Response:
    from paper2prod.promotion import PromotionError, revoke

    form = await request.form()
    note = form.get("note") if isinstance(form.get("note"), str) else ""
    back = form.get("back") if isinstance(form.get("back"), str) else "/"
    back = back if back.startswith("/reports/") else "/"
    state = request.app.state
    try:
        revoke(strategy_id, state.settings, note=note, base_dir=state.base_dir, library=state.store)
    except PromotionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RedirectResponse(f"{back}?done=revoked" if back != "/" else "/", status_code=303)

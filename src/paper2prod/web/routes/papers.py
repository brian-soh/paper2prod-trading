"""Routes for the paper library, a paper's page, and importing from seed lists."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import FormData, UploadFile

from paper2prod.backtest.strategies import ID_RE
from paper2prod.research.overlap import Overlap, overlap
from paper2prod.research.seeds import import_entries, load_seeds
from paper2prod.research.spec import FIELD_DEFS, Citation, Replication, Spec, SpecField
from paper2prod.research.store import (
    PDF_FILE,
    SPEC_FILE,
    STATUSES,
    USER_STATUSES,
    LibraryError,
    Paper,
    PaperMeta,
    PaperNotFound,
    PaperStore,
)
from paper2prod.research.template import TemplateError, create_strategy
from paper2prod.research.validate import SpecCheck, check_spec
from paper2prod.web.compare import telling_settings
from paper2prod.web.workspace import workspace

router = APIRouter()

# Messages shown after a redirect. Only fixed codes travel in the URL, never free text.
DONE_MESSAGES = {
    "added": "Paper added.",
    "meta": "Details saved.",
    "spec": "Spec saved.",
    "notes": "Notes saved.",
    "pdf": "PDF saved.",
    "status": "Status changed.",
    "rejected": "Paper rejected. The reason is kept in its history.",
    "reopened": "Paper reopened.",
    "opened": "Opened notes.md in your default app.",
}


# --- helpers ---------------------------------------------------------------------------------


def _store(request: Request) -> PaperStore:
    return request.app.state.store


def _render(
    request: Request,
    name: str,
    status_code: int = 200,
    *,
    strategy_open: str | None = None,
    strategy_page: str = "",
    **ctx: Any,
) -> HTMLResponse:
    """A page in the app's frame. ``strategy_open`` is the strategy whose own pages the sidebar
    lists, and ``strategy_page`` which of them this is."""
    if not name.startswith("partials/"):
        ctx.setdefault("side", workspace(request).sidebar(strategy_open, strategy_page))
    ctx.setdefault("library_display", request.app.state.library_display)
    ctx.setdefault("coverage", request.app.state.catalog_coverage())
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status_code)


def _get_paper(request: Request, paper_id: str) -> Paper:
    try:
        return _store(request).get(paper_id)
    except PaperNotFound as exc:
        raise HTTPException(status_code=404, detail="No such paper") from exc


def _redirect(url: str, **params: str) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v})
    return RedirectResponse(f"{url}?{query}" if query else url, status_code=303)


def _errors(exc: ValidationError | LibraryError) -> list[str]:
    if isinstance(exc, LibraryError):
        return [str(exc)]
    out = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"] if p != "__root__")
        msg = err["msg"].removeprefix("Value error, ")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out


def _form_str(form: FormData, key: str) -> str:
    value = form.get(key, "")
    return value if isinstance(value, str) else ""


def _meta_from_form(form: FormData) -> dict[str, Any]:
    authors = _form_str(form, "authors").replace("\n", ";")
    return {
        "title": _form_str(form, "title"),
        "authors": authors,
        "venue": _form_str(form, "venue").strip(),
        "published": _form_str(form, "published"),
        "link": _form_str(form, "link"),
        "asset_class": _form_str(form, "asset_class").strip(),
        "universe": _form_str(form, "universe").strip(),
        "holding": {
            "bucket": _form_str(form, "holding_bucket") or "unknown",
            "note": _form_str(form, "holding_note").strip(),
        },
        "long_only": _form_str(form, "long_only") or "unknown",
        "sample": {
            "start": _form_str(form, "sample_start"),
            "end": _form_str(form, "sample_end"),
        },
    }


async def _upload_bytes(form: FormData, key: str) -> bytes | None:
    upload = form.get(key)
    if not isinstance(upload, UploadFile) or not upload.filename:
        return None
    return await upload.read()


# --- library ---------------------------------------------------------------------------------


def _filtered(
    papers: list[Paper],
    q: str,
    holding: str,
    long_only: str,
    data: str = "any",
    overlaps: dict[str, Overlap] | None = None,
    strategies: dict[str, list[str]] | None = None,
) -> list[Paper]:
    q = q.strip().lower()
    out = []
    for p in papers:
        kind = overlaps[p.id].kind if overlaps else None
        if data == "inside" and kind not in {"full", "partial"}:
            continue
        if data == "post_pub" and kind != "post_pub_only":
            continue
        last = p.latest_rejection if p.status == "rejected" else None
        words = [p.title, *p.authors, p.id, *(strategies or {}).get(p.id, [])]
        if q and not any(q in w.lower() for w in [*words, last.reason if last else ""] if w):
            continue
        if holding == "intraday" and p.holding.bucket not in {"intraday", "unknown"}:
            continue
        if long_only == "exists" and p.long_only != "yes":
            continue
        if long_only == "missing" and p.long_only != "no":
            continue
        out.append(p)
    return out


@router.get("/papers", response_class=HTMLResponse)
def library(
    request: Request,
    status: str = "all",
    q: str = "",
    holding: str = "intraday",
    long_only: str = "any",
    data: str = "any",
    imported: str = "",
    skipped: str = "",
) -> HTMLResponse:
    status = status if status in {"all", *STATUSES} else "all"
    holding = holding if holding in {"intraday", "any"} else "intraday"
    long_only = long_only if long_only in {"any", "exists", "missing"} else "any"
    coverage = request.app.state.catalog_coverage()
    data = data if data in {"any", "inside", "post_pub"} and coverage else "any"

    papers, load_errors = _store(request).all()
    overlaps = {p.id: overlap(p, coverage) for p in papers}
    strategies = request.app.state.strategies_by_paper()
    matching = _filtered(papers, q, holding, long_only, data, overlaps, strategies)
    counts = {s: sum(1 for p in matching if p.status == s) for s in STATUSES}
    counts["all"] = len(matching)
    rows = matching if status == "all" else [p for p in matching if p.status == status]
    # Newest change first, but what is finished with never pushes the open papers down.
    rows = sorted(rows, key=lambda p: p.status == "rejected")

    ctx = {
        "papers": rows,
        "total": len(papers),
        "counts": counts,
        "filters": {
            "status": status,
            "q": q,
            "holding": holding,
            "long_only": long_only,
            "data": data,
        },
        "overlaps": overlaps,
        "strategies": strategies,
        "coverage": coverage,
        "load_errors": load_errors,
        "imported": imported,
        "skipped": skipped,
    }
    template = (
        "partials/library_results.html"
        if request.headers.get("hx-request") and request.headers.get("hx-target") == "results"
        else "library.html"
    )
    return _render(request, template, **ctx)


# --- add / edit ------------------------------------------------------------------------------


@router.get("/papers/new", response_class=HTMLResponse)
def new_paper_form(request: Request) -> HTMLResponse:
    return _render(request, "paper_form.html", paper=None, values=None, errors=[])


@router.post("/papers/new", response_model=None)
async def create_paper(request: Request) -> Response:
    form = await request.form()
    values = _meta_from_form(form)
    store = _store(request)
    try:
        meta = PaperMeta.model_validate(values)
        pdf = await _upload_bytes(form, "pdf")
        if pdf is not None and not pdf.startswith(b"%PDF-"):
            raise LibraryError("that file isn't a PDF")
        paper = store.create(meta)
        if pdf is not None:
            store.save_pdf(paper.id, pdf)
    except (ValidationError, LibraryError) as exc:
        return _render(
            request, "paper_form.html", 422, paper=None, values=values, errors=_errors(exc)
        )
    return _redirect(f"/papers/{paper.id}", done="added")


@router.get("/papers/{paper_id}/edit", response_class=HTMLResponse)
def edit_paper_form(request: Request, paper_id: str) -> HTMLResponse:
    paper = _get_paper(request, paper_id)
    return _render(request, "paper_form.html", paper=paper, values=None, errors=[])


@router.post("/papers/{paper_id}/edit", response_model=None)
async def edit_paper(request: Request, paper_id: str) -> Response:
    paper = _get_paper(request, paper_id)
    form = await request.form()
    values = _meta_from_form(form)
    try:
        _store(request).update_meta(paper_id, PaperMeta.model_validate(values))
    except (ValidationError, LibraryError) as exc:
        return _render(
            request, "paper_form.html", 422, paper=paper, values=values, errors=_errors(exc)
        )
    return _redirect(f"/papers/{paper_id}", done="meta")


# --- import ----------------------------------------------------------------------------------


@router.get("/papers/import", response_class=HTMLResponse)
def import_form(request: Request, list: str = "") -> HTMLResponse:
    try:
        seeds = load_seeds(request.app.state.seeds_dir)
        error = None
    except LibraryError as exc:
        seeds, error = [], str(exc)
    current = next((s for s in seeds if s.key == list), seeds[0] if seeds else None)
    return _render(
        request,
        "import.html",
        seeds=seeds,
        current=current,
        in_library=_store(request).links(),
        error=error,
    )


@router.post("/papers/import", response_model=None)
async def import_selected(request: Request) -> Response:
    form = await request.form()
    key = _form_str(form, "list")
    seeds = {s.key: s for s in load_seeds(request.app.state.seeds_dir)}
    if key not in seeds:
        raise HTTPException(status_code=400, detail="Unknown list")
    try:
        indices = [int(v) for v in form.getlist("entry") if isinstance(v, str)]
        created, skipped = import_entries(_store(request), seeds[key], indices)
    except (ValueError, LibraryError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _redirect(
        "/papers",
        status="to_read",
        holding="any",
        imported=str(len(created)),
        skipped=str(skipped) if skipped else "",
    )


# --- one paper -------------------------------------------------------------------------------


def _paper_context(request: Request, paper_id: str, tab: str = "spec") -> dict[str, Any]:
    paper = _get_paper(request, paper_id)
    store = _store(request)
    try:
        spec, spec_error = store.get_spec(paper_id), None
    except LibraryError as exc:
        spec, spec_error = Spec.empty(paper_id), str(exc)
    coverage = request.app.state.catalog_coverage()
    spec_check: SpecCheck | None = None
    if spec_error is None:
        spec_check = check_spec(spec, paper, store.pdf_path(paper_id))
    return {
        "paper": paper,
        "spec_check": spec_check,
        "strategies_dir": request.app.state.strategies_dir_display,
        "coverage": coverage,
        "paper_overlap": overlap(paper, coverage),
        "spec": spec,
        "spec_error": spec_error,
        "field_defs": FIELD_DEFS,
        "notes": store.get_notes(paper_id),
        "has_pdf": store.pdf_path(paper_id) is not None,
        "tab": tab if tab in {"spec", "notes", "runs", "history"} else "spec",
        "runs": request.app.state.runs.list(paper_id=paper_id),
        "settings": telling_settings(workspace(request).runs_by),
        "paper_strategies": request.app.state.strategies_by_paper().get(paper_id, []),
        "done": "",
        "user_statuses": [s for s in STATUSES if s in USER_STATUSES],
        "spec_path": f"{request.app.state.library_display}/{paper_id}/{SPEC_FILE}",
        "notes_path": str(store.file(paper_id, "notes.md")),
        "today": date.today().isoformat(),
        "errors": [],
    }


@router.get("/papers/{paper_id}", response_class=HTMLResponse)
def paper_page(
    request: Request,
    paper_id: str,
    tab: str = "spec",
    done: str = "",
    strategy: str = "",
    reject: bool = False,
) -> HTMLResponse:
    ctx = _paper_context(request, paper_id, tab)
    ctx["done"] = DONE_MESSAGES.get(done, "")
    if reject:  # open the form, with the failed rules as a first draft of the reason
        from paper2prod.web.path import failed_rules

        ctx["reject_open"] = True
        ctx["reject_reason"] = failed_rules(workspace(request), paper_id)
    # Only an ID that names an existing strategy folder is echoed back.
    folder = request.app.state.strategies_dir / strategy
    if done == "strategy" and ID_RE.fullmatch(strategy) and folder.is_dir():
        ctx["created_strategy"] = strategy
        # What a first backtest still lacks, as `p2p strategy new` lists it.
        ctx["first_run"] = {
            "cash": request.app.state.settings.backtest.starting_cash is not None,
            "synthetic": request.app.state.has_synthetic_data(),
        }
    return _paper_page(request, ctx)


def _paper_page(request: Request, ctx: dict[str, Any], status: int = 200) -> HTMLResponse:
    # The sidebar opens this paper's strategy when it has exactly one.
    mine = ctx["paper_strategies"]
    return _render(
        request,
        "paper.html",
        status,
        strategy_open=mine[0] if len(mine) == 1 else None,
        strategy_page="paper",
        **ctx,
    )


def _paper_error(
    request: Request, paper_id: str, exc: LibraryError | ValidationError, tab: str = "spec"
) -> Response:
    ctx = _paper_context(request, paper_id, tab)
    ctx["errors"] = _errors(exc)
    return _paper_page(request, ctx, 422)


@router.post("/papers/{paper_id}/status", response_model=None)
async def change_status(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    form = await request.form()
    action = _form_str(form, "action")
    store = _store(request)
    try:
        if action == "reject":
            store.reject(paper_id, _form_str(form, "reason"))
            done = "rejected"
        elif action == "reopen":
            store.reopen(paper_id, _form_str(form, "reason"))
            done = "reopened"
        elif action == "set":
            store.set_status(paper_id, _form_str(form, "to"))
            done = "status"
        else:
            raise LibraryError("unknown status action")
    except LibraryError as exc:
        return _paper_error(request, paper_id, exc)
    return _redirect(f"/papers/{paper_id}", done=done)


def _citations_from_form(form: FormData, key: str, label: str) -> list[Citation]:
    citations = []
    pages, quotes = form.getlist(f"{key}-page"), form.getlist(f"{key}-quote")
    for page, quote in zip(pages, quotes, strict=False):
        page = page.strip() if isinstance(page, str) else ""
        quote = quote.strip() if isinstance(quote, str) else ""
        if not page and not quote:
            continue
        if not (page.isascii() and page.isdigit()):  # "²".isdigit() is True; int("²") fails
            raise LibraryError(f"{label}: each citation needs a page number")
        citations.append(Citation(page=int(page), quote=quote))
    return citations


def _replication_from_form(form: FormData) -> Replication:
    raw = _form_str(form, "replication-sharpe").strip()
    try:
        sharpe = float(raw) if raw else None
    except ValueError as exc:
        raise LibraryError("Replication target: the Sharpe ratio must be a number") from exc
    costs = _form_str(form, "replication-costs") or "none"
    if costs not in ("none", "1x"):
        raise LibraryError("Replication target: costs must be before or after costs")
    return Replication(
        sharpe=sharpe,
        costs=costs,
        citations=_citations_from_form(form, "replication", "Replication target"),
        explanation=_form_str(form, "replication-explanation").replace("\r\n", "\n").strip(),
    )


@router.post("/papers/{paper_id}/spec", response_model=None)
async def save_spec(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    form = await request.form()
    try:
        fields: dict[str, SpecField] = {}
        for fd in FIELD_DEFS:
            citations = _citations_from_form(form, fd.key, fd.label)
            fields[fd.key] = SpecField(
                value=_form_str(form, f"{fd.key}-value").replace("\r\n", "\n").strip(),
                deviation=_form_str(form, f"{fd.key}-deviation").replace("\r\n", "\n").strip(),
                citations=citations,
            )
        replication = _replication_from_form(form)
        store = _store(request)
        current = store.get_spec(paper_id)
        store.save_spec(
            Spec(paper_id=paper_id, demo=current.demo, fields=fields, replication=replication)
        )
    except (ValidationError, LibraryError) as exc:
        return _paper_error(request, paper_id, exc)
    return _redirect(f"/papers/{paper_id}", done="spec")


@router.post("/papers/{paper_id}/strategy", response_model=None)
async def new_strategy(request: Request, paper_id: str) -> Response:
    """Create a strategy folder from this paper's spec (the template; never trading logic)."""
    _get_paper(request, paper_id)
    form = await request.form()
    try:
        folder = create_strategy(
            _store(request),
            paper_id,
            request.app.state.strategies_dir,
            strategy_id=_form_str(form, "strategy_id"),
            symbol=_form_str(form, "symbol"),
            other_roots=[
                r for r in request.app.state.strategy_roots if r != request.app.state.strategies_dir
            ],
        )
    except (TemplateError, LibraryError) as exc:
        return _paper_error(request, paper_id, LibraryError(str(exc)))
    return _redirect(f"/papers/{paper_id}", done="strategy", strategy=folder.name)


@router.post("/papers/{paper_id}/notes", response_model=None)
async def save_notes(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    form = await request.form()
    _store(request).save_notes(paper_id, _form_str(form, "notes"))
    return _redirect(f"/papers/{paper_id}", tab="notes", done="notes")


@router.post("/papers/{paper_id}/notes/open", response_model=None)
def open_notes(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    path = _store(request).file(paper_id, "notes.md")
    path.touch(exist_ok=True)
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])
    return _redirect(f"/papers/{paper_id}", tab="notes", done="opened")


@router.get("/papers/{paper_id}/pdf", response_model=None)
def get_pdf(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    path = _store(request).pdf_path(paper_id)
    if path is None:
        raise HTTPException(status_code=404, detail="No PDF for this paper")
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{paper_id}.pdf"'},
    )


@router.post("/papers/{paper_id}/pdf", response_model=None)
async def upload_pdf(request: Request, paper_id: str) -> Response:
    _get_paper(request, paper_id)
    form = await request.form()
    data = await _upload_bytes(form, "pdf")
    try:
        if data is None:
            raise LibraryError("choose a PDF file to upload")
        _store(request).save_pdf(paper_id, data)
    except LibraryError as exc:
        return _paper_error(request, paper_id, exc)
    return _redirect(f"/papers/{paper_id}", done="pdf")


__all__ = ["PDF_FILE", "router"]

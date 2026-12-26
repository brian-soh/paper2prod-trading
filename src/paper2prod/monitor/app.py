"""The monitor's web app: routes, and the guard in front of them.

**Who can reach it.** The monitor listens on 127.0.0.1 only, on two ports that never share a
rule:

- the **local** port (``monitor.port``), for this machine's own browser. ``Host`` must be
  localhost, the request must not have come through a proxy, and a POST must come from the
  monitor's own pages on that port.
- the **tailnet** port (``monitor.serve_port``), which exists only for ``tailscale serve`` to
  forward to. *Every* request on it must carry the signed-in Tailscale user that Serve adds,
  and that user must be in ``monitor.allowed_users``. Tailscale Funnel (the public-internet
  version) adds no user, so pointing Funnel at this port exposes nothing; and because the rule
  doesn't depend on which ``Host`` or forwarding headers the proxy sends, nothing a remote
  client puts in its request can make it look local.

There is no login yet: being an allowed user on your tailnet is the key. Every action is
logged with that user.

**What it can do.** The routes below are all of it; ``ROUTES`` lists them and a test compares
the app against that list. There is no ``/live``.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from paper2prod import __version__
from paper2prod.config import RiskConfig, Settings, load_risk
from paper2prod.monitor.actions import ActionError, Actions, Sent
from paper2prod.monitor.data import Reader

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FORWARDED = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded")
IDENTITY = "tailscale-user-login"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; object-src 'none'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)

# Every route the monitor has: (method, path, what it is). GETs only read. Each POST is one
# row of the table in ``monitor.actions``. A test fails if the app and this list ever differ.
ROUTES = (
    ("GET", "/", "to /paper"),
    ("GET", "/paper", "the monitor"),
    ("GET", "/paper/live", "the monitor's live part, polled every second"),
    ("GET", "/paper/kill", "the kill switch page"),
    ("GET", "/paper/kill/status", "its live state and a kill's result, polled"),
    ("GET", "/paper/command/{command_id}", "whether the node answered a command"),
    ("GET", "/ops", "checks, reconciliation, limits, alerts"),
    ("POST", "/paper/halt", "halt entries"),
    ("POST", "/paper/pause", "pause a strategy"),
    ("POST", "/paper/kill", "kill switch page: halt and cancel / halt, cancel and close / kill"),
    ("POST", "/paper/resume", "resume an auto-paused strategy"),
    ("POST", "/ops/reconcile/clear", "clear a reconciliation mismatch"),
    ("POST", "/ops/alerts/ack", "acknowledge alerts"),
)
KILL_OPTIONS = ("cancel", "flatten", "kill")


def _headers(response) -> None:
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Frame-Options", "DENY")


def _refuse(text: str) -> PlainTextResponse:
    response = PlainTextResponse(f"PAPER monitor. {text}", status_code=403)
    _headers(response)
    return response


class Guard(BaseHTTPMiddleware):
    """``tailnet`` False: the local port. True: the port ``tailscale serve`` forwards to."""

    def __init__(self, app, settings: Settings, tailnet: bool) -> None:
        super().__init__(app)
        m = settings.monitor
        self.tailnet = tailnet
        self.users = set(m.allowed_users)
        if tailnet:
            if not m.hostname or not self.users:
                raise ValueError("the tailnet port needs monitor.hostname and allowed_users")
            # What Host a proxy passes on isn't promised, so both forms are accepted here;
            # the Tailscale user below is what decides.
            self.hosts = {
                m.hostname,
                f"{m.hostname}:443",
                f"127.0.0.1:{m.serve_port}",
                f"localhost:{m.serve_port}",
            }
            self.origins = {f"https://{m.hostname}"}
        else:
            self.hosts = {f"127.0.0.1:{m.port}", f"localhost:{m.port}"}
            self.origins = {f"http://127.0.0.1:{m.port}", f"http://localhost:{m.port}"}

    async def dispatch(self, request: Request, call_next):
        host = request.headers.get("host", "").lower()
        if host not in self.hosts:
            return _refuse("Host not allowed.")
        if self.tailnet:
            login = _clean(request.headers.get(IDENTITY, "")).lower()
            if not login:
                return _refuse(
                    "Refused: this address only answers signed-in devices on your tailnet "
                    "(tailscale serve). Tailscale Funnel and tagged devices are not supported."
                )
            if login not in self.users:
                return _refuse("Refused: this Tailscale user isn't in monitor.allowed_users.")
            who = login
        else:
            if any(h in request.headers for h in FORWARDED) or IDENTITY in request.headers:
                # Something is forwarding to the local port. Only the tailnet port, where the
                # Tailscale user is checked, may be published.
                return _refuse(
                    "Refused: the local port must not be published. Point tailscale serve at "
                    "monitor.serve_port."
                )
            who = "localhost"
        if request.method not in SAFE_METHODS and not self._same_origin(request):
            return _refuse("Refused: this request didn't come from the monitor's own pages.")
        request.state.who = who
        response = await call_next(request)
        _headers(response)
        return response

    def _same_origin(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None:
            return origin.lower() in self.origins
        referer = request.headers.get("referer", "").lower()
        return any(referer.startswith(f"{o}/") for o in self.origins)


def _clean(value: str) -> str:
    """A header value safe to compare and log: printable ASCII, a sensible length."""
    return "".join(ch for ch in value if 32 < ord(ch) < 127)[:100]


def create_app(
    settings: Settings,
    *,
    tailnet: bool = False,
    base_dir: Path | None = None,
    risk: Callable[[], RiskConfig | None] = load_risk,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    port_open: Callable[[str, int], bool] | None = None,
    start_kill: Callable[[Path, Path], None] | None = None,
    reader: Reader | None = None,
    actions: Actions | None = None,
) -> FastAPI:
    """One of the monitor's two apps. Pass the first one's ``reader`` and ``actions`` to the
    second so both ports see the same state (and one kill guard)."""
    base = (base_dir or Path.cwd()).resolve()
    app = FastAPI(
        title="Paper2Prod Monitor",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(Guard, settings=settings, tailnet=tailnet)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=WEB_DIR / "templates")

    reader = reader or Reader(settings, base, risk=risk, now=now, port_open=port_open)
    actions = actions or Actions(
        settings, base, now=now, reader=reader, **({"start_kill": start_kill} if start_kill else {})
    )
    app.state.reader, app.state.actions = reader, actions

    def page(request: Request, name: str, **context) -> HTMLResponse:
        context.setdefault("who", request.state.who)
        context.setdefault("version", __version__)
        return templates.TemplateResponse(request, f"monitor/{name}", context)

    def back(to: str, sent: Sent | None = None, error: str | None = None) -> RedirectResponse:
        """After a POST: back to the page, saying what was sent (or why it wasn't)."""
        query: dict[str, str] = {"at": now().isoformat()}
        if sent is not None:
            query["did"] = (sent.what + (f" ({sent.detail})" if sent.detail else ""))[:200]
            if sent.command_ids:
                query["cmd"] = ",".join(sent.command_ids)
            if sent.missed:
                query["missed"] = ",".join(f"{node}.{why}" for node, why in sent.missed)
        if error:
            query["error"] = error[:300]
        return RedirectResponse(f"{to}?{urlencode(query)}", status_code=303)

    def notice(request: Request) -> dict[str, object]:
        """What the last action did, from the query string a POST redirected with."""
        ids = [c for c in request.query_params.get("cmd", "").split(",") if c][:4]
        sent = [actions.command_status(c) for c in ids]
        at = reader.stamp(request.query_params.get("at"))
        missed = [m.split(".") for m in request.query_params.get("missed", "").split(",")][:2]
        return {
            "did": request.query_params.get("did", "")[:200],
            "error": request.query_params.get("error", "")[:300],
            "at": "" if at == "—" else at,
            "commands": [c | {"time": reader.stamp(c.get("at"))} for c in sent],
            "missed": [
                {"node": m[0], "silent": m[1] == "silent"}
                for m in missed
                if len(m) == 2 and m[0] in ("stock", "forex") and m[1] in ("silent", "idle")
            ],
        }

    def fragment(request: Request) -> bool:
        """A fragment is only for the page's own polling; opened directly it has no band."""
        return request.headers.get("hx-request") == "true"

    @app.exception_handler(Exception)
    async def broken(request: Request, exc: Exception) -> HTMLResponse:
        """Whatever went wrong building a page, the way to the kill stays on screen."""
        body = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Monitor error · Paper2Prod</title>"
            '<link rel="stylesheet" href="/static/tokens.css">'
            '<link rel="stylesheet" href="/static/frame.css">'
            '<link rel="stylesheet" href="/static/monitor/monitor.css"></head><body>'
            '<div class="env-band env-paper" role="status">PAPER</div>'
            '<main class="error-page"><h1>The monitor could not show this page</h1>'
            f"<p>{html.escape(type(exc).__name__)}: {html.escape(str(exc))[:300]}</p>"
            "<p>The trading node is not affected. If you need to stop trading now, the "
            "out-of-band kill does not need this page to work:</p>"
            '<form method="post" action="/paper/kill">'
            '<input type="hidden" name="option" value="kill">'
            '<button type="submit" class="btn-kill">Run the out-of-band kill</button></form>'
            '<p><a href="/paper">Try the monitor again</a></p></main></body></html>'
        )
        response = HTMLResponse(body, status_code=500)
        _headers(response)
        return response

    # --- pages (they only read) -----------------------------------------------------------------

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse("/paper", status_code=307)

    @app.get("/paper", response_class=HTMLResponse)
    def paper(request: Request):
        return page(request, "paper.html", v=reader.paper(), notice=notice(request), nav="paper")

    @app.get("/paper/live", response_class=HTMLResponse)
    def paper_live(request: Request, have: str = ""):
        """``have`` names the buttons the page already shows, so they are only sent again when
        they change: a note being typed is never wiped by the next second's figures."""
        if not fragment(request):
            return RedirectResponse("/paper", status_code=307)
        return page(request, "_live.html", v=reader.paper(), have=have, polled=True)

    @app.get("/paper/kill", response_class=HTMLResponse)
    def kill_sheet(request: Request):
        return page(request, "kill.html", v=reader.paper(), notice=notice(request), nav="kill")

    @app.get("/paper/kill/status", response_class=HTMLResponse)
    def kill_status(request: Request):
        if not fragment(request):
            return RedirectResponse("/paper/kill", status_code=307)
        return page(request, "_kill_status.html", v=reader.paper(), polled=True)

    @app.get("/paper/command/{command_id}", response_class=HTMLResponse)
    def command(request: Request, command_id: str):
        if not fragment(request):
            return RedirectResponse("/paper", status_code=307)
        return page(request, "_command.html", c=actions.command_status(command_id))

    @app.get("/ops", response_class=HTMLResponse)
    def ops(request: Request):
        return page(request, "ops.html", v=reader.ops(), notice=notice(request), nav="ops")

    # --- actions: see monitor.actions for the whole list ----------------------------------------

    def attempt(to: str, fn: Callable[..., Sent], *args: Any) -> RedirectResponse:
        try:
            return back(to, fn(*args))
        except ActionError as exc:
            return back(to, error=str(exc))
        except Exception as exc:
            # Never a bare error page after a button: say it failed, and what still works.
            return back(
                to,
                error=f"It could not be done ({type(exc).__name__}). If you need to stop "
                "trading, use the out-of-band kill.",
            )

    @app.post("/paper/halt")
    def halt(request: Request):
        return attempt("/paper", actions.halt, request.state.who)

    @app.post("/paper/pause")
    def pause(request: Request, strategy: Annotated[str, Form()] = ""):
        return attempt("/paper", actions.pause, request.state.who, strategy.strip())

    @app.post("/paper/kill")
    def kill_now(request: Request, option: Annotated[str, Form()] = ""):
        who = request.state.who
        if option == "cancel":
            return attempt("/paper/kill", actions.halt_and_cancel, who)
        if option == "flatten":
            return attempt("/paper/kill", actions.flatten_all, who)
        if option == "kill":
            return attempt("/paper/kill", actions.kill, who)
        return back("/paper/kill", error="choose one of the three options")

    @app.post("/paper/resume")
    def resume(
        request: Request,
        strategy: Annotated[str, Form()] = "",
        confirm: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
    ):
        return attempt(
            "/paper", actions.resume, request.state.who, strategy.strip(), confirm.strip(), note
        )

    @app.post("/ops/reconcile/clear")
    def clear(
        request: Request,
        session: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
    ):
        return attempt("/ops", actions.clear_reconciliation, request.state.who, session, note)

    @app.post("/ops/alerts/ack")
    def ack(request: Request):
        return attempt("/ops", actions.ack_alerts, request.state.who)

    return app

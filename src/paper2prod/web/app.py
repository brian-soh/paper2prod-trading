"""The research app: a local FastAPI + Jinja + HTMX web app for your paper library.

It runs on your own machine and only answers on 127.0.0.1. Two checks guard it:

- Host must be ``127.0.0.1:<port>`` or ``localhost:<port>``. This blocks DNS-rebinding
  attacks, where a website resolves its own name to 127.0.0.1 to reach local apps.
- Every POST must come from the app's own pages (same ``Origin``, or ``Referer`` when a
  browser leaves Origin out). This blocks other websites from submitting forms to it.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from paper2prod import __version__
from paper2prod.config import Settings
from paper2prod.research.store import (
    HOLDING_LABELS,
    LONG_ONLY_LABELS,
    STATUS_LABELS,
    PaperStore,
)
from paper2prod.web.latest import cost_words

WEB_DIR = Path(__file__).resolve().parent
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; frame-src 'self'; object-src 'self'; "
    "frame-ancestors 'self'; base-uri 'none'; form-action 'self'"
)


class LocalOnlyMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, allowed_hosts: set[str]) -> None:
        super().__init__(app)
        self.allowed_hosts = allowed_hosts
        self.allowed_origins = {f"http://{h}" for h in allowed_hosts}

    async def dispatch(self, request: Request, call_next):
        host = request.headers.get("host", "")
        if host not in self.allowed_hosts:
            return PlainTextResponse("Host not allowed", status_code=403)
        if request.method not in SAFE_METHODS and not self._same_origin(request):
            return PlainTextResponse(
                "Refused: this request didn't come from the research app's own pages.",
                status_code=403,
            )
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    def _same_origin(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None:
            return origin in self.allowed_origins
        referer = request.headers.get("referer", "")
        return any(referer.startswith(f"{o}/") for o in self.allowed_origins)


def allowed_hosts_for(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


def create_app(
    settings: Settings,
    *,
    allowed_hosts: set[str],
    base_dir: Path | None = None,
) -> FastAPI:
    """Build the app. ``base_dir`` is what relative config paths resolve against."""
    base = (base_dir or Path.cwd()).resolve()
    library = settings.research.library_path
    seeds = settings.research.seeds_path
    library = library if library.is_absolute() else base / library
    seeds = seeds if seeds.is_absolute() else base / seeds
    catalog = settings.data.catalog_path
    catalog = catalog if catalog.is_absolute() else base / catalog

    app = FastAPI(title="Paper2Prod Research", version=__version__, docs_url=None, redoc_url=None)
    app.add_middleware(LocalOnlyMiddleware, allowed_hosts=allowed_hosts)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")

    templates = Jinja2Templates(directory=WEB_DIR / "templates")
    tz = ZoneInfo(settings.display_timezone)

    def local_dt(value: datetime | str | None, fmt: str = "%b %-d, %Y %H:%M") -> str:
        if not value:
            return ""
        if isinstance(value, str):  # the promotions log's own form
            value = datetime.fromisoformat(value)
        local = value.astimezone(tz)
        # Windows' strftime has no %-d (the day without a leading zero), so fill it in first.
        return local.strftime(fmt.replace("%-d", str(local.day)))

    env = templates.env
    env.filters["local_dt"] = local_dt
    env.filters["pct"] = lambda v, signed=True: (
        "—" if v is None else (f"{v * 100:+.2f}%" if signed else f"{v * 100:.1f}%")
    )
    env.filters["cost_words"] = cost_words
    env.filters["num"] = lambda v, fmt="{:.2f}": "—" if v is None else fmt.format(v)
    env.filters["signed"] = lambda v: "—" if v is None else f"{Decimal(v):+,.2f}"
    env.filters["usd"] = lambda v: "—" if v is None else f"US${Decimal(v):,.2f}"
    # An amount in a run's own currency: forex runs are measured in the account's base currency.
    env.filters["cash"] = lambda v, currency="USD": (
        "—"
        if v is None
        else f"US${Decimal(v):,.2f}"
        if currency == "USD"
        else f"{currency} {Decimal(v):,.2f}"
    )
    env.globals.update(
        STATUS_LABELS=STATUS_LABELS,
        HOLDING_LABELS=HOLDING_LABELS,
        LONG_ONLY_LABELS=LONG_ONLY_LABELS,
        tz_name=settings.display_timezone,
        version=__version__,
    )

    app.state.settings = settings
    app.state.store = PaperStore(library, max_pdf_bytes=settings.research.max_pdf_mb * 1024 * 1024)
    app.state.seeds_dir = seeds
    app.state.templates = templates
    app.state.library_display = _display_path(library, base)
    app.state.catalog_path = catalog

    def catalog_coverage():
        """Coverage of the real catalog, read fresh so a new download shows up at once."""
        from paper2prod.data.manifest import load_manifest

        try:
            manifest = load_manifest(catalog)
        except (OSError, ValueError):
            return None
        if manifest is None or manifest.synthetic:
            return None
        return manifest.coverage()

    app.state.catalog_coverage = catalog_coverage

    from paper2prod.backtest.runner import Paths
    from paper2prod.backtest.runs import RunStore
    from paper2prod.calendar import TradingCalendar

    paths = Paths(base, settings)

    def has_synthetic_data() -> bool:
        from paper2prod.data.manifest import load_manifest

        try:
            return load_manifest(paths.catalog("synthetic")) is not None
        except (OSError, ValueError):
            return False

    app.state.has_synthetic_data = has_synthetic_data
    app.state.runs = RunStore(paths.db)
    app.state.runs_dir = paths.runs_dir
    app.state.strategies_dir = paths.strategy_roots[0]
    app.state.strategies_dir_display = _display_path(paths.strategy_roots[0], base)
    app.state.calendar = TradingCalendar.from_settings(settings)

    def strategies_by_paper() -> dict[str, list[str]]:
        """Strategy IDs per paper ID, found fresh so a new strategy folder shows up at once."""
        from paper2prod.backtest.strategies import discover

        found, _ = discover(paths.strategy_roots)
        out: dict[str, list[str]] = {}
        for f in found.values():
            if f.definition.paper_id:
                out.setdefault(f.definition.paper_id, []).append(f.id)
        return out

    app.state.strategies_by_paper = strategies_by_paper
    app.state.strategy_roots = paths.strategy_roots
    app.state.base_dir = base

    def strategy_symbol(strategy_id: str) -> str | None:
        """The symbol in a strategy's strategy.yaml, for runs logged before runs kept it."""
        from paper2prod.backtest.strategies import discover

        found, _ = discover(paths.strategy_roots)
        return found[strategy_id].definition.symbol if strategy_id in found else None

    app.state.strategy_symbol = strategy_symbol

    from paper2prod.web.routes.papers import router
    from paper2prod.web.routes.pipeline import router as pipeline_router
    from paper2prod.web.routes.runs import router as runs_router
    from paper2prod.web.routes.strategies import router as strategies_router

    app.include_router(pipeline_router)
    app.include_router(router)
    app.include_router(runs_router)
    app.include_router(strategies_router)

    return app


def _display_path(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)

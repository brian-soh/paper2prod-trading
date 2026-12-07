"""``write_report``: render a finished validation as the Gate 1 report.

Two forms from the same body:

- **The file** (``data/reports/<validation-id>.html``): one self-contained HTML file. CSS and the
  Inter and JetBrains Mono fonts are inlined, charts are inline SVG, and there's no script, so it
  opens the same anywhere, offline included.
- **The app page** (``/reports/<id>``): the same body inside the research app, plus a crosshair
  tooltip on the growth chart.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from paper2prod import __version__
from paper2prod.report import charts
from paper2prod.report.data import build, report_path

HERE = Path(__file__).resolve().parent
STATIC = HERE.parent / "web" / "static"
# Each font comes in two subsets, picked by the browser per character with unicode-range.
LATIN = ",".join(
    (
        "U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329",
        "U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD",
    )
)
LATIN_EXT = ",".join(
    (
        "U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329",
        "U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F",
        "U+A720-A7FF",
    )
)
FONTS = tuple(
    (family, weight, f"{slug}-{subset}-{weight}.woff2", unicode_range)
    for family, slug, weights in (
        ("Inter", "inter", (400, 600)),
        ("JetBrains Mono", "jetbrains-mono", (400, 500)),
    )
    for weight in weights
    for subset, unicode_range in (("latin-ext", LATIN_EXT), ("latin", LATIN))
)


def _env(tz: ZoneInfo) -> Environment:
    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=select_autoescape(["html"]),
        keep_trailing_newline=True,
    )
    env.filters["num"] = lambda v, fmt="{:.2f}": (
        "—" if v is None else fmt.format(v).replace("-", "\u2212")
    )
    env.filters["pct"] = lambda v: "—" if v is None else f"{v * 100:+.1f}%".replace("-", "\u2212")

    def local_dt(v: datetime | None, fmt: str = "%b %-d, %Y %H:%M") -> str:
        if v is None:
            return ""
        local = v.astimezone(tz)
        # Windows' strftime has no %-d (the day without a leading zero), so fill it in first.
        return local.strftime(fmt.replace("%-d", str(local.day)))

    env.filters["local_dt"] = local_dt
    return env


def _fonts_css() -> str:
    rules = []
    for family, weight, name, unicode_range in FONTS:
        data = base64.b64encode((STATIC / "vendor" / "fonts" / name).read_bytes()).decode()
        rules.append(
            f'@font-face {{ font-family: "{family}"; font-weight: {weight}; font-display: swap; '
            f'src: url(data:font/woff2;base64,{data}) format("woff2"); '
            f"unicode-range: {unicode_range}; }}"
        )
    return "\n".join(rules)


def render_body(
    ctx: dict[str, Any], *, tz: ZoneInfo, in_app: bool, now: datetime | None = None
) -> str:
    local_now = (now or datetime.now(UTC)).astimezone(tz)
    growth_svg, growth_data = charts.growth_chart(ctx["series"])
    return (
        _env(tz)
        .get_template("report_body.html")
        .render(
            **ctx,
            in_app=in_app,
            # Not strftime("%-d"): Windows has no %-d (the day without a leading zero).
            generated=f"{local_now:%b} {local_now.day} {local_now:%Y %H:%M} {local_now.tzname()}",
            growth_svg=growth_svg,
            growth_data=growth_data,
            hist_svg=charts.histogram(ctx["perm"]["values"], ctx["perm"]["real"]),
            wf_svg=charts.window_bars(ctx["wf_windows"]),
            dd_svg=charts.drawdown_band(ctx["band"]),
        )
    )


def render_file(ctx: dict[str, Any], *, tz: ZoneInfo, now: datetime | None = None) -> str:
    body = render_body(ctx, tz=tz, in_app=False, now=now)
    return (
        _env(tz)
        .get_template("report_standalone.html")
        .render(
            **ctx,
            body=body,
            version=__version__,
            fonts_css=_fonts_css(),
            tokens_css=(STATIC / "tokens.css").read_text(encoding="utf-8"),
            report_css=(STATIC / "report.css").read_text(encoding="utf-8"),
        )
    )


def write_report(
    validation_id: str,
    settings,
    *,
    base_dir: Path | None = None,
    library=None,
    out: Path | None = None,
) -> Path:
    """Render the report for a finished validation and write it. Returns the file's path."""
    from paper2prod.backtest.runner import Paths
    from paper2prod.config import ConfigError, load_gates

    try:
        now_version = load_gates().version
    except ConfigError:
        now_version = None
    ctx = build(
        validation_id, settings, base_dir=base_dir, library=library, gates_version_now=now_version
    )
    html = render_file(ctx, tz=ZoneInfo(settings.display_timezone))
    path = out or report_path(Paths((base_dir or Path.cwd()).resolve(), settings), validation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(path)
    return path

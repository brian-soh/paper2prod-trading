"""Server-side SVG charts for the Gate 1 report: no JavaScript, no external files.

Colours come from CSS classes (``report.css``), which read the design tokens, so the charts
follow the same palette as the app. One chart = one y-axis, as the UI spec asks.
"""

from __future__ import annotations

import math
from datetime import date
from html import escape

MAX_POINTS = 900


def _nice_step(span: float, target: int = 5) -> float:
    if span <= 0:
        return 1.0
    raw = span / target
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def _ticks(lo: float, hi: float, target: int = 5) -> list[float]:
    step = _nice_step(hi - lo, target)
    start = math.ceil(lo / step) * step
    out, t = [], start
    while t <= hi + step * 1e-9:
        out.append(round(t, 10))
        t += step
    return out


def _fmt(v: float, step: float) -> str:
    decimals = 0
    while decimals < 6 and abs(step * 10**decimals - round(step * 10**decimals)) > 1e-9:
        decimals += 1
    return f"{v:.{decimals}f}".replace("-", "\u2212")


def _downsample(n: int) -> list[int]:
    if n <= MAX_POINTS:
        return list(range(n))
    step = n / MAX_POINTS
    idx = sorted({int(i * step) for i in range(MAX_POINTS)} | {n - 1})
    return idx


def growth_chart(series, *, width: int = 1100, height: int = 330) -> tuple[str, dict]:
    """Growth of $1. Returns the SVG and the data the app's crosshair reads."""
    left, right, top, bottom = 52, 72, 14, 30
    all_dates = sorted({d for s in series for d in s.dates})
    if not all_dates:
        return "", {}
    d0, d1 = all_dates[0].toordinal(), all_dates[-1].toordinal()
    span_x = max(1, d1 - d0)
    vals = [v for s in series for v in s.values]
    lo, hi = min(min(vals), 1.0), max(max(vals), 1.0)
    pad = (hi - lo) * 0.06 or 0.05
    lo, hi = lo - pad, hi + pad
    w, h = width - left - right, height - top - bottom

    def x(d: date) -> float:
        return left + (d.toordinal() - d0) / span_x * w

    def y(v: float) -> float:
        return top + (hi - v) / (hi - lo) * h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Growth of $1 after costs" data-chart="growth">'
    ]
    step = _nice_step(hi - lo)
    for t in _ticks(lo, hi):
        parts.append(
            f'<line class="grid" x1="{left}" x2="{left + w}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
        )
        parts.append(
            f'<text class="tick" x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{_fmt(t, step)}</text>'
        )
    parts.append(
        f'<line class="base" x1="{left}" x2="{left + w}" y1="{y(1.0):.1f}" y2="{y(1.0):.1f}"/>'
    )

    years = all_dates[-1].year - all_dates[0].year
    if years >= 2:
        marks = [date(yr, 1, 1) for yr in range(all_dates[0].year + 1, all_dates[-1].year + 1)]
        every = max(1, len(marks) // 8 + (1 if len(marks) % 8 else 0))
        marks = marks[::every]
        label = lambda d: str(d.year)  # noqa: E731
    else:
        marks = []
        yr, mo = all_dates[0].year, all_dates[0].month
        while date(yr, mo, 1) <= all_dates[-1]:
            if date(yr, mo, 1) >= all_dates[0] and (mo - 1) % 3 == 0:
                marks.append(date(yr, mo, 1))
            yr, mo = (yr + 1, 1) if mo == 12 else (yr, mo + 1)
        label = lambda d: d.strftime("%b %Y")  # noqa: E731
    for m in marks:
        parts.append(
            f'<text class="tick" x="{x(m):.1f}" y="{top + h + 20}" text-anchor="middle">{label(m)}</text>'
        )

    ends = []
    for s in series:
        idx = _downsample(len(s.dates))
        pts = " ".join(f"{x(s.dates[i]):.1f},{y(s.values[i]):.1f}" for i in idx)
        dash = ' stroke-dasharray="5 4"' if s.dashed else ""
        parts.append(
            f'<polyline class="line {s.css}" points="{pts}"{dash}><title>{escape(s.name)}</title></polyline>'
        )
        ends.append([y(s.values[-1]), s.values[-1], s.css, x(s.dates[-1])])
    ends.sort(key=lambda e: e[0])
    for i in range(1, len(ends)):  # keep end labels at least 14px apart
        ends[i][0] = max(ends[i][0], ends[i - 1][0] + 14)
    for ly, v, css, ex in ends:
        parts.append(f'<text class="end {css}" x="{ex + 8:.1f}" y="{ly + 4:.1f}">{v:.2f}</text>')
    parts.append(
        f'<line class="cross" x1="0" x2="0" y1="{top}" y2="{top + h}" visibility="hidden"/>'
    )
    parts.append("</svg>")

    # Aligned data for the crosshair: every date, each series' value (or null) on it.
    lookup = [dict(zip(s.dates, s.values, strict=True)) for s in series]
    idx = _downsample(len(all_dates))
    data = {
        "geometry": {"left": left, "width": w, "d0": d0, "span": span_x},
        "dates": [all_dates[i].isoformat() for i in idx],
        "series": [
            {"name": s.name, "css": s.css, "values": [lk.get(all_dates[i]) for i in idx]}
            for s, lk in zip(series, lookup, strict=True)
        ],
    }
    return "".join(parts), data


def histogram(
    values: list[float | None], real: float | None, *, width: int = 540, height: int = 210
) -> str:
    """The shuffles' results with the real one marked."""
    vals = [v for v in values if v is not None]
    if not vals:
        return '<p class="small faint">No shuffle results.</p>'
    left, right, top, bottom = 12, 12, 26, 28
    lo, hi = min(vals), max(vals)
    if real is not None:
        lo, hi = min(lo, real), max(hi, real)
    pad = (hi - lo) * 0.05 or 0.5
    lo, hi = lo - pad, hi + pad
    bins = 30
    counts = [0] * bins
    for v in vals:
        counts[min(bins - 1, int((v - lo) / (hi - lo) * bins))] += 1
    w, h = width - left - right, height - top - bottom
    top_count = max(counts) or 1
    bw = w / bins
    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Shuffled results, with the real result marked">'
    ]
    for i, c in enumerate(counts):
        if c:
            bh = c / top_count * h
            parts.append(
                f'<rect class="bar-shuffle" x="{left + i * bw + 1:.1f}" y="{top + h - bh:.1f}" width="{bw - 2:.1f}" height="{bh:.1f}"/>'
            )
    parts.append(f'<line class="base" x1="{left}" x2="{left + w}" y1="{top + h}" y2="{top + h}"/>')
    step = _nice_step(hi - lo)
    for t in _ticks(lo, hi):
        tx = left + (t - lo) / (hi - lo) * w
        parts.append(
            f'<text class="tick" x="{tx:.1f}" y="{top + h + 18}" text-anchor="middle">{_fmt(t, step)}</text>'
        )
    if real is not None:
        rx = left + (real - lo) / (hi - lo) * w
        anchor = "end" if rx > left + w * 0.8 else "start"
        dx = -6 if anchor == "end" else 6
        parts.append(
            f'<line class="marker" x1="{rx:.1f}" x2="{rx:.1f}" y1="{top - 6}" y2="{top + h}"/>'
        )
        parts.append(
            f'<text class="marker-label" x="{rx + dx:.1f}" y="{top - 10}" text-anchor="{anchor}">Real {real:.2f}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def window_bars(windows: list[dict], *, width: int = 540, height: int = 210) -> str:
    """Out-of-sample Sharpe per walk-forward window, as bars around zero."""
    if not windows:
        return '<p class="small faint">No walk-forward windows: not enough data.</p>'
    vals = [w["sharpe"] if w["sharpe"] is not None else 0.0 for w in windows]
    left, right, top, bottom = 40, 10, 12, 26
    m = max(1.0, max(abs(v) for v in vals)) * 1.1
    w, h = width - left - right, height - top - bottom

    def y(v: float) -> float:
        return top + (m - v) / (2 * m) * h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Out-of-sample Sharpe per window">'
    ]
    step = _nice_step(2 * m, 4)
    for t in _ticks(-m, m, 4):
        parts.append(
            f'<line class="grid" x1="{left}" x2="{left + w}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
        )
        parts.append(
            f'<text class="tick" x="{left - 6}" y="{y(t) + 4:.1f}" text-anchor="end">{_fmt(t, step)}</text>'
        )
    parts.append(
        f'<line class="base" x1="{left}" x2="{left + w}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>'
    )
    bw = w / len(vals)
    for i, (v, win) in enumerate(zip(vals, windows, strict=True)):
        y0, y1 = sorted((y(0), y(v)))
        cls = "bar-pos" if v >= 0 else "bar-neg"
        tip = f"W{i + 1}: Sharpe {'—' if win['sharpe'] is None else f'{v:.2f}'}, {win['total_return'] * 100:+.2f}%, {win['test_sessions']} sessions"
        parts.append(
            f'<rect class="{cls}" x="{left + i * bw + bw * 0.15:.1f}" y="{y0:.1f}" width="{bw * 0.7:.1f}" '
            f'height="{max(1.5, y1 - y0):.1f}"><title>{escape(tip)}</title></rect>'
        )
    parts.append(f'<text class="tick" x="{left}" y="{top + h + 18}">W1</text>')
    parts.append(
        f'<text class="tick" x="{left + w}" y="{top + h + 18}" text-anchor="end">W{len(vals)}</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def drawdown_band(band: dict, *, width: int = 1100, height: int = 92) -> str:
    """The reshuffled max-drawdown band, the median, the actual and the auto-pause line."""
    if band.get("low") is None:
        return '<p class="small faint">Too few trades to reshuffle.</p>'
    left, right, top = 20, 20, 30
    deepest = min(band["high"], band["actual"], band["auto_pause"])
    scale = _ticks(deepest * 1.15, 0)[0] if deepest < 0 else -0.01
    scale = min(scale, deepest * 1.1)
    w = width - left - right

    def x(v: float) -> float:
        return left + v / scale * w  # 0 at the left, the scale's depth at the right

    def pct(v: float) -> str:
        return f"{v * 100:.1f}%".replace("-", "\u2212")

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Drawdown band from trade reshuffles">'
    ]
    parts.append(f'<rect class="track" x="{left}" y="{top}" width="{w}" height="18" rx="3"/>')
    parts.append(
        f'<rect class="band" x="{x(band["low"]):.1f}" y="{top}" width="{x(band["high"]) - x(band["low"]):.1f}" height="18"/>'
    )
    marks = [
        ("Median", band["median"], "mark-median", "above"),
        ("Actual max", band["actual"], "mark-actual", "below"),
        ("95th pct = auto-pause", band["auto_pause"], "mark-pause", "above"),
    ]
    for label, v, cls, where in marks:
        mx = x(v)
        parts.append(
            f'<line class="{cls}" x1="{mx:.1f}" x2="{mx:.1f}" y1="{top - 6}" y2="{top + 24}"/>'
        )
        ty = top - 10 if where == "above" else top + 40
        anchor = "end" if mx > left + w * 0.85 else ("start" if mx < left + w * 0.15 else "middle")
        parts.append(
            f'<text class="mark-label {cls}" x="{mx:.1f}" y="{ty}" text-anchor="{anchor}">{label} {pct(v)}</text>'
        )
    parts.append(f'<text class="tick" x="{left}" y="{height - 4}">0%</text>')
    parts.append(
        f'<text class="tick" x="{left + w}" y="{height - 4}" text-anchor="end">{pct(scale)}</text>'
    )
    parts.append("</svg>")
    return "".join(parts)

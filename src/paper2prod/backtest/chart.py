"""Chart data for a run: one session's price, fills and signals, and the run's daily equity.

The run folder holds the run's own output (``fills.parquet``, ``daily.parquet`` and, from M3.1,
``signals.parquet``). Prices aren't copied into it: a session's bars are read from the catalog
the run used, and if that catalog changed since, the chart says so.

Times go out as Unix seconds. Chart values are floats, for drawing only; the money shown in
words (fill prices, costs) stays as the exact decimal strings the run saved.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from paper2prod.backtest.runs import Run
from paper2prod.calendar import TradingCalendar

NS = 1_000_000_000


class ChartError(Exception):
    """There's nothing to chart: the run failed, its files are gone, or the day isn't in it."""


@dataclass
class RunFrames:
    fills: pd.DataFrame
    daily: pd.DataFrame
    signals: pd.DataFrame  # ts, name, value, on_price; empty for runs made before M3.1


def _read(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def load_frames(run: Run, folder: Path) -> RunFrames:
    if run.status != "ok":
        raise ChartError("only a run that finished OK has a chart")
    if not (folder / "daily.parquet").exists():
        raise ChartError(f"the run's files are missing from {folder}")
    signals = _read(folder / "signals.parquet")
    if signals.empty:
        signals = pd.DataFrame(columns=["ts", "name", "value", "on_price"])
    return RunFrames(_read(folder / "fills.parquet"), _read(folder / "daily.parquet"), signals)


def _sessions_traded(fills: pd.DataFrame) -> list[str]:
    if fills.empty:
        return []
    return sorted({pd.Timestamp(s).date().isoformat() for s in fills["session"]})


def _num(v: float) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def overview(run: Run, frames: RunFrames, *, display_timezone: str) -> dict[str, Any]:
    """The whole run: daily equity, the sessions with trades, and which signals exist."""
    daily = frames.daily
    days = [pd.Timestamp(s).date() for s in daily["session"]] if not daily.empty else []
    traded = _sessions_traded(frames.fills)
    sig = frames.signals
    names = sig.drop_duplicates("name")[["name", "on_price"]].to_dict("records") if len(sig) else []
    return {
        "run_id": run.id,
        "symbol": run.symbol,
        "synthetic": run.synthetic,
        "start": run.start,
        "end": run.end,
        "timezone": display_timezone,
        "sessions": [d.isoformat() for d in days],
        "sessions_traded": traded,
        "default_session": traded[0] if traded else (days[0].isoformat() if days else None),
        "signals": [{"name": n["name"], "on_price": bool(n["on_price"])} for n in names],
        "daily": {
            # Noon UTC on each session's date, so the date reads the same in any timezone.
            "x": [datetime(d.year, d.month, d.day, 12, tzinfo=UTC).timestamp() for d in days],
            "equity": [float(e) for e in daily["equity"]] if days else [],
        },
    }


def _bars(catalog: Path, symbol: str, open_ns: int, close_ns: int) -> list[tuple[int, float]]:
    """(ts_ns, close) for the session's 1-minute bars, (open, close] as the runner uses them."""
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    from paper2prod.data.catalog import bar_type

    cat = ParquetDataCatalog(str(catalog))
    venues = [i.id.venue.value for i in cat.instruments() if i.id.symbol.value == symbol]
    if not venues:
        return []
    bars = cat.bars(
        bar_types=[str(bar_type(symbol, venues[0]))],
        start=pd.Timestamp(open_ns, tz="UTC"),
        end=pd.Timestamp(close_ns, tz="UTC"),
    )
    return [(b.ts_event, float(b.close)) for b in bars if open_ns < b.ts_event <= close_ns]


def _fx_mids(catalog: Path, symbol: str, open_ns: int, close_ns: int) -> list[tuple[int, float]]:
    """(ts_ns, mid) once a minute for a forex pair: the last quote of each minute, stamped at
    the minute's end as the platform's own bars are."""
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    cat = ParquetDataCatalog(str(catalog))
    ids = [str(i.id) for i in cat.instruments() if i.id.symbol.value == symbol]
    if not ids:
        return []
    ticks = cat.quote_ticks(
        instrument_ids=ids[:1],
        start=pd.Timestamp(open_ns, tz="UTC"),
        end=pd.Timestamp(close_ns, tz="UTC"),
    )
    minute = 60 * NS
    last: dict[int, float] = {}
    for t in ticks:
        if open_ns <= t.ts_event < close_ns:
            end = (t.ts_event // minute + 1) * minute
            last[end] = (float(t.bid_price) + float(t.ask_price)) / 2
    return sorted(last.items())


def session_chart(
    run: Run,
    frames: RunFrames,
    cal: TradingCalendar,
    session: date,
    *,
    symbol: str | None,
) -> dict[str, Any]:
    """One session: the 1-minute close, each fill, and each recorded signal on one time axis."""
    from paper2prod.data.manifest import load_manifest

    if not (date.fromisoformat(run.start) <= session <= date.fromisoformat(run.end)):
        raise ChartError(f"{session} is outside this run ({run.start} → {run.end})")
    if not cal.is_session(session):
        raise ChartError(f"{session} is not a {cal.exchange} session")
    open_, close = cal.open_close(session)
    open_ns, close_ns = int(open_.timestamp()) * NS, int(close.timestamp()) * NS

    notes: list[str] = []
    catalog = Path(run.catalog)
    bars: list[tuple[int, float]] = []
    try:
        manifest = load_manifest(catalog)
    except (OSError, ValueError):
        manifest = None
    if manifest is None:
        notes.append(f"No price line: the catalog at {catalog} is gone.")
    elif symbol is None:
        notes.append("No price line: this run doesn't record its symbol.")
    else:
        if manifest.snapshot_id != run.snapshot_id:
            notes.append(
                f"The catalog changed since this run ({run.snapshot_id} then, "
                f"{manifest.snapshot_id} now): the price line may differ from what it ran on."
            )
        read = _fx_mids if run.asset_class == "fx" else _bars
        bars = read(catalog, symbol, open_ns, close_ns)
        if not bars:
            notes.append(f"No {symbol} bars in the catalog for {session}.")

    sig = frames.signals
    if len(sig):
        sig = sig[(sig["ts"] >= open_ns) & (sig["ts"] <= close_ns)]
        sig = sig.drop_duplicates(["ts", "name"], keep="last")
    ts = sorted({t for t, _ in bars} | set(sig["ts"].astype("int64")))
    index = {t: i for i, t in enumerate(ts)}

    price: list[float | None] = [None] * len(ts)
    for t, c in bars:
        price[index[t]] = c

    overlays, panels = [], []
    for name in dict.fromkeys(frames.signals["name"]):  # every signal, in first-recorded order
        rows = sig[sig["name"] == name]
        values: list[float | None] = [None] * len(ts)
        for t, v in zip(rows["ts"], rows["value"], strict=True):
            values[index[int(t)]] = _num(v)
        on_price = bool(frames.signals.loc[frames.signals["name"] == name, "on_price"].iloc[0])
        (overlays if on_price else panels).append({"name": name, "values": values})

    fills = []
    f = frames.fills
    if not f.empty:
        f = f[(f["ts"] >= open_ns) & (f["ts"] <= close_ns)]
        for row in f.to_dict("records"):
            fills.append(
                {
                    "t": row["ts"] / NS,
                    "side": row["side"],
                    "shares": int(row["shares"]),
                    "price": row["price"],
                    "value": row["value"],
                    "total_cost": row["total_cost"],
                    "tag": row["tag"],
                }
            )

    traded = _sessions_traded(frames.fills)
    key = session.isoformat()
    earlier = [s for s in traded if s < key]
    later = [s for s in traded if s > key]
    return {
        "session": key,
        "symbol": symbol,
        "open": open_ns / NS,
        "close": close_ns / NS,
        "flatten": cal.flatten_time(session).timestamp(),
        "early_close": cal.is_early_close(session),
        "x": [t / NS for t in ts],
        "price": price,
        "overlays": overlays,
        "panels": panels,
        "fills": fills,
        "prev_traded": earlier[-1] if earlier else None,
        "next_traded": later[0] if later else None,
        "notes": notes,
    }

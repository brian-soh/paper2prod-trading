"""Seeded synthetic 1-minute bars, so everything runs with no API keys and no data cost.

The model (``gbm-ushape-v1``) is deliberately simple and fully determined by its seed:

- Prices follow a geometric random walk, one step per minute, only inside exchange sessions
  (early closes respected), with a random overnight gap between sessions.
- Volatility and volume are U-shaped through the day: high at the open and close, low midday.
- An optional **effect** plants a known edge: the first half hour's return (from the previous
  close) adds ``effect * that return`` to the last half hour, spread evenly over its minutes.
  With ``effect=0`` there is no edge, so a correct validation suite should reject strategies on
  it. With a large effect a last-half-hour momentum strategy should pass. That's how the demo
  shows both outcomes.
- Each minute also gets a top-of-book quote one or two cents wide, for the cost model.

None of this is market data. Catalogs built from it are marked synthetic in their manifest,
and every report built on it will say SYNTHETIC.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
from nautilus_trader.model.data import Bar, QuoteTick
from nautilus_trader.model.objects import Price, Quantity

from paper2prod.calendar import TradingCalendar
from paper2prod.data.catalog import PRICE_PRECISION, bar_type, make_equity, open_catalog
from paper2prod.data.manifest import Entry, GeneratorInfo, Manifest, save_manifest

MODEL = "gbm-ushape-v1"
MINUTES_PER_YEAR = 252 * 390
ANNUAL_VOL = 0.16
ANNUAL_DRIFT = 0.07
OVERNIGHT_VOL = 0.006
EFFECT_WINDOW = 30  # minutes: first and last half hour
NS = 1_000_000_000


@dataclass(frozen=True)
class SynthConfig:
    seed: int = 42
    start: date = date(2018, 5, 1)
    end: date = date(2026, 11, 25)
    effect: Decimal = Decimal("0")
    start_price: Decimal = Decimal("265.00")
    symbol: str = "SPY"
    venue: str = "XNAS"
    quotes: bool = True


@dataclass
class SessionData:
    session: date
    bars: list[Bar]
    quotes: list[QuoteTick]


def _round2(x: np.ndarray) -> np.ndarray:
    return np.round(x, PRICE_PRECISION)


def generate(cfg: SynthConfig, calendar: TradingCalendar) -> Iterator[SessionData]:
    """Yield one session of bars (and quotes) at a time, in order."""
    if cfg.end < cfg.start:
        raise ValueError("end is before start")
    rng = np.random.Generator(np.random.PCG64(cfg.seed))
    bt = bar_type(cfg.symbol, cfg.venue)
    iid = bt.instrument_id
    sigma = ANNUAL_VOL / np.sqrt(MINUTES_PER_YEAR)
    drift = ANNUAL_DRIFT / MINUTES_PER_YEAR
    effect = float(cfg.effect)
    prev_close = float(cfg.start_price)

    for session in calendar.sessions(cfg.start, cfg.end):
        open_, close = calendar.open_close(session)
        n = int((close - open_).total_seconds() // 60)
        x = np.linspace(-1.0, 1.0, n)
        u_shape = 0.6 + 1.6 * x**2
        sig = sigma * u_shape

        gap = rng.normal(0.0, OVERNIGHT_VOL)
        rets = rng.normal(drift, sig)
        if effect and n > 2 * EFFECT_WINDOW:
            first_half_hour = gap + rets[:EFFECT_WINDOW].sum()
            rets[n - EFFECT_WINDOW :] += effect * first_half_hour / EFFECT_WINDOW

        first_open = prev_close * np.exp(gap)
        closes = first_open * np.exp(np.cumsum(rets))
        opens = np.concatenate(([first_open], closes[:-1]))
        wick = np.abs(rng.normal(0.0, sig * 0.5, size=(2, n)))
        o, c = _round2(opens), _round2(closes)
        h = np.maximum(_round2(np.maximum(opens, closes) * np.exp(wick[0])), np.maximum(o, c))
        lo = np.minimum(_round2(np.minimum(opens, closes) * np.exp(-wick[1])), np.minimum(o, c))
        volume = (150_000 * (0.5 + 2.0 * x**2) * rng.lognormal(0.0, 0.3, n)).astype(np.int64)
        spread_ticks = np.where(rng.random(n) < 0.1, 2, 1)
        sizes = rng.integers(100, 2_000, size=(2, n))
        prev_close = float(c[-1])

        start_ns = int(open_.timestamp()) * NS
        bars, quotes = [], []
        for i in range(n):
            ts = start_ns + (i + 1) * 60 * NS  # bars are stamped at their close
            bars.append(
                Bar(
                    bt,
                    Price(o[i], PRICE_PRECISION),
                    Price(h[i], PRICE_PRECISION),
                    Price(lo[i], PRICE_PRECISION),
                    Price(c[i], PRICE_PRECISION),
                    Quantity(int(volume[i]), 0),
                    ts,
                    ts,
                )
            )
            if cfg.quotes:
                bid = c[i]
                ask = round(bid + 0.01 * int(spread_ticks[i]), PRICE_PRECISION)
                quotes.append(
                    QuoteTick(
                        iid,
                        Price(bid, PRICE_PRECISION),
                        Price(ask, PRICE_PRECISION),
                        Quantity(int(sizes[0, i]), 0),
                        Quantity(int(sizes[1, i]), 0),
                        ts,
                        ts,
                    )
                )
        yield SessionData(session, bars, quotes)


def build_catalog(
    cfg: SynthConfig,
    calendar: TradingCalendar,
    catalog_path: Path,
    *,
    progress: Callable[[date, int], None] | None = None,
) -> Manifest:
    """Generate bars into a fresh catalog (any old synthetic catalog there is replaced)."""
    import shutil
    from datetime import UTC, datetime

    catalog_path = Path(catalog_path)
    if catalog_path.exists():
        shutil.rmtree(catalog_path)
    catalog = open_catalog(catalog_path)
    catalog.write_data([make_equity(cfg.symbol, cfg.venue)])

    total_bars = total_quotes = 0
    first = last = None
    batch_bars: list[Bar] = []
    batch_quotes: list[QuoteTick] = []
    year = None

    def flush() -> None:
        if batch_bars:
            catalog.write_data(batch_bars)
        if batch_quotes:
            catalog.write_data(batch_quotes)
        batch_bars.clear()
        batch_quotes.clear()

    for day in generate(cfg, calendar):
        if year is not None and day.session.year != year:
            flush()
        year = day.session.year
        batch_bars.extend(day.bars)
        batch_quotes.extend(day.quotes)
        total_bars += len(day.bars)
        total_quotes += len(day.quotes)
        first = first or day.session
        last = day.session
        if progress:
            progress(day.session, total_bars)
    flush()
    if first is None:
        raise ValueError(f"no sessions between {cfg.start} and {cfg.end}")

    now = datetime.now(UTC).replace(microsecond=0)
    entries = [
        Entry(
            source="synthetic",
            dataset=MODEL,
            schema="ohlcv-1m",
            symbols=[cfg.symbol],
            start=first,
            end=last,
            records=total_bars,
            loaded_at=now,
        )
    ]
    if cfg.quotes:
        entries.append(
            Entry(
                source="synthetic",
                dataset=MODEL,
                schema="bbo-1m",
                symbols=[cfg.symbol],
                start=first,
                end=last,
                records=total_quotes,
                loaded_at=now,
            )
        )
    manifest = Manifest(
        synthetic=True,
        generator=GeneratorInfo(
            model=MODEL, seed=cfg.seed, effect=str(cfg.effect), start_price=str(cfg.start_price)
        ),
        entries=entries,
    )
    return save_manifest(catalog_path, manifest)

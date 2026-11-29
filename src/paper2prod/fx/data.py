"""Forex data: the instrument, quotes, and the 1-minute bars the platform builds from them.

Spot forex has no trades feed and no volume, so everything rests on **quotes** (a bid and an
ask). The catalog holds quote ticks only. The 1-minute BID and ASK bars a strategy sees are
built inside the platform from those quote ticks by NautilusTrader's own aggregator, the same
way in a backtest and in the live node; nothing depends on bars streamed by the broker.

Historical quotes come from 1-minute BID and ASK bars (IBKR's history, or the synthetic
generator): each minute becomes four quote ticks, at its open, its two extremes and its close,
so the bars the platform rebuilds from them have the same open, high, low and close.

``SYNTH`` data is not market data: its catalog is marked synthetic and every report says so.
"""

from __future__ import annotations

import shutil
import time as time_module
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
from nautilus_trader.model.currencies import Currency
from nautilus_trader.model.data import BarType, QuoteTick
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Price, Quantity

from paper2prod.data.catalog import open_catalog
from paper2prod.data.manifest import (
    Entry,
    GeneratorInfo,
    Manifest,
    load_manifest,
    save_manifest,
)
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.pairs import VENUE, Pair

NS = 1_000_000_000
SCHEMA = "quotes-from-1m-bid-ask"
MODEL = "fx-gbm-v1"
QUOTE_SIZE = 5_000_000  # units shown on each side of a historical quote (the source has none)
# Where in the minute its four quotes are stamped (seconds): open, first extreme, second, close.
OFFSETS = (1, 20, 40, 59)


class FxDataError(Exception):
    """Forex data can't be built or read; the message says why."""


def fx_instrument_id(pair: Pair, venue: str = VENUE) -> InstrumentId:
    return InstrumentId(symbol=Symbol(pair.symbol), venue=Venue(venue))


def fx_bar_type(pair: Pair, side: str, venue: str = VENUE) -> BarType:
    """1-minute bars of one side of the quote (BID, ASK or MID), built inside the platform."""
    if side not in ("BID", "ASK", "MID"):
        raise ValueError("side is BID, ASK or MID")
    return BarType.from_str(f"{pair.symbol}.{venue}-1-MINUTE-{side}-INTERNAL")


def make_fx_pair(pair: Pair, *, tick: Decimal, venue: str = VENUE) -> CurrencyPair:
    """The pair as a NautilusTrader instrument. ``tick`` is the venue's smallest price step,
    taken from its contract (IBKR's is half a pip for the majors): it is never guessed here.
    Quantities are whole units of the base currency."""
    precision = pair.price_precision
    if tick <= 0 or tick != tick.quantize(Decimal(1).scaleb(-precision)):
        raise FxDataError(f"a price step of {tick} doesn't fit {pair}'s {precision} decimals")
    return CurrencyPair(
        instrument_id=fx_instrument_id(pair, venue),
        raw_symbol=Symbol(f"{pair.base}.{pair.quote}"),
        base_currency=Currency.from_str(pair.base),
        quote_currency=Currency.from_str(pair.quote),
        price_precision=precision,
        size_precision=0,
        price_increment=Price(tick, precision),
        size_increment=Quantity.from_int(1),
        lot_size=None,
        max_quantity=None,
        min_quantity=Quantity.from_int(1),
        max_notional=None,
        min_notional=None,
        max_price=None,
        min_price=None,
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal(0),
        taker_fee=Decimal(0),
        ts_event=0,
        ts_init=0,
    )


# --- quotes from 1-minute bid and ask bars ------------------------------------------------------


@dataclass(frozen=True)
class MinuteQuote:
    """One minute of one pair: when it starts (UTC seconds) and the bid and ask bars' OHLC."""

    start: int
    bid: tuple[Decimal, Decimal, Decimal, Decimal]
    ask: tuple[Decimal, Decimal, Decimal, Decimal]


def quotes_from_minutes(
    pair: Pair, minutes: list[MinuteQuote], venue: str = VENUE
) -> list[QuoteTick]:
    """Four quote ticks per minute: open, the two extremes, close. A minute that closed up is
    taken to have made its low first, one that closed down its high first. Minutes whose bid
    is above their ask at any of the four points are dropped as bad data."""
    iid = fx_instrument_id(pair, venue)
    precision = pair.price_precision
    size = Quantity.from_int(QUOTE_SIZE)
    out: list[QuoteTick] = []
    for m in minutes:
        bo, bh, bl, bc = m.bid
        ao, ah, al, ac = m.ask
        up = (bc + ac) >= (bo + ao)
        points = [(bo, ao), (bl, al) if up else (bh, ah), (bh, ah) if up else (bl, al), (bc, ac)]
        if any(b <= 0 or a < b for b, a in points):
            continue
        for offset, (bid, ask) in zip(OFFSETS, points, strict=True):
            ts = (m.start + offset) * NS
            out.append(
                QuoteTick(iid, Price(bid, precision), Price(ask, precision), size, size, ts, ts)
            )
    return out


def read_fx_quotes(
    catalog_path: Path, pair: Pair, start: datetime, end: datetime, venue: str = VENUE
) -> list[QuoteTick]:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    catalog = ParquetDataCatalog(str(catalog_path))
    return catalog.quote_ticks(
        instrument_ids=[str(fx_instrument_id(pair, venue))], start=start, end=end
    )


def read_fx_instrument(catalog_path: Path, pair: Pair) -> CurrencyPair:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    if not Path(catalog_path).exists():
        raise FxDataError(f"there is no forex catalog at {catalog_path}")
    found = [
        i
        for i in ParquetDataCatalog(str(catalog_path)).instruments()
        if i.id.symbol.value == pair.symbol
    ]
    if not found:
        raise FxDataError(f"{pair} is not in {catalog_path}")
    return found[0]


# --- synthetic forex ------------------------------------------------------------------------------

ANNUAL_VOL = 0.08
MINUTES_PER_YEAR = 252 * 1425


@dataclass(frozen=True)
class FxSynthConfig:
    """A seeded random walk for one pair, inside the forex days of your calendar.

    ``effect`` plants a known edge for the demo and the tests: the pair's return over the
    ``lead`` minutes starting ``anchor`` minutes after each day's open continues, scaled by
    ``effect``, over the ``follow`` minutes after that. With ``effect=0`` there is no edge.
    """

    pair: Pair
    seed: int = 42
    start: date = date(2024, 1, 1)
    end: date = date(2024, 12, 31)
    start_price: Decimal = Decimal("1.10000")
    tick: Decimal = Decimal("0.00005")
    spread_ticks: int = 2
    effect: Decimal = Decimal("0")
    anchor: int = 480
    lead: int = 60
    follow: int = 180


def generate_fx(
    cfg: FxSynthConfig, calendar: FxCalendar
) -> Iterator[tuple[date, list[MinuteQuote]]]:
    """Yield one forex day of minutes at a time, in order."""
    if cfg.end < cfg.start:
        raise ValueError("end is before start")
    rng = np.random.Generator(np.random.PCG64(cfg.seed))
    sigma = ANNUAL_VOL / np.sqrt(MINUTES_PER_YEAR)
    tick = float(cfg.tick)
    effect = float(cfg.effect)
    price = float(cfg.start_price)
    q = Decimal(1).scaleb(-cfg.pair.price_precision)

    def snap(x: np.ndarray) -> np.ndarray:
        return np.round(x / tick) * tick

    for session in calendar.sessions(cfg.start, cfg.end):
        open_, close = calendar.open_close(session)
        n = int((close - open_).total_seconds() // 60)
        rets = rng.normal(0.0, sigma, n)
        a, b, c = cfg.anchor, cfg.anchor + cfg.lead, cfg.anchor + cfg.lead + cfg.follow
        if effect and c <= n:
            rets[b:c] += effect * rets[a:b].sum() / cfg.follow
        closes = price * np.exp(np.cumsum(rets))
        opens = np.concatenate(([price], closes[:-1]))
        wick = np.abs(rng.normal(0.0, sigma * 0.5, size=(2, n)))
        highs = np.maximum(opens, closes) * np.exp(wick[0])
        lows = np.minimum(opens, closes) * np.exp(-wick[1])
        # Wider at the day's open and into its close, as a real spread is.
        edge = np.minimum(np.arange(n), np.arange(n)[::-1])
        spread = tick * (cfg.spread_ticks + np.where(edge < 30, 4, 0))
        mids = [snap(x) for x in (opens, highs, lows, closes)]
        price = float(closes[-1])
        start = int(open_.timestamp())
        minutes = []
        for i in range(n):
            half = spread[i] / 2
            bid = tuple(Decimal(str(round(m[i] - half, 6))).quantize(q) for m in mids)
            ask = tuple(Decimal(str(round(m[i] + half, 6))).quantize(q) for m in mids)
            # The bars' own order: open, high, low, close.
            minutes.append(MinuteQuote(start + i * 60, bid, ask))
        yield session, minutes


def build_fx_catalog(
    configs: list[FxSynthConfig],
    calendar: FxCalendar,
    catalog_path: Path,
    *,
    progress: Callable[[str, date], None] | None = None,
) -> Manifest:
    """Generate quotes for each pair into a fresh synthetic catalog (an old one is replaced)."""
    catalog_path = Path(catalog_path)
    if catalog_path.exists():
        shutil.rmtree(catalog_path)
    catalog = open_catalog(catalog_path)
    entries = []
    now = datetime.now(UTC).replace(microsecond=0)
    for cfg in configs:
        catalog.write_data([make_fx_pair(cfg.pair, tick=cfg.tick)])
        first = last = None
        batch: list[QuoteTick] = []
        total = 0
        for session, minutes in generate_fx(cfg, calendar):
            batch.extend(quotes_from_minutes(cfg.pair, minutes))
            first, last = first or session, session
            if progress:
                progress(cfg.pair.symbol, session)
            if len(batch) > 400_000:
                catalog.write_data(batch)
                total += len(batch)
                batch = []
        if batch:
            catalog.write_data(batch)
            total += len(batch)
        if first is None:
            raise FxDataError(f"no forex days between {cfg.start} and {cfg.end}")
        entries.append(
            Entry(
                source="synthetic",
                dataset=MODEL,
                schema=SCHEMA,
                symbols=[cfg.pair.symbol],
                start=first,
                end=last,
                records=total,
                loaded_at=now,
            )
        )
    head = configs[0]
    generator = GeneratorInfo(
        model=MODEL, seed=head.seed, effect=str(head.effect), start_price=str(head.start_price)
    )
    return save_manifest(
        catalog_path, Manifest(synthetic=True, generator=generator, entries=entries)
    )


# --- IBKR history ---------------------------------------------------------------------------------

# IBKR allows about 60 historical requests in 10 minutes; a forex day needs two (BID and ASK).
REQUESTS_PER_DAY = 2
SECONDS_PER_REQUEST = 10.5


@dataclass(frozen=True)
class FetchPlan:
    pair: str
    days: list[date]
    requests: int
    seconds: float

    def describe(self) -> str:
        minutes = self.seconds / 60
        return (
            f"{self.pair}: {len(self.days)} forex days, {self.requests} requests to IBKR, "
            f"about {minutes:.0f} minutes at IBKR's request limit. IBKR charges nothing for it."
        )


def plan_fetch(pair: Pair, start: date, end: date, calendar: FxCalendar) -> FetchPlan:
    days = calendar.sessions(start, end)
    requests = len(days) * REQUESTS_PER_DAY
    return FetchPlan(pair.symbol, days, requests, requests * SECONDS_PER_REQUEST)


def _ohlc(bar: dict[str, Any], precision: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    q = Decimal(1).scaleb(-precision)
    return tuple(Decimal(str(bar[k])).quantize(q) for k in ("open", "high", "low", "close"))


def minutes_from_ibkr(
    pair: Pair, bid_bars: list[dict[str, Any]], ask_bars: list[dict[str, Any]]
) -> list[MinuteQuote]:
    """Pair IBKR's BID and ASK 1-minute bars by their timestamp (epoch seconds)."""
    asks = {int(b["time"]): b for b in ask_bars}
    out = []
    for bar in bid_bars:
        start = int(bar["time"])
        if start in asks:
            precision = pair.price_precision
            out.append(MinuteQuote(start, _ohlc(bar, precision), _ohlc(asks[start], precision)))
    return out


def fetch_fx_history(
    session,
    pair: Pair,
    plan: FetchPlan,
    calendar: FxCalendar,
    catalog_path: Path,
    *,
    sleep: Callable[[float], None] = time_module.sleep,
    progress: Callable[[date, int], None] | None = None,
) -> Manifest:
    """Download each planned forex day's BID and ASK bars and add their quotes to the real
    forex catalog. Read-only at IBKR: history requests only."""
    catalog_path = Path(catalog_path)
    existing = load_manifest(catalog_path)
    if existing is not None and existing.synthetic:
        raise FxDataError(f"{catalog_path} is a synthetic catalog: real data never goes in it")
    contract = session.fx_contract(pair.base, pair.quote)
    tick = Decimal(str(contract["min_tick"]))
    catalog = open_catalog(catalog_path)
    catalog.write_data([make_fx_pair(pair, tick=tick)])
    total = 0
    done: list[date] = []
    for day in plan.days:
        _open, close = calendar.open_close(day)
        bars = {}
        for what in ("BID", "ASK"):
            bars[what] = session.fx_bars(
                pair.base, pair.quote, what=what, end=close + timedelta(seconds=1), duration="1 D"
            )
            sleep(SECONDS_PER_REQUEST)
        opened = int(_open.timestamp())
        closed = int(close.timestamp())
        minutes = [
            m
            for m in minutes_from_ibkr(pair, bars["BID"], bars["ASK"])
            if opened <= m.start < closed
        ]
        quotes = quotes_from_minutes(pair, minutes)
        if quotes:
            catalog.write_data(quotes)
            done.append(day)
            total += len(quotes)
        if progress:
            progress(day, len(quotes))
    if not done:
        raise FxDataError(f"IBKR returned no {pair} bars for those days")
    entry = Entry(
        source="ibkr",
        dataset="IDEALPRO",
        schema=SCHEMA,
        symbols=[pair.symbol],
        start=done[0],
        end=done[-1],
        records=total,
        loaded_at=datetime.now(UTC).replace(microsecond=0),
    )
    manifest = existing or Manifest(synthetic=False)
    return save_manifest(
        catalog_path, manifest.model_copy(update={"entries": [*manifest.entries, entry]})
    )

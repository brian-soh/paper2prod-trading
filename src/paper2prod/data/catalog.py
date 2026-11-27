"""Thin helpers over NautilusTrader's Parquet catalog."""

from __future__ import annotations

from pathlib import Path

from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import Equity
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

PRICE_PRECISION = 2


def instrument_id(symbol: str, venue: str) -> InstrumentId:
    return InstrumentId(symbol=Symbol(symbol), venue=Venue(venue))


def bar_type(symbol: str, venue: str) -> BarType:
    """1-minute bars built from trades, as Databento's ohlcv-1m loads into Nautilus."""
    return BarType.from_str(f"{symbol}.{venue}-1-MINUTE-LAST-EXTERNAL")


def make_equity(symbol: str, venue: str) -> Equity:
    """A US equity priced in cents. Lot size 1, so single-share orders are possible."""
    return Equity(
        instrument_id=instrument_id(symbol, venue),
        raw_symbol=Symbol(symbol),
        currency=USD,
        price_precision=PRICE_PRECISION,
        price_increment=Price.from_str("0.01"),
        lot_size=Quantity.from_int(1),
        ts_event=0,
        ts_init=0,
    )


def open_catalog(path: Path) -> ParquetDataCatalog:
    Path(path).mkdir(parents=True, exist_ok=True)
    return ParquetDataCatalog(str(path))


def read_bars(path: Path, symbol: str, venue: str) -> list[Bar]:
    catalog = ParquetDataCatalog(str(path))
    return catalog.bars(bar_types=[str(bar_type(symbol, venue))])


def read_quotes(path: Path, symbol: str, venue: str) -> list[QuoteTick]:
    catalog = ParquetDataCatalog(str(path))
    return catalog.quote_ticks(instrument_ids=[str(instrument_id(symbol, venue))])

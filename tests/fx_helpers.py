"""Shared pieces for the forex tests. Every value here is a test value: the user's own forex
week, limits and costs live in their config and ship blank."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from paper2prod.config import ForexSettings, Settings
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.data import FxSynthConfig, build_fx_catalog
from paper2prod.fx.pairs import Pair

EURUSD = Pair.parse("EUR/USD")
USDCAD = Pair.parse("USD/CAD")
# The week IBKR publishes for its forex venue, used as the tests' calendar.
FOREX = {
    "pairs": ["EUR/USD", "USD/CAD"],
    "week_open": "Sun 17:15",
    "week_close": "Fri 17:00",
    "daily_break_start": "17:00",
    "daily_break_end": "17:15",
    "roll_time": "17:00",
    "flatten_lead_minutes": 60,
}
START, END = date(2024, 5, 20), date(2024, 5, 31)
DAY = date(2024, 5, 21)


def forex(**over) -> ForexSettings:
    return ForexSettings.model_validate(FOREX | over)


def fx_calendar(**over) -> FxCalendar:
    return FxCalendar(forex(**over))


def fx_settings(tmp: Path, **over) -> Settings:
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "research": {"db_path": str(tmp / "data" / "p2p.db")},
            "forex": FOREX
            | {
                "catalog_path": str(tmp / "fx-real"),
                "synthetic_catalog_path": str(tmp / "fx-synthetic"),
            }
            | over.pop("forex", {}),
        }
        | over
    )


def synth(pair: Pair = EURUSD, **over) -> FxSynthConfig:
    defaults = {"start": START, "end": END, "seed": 7}
    if pair == USDCAD:
        defaults |= {"start_price": Decimal("1.36000"), "seed": 8}
    return FxSynthConfig(pair, **(defaults | over))


def build(path: Path, *configs: FxSynthConfig, **over) -> Path:
    build_fx_catalog(list(configs) or [synth(**over)], fx_calendar(), path)
    return path

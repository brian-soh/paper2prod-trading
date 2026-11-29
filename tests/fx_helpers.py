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
    "starting_cash": "100000",  # in the base currency
    "margin_rate": "0.05",
}
# Test costs: not anyone's real schedule.
COSTS = """schedule: fixed
forex:
  currency: USD
  commission_rate: "0.00003"
  min_per_order: "2.50"
  odd_lot_below: "30000"
  odd_lot_penalty_bps: "1.5"
"""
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
            "research": {
                "db_path": str(tmp / "data" / "p2p.db"),
                "strategies_path": str(tmp / "strategies"),
            },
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


def costs_file(tmp: Path, text: str = COSTS) -> Path:
    path = tmp / "costs.yaml"
    path.write_text(text)
    return path


SCRIPT_YAML = """id: {id}
asset_class: fx
entry: strategy:Scripted
config: strategy:ScriptedConfig
symbol: {symbol}
window: {{start: "{start}", end: "{end}"}}
params:
  plan: []
"""

SCRIPT_PY = '''"""A test strategy that follows its plan: [minutes after the open, action, units]."""
from decimal import Decimal

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Price, Quantity

from paper2prod.fx.strategy import Paper2ProdFxConfig, Paper2ProdFxStrategy


class ScriptedConfig(Paper2ProdFxConfig, frozen=True):
    plan: list = []
    every_day: bool = True
    on_cancel: list = []  # an action to take each time one of its orders is cancelled


class Scripted(Paper2ProdFxStrategy):
    def on_session_open(self, session):
        self.done = set()
        self.first = getattr(self, "first", session)

    def on_order_canceled(self, event):
        if self.config.on_cancel:
            action, units, *rest = self.config.on_cancel
            limit = Decimal(str(rest[0])) if rest else None
            getattr(self, action)(int(units), limit=limit)

    # Ways around the base class's guards, for the tests of what stops them further down.
    def raw_buy(self, units, limit=None):
        self._raw(OrderSide.BUY, units, limit)

    def raw_sell(self, units, limit=None):
        self._raw(OrderSide.SELL, units, limit)

    def _raw(self, side, units, limit):
        qty = Quantity.from_int(units)
        if limit is None:
            order = self.order_factory.market(self.instrument_id, side, qty)
        else:
            px = Price(limit, self.instrument.price_precision)
            order = self.order_factory.limit(self.instrument_id, side, qty, px)
        self.raw_orders = [*getattr(self, "raw_orders", []), order]
        self.submit_order(order)

    def raw_bracket(self, units, limit=None):
        bracket = self.order_factory.bracket(
            self.instrument_id,
            OrderSide.BUY,
            Quantity.from_int(units),
            sl_trigger_price=Price(Decimal("0.5"), self.instrument.price_precision),
            tp_price=Price(Decimal("2.0"), self.instrument.price_precision),
        )
        self.submit_order_list(bracket)

    def raw_grow(self, units, limit=None):
        """Modify the newest raw order to ``units``."""
        self.modify_order(self.raw_orders[-1], Quantity.from_int(units))

    def on_minute(self, bid, ask):
        if not self.config.every_day and self.session != self.first:
            return
        minute = int((bid.ts_event / 1e9 - self.session_open.timestamp()) // 60)
        for i, step in enumerate(self.config.plan):
            at, action, *rest = step
            if i in self.done or minute < at:
                continue
            self.done.add(i)
            if action == "flatten":
                self.flatten()
            else:
                limit = Decimal(str(rest[1])) if len(rest) > 1 else None
                getattr(self, action)(int(rest[0]), limit=limit)
'''


def scripted(
    tmp: Path, *, id: str = "fx-script", symbol: str = "EUR/USD", start="02:00", end="06:00"
):
    """Write the scripted test strategy under tmp/strategies and return its id."""
    folder = tmp / "strategies" / id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "strategy.yaml").write_text(
        SCRIPT_YAML.format(id=id, symbol=symbol, start=start, end=end)
    )
    (folder / "strategy.py").write_text(SCRIPT_PY)
    return id

"""Run an ``FxNodeCore`` session inside a backtest engine: the forex node's wiring without a
gateway.

The simulated venue is a margin account with far more money than the book, in every currency:
it would fill any order, of any size, either way. Whatever stops one in these tests is
therefore the forex risk layer and the forex order gate, not the venue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FillModel
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import CAD, EUR, USD
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Money, Quantity

from paper2prod.backtest.strategies import code_hash, discover, load_classes
from paper2prod.config import ForexRisk
from paper2prod.fx import data as fxd
from paper2prod.fx.node import FxNodeCore, fx_dirs
from paper2prod.node.eligibility import Runnable

from . import fx_helpers as fx
from .fx_helpers import EURUSD, USDCAD

SESSION = date(2024, 5, 21)
ACCOUNT = "DU1234567"
# Test values only: the user sets their own in config/risk.yaml. All in the base currency.
LIMITS = {
    "sizing_capital": "100000",
    "max_daily_loss": "1500",
    "max_leverage": "3",
    "max_pair_notional": "250000",
    "max_currency_exposure": "250000",
    "max_orders_per_minute": 10,
    "price_band_pct": "0.02",
    "max_quote_age_seconds": 120,
}


def risk_config(*strategies: str, notional: str = "150000", **over) -> ForexRisk:
    return ForexRisk.model_validate(
        LIMITS | {"strategies": {s: {"max_notional": notional} for s in strategies}} | over
    )


def runnable(tmp: Path, sid: str = "fx-script", *, band=-0.5, params=None, **kw) -> Runnable:
    fx.scripted(tmp, id=sid, **kw)
    found, problems = discover([tmp / "strategies"])
    assert sid in found, problems
    promotion = {"id": f"prom-test-{sid}", "setup": {"auto_pause_drawdown": band}}
    return Runnable(sid, found[sid], promotion, params or {}, code_hash(found[sid].folder))


def as_ibkr_defines_it(instrument: CurrencyPair) -> CurrencyPair:
    """The pair as NautilusTrader reads it from IBKR's contract: sizes in steps of 0.01."""
    values = CurrencyPair.to_dict(instrument)
    return CurrencyPair.from_dict(
        values | {"size_precision": 2, "size_increment": "0.01", "min_quantity": None}
    )


def _sized(quote: QuoteTick, precision: int) -> QuoteTick:
    return QuoteTick(
        quote.instrument_id,
        quote.bid_price,
        quote.ask_price,
        Quantity(quote.bid_size, precision),
        Quantity(quote.ask_size, precision),
        quote.ts_event,
        quote.ts_init,
    )


class _Ticker(Actor):
    def __init__(self, tick, at) -> None:
        super().__init__()
        self._tick = tick
        self._at = at

    def on_start(self) -> None:
        self.clock.set_timer("p2p-tick", timedelta(minutes=1), callback=lambda _e: self._tick())
        for i, (when, fn) in enumerate(self._at):
            self.clock.set_time_alert(f"p2p-at-{i}", when, callback=lambda _e, fn=fn: fn())


@dataclass
class Session:
    core: FxNodeCore
    engine: BacktestEngine

    def orders(self):
        return self.engine.cache.orders()

    def position(self, pair=EURUSD) -> int:
        return int(self.engine.portfolio.net_position(fxd.fx_instrument_id(pair)))

    def fills(self) -> list[tuple[str, int]]:
        out = []
        for ctx in self.core.contexts.values():
            out += [(f["side"], f["shares"]) for f in ctx.fills]
        return out


def start(
    tmp: Path,
    runnables: list[Runnable],
    risk: ForexRisk,
    *,
    mode: str = "shadow",
    session: date = SESSION,
    data: str = "real-time",
    at: list | None = None,
    quotes: bool = True,
    ibkr_sizes: bool = False,
) -> Session:
    """Build the engine and the core, wired as the live forex node wires them. Not yet run.

    ``at`` is a list of (minutes after the forex day's open, function taking the core)."""
    cal = fx.fx_calendar()
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR", bypass_logging=True))
    )
    engine.add_venue(
        Venue("IDEALPRO"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10**9, c) for c in (CAD, USD, EUR)],  # it would allow anything
        fill_model=FillModel(prob_fill_on_limit=0.0, prob_slippage=0.0, random_seed=0),
    )
    for pair, cfg in (
        (EURUSD, fx.synth(start=session, end=session)),
        (USDCAD, fx.synth(USDCAD, start=session, end=session)),
    ):
        instrument = fxd.make_fx_pair(pair, tick=Decimal("0.00005"))
        if ibkr_sizes:
            instrument = as_ibkr_defines_it(instrument)
        engine.add_instrument(instrument)
        if quotes or pair == EURUSD:
            _day, minutes = next(fxd.generate_fx(cfg, cal))
            ticks = fxd.quotes_from_minutes(pair, minutes)
            engine.add_data([_sized(t, instrument.size_precision) for t in ticks])
    clock = engine.kernel.clock
    open_, _close = cal.open_close(session)
    before_open = open_ - timedelta(minutes=1)

    def now():
        return max(clock.utc_now(), before_open)

    core = FxNodeCore(
        dirs=fx_dirs(tmp / "data"),
        risk_config=risk,
        calendar=cal,
        session=session,
        mode=mode,
        data=data,
        account=ACCOUNT,
        runnables=runnables,
        classes={r.id: load_classes(r.found) for r in runnables},
        base_currency="CAD",
        margin_rate=Decimal("0.05"),
        rate_pairs=[EURUSD, USDCAD],
        estimate_fees=lambda pair: lambda units, price, half: Decimal(0),
        contracts={"EUR/USD": 12087792, "USD/CAD": 15016062},
        now=now,
    )
    core.wire(
        engine.kernel.msgbus, engine.kernel.exec_engine, engine.cache, engine.portfolio, clock
    )
    for strategy in core.strategies.values():
        engine.add_strategy(strategy)
    timed = [(open_ + timedelta(minutes=m), lambda fn=fn: fn(core)) for m, fn in (at or [])]
    engine.add_actor(_Ticker(core.tick, timed))
    return Session(core, engine)


def run(s: Session, *, until_minutes_after_open: int | None = None) -> Session:
    open_, close = s.core.calendar.open_close(s.core.session)
    end = (
        open_ + timedelta(minutes=until_minutes_after_open)
        if until_minutes_after_open is not None
        else close + timedelta(minutes=1)
    )
    s.engine.run(start=open_ - timedelta(minutes=1), end=end)
    return s

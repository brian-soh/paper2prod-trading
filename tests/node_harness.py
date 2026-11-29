"""Run a ``NodeCore`` session inside a backtest engine: the node's wiring without a gateway.

The simulated venue is a **margin** account with far more cash than the ledger, like an IBKR
paper account: it would happily fill an oversized buy or a short sale. Whatever stops one in
these tests is therefore the risk layer and the order gate, not the venue.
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
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money

from paper2prod.backtest.runner import load_market_data
from paper2prod.backtest.strategies import code_hash, discover, load_classes
from paper2prod.calendar import TradingCalendar
from paper2prod.config import RiskConfig
from paper2prod.node.core import NodeCore
from paper2prod.node.eligibility import Runnable
from paper2prod.node.state import NodeDirs

HERE = Path(__file__).parent
SESSION = date(2024, 5, 21)
ACCOUNT = "DU1234567"
# Test values only: the user sets their own in config/risk.yaml.
LIMITS = {
    "max_daily_loss": "500",
    "max_open_positions": 3,
    "max_position_share": "0.5",
    "max_orders_per_minute": 10,
    "price_band_pct": "0.02",
    "max_quote_age_seconds": 120,
}


def risk_config(shares: dict[str, str], capital: str = "10000") -> RiskConfig:
    return RiskConfig.model_validate(
        {
            "account": {"sizing_capital": capital},
            "limits": LIMITS,
            "strategies": {sid: {"cash_share": s} for sid, s in shares.items()},
        }
    )


def runnable(sid: str, *, band: float | None = -0.5, params: dict | None = None) -> Runnable:
    found, problems = discover([HERE / "strategies_node", HERE / "strategies"])
    assert sid in found, problems
    promotion = {"id": f"prom-test-{sid}", "setup": {"auto_pause_drawdown": band}}
    return Runnable(sid, found[sid], promotion, params or {}, code_hash(found[sid].folder))


class _Ticker(Actor):
    """Calls ``core.tick()`` once a simulated minute, as the live loop does once a second."""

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
    core: NodeCore
    engine: BacktestEngine
    venue: str

    def orders(self):
        return self.engine.cache.orders()

    def filled(self, side: str | None = None) -> int:
        total = 0
        for o in self.orders():
            if side is None or o.side.name == side:
                total += int(o.filled_qty.as_decimal())
        return total

    def position(self) -> int:
        strategy = next(iter(self.core.strategies.values()))
        return int(self.engine.portfolio.net_position(strategy.instrument_id))


def start(
    tmp: Path,
    catalog: Path,
    runnables: list[Runnable],
    risk: RiskConfig,
    *,
    mode: str = "shadow",
    session: date = SESSION,
    data: str = "real-time",
    at: list | None = None,
) -> Session:
    """Build the engine and the core, wired as the live node wires them. Not yet run.

    ``at`` is a list of (minutes after the open, function taking the core) to call mid-session.
    """
    cal = TradingCalendar()
    market = load_market_data(catalog, "SPY", cal, [session])
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR", bypass_logging=True))
    )
    engine.add_venue(
        Venue(market.venue),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,  # like an IBKR paper account: it would allow anything
        base_currency=USD,
        starting_balances=[Money(Decimal("1000000"), USD)],
        fill_model=FillModel(prob_fill_on_limit=0.0, prob_slippage=0.0, random_seed=0),
    )
    engine.add_instrument(market.instrument)
    engine.add_data(market.quotes)
    engine.add_data(market.bars)
    clock = engine.kernel.clock
    before_open = cal.open_close(session)[0] - timedelta(minutes=1)

    def now():
        # The engine's clock sits at 1970 until the run starts; the node is started shortly
        # before the open, so that is the earliest time it ever reports.
        return max(clock.utc_now(), before_open)

    core = NodeCore(
        dirs=NodeDirs.under(tmp / "data"),
        risk_config=risk,
        calendar=cal,
        session=session,
        mode=mode,
        data=data,
        account=ACCOUNT,
        runnables=runnables,
        classes={r.id: load_classes(r.found) for r in runnables},
        venues={"SPY": market.venue},
        estimate_fees=lambda shares, price, is_sell, half_spread: Decimal(0),
        now=now,
    )
    core.wire(
        engine.kernel.msgbus, engine.kernel.exec_engine, engine.cache, engine.portfolio, clock
    )
    for strategy in core.strategies.values():
        engine.add_strategy(strategy)
    open_ = cal.open_close(session)[0]
    timed = [(open_ + timedelta(minutes=m), lambda fn=fn: fn(core)) for m, fn in (at or [])]
    engine.add_actor(_Ticker(core.tick, timed))
    return Session(core, engine, market.venue)


def run(s: Session, *, until_minutes_after_open: int | None = None) -> Session:
    cal = s.core.calendar
    open_, close = cal.open_close(s.core.session)
    end = (
        open_ + timedelta(minutes=until_minutes_after_open)
        if until_minutes_after_open is not None
        else close + timedelta(minutes=1)
    )
    s.engine.run(start=open_ - timedelta(minutes=1), end=end)
    return s

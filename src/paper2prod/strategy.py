"""The base class every Paper2Prod strategy extends.

It wraps NautilusTrader's ``Strategy`` with the cash-account rules, so a strategy can't place
an order the account couldn't place. The guards can only block or flatten, never add:

- **Long only:** a sell can't exceed the shares held (minus sells already working).
- **Settled cash:** a buy can't cost more than settled cash minus cash reserved by working
  buys. Sale proceeds settle T+2 (before 2024-05-28) or T+1 (see ``paper2prod.settlement``).
- **Session hours:** buys only from the open until flatten time, sells until the close. Both
  come from the exchange calendar, early closes included.
- **Today's price:** a market order waits for a quote stamped at or after today's open, so it
  can never fill at the previous session's closing quote.
- **Flat by flatten time:** at flatten time every working order is cancelled and any position
  is sold at market. Each one is counted, because a strategy should flatten itself.

Write a strategy like this (signals in ``on_bar``; orders through ``buy``/``sell``)::

    class MyConfig(Paper2ProdConfig, frozen=True):
        lookback: int = 30

    class MyStrategy(Paper2ProdStrategy):
        def on_bar(self, bar):
            if self.position == 0 and <signal>:
                self.buy(self.affordable_shares())

Override ``on_ready`` instead of ``on_start``, and ``on_session_open`` for per-day setup. If you
override ``on_start``, call ``super().on_start()`` first.

``record(name, value)`` logs a signal's value at the current time, for the run's chart (and,
later, for comparing paper signals with the backtest's). It only writes to the log: it can't
place, change or block an order.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pandas as pd
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from paper2prod.calendar import TradingCalendar
from paper2prod.settlement import SettledCash

ZERO = Decimal(0)
NS = 1_000_000_000
# Partial fills are charged cent-rounded pieces, so a buy can cost a cent or two more than the
# whole-order estimate. Keeping this much back means the cash balance never dips below zero.
ROUNDING_MARGIN = Decimal("0.02")
SIGNAL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,39}")


class StrategyError(Exception):
    """A strategy was set up or used wrongly."""


@dataclass
class TradingContext:
    """What the guards need, supplied by the backtest runner (and later the trading node)."""

    calendar: TradingCalendar
    sessions: list[date]
    ledger: SettledCash
    # (shares, price, is_sell, half_spread) -> commission, fees and spread charge
    estimate_fees: Callable[[int, Decimal, bool, Decimal], Decimal]
    slippage_ticks: int = 0
    # Research-only: the paper's own version, shorts allowed, for the Replication test.
    # Never tradable; the runner gives it a margin account and a ledger with no settlement.
    replication_mode: bool = False
    # The account-wide risk layer (paper and live trading, and backtests with --with-risk).
    # It can only block or shrink entries; see paper2prod.risk.
    risk: Any = None
    strategy_id: str = ""
    fill_costs: dict | None = None  # client order id -> FillCost of its latest fill
    blocked: Counter = field(default_factory=Counter)
    fills: list[dict] = field(default_factory=list)
    daily: list[dict] = field(default_factory=list)
    # record(): (ts_ns, name, value) rows, and per name whether it's drawn on the price chart
    signals: list[tuple[int, str, float]] = field(default_factory=list)
    signal_on_price: dict[str, bool] = field(default_factory=dict)
    forced_flattens: int = 0
    risk_shrinks: int = 0
    not_flat_sessions: list[date] = field(default_factory=list)


class Paper2ProdConfig(StrategyConfig, frozen=True):
    symbol: str = "SPY"
    venue: str = "XNAS"  # set by the runner to the catalog's venue


def _ts(dt: datetime) -> pd.Timestamp:
    return pd.Timestamp(dt)


class Paper2ProdStrategy(Strategy):
    def __init__(self, config: Paper2ProdConfig) -> None:
        super().__init__(config)
        self.p2p: TradingContext | None = None
        self.session: date | None = None
        self.instrument_id = InstrumentId.from_str(f"{config.symbol}.{config.venue}")
        self._reserved: dict[str, Decimal] = {}  # working buys: cash set aside
        self._selling: dict[str, int] = {}  # working sells: shares not yet filled
        self._tags: dict[str, str] = {}
        self._flatten_tag: str | None = None  # a flatten waiting for working sells to end
        self._last_price: Decimal | None = None
        self._bar_at: int | None = None  # ts of the newest bar (ns), for runs with bars only
        self._windows: dict[date, tuple[datetime, datetime, datetime]] = {}

    def attach(self, context: TradingContext) -> None:
        self.p2p = context

    # --- hooks for strategies ------------------------------------------------------------

    def on_ready(self) -> None:
        """Called once after setup. Subscribe to anything extra here."""

    def on_session_open(self, session: date) -> None:
        """Called at each session's open."""

    # --- lifecycle -----------------------------------------------------------------------

    def on_start(self) -> None:
        from paper2prod.data.catalog import bar_type

        if self.p2p is None:
            raise StrategyError("attach(TradingContext) before the strategy starts")
        cfg = self.config
        self.instrument = self.cache.instrument(self.instrument_id)
        if self.instrument is None:
            raise StrategyError(f"instrument {self.instrument_id} is not loaded")
        self.bar_type = bar_type(cfg.symbol, cfg.venue)
        self.subscribe_bars(self.bar_type)
        self.subscribe_quote_ticks(self.instrument_id)

        cal = self.p2p.calendar
        now = self.clock.utc_now()
        for s in self.p2p.sessions:
            open_, close = cal.open_close(s)
            flat = cal.flatten_time(s)
            if close < now:
                continue
            self._windows[s] = (open_, flat, close)
            self.clock.set_time_alert(f"p2p-open-{s}", _ts(max(open_, now)), self._on_open)
            self.clock.set_time_alert(f"p2p-flat-{s}", _ts(flat), self._on_flatten)
            self.clock.set_time_alert(f"p2p-close-{s}", _ts(close), self._on_close)
        self.on_ready()

    @staticmethod
    def _session_of(event) -> date:
        # Alert names are "p2p-<kind>-<YYYY-MM-DD>".
        return date.fromisoformat(event.name.split("-", 2)[2])

    def _on_open(self, event) -> None:
        session = self._session_of(event)
        self.p2p.ledger.roll(session)
        if self.p2p.risk is not None:
            self.p2p.risk.on_session_open(session)
        self.session = session
        self.on_session_open(session)

    def _on_flatten(self, event) -> None:
        self._platform_flatten()

    def _platform_flatten(self, tag: str = "forced_flatten") -> None:
        """Cancel everything and sell the position at market. The trading node calls this too
        (its flatten backstop and the flatten-all command); it can only reduce the position.

        If a sell is still working, the closing sell waits until that sell is confirmed
        cancelled (or filled): sending it at once could sell the same shares twice, and the
        node's order gate would rightly drop it.
        """
        self.cancel_all_orders(self.instrument_id)
        self._reserved.clear()
        if self.p2p.risk is not None:
            self.p2p.risk.release_all(self.p2p.strategy_id)
        if self._selling:
            self._flatten_tag = tag
            return
        self._sell_out(tag)

    def _sell_out(self, tag: str) -> None:
        self._flatten_tag = None
        qty = self.position
        if qty == 0:
            return
        if tag == "forced_flatten":
            self.p2p.forced_flattens += 1
        self._submit(OrderSide.SELL if qty > 0 else OrderSide.BUY, abs(qty), None, tag=tag)

    def _on_close(self, event) -> None:
        session = self._session_of(event)
        qty = self.position
        if qty != 0:
            self.p2p.not_flat_sessions.append(session)
        ledger = self.p2p.ledger
        price = self._last_price or ZERO
        self.p2p.daily.append(
            {
                "session": session,
                "equity": ledger.total + price * qty,
                "cash": ledger.total,
                "settled": ledger.settled,
                "unsettled": ledger.unsettled,
                "position": qty,
                "close_price": price,
            }
        )
        self.session = None

    def handle_quote_tick(self, tick) -> None:
        self._last_price = (tick.bid_price.as_decimal() + tick.ask_price.as_decimal()) / 2
        if self.p2p is not None and self.p2p.risk is not None:
            self.p2p.risk.mark(
                self.config.symbol, self._last_price, self.clock.utc_now(), quote=True
            )
        super().handle_quote_tick(tick)

    def handle_bar(self, bar) -> None:
        # Track the last price even when only bars are loaded, then pass the bar on.
        self._last_price = bar.close.as_decimal()
        self._bar_at = bar.ts_event
        if self.p2p is not None and self.p2p.risk is not None:
            self.p2p.risk.mark(self.config.symbol, self._last_price)
        super().handle_bar(bar)

    # --- state ---------------------------------------------------------------------------

    @property
    def position(self) -> int:
        return int(self.portfolio.net_position(self.instrument_id))

    def _working_sells(self) -> int:
        # Tracked here rather than read from the cache: a just-submitted order is "in flight"
        # and not yet among the cache's open orders.
        return sum(self._selling.values())

    @property
    def available_cash(self) -> Decimal:
        """Settled cash not yet reserved by working buy orders."""
        return self.p2p.ledger.settled - sum(self._reserved.values(), ZERO)

    def _buy_price(self, limit: Decimal | None) -> Decimal | None:
        if limit is not None:
            return limit
        quote = self.cache.quote_tick(self.instrument_id)
        if quote is not None:
            return quote.ask_price.as_decimal()
        return self._last_price

    def _price_is_fresh(self) -> bool:
        """Whether a quote of the current session has arrived (a bar, in runs with bars only).

        At the open the newest quote can still be the previous session's close. A market order
        priced and filled against it would capture the overnight gap, so market orders wait for
        a quote stamped at or after today's open.
        """
        window = self._window()
        if window is None:
            return False
        open_ns = int(window[0].timestamp()) * NS
        quote = self.cache.quote_tick(self.instrument_id)
        if quote is not None:
            return quote.ts_event >= open_ns
        return self._bar_at is not None and self._bar_at > open_ns

    def _buy_cost(self, shares: int, price: Decimal, limit: Decimal | None = None) -> Decimal:
        """A cautious estimate of what a buy will cost, fees included.

        A limit buy costs at most its limit. A market buy fills at the ask for the shares the
        quote shows there and one tick worse for the rest (as the fill model does), plus any
        slippage ticks of the cost level.
        """
        tick = self.instrument.price_increment.as_decimal()
        quote = self.cache.quote_tick(self.instrument_id)
        half_spread = ZERO
        if limit is not None:
            value = limit * shares
        else:
            px = price + tick * self.p2p.slippage_ticks
            shown = int(quote.ask_size.as_decimal()) if quote is not None else shares
            at_ask = min(shares, shown)
            value = px * at_ask + (px + tick) * (shares - at_ask)
            if quote is not None:
                half_spread = (quote.ask_price.as_decimal() - quote.bid_price.as_decimal()) / 2
        fees = self.p2p.estimate_fees(shares, value / shares, False, half_spread)
        return value + max(ZERO, fees) + ROUNDING_MARGIN

    def affordable_shares(self, limit: Decimal | None = None) -> int:
        """Most shares a buy could take now, within available settled cash."""
        price = self._buy_price(limit)
        if not price or price <= 0:
            return 0
        cash = self.available_cash
        shares = int(cash / price)
        while shares > 0 and self._buy_cost(shares, price, limit) > cash:
            shares -= 1
        return shares

    def _window(self) -> tuple[datetime, datetime, datetime] | None:
        return self._windows.get(self.session) if self.session else None

    @property
    def session_open(self) -> datetime | None:
        """Today's open (UTC), from the exchange calendar; None outside a session."""
        w = self._window()
        return w[0] if w else None

    @property
    def flatten_at(self) -> datetime | None:
        """When the platform flattens today (UTC): the close minus flatten_minutes_before_close."""
        w = self._window()
        return w[1] if w else None

    @property
    def session_close(self) -> datetime | None:
        """Today's close (UTC), early closes included; None outside a session."""
        w = self._window()
        return w[2] if w else None

    # --- signals -------------------------------------------------------------------------

    def record(self, name: str, value, *, on_price: bool = False) -> None:
        """Log a signal's value now, for the run's chart. It never affects orders.

        ``on_price=True`` draws it over the price line (for values in price units, such as a
        VWAP); otherwise it gets its own panel under the price. ``None`` or NaN leaves a gap.
        """
        if not isinstance(name, str) or not SIGNAL_NAME.fullmatch(name):
            raise StrategyError(
                f"signal name {name!r}: start with a letter; letters, digits, _ . - only; "
                "at most 40 characters"
            )
        known = self.p2p.signal_on_price.setdefault(name, on_price)
        if known != on_price:
            raise StrategyError(f"signal {name!r} was first recorded with on_price={known}")
        if value is None:
            v = math.nan
        else:
            try:
                v = float(value)
            except (TypeError, ValueError):
                raise StrategyError(f"signal {name!r}: {value!r} is not a number") from None
            if math.isinf(v):
                raise StrategyError(f"signal {name!r}: value is infinite")
        self.p2p.signals.append((self.clock.timestamp_ns(), name, v))

    # --- orders --------------------------------------------------------------------------

    def _block(self, reason: str) -> bool:
        self.p2p.blocked[reason] += 1
        return False

    def buy(self, shares: int, *, limit: Decimal | None = None) -> bool:
        """Buy at market (or at ``limit``). Returns False when a guard blocks it."""
        if shares <= 0:
            raise StrategyError("buy needs a positive number of shares")
        window = self._window()
        now = self.clock.utc_now()
        if window is None or not (window[0] <= now < window[1]):
            return self._block("buy outside hours")
        price = self._buy_price(limit)
        if price is None or (limit is None and not self._price_is_fresh()):
            return self._block("no price yet")
        risk = self.p2p.risk
        if risk is not None:
            # The account-wide risk layer: block, or shrink to what fits. Never more.
            decision = risk.check_entry(
                self.p2p.strategy_id,
                self.config.symbol,
                shares,
                price=price,
                cost_of=lambda n: self._buy_cost(n, price, limit),
                settled_available=self.available_cash,
                limit=limit,
                at=now,
            )
            if not decision.allowed:
                return self._block(f"risk: {decision.rule}")
            if decision.shares < shares:
                self.p2p.risk_shrinks += 1
                shares = decision.shares
        cost = self._buy_cost(shares, price, limit)
        if cost > self.available_cash:
            if risk is not None:
                risk.withdraw(self.p2p.strategy_id)
            return self._block("settled cash")
        order = self._submit(OrderSide.BUY, shares, limit, tag="strategy", cost=cost)
        self._reserved[order.client_order_id.value] = cost
        return True

    def sell(self, shares: int, *, limit: Decimal | None = None) -> bool:
        """Sell at market (or at ``limit``). Long only: never more than you hold."""
        if shares <= 0:
            raise StrategyError("sell needs a positive number of shares")
        window = self._window()
        now = self.clock.utc_now()
        if window is None or not (window[0] <= now <= window[2]):
            return self._block("sell outside hours")
        if limit is None and not self._price_is_fresh():
            return self._block("no price yet")
        if not self.p2p.replication_mode and shares > self.position - self._working_sells():
            return self._block("long only")
        self._submit(OrderSide.SELL, shares, limit, tag="strategy")
        return True

    @property
    def replication_mode(self) -> bool:
        """True in a research-only run of the paper's own version (shorts allowed)."""
        return bool(self.p2p and self.p2p.replication_mode)

    def flatten(self) -> None:
        """Cancel working orders and close the whole position at market."""
        if self._selling:  # a sell is working: close out once it is confirmed cancelled
            self._platform_flatten(tag="strategy")
            return
        self.cancel_all_orders(self.instrument_id)
        self._reserved.clear()
        if self.p2p.risk is not None:
            self.p2p.risk.release_all(self.p2p.strategy_id)
        qty = self.position
        if qty > 0:
            self.sell(qty)
        elif qty < 0:  # only in replication mode
            self.buy(-qty)

    def _submit(
        self,
        side: OrderSide,
        shares: int,
        limit: Decimal | None,
        *,
        tag: str,
        cost: Decimal | None = None,
    ):
        qty = Quantity.from_int(shares)
        if limit is None:
            order = self.order_factory.market(self.instrument_id, side, qty)
        else:
            px = Price(limit, self.instrument.price_precision)
            order = self.order_factory.limit(
                self.instrument_id, side, qty, px, time_in_force=TimeInForce.DAY
            )
        self._tags[order.client_order_id.value] = tag
        if side == OrderSide.SELL:
            self._selling[order.client_order_id.value] = shares
        if self.p2p.risk is not None:
            if cost is not None:  # an entry: it counts toward the caps while it is working
                self.p2p.risk.on_order(
                    self.clock.utc_now(),
                    key=order.client_order_id.value,
                    strategy=self.p2p.strategy_id,
                    symbol=self.config.symbol,
                    shares=shares,
                    cost=cost,
                )
            else:
                self.p2p.risk.on_order(self.clock.utc_now())
        self.submit_order(order)
        return order

    # --- bookkeeping, before any of the strategy's own event handlers -----------------------

    def handle_event(self, event) -> None:
        if self.p2p is not None:
            if isinstance(event, OrderFilled):
                self._record_fill(event)
            elif isinstance(event, OrderCanceled | OrderRejected | OrderDenied | OrderExpired):
                self._reserved.pop(event.client_order_id.value, None)
                self._selling.pop(event.client_order_id.value, None)
                if self.p2p.risk is not None:
                    self.p2p.risk.release(event.client_order_id.value)
            if self._flatten_tag is not None and not self._selling:
                self._sell_out(self._flatten_tag)  # the sells being cancelled are all over
        super().handle_event(event)

    def _record_fill(self, event: OrderFilled) -> None:
        key = event.client_order_id.value
        shares = int(event.last_qty.as_decimal())
        px = event.last_px.as_decimal()
        commission = event.commission.as_decimal()
        value = px * shares
        ledger = self.p2p.ledger
        session = (
            self.session
            or self.p2p.calendar.to_exchange(
                datetime.fromtimestamp(event.ts_event / NS, tz=self.p2p.calendar.exchange_tz)
            ).date()
        )
        if event.order_side == OrderSide.BUY:
            ledger.on_buy(value + commission)
            order = self.cache.order(event.client_order_id)
            if order is None or order.is_closed:
                self._reserved.pop(key, None)
            elif key in self._reserved:
                self._reserved[key] = max(ZERO, self._reserved[key] - value - commission)
            if self.p2p.risk is not None:  # the filled part moves from working to held
                self.p2p.risk.release(key, cost=self._reserved.get(key))
        else:
            ledger.on_sell(session, value - commission)
            left = self._selling.get(key, 0) - shares
            if left > 0:
                self._selling[key] = left
            else:
                self._selling.pop(key, None)
        cost = (self.p2p.fill_costs or {}).pop(key, None)
        self.p2p.fills.append(
            {
                "ts": event.ts_event,
                "session": session,
                "order_id": key,
                "side": "buy" if event.order_side == OrderSide.BUY else "sell",
                "shares": shares,
                "price": px,
                "value": value,
                "commission": cost.commission if cost else commission,
                "sell_fees": cost.sell_fees if cost else ZERO,
                "spread": cost.spread if cost else ZERO,
                "total_cost": commission,
                "tag": self._tags.get(key, "strategy"),
            }
        )
        if self.p2p.risk is not None:
            self.p2p.risk.on_fill(
                self.p2p.strategy_id,
                self.config.symbol,
                "buy" if event.order_side == OrderSide.BUY else "sell",
                shares,
                px,
                commission,
                self.clock.utc_now(),
            )

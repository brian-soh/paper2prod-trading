"""The base class every Paper2Prod forex strategy extends.

It wraps NautilusTrader's ``Strategy`` with the forex rules, so a strategy can't place an order
the platform wouldn't allow. It sits beside ``paper2prod.strategy.Paper2ProdStrategy`` (the
stock rules) and shares nothing with it: no forex setting can loosen a stock rule. The guards
can only block or flatten, never add:

- **Entries and exits.** An order that makes the position bigger, long or short, is an *entry*.
  One that makes it smaller is an *exit*. An exit can never be larger than the position (minus
  exits already working), so one order can never turn a long into a short. To reverse, close
  first and then enter. An entry is refused while an exit is working.
- **The window.** A strategy trades inside the window its ``strategy.yaml`` declares, on the
  market's clock. Entries are allowed from the window's start until flatten time. Exits are
  allowed until the forex day closes.
- **Flat well before the close.** Flatten time is the window's end, or your
  ``forex.flatten_lead_minutes`` before the day's close, whichever comes first. Then every
  working order is cancelled and any position is closed at market. Each one is counted,
  because a strategy should flatten itself. Nothing is carried through the roll.
- **Margin.** An entry is blocked when the margin the position would need (``forex.margin_rate``
  of its value) is more than the account's equity, both in the account's base currency.
- **Today's price.** A market order waits for a quote from the current forex day.

Signals come from the 1-minute bid and ask bars the platform builds from quotes, the same way
in a backtest and live. Write a strategy like this::

    class MyConfig(Paper2ProdFxConfig, frozen=True):
        lookback: int = 60

    class MyStrategy(Paper2ProdFxStrategy):
        def on_minute(self, bid, ask):
            if self.position == 0 and <signal>:
                self.buy(self.config.units)      # or self.sell(...) to go short

Override ``on_ready`` instead of ``on_start``, and ``on_session_open`` for per-day setup.
``record(name, value)`` logs a signal's value for the run's chart; it can't touch an order.
"""

from __future__ import annotations

import contextlib
import math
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
from nautilus_trader.model.objects import Price
from nautilus_trader.trading.strategy import Strategy

from paper2prod.fx.book import FxBook
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.data import fx_bar_type, fx_instrument_id
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import NoRate, Rates
from paper2prod.strategy import SIGNAL_NAME, StrategyError

ZERO = Decimal(0)
NS = 1_000_000_000


@dataclass
class FxContext:
    """What the guards need, supplied by the backtest runner (and the forex node)."""

    calendar: FxCalendar
    sessions: list[date]
    window: tuple[str, str]  # start and end, HH:MM on the market's clock
    book: FxBook
    rates: Rates
    margin_rate: Decimal
    # (units, price, half_spread) -> what the order would be charged, in the base currency
    estimate_fees: Callable[[int, Decimal, Decimal], Decimal]
    # The forex risk layer (paper trading, and backtests with --with-risk). It can only block
    # or shrink entries; see paper2prod.fx.risk.
    risk: Any = None
    # The forex node's cap on what counts as held (None in backtests): the engine's position,
    # but never more than the node's own book records. See ``FxNodeCore.closable``.
    closable: Callable[[str], int] | None = None
    strategy_id: str = ""
    fill_costs: dict | None = None  # client order id -> FxFillCost of its latest fill
    blocked: Counter = field(default_factory=Counter)
    fills: list[dict] = field(default_factory=list)
    daily: list[dict] = field(default_factory=list)
    signals: list[tuple[int, str, float]] = field(default_factory=list)
    signal_on_price: dict[str, bool] = field(default_factory=dict)
    forced_flattens: int = 0
    risk_shrinks: int = 0
    not_flat_sessions: list[date] = field(default_factory=list)


class Paper2ProdFxConfig(StrategyConfig, frozen=True):
    pair: str = "EUR/USD"
    venue: str = "IDEALPRO"  # set by the runner to the catalog's venue


def session_windows(
    calendar: FxCalendar, sessions: list[date], window: tuple[str, str]
) -> dict[date, tuple[datetime, datetime, datetime, datetime]]:
    """For each forex day: its open, the window's start, flatten time and the day's close.
    Raises ``StrategyError`` when the window doesn't fit inside a forex day."""
    out = {}
    for s in sessions:
        open_, close = calendar.open_close(s)
        try:
            start, end = calendar.at(s, window[0]), calendar.at(s, window[1])
        except ValueError as exc:
            raise StrategyError(f"window {window[0]}-{window[1]}: {exc}") from exc
        if not start < end:
            raise StrategyError(
                f"window {window[0]}-{window[1]} doesn't fit in one forex day: on {s} it "
                "would start after it ends"
            )
        flat = min(end, calendar.flatten_time(s))
        if not start < flat:
            raise StrategyError(
                f"window {window[0]}-{window[1]} never opens on {s}: it starts at or after "
                "flatten time (the day's close less forex.flatten_lead_minutes)"
            )
        out[s] = (open_, start, flat, close)
    return out


class Paper2ProdFxStrategy(Strategy):
    def __init__(self, config: Paper2ProdFxConfig) -> None:
        super().__init__(config)
        self.p2p: FxContext | None = None
        self.session: date | None = None
        self.pair = Pair.parse(config.pair)
        self.instrument_id = fx_instrument_id(self.pair, config.venue)
        self.bid_bars = fx_bar_type(self.pair, "BID", config.venue)
        self.ask_bars = fx_bar_type(self.pair, "ASK", config.venue)
        # Working orders: client order id -> [is_buy, units left, is_entry]
        self._working: dict[str, list] = {}
        self._tags: dict[str, str] = {}
        self._flatten_tag: str | None = None  # a flatten waiting for working orders to end
        self._half: dict[str, Any] = {}  # the newest bid or ask bar, waiting for its other side
        self._windows: dict[date, tuple[datetime, datetime, datetime, datetime]] = {}
        # The rate that turns this forex day's fills into the base currency, fixed at the
        # day's first fill (see ``_record_fill``).
        self.session_rate: Decimal | None = None

    def attach(self, context: FxContext) -> None:
        self.p2p = context

    # --- hooks for strategies ---------------------------------------------------------------------

    def on_ready(self) -> None:
        """Called once after setup. Subscribe to anything extra here."""

    def on_session_open(self, session: date) -> None:
        """Called at each forex day's open."""

    def on_minute(self, bid, ask) -> None:
        """Called once a minute inside the forex day with that minute's bid bar and ask bar."""

    # --- lifecycle --------------------------------------------------------------------------------

    def on_start(self) -> None:
        if self.p2p is None:
            raise StrategyError("attach(FxContext) before the strategy starts")
        self.instrument = self.cache.instrument(self.instrument_id)
        if self.instrument is None:
            raise StrategyError(f"instrument {self.instrument_id} is not loaded")
        self.subscribe_quote_ticks(self.instrument_id)
        for other in self.p2p.rates.pairs:  # the pairs results are converted with
            other_id = fx_instrument_id(other, self.config.venue)
            if other != self.pair and self.cache.instrument(other_id) is not None:
                self.subscribe_quote_ticks(other_id)
        self.subscribe_bars(self.bid_bars)
        self.subscribe_bars(self.ask_bars)

        now = self.clock.utc_now()
        windows = session_windows(self.p2p.calendar, self.p2p.sessions, self.p2p.window)
        for s, (open_, start, flat, close) in windows.items():
            if close < now:
                continue
            self._windows[s] = (open_, start, flat, close)
            self.clock.set_time_alert(f"p2pfx-open-{s}", pd.Timestamp(max(open_, now)), self._open)
            self.clock.set_time_alert(f"p2pfx-flat-{s}", pd.Timestamp(flat), self._on_flatten)
            self.clock.set_time_alert(f"p2pfx-close-{s}", pd.Timestamp(close), self._on_close)
        self.on_ready()

    @staticmethod
    def _session_of(event) -> date:
        return date.fromisoformat(event.name.split("-", 2)[2])

    def _open(self, event) -> None:
        session = self._session_of(event)
        if self.p2p.risk is not None:
            self.p2p.risk.on_session_open(session)
        self.session = session
        self.session_rate = None
        self._half.clear()
        self.on_session_open(session)

    def _on_flatten(self, event) -> None:
        self._platform_flatten()

    def _platform_flatten(self, tag: str = "forced_flatten") -> None:
        """Cancel everything and close the position at market. The forex node calls this too
        (its flatten backstop and the flatten-all command); it can only reduce the position.

        While any order is still working, the closing order waits until each is confirmed
        cancelled or filled: sending it at once could close more than is held once a working
        exit also fills, and that would open a position the other way.
        """
        self.cancel_all_orders(self.instrument_id)
        self._forget_finished()
        if self._working:
            # From here until the close-out, the strategy can place nothing (see ``_order``):
            # a new order would never be cancelled and would hold the close-out back for good.
            # Each working entry leaves the risk layer's count when its own cancel is confirmed.
            self._flatten_tag = tag
            return
        self._close_out(tag)

    def _forget_finished(self) -> None:
        """Drop working orders the engine says are over. An order whose last event never
        reached the strategy must not hold a flatten back."""
        from nautilus_trader.model.identifiers import ClientOrderId

        for key in list(self._working):
            order = self.cache.order(ClientOrderId(key))
            if order is not None and order.is_closed:
                self._working.pop(key, None)
                if self.p2p.risk is not None:
                    self.p2p.risk.release(key)

    def _close_out(self, tag: str) -> None:
        self._flatten_tag = None
        qty = self.position
        if qty == 0:
            return
        if tag == "forced_flatten":
            self.p2p.forced_flattens += 1
        self._submit(qty < 0, abs(qty), None, tag=tag, entry=False)

    def _on_close(self, event) -> None:
        session = self._session_of(event)
        if self._flatten_tag is not None or self.position != 0 or self._working:
            self._platform_flatten()  # the last chance before the day ends: try once more
        qty = self.position
        if qty != 0:
            self.p2p.not_flat_sessions.append(session)
        book = self.p2p.book
        try:
            equity = book.equity(self.p2p.rates)
        except NoRate:  # no quote all day: the balances can't be measured, so say so
            equity = book.balances.get(book.base, ZERO)
        residue = book.residue()
        self.p2p.daily.append(
            {
                "session": session,
                "equity": equity,
                "cash": book.balances.get(book.base, ZERO),
                "position": qty,
                "close_price": self.mid or ZERO,
                "residue": "; ".join(f"{c} {v}" for c, v in residue.items()),
            }
        )
        self.session = None

    def handle_quote_tick(self, tick) -> None:
        risk = self.p2p.risk if self.p2p is not None else None
        if risk is not None:  # the pair's own quotes and those of the pairs that convert it
            risk.mark(tick.instrument_id.symbol.value, self.clock.utc_now())
        super().handle_quote_tick(tick)

    def handle_bar(self, bar) -> None:
        # The platform's bar builder also ticks through the weekend and the daily break, with
        # nothing in the bar. Only bars inside a forex day reach the strategy.
        if self.session is None:
            return
        super().handle_bar(bar)
        side = "bid" if bar.bar_type == self.bid_bars else "ask"
        other = self._half.get("ask" if side == "bid" else "bid")
        self._half[side] = bar
        if other is not None and other.ts_event == bar.ts_event:
            self._half.clear()
            self.on_minute(bar if side == "bid" else other, other if side == "bid" else bar)

    # --- state ------------------------------------------------------------------------------------

    @property
    def position(self) -> int:
        """Units of the base currency held: positive long, negative short. In the node this is
        capped by the node's own book, so a position only the broker reports is never treated
        as this strategy's to close."""
        if self.p2p is not None and self.p2p.closable is not None:
            return int(self.p2p.closable(self.pair.symbol))
        return int(self.portfolio.net_position(self.instrument_id))

    @property
    def quote(self) -> tuple[Decimal, Decimal] | None:
        """The newest bid and ask, or None before the first quote."""
        tick = self.cache.quote_tick(self.instrument_id)
        if tick is None:
            return None
        bid, ask = tick.bid_price.as_decimal(), tick.ask_price.as_decimal()
        return None if bid <= 0 or ask < bid else (bid, ask)  # a crossed quote is no quote

    @property
    def mid(self) -> Decimal | None:
        q = self.quote
        return None if q is None else (q[0] + q[1]) / 2

    @property
    def equity(self) -> Decimal:
        """The account's equity in its base currency, at the platform's latest rates."""
        return self.p2p.book.equity(self.p2p.rates)

    def _units_working(self, *, buy: bool, entry: bool) -> int:
        return sum(w[1] for w in self._working.values() if w[0] == buy and w[2] == entry)

    def _window(self):
        return self._windows.get(self.session) if self.session else None

    @property
    def session_open(self) -> datetime | None:
        w = self._window()
        return w[0] if w else None

    @property
    def window_start(self) -> datetime | None:
        """When today's entries may start (UTC); None outside a forex day."""
        w = self._window()
        return w[1] if w else None

    @property
    def flatten_at(self) -> datetime | None:
        """When the platform flattens today (UTC)."""
        w = self._window()
        return w[2] if w else None

    @property
    def session_close(self) -> datetime | None:
        w = self._window()
        return w[3] if w else None

    def _price_is_fresh(self) -> bool:
        window = self._window()
        tick = self.cache.quote_tick(self.instrument_id)
        if window is None or tick is None:
            return False
        return tick.ts_event >= int(window[0].timestamp()) * NS

    def _margin_needed(self, units: int, price: Decimal) -> Decimal:
        """Margin for a position of ``units`` at ``price``, in the base currency."""
        value = self.p2p.rates.convert(price * units, self.pair.quote, self.p2p.book.base)
        return value * self.p2p.margin_rate

    def _entry_price(self, buy: bool, limit: Decimal | None) -> Decimal | None:
        if limit is not None:
            return limit
        q = self.quote
        return None if q is None else (q[1] if buy else q[0])

    def affordable_units(self, limit: Decimal | None = None) -> int:
        """Most units an entry could take now within the account's margin (either direction)."""
        price = self._entry_price(True, limit)
        if not price or price <= 0:
            return 0
        try:
            per_unit = self._margin_needed(1, price)
            room = self.equity / per_unit if per_unit > 0 else ZERO
        except NoRate:
            return 0
        held = abs(self.position) + sum(w[1] for w in self._working.values() if w[2])
        return max(0, int(room) - held)

    # --- signals ----------------------------------------------------------------------------------

    def record(self, name: str, value, *, on_price: bool = False) -> None:
        """Log a signal's value now, for the run's chart. It never affects orders."""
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

    # --- orders -----------------------------------------------------------------------------------

    def _block(self, reason: str) -> bool:
        self.p2p.blocked[reason] += 1
        return False

    def buy(self, units: int, *, limit: Decimal | None = None) -> bool:
        """Buy the base currency at market (or at ``limit``): an entry when flat or long, an
        exit when short. Returns False when a guard blocks it."""
        return self._order(True, units, limit)

    def sell(self, units: int, *, limit: Decimal | None = None) -> bool:
        """Sell the base currency at market (or at ``limit``): an entry when flat or short, an
        exit when long. Returns False when a guard blocks it."""
        return self._order(False, units, limit)

    def _order(self, buy: bool, units: int, limit: Decimal | None) -> bool:
        if not isinstance(units, int) or isinstance(units, bool) or units <= 0:
            raise StrategyError("an order needs a positive whole number of units")
        window = self._window()
        now = self.clock.utc_now()
        if window is None:
            return self._block("outside the forex day")
        if self._flatten_tag is not None:
            return self._block("flatten in progress")
        _open, start, flat, close = window
        position = self.position
        reduces = position != 0 and (position > 0) != buy

        if reduces:  # an exit: never more than is held, less the exits already working
            room = abs(position) - self._units_working(buy=buy, entry=False)
            if units > room:
                return self._block("exit larger than the position")
            if not (_open <= now <= close):
                return self._block("exit outside hours")
            if limit is None and not self._price_is_fresh():
                return self._block("no price yet")
            self._submit(buy, units, limit, tag="strategy", entry=False)
            return True

        # An entry: it makes the position bigger, long or short.
        if self._units_working(buy=not buy, entry=False) or self._units_working(
            buy=not buy, entry=True
        ):
            return self._block("entry while an opposite order is working")
        if not (start <= now < flat):
            return self._block("entry outside the window")
        price = self._entry_price(buy, limit)
        if price is None or (limit is None and not self._price_is_fresh()):
            return self._block("no price yet")
        risk = self.p2p.risk
        if risk is not None:
            # The forex risk layer: block, or shrink to what fits. Never more.
            decision = risk.check_entry(
                self.p2p.strategy_id,
                self.pair,
                "buy" if buy else "sell",
                units,
                price=price,
                limit=limit,
                at=now,
            )
            if not decision.allowed:
                return self._block(f"risk: {decision.rule}")
            if decision.units < units:
                self.p2p.risk_shrinks += 1
                units = decision.units
        try:
            held = abs(position) + self._units_working(buy=buy, entry=True)
            q = self.quote
            half = (q[1] - q[0]) / 2 if q else ZERO
            needed = self._margin_needed(held + units, price)
            needed += max(ZERO, self.p2p.estimate_fees(units, price, half))
            affordable = needed <= self.equity
        except NoRate:
            affordable = None
        if not affordable:
            if risk is not None:
                risk.withdraw(self.p2p.strategy_id)
            return self._block("no conversion rate yet" if affordable is None else "margin")
        self._submit(buy, units, limit, tag="strategy", entry=True, price=price)
        return True

    def flatten(self) -> None:
        """Cancel working orders and close the whole position at market."""
        self._platform_flatten(tag="strategy")

    def _submit(
        self,
        buy: bool,
        units: int,
        limit: Decimal | None,
        *,
        tag: str,
        entry: bool,
        price: Decimal | None = None,
    ):
        side = OrderSide.BUY if buy else OrderSide.SELL
        # Whole units, written with the instrument's own number of decimals: IBKR defines its
        # forex pairs with two, and NautilusTrader stops on an order that doesn't match.
        qty = self.instrument.make_qty(units)
        if limit is None:
            order = self.order_factory.market(self.instrument_id, side, qty)
        else:
            px = Price(limit, self.instrument.price_precision)
            order = self.order_factory.limit(
                self.instrument_id, side, qty, px, time_in_force=TimeInForce.DAY
            )
        key = order.client_order_id.value
        self._tags[key] = tag
        self._working[key] = [buy, units, entry]
        if self.p2p.risk is not None:
            self.p2p.risk.on_order(
                self.clock.utc_now(),
                key=key if entry else None,
                strategy=self.p2p.strategy_id,
                pair=self.pair,
                side="buy" if buy else "sell",
                units=units,
                price=price,
            )
        self.submit_order(order)
        return order

    # --- bookkeeping, before any of the strategy's own event handlers -----------------------------

    def handle_event(self, event) -> None:
        if self.p2p is not None:
            if isinstance(event, OrderFilled):
                untracked = event.client_order_id.value not in self._working
                self._record_fill(event)
                if untracked:
                    # A fill for an order already counted as over: a broker can report a
                    # cancel and then a fill. Whatever it left (it may have taken the position
                    # through zero behind a close-out) is cancelled and closed at once.
                    self.p2p.blocked["fill for an order counted as over"] += 1
                    self._platform_flatten()
            elif isinstance(event, OrderCanceled | OrderRejected | OrderDenied | OrderExpired):
                self._working.pop(event.client_order_id.value, None)
                if self.p2p.risk is not None:
                    self.p2p.risk.release(event.client_order_id.value)
            if self._flatten_tag is not None and not self._working:
                self._close_out(self._flatten_tag)  # everything being cancelled is over
        super().handle_event(event)

    def _record_fill(self, event: OrderFilled) -> None:
        key = event.client_order_id.value
        units = int(event.last_qty.as_decimal())
        px = event.last_px.as_decimal()
        charged = event.commission.as_decimal()
        side = "buy" if event.order_side == OrderSide.BUY else "sell"
        book = self.p2p.book
        # The cost comes out of whichever currency the venue charged it in (the base currency
        # in a backtest; a broker may say otherwise), and is shown in the base currency.
        charged_in = event.commission.currency.code
        try:
            cost = self.p2p.rates.convert(charged, charged_in, book.base)
        except NoRate:
            cost = charged
        book.on_fill(self.pair, side, units, px, charged, charged_in, cost)
        working = self._working.get(key)
        if working is not None:
            working[1] -= units
            if working[1] <= 0:
                self._working.pop(key, None)
        calendar = self.p2p.calendar
        at = datetime.fromtimestamp(event.ts_event / NS, tz=calendar.tz)
        session = self.session or calendar.session_of(at) or at.date()
        # A trade's result is made in the pair's quote currency. To show it in the base
        # currency, every fill of the forex day is converted at one rate, fixed at the day's
        # first fill. Converting each fill at its own moment's rate would count the change in
        # that rate on the whole amount traded as profit or loss, which it isn't: only the
        # result is exposed to it. (The book's equity is exact; this is the per-trade view.)
        if self.session_rate is None:
            with contextlib.suppress(NoRate):
                self.session_rate = self.p2p.rates.rate(self.pair.quote, book.base)
        to_base = self.session_rate if self.session_rate is not None else ZERO
        cost_split = (self.p2p.fill_costs or {}).pop(key, None)
        self.p2p.fills.append(
            {
                "ts": event.ts_event,
                "session": session,
                "order_id": key,
                "side": side,
                "shares": units,  # units of the base currency (the column name runs share)
                "price": px,
                "value": px * units * to_base,  # in the account's base currency
                "value_quote": px * units,
                "commission": cost_split.commission if cost_split else cost,
                "sell_fees": ZERO,
                "odd_lot": cost_split.odd_lot if cost_split else ZERO,
                "spread": cost_split.spread if cost_split else ZERO,
                "total_cost": cost,  # in the base currency
                "cost_charged": charged,  # as the venue charged it
                "cost_currency": charged_in,
                "tag": self._tags.get(key, "strategy"),
            }
        )
        if self.p2p.risk is not None:
            self.p2p.risk.on_fill(
                self.p2p.strategy_id, self.pair, side, units, px, key, self.clock.utc_now()
            )

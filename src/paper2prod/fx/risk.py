"""The forex risk layer: checks before every forex entry. It can only block or shrink.

It sits beside ``paper2prod.risk.RiskLayer`` (the stock layer) and shares no limit with it. One
``FxRiskLayer`` per forex node (or per forex backtest with ``--with-risk``) is shared by every
forex strategy. ``Paper2ProdFxStrategy`` asks it before any entry is created; it answers
**allow**, **shrink to N units** or **block, with the reason in plain words**. It never raises
a quantity and never creates an order. Exits always go through: a risk rule must never strand a
position.

**Every amount is measured in the account's base currency**, at the platform's own latest mid
quotes, whatever pair is traded. The limits come from ``config/risk.yaml``'s ``forex:``
section; every value is yours and none has a default:

- **Strategy budget**: the strategy's position in the pair plus this entry stays within its
  ``max_notional``. Shrinks.
- **Pair notional**: the pair's position across strategies stays within
  ``max_pair_notional``. Shrinks.
- **Leverage**: every forex position's value together stays within
  ``max_leverage x sizing_capital``. Shrinks.
- **Currency exposure**: the account's net balance in any one foreign currency, as it would be
  after the entry, stays within ``max_currency_exposure`` either way. The balances are the
  book's own, so a leftover balance from earlier trades counts. An entry that brings a
  currency's exposure back toward zero is not held back by that currency. Shrinks.
- **Order rate**: entries are blocked once ``max_orders_per_minute`` orders went out in the
  last minute (exits count toward the rate but are never blocked by it).
- **Daily loss**: once the account's equity has fallen ``max_daily_loss`` below where the
  forex day opened, new entries are halted for the rest of the day.
- **Price band**: a limit price more than ``price_band_pct`` from the mid is blocked.
- **Stale quote**: an entry is blocked when the latest quote of the pair, or of any pair used to
  convert it to the base currency, is older than ``max_quote_age_seconds``.
- **No rate, no entry**: when a currency can't be converted to the base currency (no quote yet
  for the pair that links them), nothing can be measured, so the entry is blocked.
- **Manual halt / pause**: the monitor's halt-entries and pause-strategy flags.

An entry counts toward every limit from the moment it is allowed, not only once it fills.
Every block, shrink and halt is recorded as a ``RiskEvent``.
"""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from paper2prod.config import ForexRisk
from paper2prod.fx.book import FxBook
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import NoRate, Rates
from paper2prod.risk import RiskConfigError, RiskEvent

ZERO = Decimal(0)
Action = Literal["allow", "shrink", "block"]
Side = Literal["buy", "sell"]


@dataclass(frozen=True)
class FxDecision:
    action: Action
    units: int
    rule: str | None = None
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.action != "block"


@dataclass
class _Pending:
    """An entry that was allowed and hasn't (fully) filled, been cancelled or been rejected."""

    strategy: str
    pair: Pair
    units: int  # signed: positive buys the base currency
    price: Decimal


@dataclass
class _Day:
    session: date | None = None
    opening_equity: Decimal | None = None
    halted: str | None = None


@dataclass
class FxRiskLayer:
    config: ForexRisk
    book: FxBook
    rates: Rates
    on_event: Callable[[RiskEvent], None] | None = None
    events: list[RiskEvent] = field(default_factory=list)
    manual_halt: str | None = None
    paused: set[str] = field(default_factory=set)
    # The forex node's additions (None in backtests): the order gate, told which order was
    # approved and for how many units; and a callback given every entry decision.
    gate: Any = None
    on_decision: Callable[[dict], None] | None = None

    def __post_init__(self) -> None:
        missing = self.config.missing()
        if missing:
            raise RiskConfigError(
                "set these in config/risk.yaml before the forex risk layer can run: "
                + ", ".join(missing)
            )
        self._positions: dict[tuple[str, str], int] = {}  # (strategy, pair) -> signed units
        self._quote_at: dict[str, datetime] = {}
        self._orders: deque[datetime] = deque()
        self._pending: dict[str, _Pending] = {}
        # strategy -> (pair, side, units, limit) of the entry just allowed
        self._grants: dict[str, tuple[str, str, int, Decimal | None]] = {}
        self._day = _Day()

    @property
    def base(self) -> str:
        return self.book.base

    # --- facts the strategies report -------------------------------------------------------------

    def on_session_open(self, session: date) -> None:
        """A new forex day: the daily result and any daily-loss halt start over. Every
        strategy reports the open, and a strategy can start part-way through a day: a second
        report of the same day changes nothing, so it can't lift a halt."""
        if session == self._day.session:
            return
        self._day = _Day(session=session)
        self._opening_equity()

    def _opening_equity(self) -> Decimal | None:
        if self._day.opening_equity is None:
            try:
                self._day.opening_equity = self.book.equity(self.rates)
            except NoRate:
                return None
        return self._day.opening_equity

    def mark(self, pair: str, at: datetime) -> None:
        """A quote for the pair arrived at ``at``."""
        self._quote_at[pair] = at

    def on_order(
        self,
        at: datetime,
        *,
        key: str | None = None,
        strategy: str = "",
        pair: Pair | None = None,
        side: str = "",
        units: int = 0,
        price: Decimal | None = None,
    ) -> None:
        """An order went out. An entry also says what it is (``key`` is its order ID), so it
        counts toward every limit while it is working."""
        self._orders.append(at)
        if key is None or pair is None or units <= 0:
            return
        signed = units if side == "buy" else -units
        self._pending[key] = _Pending(strategy, pair, signed, price or ZERO)
        # Only the entry this layer just allowed is approved at the order gate, and for no more
        # than it allowed. An order that arrives here without a decision gets nothing.
        grant = self._grants.pop(strategy, None)
        if self.gate is not None and grant is not None:
            granted_pair, granted_side, granted, limit = grant
            if granted_pair == pair.symbol and granted_side == side and units <= granted:
                self.gate.approve(key, strategy, pair.symbol, units, limit, side=side)

    def withdraw(self, strategy: str) -> None:
        """The entry just allowed isn't being sent after all."""
        self._grants.pop(strategy, None)

    def release(self, key: str) -> None:
        """A working entry is over (filled, cancelled or rejected)."""
        self._pending.pop(key, None)

    def release_all(self, strategy: str) -> None:
        """Every working entry of one strategy is being cancelled (the flatten)."""
        self._pending = {k: p for k, p in self._pending.items() if p.strategy != strategy}

    def on_fill(
        self,
        strategy: str,
        pair: Pair,
        side: str,
        units: int,
        price: Decimal,
        key: str,
        at: datetime,
    ) -> None:
        signed = units if side == "buy" else -units
        k = (strategy, pair.symbol)
        self._positions[k] = self._positions.get(k, 0) + signed
        if not self._positions[k]:
            del self._positions[k]
        pending = self._pending.get(key)
        if pending is not None:  # the filled part moves from working to held
            pending.units -= signed
            if pending.units == 0 or (pending.units > 0) != (signed > 0):
                del self._pending[key]
        self._check_daily_loss(strategy, pair.symbol, at)

    # --- the account's state ----------------------------------------------------------------------

    def day_result(self) -> Decimal | None:
        """Today's result in the base currency, after costs: equity now less equity at the
        forex day's open. None when a balance can't be converted yet."""
        opening = self._opening_equity()
        if opening is None:
            return None
        try:
            return self.book.equity(self.rates) - opening
        except NoRate:
            return None

    def _unit_value(self, pair: Pair, price: Decimal | None = None) -> Decimal:
        """One unit of the pair's base currency, in the account's base currency. At least the
        platform's own mid: a caller's lower price can't make a position look smaller."""
        mid = self.rates.mid(pair)
        px = max(price, mid) if price is not None else mid
        return self.rates.convert(px, pair.quote, self.base)

    def strategy_units(self, strategy: str, pair: Pair) -> int:
        """Units the strategy holds in the pair, or is about to: a working entry counts."""
        held = abs(self._positions.get((strategy, pair.symbol), 0))
        working = sum(
            abs(p.units)
            for p in self._pending.values()
            if p.strategy == strategy and p.pair == pair
        )
        return held + working

    def pair_units(self, pair: Pair) -> int:
        held = sum(abs(u) for (_s, sym), u in self._positions.items() if sym == pair.symbol)
        return held + sum(abs(p.units) for p in self._pending.values() if p.pair == pair)

    def gross_value(self) -> Decimal:
        """Every forex position and working entry, valued in the base currency."""
        total = ZERO
        for (_s, sym), units in self._positions.items():
            total += abs(units) * self._unit_value(Pair.parse(sym))
        for p in self._pending.values():
            total += abs(p.units) * self._unit_value(p.pair, p.price or None)
        return total

    def currency_exposure(self) -> dict[str, Decimal]:
        """Each foreign currency's net balance as it would be once the working entries fill,
        in that currency's own units."""
        out = {c: v for c, v in self.book.balances.items() if c != self.base}
        for p in self._pending.values():
            price = p.price or self.rates.mid(p.pair)
            for ccy, amount in ((p.pair.base, Decimal(p.units)), (p.pair.quote, -p.units * price)):
                if ccy != self.base:
                    out[ccy] = out.get(ccy, ZERO) + amount
        return out

    def leverage(self) -> Decimal:
        return self.gross_value() / self.config.sizing_capital

    @property
    def halted(self) -> str | None:
        return self.manual_halt or self._day.halted

    # --- the monitor's levers: they only ever stop things -----------------------------------------

    def halt_entries(self, reason: str) -> None:
        self.manual_halt = reason

    def pause(self, strategy: str) -> None:
        self.paused.add(strategy)

    # --- the checks -------------------------------------------------------------------------------

    def check_entry(
        self,
        strategy: str,
        pair: Pair,
        side: Side,
        units: int,
        *,
        price: Decimal,
        limit: Decimal | None,
        at: datetime,
    ) -> FxDecision:
        """An order that opens or adds to a position, long (``buy``) or short (``sell``)."""
        self._grants.pop(strategy, None)
        try:
            decision = self._decide(strategy, pair, side, units, price, limit, at)
        except NoRate as exc:
            decision = self._record(
                strategy,
                pair.symbol,
                units,
                FxDecision("block", 0, "no rate", f"can't measure it in {self.base}: {exc}"),
                at,
            )
        if decision.allowed and decision.units > 0:
            self._grants[strategy] = (pair.symbol, side, decision.units, limit)
        if self.on_decision is not None:
            self.on_decision(
                {
                    "at": at.isoformat(),
                    "strategy": strategy,
                    "symbol": pair.symbol,
                    "side": side,
                    "action": decision.action,
                    "rule": decision.rule,
                    "requested": units,
                    "allowed": decision.units if decision.allowed else 0,
                    "reason": decision.reason,
                    "price": str(price),
                    "currency": self.base,
                }
            )
        return decision

    def _decide(self, strategy, pair: Pair, side, units: int, price, limit, at) -> FxDecision:
        cfg = self.config

        def block(rule: str, reason: str) -> FxDecision:
            return self._record(
                strategy, pair.symbol, units, FxDecision("block", 0, rule, reason), at
            )

        if side not in ("buy", "sell") or units <= 0:
            return block("bad order", "an entry needs a side and a positive number of units")
        # An open position can fall through the daily loss limit with no fill to trigger the
        # check, so the day's result is looked at again before every entry.
        self._check_daily_loss(strategy, pair.symbol, at)
        if self.halted:
            return block("halted", f"new entries are halted: {self.halted}")
        if strategy in self.paused:
            return block("paused", f"{strategy} is paused")
        if self.day_result() is None:
            raise NoRate("the account's balances can't all be converted yet")
        recent = self._recent_orders(at)
        if recent >= cfg.max_orders_per_minute:
            return block(
                "order rate",
                f"{recent} orders in the last minute (max {cfg.max_orders_per_minute})",
            )
        # Every figure below rests on the pair's quote and on the quotes of the pairs that
        # convert it to the base currency: none of them may be old, for any kind of entry.
        for needed in self._pairs_behind(pair):
            seen = self._quote_at.get(needed.symbol)
            age = (at - seen).total_seconds() if seen else None
            if age is None or age > cfg.max_quote_age_seconds:
                shown = "no quote yet" if age is None else f"quote {age:.0f}s old"
                return block("stale quote", f"{needed}: {shown} (max {cfg.max_quote_age_seconds}s)")
        mid = self.rates.mid(pair)
        if limit is not None:
            if abs(limit - mid) / mid > cfg.price_band_pct:
                return block(
                    "price band", f"limit {limit} is more than {cfg.price_band_pct:.2%} from {mid}"
                )
            price = limit

        # Shrinks. Everything is in the base currency; ``value`` is one unit's worth of it.
        value = self._unit_value(pair, price)
        share = cfg.strategies.get(strategy)
        if share is None or share.max_notional is None:
            return block(
                "budget", f"forex.strategies.{strategy}.max_notional isn't set in config/risk.yaml"
            )
        rooms = {
            "budget": share.max_notional / value - self.strategy_units(strategy, pair),
            "pair notional": cfg.max_pair_notional / value - self.pair_units(pair),
            "leverage": (cfg.max_leverage * cfg.sizing_capital - self.gross_value()) / value,
            "currency exposure": self._exposure_room(pair, side, price),
        }
        rule = min(rooms, key=lambda k: rooms[k])
        allowed = min(units, max(0, int(rooms[rule])))
        if allowed == units:
            return FxDecision("allow", units)
        why = {
            "budget": f"{strategy}'s largest position ({self.base} {share.max_notional:,.0f})",
            "pair notional": f"{pair} at most {self.base} {cfg.max_pair_notional:,.0f}",
            "leverage": f"leverage of {cfg.max_leverage} on {self.base} {cfg.sizing_capital:,.0f}",
            "currency exposure": (
                f"{self.base} {cfg.max_currency_exposure:,.0f} of exposure to one currency"
            ),
        }[rule]
        if allowed <= 0:
            return block(rule, f"no room left within {why}")
        return self._record(
            strategy,
            pair.symbol,
            units,
            FxDecision("shrink", allowed, rule, f"{units} -> {allowed} units to stay within {why}"),
            at,
        )

    def _exposure_room(self, pair: Pair, side: str, price: Decimal) -> Decimal:
        """Most units this entry may add before a foreign currency's net balance, in the base
        currency, passes ``max_currency_exposure``."""
        cap = self.config.max_currency_exposure
        now = self.currency_exposure()
        sign = 1 if side == "buy" else -1
        room: Decimal | None = None
        for ccy, per_unit in ((pair.base, Decimal(sign)), (pair.quote, -sign * price)):
            if ccy == self.base:
                continue
            to_base = self.rates.rate(ccy, self.base)
            before = now.get(ccy, ZERO) * to_base
            step = per_unit * to_base  # what one unit adds to this currency's exposure
            if step == 0:
                continue
            if before == 0 or (before > 0) == (step > 0):  # the entry adds to the exposure
                r = (cap - abs(before)) / abs(step)
            else:  # it brings the exposure back toward zero, and may go on to the far limit
                r = (abs(before) + cap) / abs(step)
            room = r if room is None else min(room, r)
        return Decimal("Infinity") if room is None else room

    def _pairs_behind(self, pair: Pair) -> list[Pair]:
        """The pair itself and every pair used to convert its two currencies to the base."""
        from paper2prod.fx.rates import route

        out = [pair]
        for ccy in pair.currencies:
            for step, _ in route(ccy, self.base, self.rates.pairs) or []:
                if step not in out:
                    out.append(step)
        return out

    def check_exit(self, strategy: str, pair: Pair, units: int, *, at: datetime) -> FxDecision:
        """An order that reduces a position: always allowed."""
        return FxDecision("allow", units)

    # --- internals --------------------------------------------------------------------------------

    def _recent_orders(self, at: datetime) -> int:
        cutoff = at - timedelta(minutes=1)
        while self._orders and self._orders[0] <= cutoff:
            self._orders.popleft()
        return len(self._orders)

    def _check_daily_loss(self, strategy: str, symbol: str, at: datetime) -> None:
        if self._day.halted:
            return
        result = self.day_result()
        limit = self.config.max_daily_loss
        if result is not None and result <= -limit:
            self._day.halted = (
                f"the day's loss {self.base} {-result:.2f} reached the {self.base} {limit} limit"
            )
            self._emit(
                RiskEvent(at, strategy, symbol, "daily loss", "halt", 0, 0, self._day.halted)
            )

    def _record(self, strategy, symbol, requested, decision: FxDecision, at) -> FxDecision:
        if decision.action != "allow":
            self._emit(
                RiskEvent(
                    at,
                    strategy,
                    symbol,
                    decision.rule or "",
                    decision.action,
                    requested,
                    decision.units,
                    decision.reason,
                )
            )
        return decision

    def _emit(self, ev: RiskEvent) -> None:
        self.events.append(ev)
        if self.on_event is not None:
            self.on_event(ev)


def load_fx_risk_for(path: Path, strategy_id: str, pair: Pair) -> tuple[ForexRisk, str]:
    """``config/risk.yaml``'s forex section, complete for this strategy, and a hash of the file
    for the run's record."""
    from paper2prod.backtest.runner import BacktestError
    from paper2prod.config import ConfigError, load_risk

    try:
        cfg = load_risk(path)
    except ConfigError as exc:
        raise BacktestError(str(exc)) from exc
    if cfg is None:
        raise BacktestError(
            f"--with-risk needs {path}: copy config/risk.example.yaml and set your own values"
        )
    missing = cfg.forex.missing([strategy_id])
    if missing:
        raise BacktestError(f"set these in {path} first: {', '.join(missing)}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    return cfg.forex, f"sha256:{digest}"

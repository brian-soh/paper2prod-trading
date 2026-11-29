"""The risk layer: account-wide checks before every order. It can only block or shrink.

One ``RiskLayer`` per trading node (or per backtest with ``--with-risk``) is shared by every
strategy. Strategies call it from ``Paper2ProdStrategy.buy`` (an entry) before any order is
created; it answers **allow**, **shrink to N shares** or **block, with the reason in plain
words**. It never raises a quantity and never creates an order. Exits always go through: a
risk rule must never strand a position (the long-only guard in the strategy still applies).

Checks, all from ``config/risk.yaml`` (every value is yours; none has a default):

- **Strategy budget**: the strategy's open position plus this buy stays within
  ``cash_share x sizing_capital``, and the buy within the settled cash available. Shrinks.
- **Position share**: one symbol's value across strategies stays within
  ``max_position_share x sizing_capital``. Shrinks.
- **Open positions**: a buy into a symbol not already held is blocked at
  ``max_open_positions``.
- **Order rate**: entries are blocked once ``max_orders_per_minute`` orders went out in the
  last minute (exits count toward the rate but are never blocked by it).
- **Daily loss**: once the day's result (realized plus open, after costs, since the session's
  open) reaches ``-max_daily_loss``, new entries are halted for the rest of the day.
- **Price band**: a limit price more than ``price_band_pct`` from the last trade or midpoint
  is blocked.
- **Stale quote**: a market order is blocked when the latest quote is older than
  ``max_quote_age_seconds``.
A buy counts toward the budget, the position share and the open positions from the moment it is
allowed, not only once it fills: otherwise a second buy sent while the first is still working
would be checked against room that is already spoken for.

- **Manual halt / pause**: the monitor's halt-entries and pause-strategy flags (M12).

Every block, shrink and halt is recorded as a ``RiskEvent``.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from paper2prod.config import RiskConfig

ZERO = Decimal(0)
Action = Literal["allow", "shrink", "block"]


class RiskConfigError(Exception):
    """The risk layer can't run: values it needs aren't set in config/risk.yaml."""


@dataclass(frozen=True)
class Decision:
    action: Action
    shares: int
    rule: str | None = None
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.action != "block"


@dataclass(frozen=True)
class RiskEvent:
    at: datetime
    strategy: str
    symbol: str
    rule: str
    action: Action | Literal["halt"]
    requested: int
    allowed: int
    reason: str

    def to_dict(self) -> dict:
        d = asdict(self)
        d["at"] = self.at.isoformat()
        return d


@dataclass
class _Holding:
    shares: int = 0
    cost: Decimal = ZERO  # what the open shares cost, fees included


@dataclass
class _Pending:
    """A buy that was allowed and hasn't (fully) filled, been cancelled or been rejected."""

    strategy: str
    symbol: str
    shares: int
    cost: Decimal  # what is still set aside for the unfilled part, fees included


@dataclass
class _Day:
    session: date | None = None
    realized: Decimal = ZERO
    fees: Decimal = ZERO
    halted: str | None = None


@dataclass
class RiskLayer:
    config: RiskConfig
    on_event: Callable[[RiskEvent], None] | None = None
    events: list[RiskEvent] = field(default_factory=list)
    manual_halt: str | None = None
    paused: set[str] = field(default_factory=set)
    # The trading node's additions (None in backtests):
    # the shared settled-cash ledger, so the layer works out the cash available itself
    # rather than trusting the figure a strategy passes in;
    ledger: Any = None
    # the order gate, told which order was approved and for how many shares;
    gate: Any = None
    # and a callback given every entry decision, allows included, for the event log.
    on_decision: Callable[[dict], None] | None = None

    def __post_init__(self) -> None:
        missing = self.config.missing()
        if missing:
            raise RiskConfigError(
                "set these in config/risk.yaml before the risk layer can run: " + ", ".join(missing)
            )
        self._holdings: dict[tuple[str, str], _Holding] = {}
        self._marks: dict[str, Decimal] = {}
        self._quote_at: dict[str, datetime] = {}
        self._orders: deque[datetime] = deque()
        self._pending: dict[str, _Pending] = {}
        # strategy -> (symbol, shares, limit) of the entry just allowed
        self._grants: dict[str, tuple[str, int, Decimal | None]] = {}
        self._day = _Day()

    # --- facts the strategies report ---------------------------------------------------------

    def on_session_open(self, session: date) -> None:
        """A new session: the daily result and any daily-loss halt start over."""
        self._day = _Day(session=session)

    def mark(
        self, symbol: str, price: Decimal, at: datetime | None = None, *, quote: bool = False
    ) -> None:
        if price > 0:
            self._marks[symbol] = price
        if quote and at is not None:
            self._quote_at[symbol] = at

    def on_order(
        self,
        at: datetime,
        *,
        key: str | None = None,
        strategy: str = "",
        symbol: str = "",
        shares: int = 0,
        cost: Decimal = ZERO,
    ) -> None:
        """An order went out. A buy also says what it is (``key`` is its order ID), so it counts
        toward the budget, the position share and the open positions while it is working."""
        self._orders.append(at)
        if key is not None and shares > 0:
            self._pending[key] = _Pending(strategy, symbol, shares, cost)
            # Only the entry this layer just allowed is approved at the order gate, and for no
            # more than it allowed. An order that arrives here without a decision gets nothing.
            grant = self._grants.pop(strategy, None)
            if self.gate is not None and grant is not None:
                granted_symbol, granted, limit = grant
                if granted_symbol == symbol and shares <= granted:
                    self.gate.approve(key, strategy, symbol, shares, limit)

    def withdraw(self, strategy: str) -> None:
        """The entry just allowed isn't being sent after all."""
        self._grants.pop(strategy, None)

    def settled_free(self) -> Decimal | None:
        """Settled cash not set aside by any strategy's working buys (None without a ledger)."""
        if self.ledger is None:
            return None
        return self.ledger.settled - sum((p.cost for p in self._pending.values()), ZERO)

    def release(self, key: str, *, cost: Decimal | None = None) -> None:
        """A working buy filled in part (``cost`` is what stays set aside) or is over."""
        if cost is None or cost <= 0:
            self._pending.pop(key, None)
        elif key in self._pending:
            self._pending[key].cost = cost

    def release_all(self, strategy: str) -> None:
        """Every working buy of one strategy is being cancelled (the flatten)."""
        self._pending = {k: p for k, p in self._pending.items() if p.strategy != strategy}

    def on_fill(
        self,
        strategy: str,
        symbol: str,
        side: Literal["buy", "sell"],
        shares: int,
        price: Decimal,
        fees: Decimal,
        at: datetime,
    ) -> None:
        h = self._holdings.setdefault((strategy, symbol), _Holding())
        self._day.fees += fees
        if side == "buy":
            h.shares += shares
            h.cost += price * shares + fees
        else:
            if h.shares > 0:
                avg = h.cost / h.shares
                sold = min(shares, h.shares)
                self._day.realized += (price - avg) * sold - fees
                h.cost -= avg * sold
                h.shares -= sold
            if h.shares == 0:
                h.cost = ZERO
        self._check_daily_loss(strategy, symbol, at)

    # --- the account's state ----------------------------------------------------------------------

    def day_result(self) -> Decimal:
        """Today's result after costs: realized, plus open positions at their last marks."""
        unrealized = ZERO
        for (_s, symbol), h in self._holdings.items():
            if h.shares:
                mark = self._marks.get(symbol)
                if mark is not None:
                    unrealized += mark * h.shares - h.cost
        return self._day.realized + unrealized

    def open_symbols(self) -> set[str]:
        """Symbols held, or about to be: a working buy counts."""
        held = {sym for (_s, sym), h in self._holdings.items() if h.shares}
        return held | {p.symbol for p in self._pending.values()}

    def strategy_value(self, strategy: str) -> Decimal:
        """What the strategy's open shares cost, plus what its working buys have set aside."""
        held = sum((h.cost for (s, _), h in self._holdings.items() if s == strategy), ZERO)
        working = sum((p.cost for p in self._pending.values() if p.strategy == strategy), ZERO)
        return held + working

    def symbol_value(self, symbol: str) -> Decimal:
        price = self._marks.get(symbol)
        total = ZERO
        for (_s, sym), h in self._holdings.items():
            if sym == symbol and h.shares:
                total += (price * h.shares) if price is not None else h.cost
        return total + sum((p.cost for p in self._pending.values() if p.symbol == symbol), ZERO)

    @property
    def halted(self) -> str | None:
        return self.manual_halt or self._day.halted

    # --- the monitor's levers (M12): they only ever stop things --------------------------------

    def halt_entries(self, reason: str) -> None:
        self.manual_halt = reason

    def pause(self, strategy: str) -> None:
        self.paused.add(strategy)

    # --- the checks -------------------------------------------------------------------------------

    def check_entry(
        self,
        strategy: str,
        symbol: str,
        shares: int,
        *,
        price: Decimal,
        cost_of: Callable[[int], Decimal],
        settled_available: Decimal,
        limit: Decimal | None,
        at: datetime,
    ) -> Decision:
        """A buy that opens or adds to a long position. ``cost_of(n)`` is n shares' full cost."""
        free = self.settled_free()
        if free is not None:
            # In the trading node the layer doesn't take the caller's word for the numbers:
            # never more cash than the shared ledger has, never a price below the last one the
            # platform saw (a limit order is priced at its limit, which the gate enforces),
            # and never a cost below price times shares.
            settled_available = min(settled_available, free)
            mark = self._marks.get(symbol)
            if limit is not None:
                price = limit
            elif mark is not None:
                price = max(price, mark)
            floor, quoted = price, cost_of

            def cost_of(n: int) -> Decimal:
                return max(quoted(n), floor * n)

        self._grants.pop(strategy, None)
        decision = self._decide(
            strategy,
            symbol,
            shares,
            price=price,
            cost_of=cost_of,
            settled_available=settled_available,
            limit=limit,
            at=at,
        )
        if decision.allowed and decision.shares > 0:
            self._grants[strategy] = (symbol, decision.shares, limit)
        if self.on_decision is not None:
            self.on_decision(
                {
                    "at": at.isoformat(),
                    "strategy": strategy,
                    "symbol": symbol,
                    "action": decision.action,
                    "rule": decision.rule,
                    "requested": shares,
                    "allowed": decision.shares if decision.allowed else 0,
                    "reason": decision.reason,
                    "price": str(price),
                    "cost": str(cost_of(decision.shares)) if decision.allowed else None,
                    "settled_available": str(settled_available),
                }
            )
        return decision

    def _decide(
        self,
        strategy: str,
        symbol: str,
        shares: int,
        *,
        price: Decimal,
        cost_of: Callable[[int], Decimal],
        settled_available: Decimal,
        limit: Decimal | None,
        at: datetime,
    ) -> Decision:
        lim = self.config.limits
        capital = self.config.account.sizing_capital

        def block(rule: str, reason: str) -> Decision:
            return self._record(strategy, symbol, shares, Decision("block", 0, rule, reason), at)

        # An open position can fall through the daily loss limit with no fill to trigger the
        # check, so the day's result is looked at again before every entry.
        self._check_daily_loss(strategy, symbol, at)
        if self.halted:
            return block("halted", f"new entries are halted: {self.halted}")
        if strategy in self.paused:
            return block("paused", f"{strategy} is paused")
        recent = self._recent_orders(at)
        if recent >= lim.max_orders_per_minute:
            return block(
                "order rate",
                f"{recent} orders in the last minute (max {lim.max_orders_per_minute})",
            )
        if symbol not in self.open_symbols() and len(self.open_symbols()) >= lim.max_open_positions:
            return block(
                "open positions",
                f"{len(self.open_symbols())} positions open (max {lim.max_open_positions})",
            )
        if limit is not None:
            ref = self._marks.get(symbol)
            if ref is None:
                return block(
                    "price band", f"no recent price for {symbol} to check the limit against"
                )
            if abs(limit - ref) / ref > lim.price_band_pct:
                return block(
                    "price band",
                    f"limit {limit} is more than {lim.price_band_pct:.2%} from {ref}",
                )
        else:
            seen = self._quote_at.get(symbol)
            age = (at - seen).total_seconds() if seen else None
            if age is None or age > lim.max_quote_age_seconds:
                shown = "no quote yet" if age is None else f"quote {age:.0f}s old"
                return block(
                    "stale quote", f"{shown} (max {lim.max_quote_age_seconds}s) for a market order"
                )

        # Shrinks: the strategy's budget, the position share, and settled cash.
        share = self.config.strategies.get(strategy)
        if share is None or share.cash_share is None:
            return block(
                "budget", f"strategies.{strategy}.cash_share isn't set in config/risk.yaml"
            )
        budget_room = share.cash_share * capital - self.strategy_value(strategy)
        symbol_room = lim.max_position_share * capital - self.symbol_value(symbol)
        room = min(budget_room, symbol_room, settled_available)
        allowed = self._fit(shares, price, cost_of, room)
        if allowed == shares:
            return Decision("allow", shares)
        if room == budget_room:
            rule, why = "budget", f"{strategy}'s budget ({share.cash_share:.0%} of sizing capital)"
        elif room == symbol_room:
            rule, why = (
                "position share",
                f"{symbol} at most {lim.max_position_share:.0%} of sizing capital",
            )
        else:
            rule, why = "settled cash", "the settled cash available"
        if allowed <= 0:
            return block(rule, f"no room left within {why}")
        return self._record(
            strategy,
            symbol,
            shares,
            Decision("shrink", allowed, rule, f"{shares} -> {allowed} shares to stay within {why}"),
            at,
        )

    def check_exit(self, strategy: str, symbol: str, shares: int, *, at: datetime) -> Decision:
        """A sell that reduces a long position: always allowed."""
        return Decision("allow", shares)

    # --- internals ------------------------------------------------------------------------------

    @staticmethod
    def _fit(shares: int, price: Decimal, cost_of: Callable[[int], Decimal], room: Decimal) -> int:
        if room <= 0 or price <= 0:
            return 0
        n = min(shares, int(room / price))
        while n > 0 and cost_of(n) > room:
            n -= 1
        return n

    def _recent_orders(self, at: datetime) -> int:
        cutoff = at - timedelta(minutes=1)
        while self._orders and self._orders[0] <= cutoff:
            self._orders.popleft()
        return len(self._orders)

    def _check_daily_loss(self, strategy: str, symbol: str, at: datetime) -> None:
        if self._day.halted:
            return
        result = self.day_result()
        limit = self.config.limits.max_daily_loss
        if result <= -limit:
            self._day.halted = f"the day's loss {-result:.2f} reached the {limit} limit"
            ev = RiskEvent(at, strategy, symbol, "daily loss", "halt", 0, 0, self._day.halted)
            self._emit(ev)

    def _record(self, strategy, symbol, requested, decision: Decision, at) -> Decision:
        if decision.action != "allow":
            self._emit(
                RiskEvent(
                    at,
                    strategy,
                    symbol,
                    decision.rule or "",
                    decision.action,
                    requested,
                    decision.shares,
                    decision.reason,
                )
            )
        return decision

    def _emit(self, ev: RiskEvent) -> None:
        self.events.append(ev)
        if self.on_event is not None:
            self.on_event(ev)


# --- the settled-cash ledger between sessions ---------------------------------------------------


def save_ledger(path: Path, ledger, session: date) -> None:
    """Persist a ``SettledCash`` at a session's close, so the next session starts from it."""
    data = {
        "session": session.isoformat(),
        "settled": str(ledger.settled),
        "pending": [[d.isoformat(), str(a)] for d, a in ledger.pending],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def load_ledger(path: Path, calendar, *, seed: Decimal):
    """The saved ledger, or a fresh one holding ``seed`` (your sizing capital) as settled cash."""
    from paper2prod.settlement import SettledCash

    if not path.exists():
        return SettledCash(calendar, seed), None
    data = json.loads(path.read_text())
    ledger = SettledCash(calendar, Decimal(data["settled"]))
    ledger.pending = [(date.fromisoformat(d), Decimal(a)) for d, a in data["pending"]]
    return ledger, date.fromisoformat(data["session"])


def nautilus_backstop(config: RiskConfig, instrument_ids: list[str]) -> dict:
    """Settings for NautilusTrader's own risk engine: an independent rate and size cap."""
    cap = config.limits.max_position_share * config.account.sizing_capital
    return {
        "max_order_submit_rate": f"{config.limits.max_orders_per_minute}/00:01:00",
        "max_notional_per_order": {iid: int(cap) for iid in instrument_ids},
    }

"""The order gate: the last check before an order leaves the process.

The risk layer decides; the gate enforces. A buy passes only if the risk layer approved that
very order (by its client order ID) for at least that many shares. A sell passes only if it
can't take the account short. Everything else is dropped and reported. The gate never creates,
enlarges or re-sends an order: it answers "pass" or "drop", nothing more.

It sits in two places, with one rule set:

- **Engine level** (``guard_engine``): in front of NautilusTrader's execution engine, so a
  dropped order never reaches any execution client: IBKR's or the shadow mode's simulated one.
- **Wire level** (``install``): around ``EClient.placeOrder`` of the node's IBKR connection,
  the one call every IBKR order, order list and modification goes through. In shadow mode it
  drops everything, whatever the engine level let through.

Cancels are never gated: they can only reduce risk.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

Mode = Literal["shadow", "orders"]
Level = Literal["engine", "wire"]
ORDER_TYPES = ("MKT", "LMT")


@dataclass(frozen=True)
class Approval:
    strategy: str
    symbol: str
    shares: int
    limit: Decimal | None = None  # the limit price the decision was made at; None: at market


@dataclass(frozen=True)
class Verdict:
    level: Level
    ref: str
    symbol: str
    side: str
    shares: int
    passed: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "order": self.ref,
            "symbol": self.symbol,
            "side": self.side,
            "shares": self.shares,
            "passed": self.passed,
            "reason": self.reason,
        }


class OrderGate:
    """``held(symbol)`` is the account's current long position in that symbol, from the
    broker's reports (not from the strategy's own bookkeeping)."""

    def __init__(
        self,
        *,
        mode: Mode,
        account: str,
        held: Callable[[str], int],
        on_verdict: Callable[[Verdict], None] | None = None,
        stop_buys: Callable[[], str | None] | None = None,
        stop_all: Callable[[], str | None] | None = None,
    ) -> None:
        if mode not in ("shadow", "orders"):
            raise ValueError(f"unknown mode {mode!r}")
        self.mode: Mode = mode
        self.account = account
        self.held = held
        self.on_verdict = on_verdict
        # Asked on every buy: a reason to drop all buys (the kill script fired), or None.
        self.stop_buys = stop_buys
        # Asked on every order: a reason to drop everything, sells included (the kill script
        # is closing the positions itself, and a second sell could take the account short).
        self.stop_all = stop_all
        self.verdicts: list[Verdict] = []
        self._approved: dict[str, Approval] = {}
        self._sells: dict[str, tuple[str, int]] = {}  # working sells: symbol, shares left
        self._reject: Callable[[str, str], None] | None = None  # set by guard_engine
        # ref -> (is over, shares left) from the engine's own record of the order, or None if
        # it has none. Set by guard_engine; keeps the working-sells count from going stale.
        self._order_state: Callable[[str], tuple[bool, int] | None] | None = None

    # --- what the risk layer and the order events tell the gate --------------------------------

    def approve(
        self, ref: str, strategy: str, symbol: str, shares: int, limit: Decimal | None = None
    ) -> None:
        """The risk layer allowed this order, for at most ``shares``, at market (``limit`` None)
        or at no more than ``limit``. Called by the risk layer only; an approval can't be
        raised afterwards."""
        if shares <= 0 or ref in self._approved:
            return
        self._approved[ref] = Approval(strategy, symbol, int(shares), limit)

    def on_fill(self, ref: str, side: str, shares: int) -> None:
        if side.upper().startswith("S") and ref in self._sells:
            symbol, left = self._sells[ref]
            left -= int(shares)
            if left > 0:
                self._sells[ref] = (symbol, left)
            else:
                self._sells.pop(ref, None)

    def order_done(self, ref: str) -> None:
        """The order is over (filled, cancelled, rejected, denied or expired)."""
        self._approved.pop(ref, None)
        self._sells.pop(ref, None)

    # --- the rule ------------------------------------------------------------------------------

    def check(
        self,
        level: Level,
        ref: str,
        symbol: str,
        side: str,
        shares: Any,
        *,
        order_type: str = "MKT",
        sec_type: str = "STK",
        account: str | None = None,
        plain: bool = True,
        limit_price: Any = None,
    ) -> Verdict:
        """Pass or drop one order (or one modification of it). Records the verdict.

        For a sell, ``shares`` is what is still to be sold (the total less what has filled).
        """
        side = "BUY" if str(side).upper().startswith("B") else "SELL"
        self._prune()
        reason = self._why_not(
            level, ref, symbol, side, shares, order_type, sec_type, account, plain, limit_price
        )
        try:
            n = int(shares)
        except (TypeError, ValueError):
            n = 0
        verdict = Verdict(level, ref, symbol, side, n, reason is None, reason or "")
        if verdict.passed and side == "SELL":
            self._sells[ref] = (symbol, n)
        self.verdicts.append(verdict)
        if self.on_verdict is not None:
            self.on_verdict(verdict)
        return verdict

    def _prune(self) -> None:
        """Drop working sells the engine says are over, and count only what they have left."""
        if self._order_state is None:
            return
        for ref in list(self._sells):
            known = self._order_state(ref)
            if known is None:
                continue
            over, left = known
            if over or left <= 0:
                self._sells.pop(ref, None)
            else:
                self._sells[ref] = (self._sells[ref][0], left)

    def _why_not(
        self, level, ref, symbol, side, shares, order_type, sec_type, account, plain, limit_price
    ) -> str | None:
        if level == "wire":
            if self.mode != "orders":
                return "shadow mode sends nothing to IBKR"
            if account != self.account:
                return f"order names account {account or 'none'}, not the configured paper account"
        try:
            n = int(shares)
        except (TypeError, ValueError):
            return f"quantity {shares!r} isn't a whole number of shares"
        if n != shares or n <= 0:
            return f"quantity {shares!r} isn't a positive whole number of shares"
        if sec_type != "STK":
            return f"only stock orders are sent, not {sec_type}"
        if order_type not in ORDER_TYPES:
            return f"only market and limit orders are sent, not {order_type}"
        if not plain:
            return "only single, plain orders are sent (no lists, brackets or attached orders)"
        if not ref:
            return "the order carries no client order ID"
        everything = self.stop_all() if self.stop_all is not None else None
        if everything:
            return everything
        if side == "BUY":
            stopped = self.stop_buys() if self.stop_buys is not None else None
            if stopped:
                return stopped
            ok = self._approved.get(ref)
            if ok is None:
                return "the risk layer didn't approve this order"
            if ok.symbol != symbol:
                return f"approved for {ok.symbol}, not {symbol}"
            if n > ok.shares:
                return f"{n} shares is more than the {ok.shares} the risk layer approved"
            if ok.limit is None:
                if order_type != "MKT":
                    return "approved as a market order, not a limit order"
                return None
            if order_type != "LMT":
                return f"approved as a limit order at {ok.limit}, not a market order"
            try:
                price = Decimal(str(limit_price))
            except (InvalidOperation, TypeError, ValueError):
                return "the limit order carries no readable price"
            if not price.is_finite() or price <= 0 or price > ok.limit:
                return f"limit {price} is above the {ok.limit} the risk layer approved"
            return None
        others = sum(left for r, (sym, left) in self._sells.items() if sym == symbol and r != ref)
        have = int(self.held(symbol))
        if n + others > have:
            return (
                f"selling {n} with {others} already working would exceed the {have} held: "
                "no short sales"
            )
        return None

    # --- wire level: EClient.placeOrder -----------------------------------------------------------

    def install(self, eclient) -> None:
        """Wrap ``eclient.placeOrder``. A dropped order is simply not sent."""
        if getattr(eclient, "_p2p_gate", None) is self:
            return
        send = eclient.placeOrder

        def place_order(order_id, contract, order):
            ref = str(getattr(order, "orderRef", "") or "")
            suffix = f":{order_id}"
            if ref.endswith(suffix):  # NautilusTrader appends the IBKR order ID
                ref = ref[: -len(suffix)]
            verdict = self.check(
                "wire",
                ref,
                str(getattr(contract, "symbol", "")),
                str(getattr(order, "action", "")),
                getattr(order, "totalQuantity", 0),
                order_type=str(getattr(order, "orderType", "")),
                sec_type=str(getattr(contract, "secType", "")),
                account=getattr(order, "account", None) or None,
                plain=_plain_ib(order),
                limit_price=getattr(order, "lmtPrice", None),
            )
            if not verdict.passed:
                self._sells.pop(ref, None)  # it never went out, so it isn't a working sell
                if self._reject is not None:  # tell the engine, so the order doesn't linger
                    self._reject(ref, verdict.reason)
                return None
            return send(order_id, contract, order)

        eclient.placeOrder = place_order
        eclient._p2p_gate = self

    # --- engine level: in front of the execution engine ---------------------------------------

    def guard_engine(self, msgbus, exec_engine, cache, clock) -> None:
        """Put the gate in front of ``ExecEngine.execute``. A dropped order is denied (or its
        modification rejected) locally, so the strategy's reservations are released."""
        from nautilus_trader.core.uuid import UUID4
        from nautilus_trader.execution.messages import ModifyOrder, SubmitOrder, SubmitOrderList
        from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TriggerType
        from nautilus_trader.model.events import OrderDenied, OrderModifyRejected, OrderRejected
        from nautilus_trader.model.identifiers import ClientOrderId

        forward = exec_engine.execute
        names = {OrderType.MARKET: "MKT", OrderType.LIMIT: "LMT"}

        def find(ref: str):
            try:
                return cache.order(ClientOrderId(ref))
            except ValueError:
                return None

        def state(ref: str) -> tuple[bool, int] | None:
            order = find(ref)
            if order is None:
                return None
            return order.is_closed, int(order.leaves_qty.as_decimal())

        self._order_state = state

        def judge(order, shares, price=None) -> Verdict:
            if order.side == OrderSide.SELL and isinstance(shares, int):
                shares -= int(order.filled_qty.as_decimal())  # what is still to be sold
            if price is None and order.order_type == OrderType.LIMIT:
                price = order.price
            return self.check(
                "engine",
                order.client_order_id.value,
                order.instrument_id.symbol.value,
                order.side.name,
                shares,
                order_type=names.get(order.order_type, order.order_type.name),
                plain=(
                    not order.is_contingency
                    and not order.is_child_order
                    and order.emulation_trigger == TriggerType.NO_TRIGGER
                    and order.exec_algorithm_id is None
                ),
                limit_price=price,
            )

        def deny(order, reason: str) -> None:
            msgbus.send(
                endpoint="ExecEngine.process",
                msg=OrderDenied(
                    trader_id=order.trader_id,
                    strategy_id=order.strategy_id,
                    instrument_id=order.instrument_id,
                    client_order_id=order.client_order_id,
                    reason=f"order gate: {reason}"[:250],
                    event_id=UUID4(),
                    ts_init=clock.timestamp_ns(),
                ),
            )

        def execute(command) -> None:
            if isinstance(command, SubmitOrder):
                verdict = judge(command.order, _whole(command.order.quantity))
                if not verdict.passed:
                    deny(command.order, verdict.reason)
                    return
            elif isinstance(command, SubmitOrderList):
                for order in command.order_list.orders:
                    self.check(
                        "engine",
                        order.client_order_id.value,
                        order.instrument_id.symbol.value,
                        order.side.name,
                        _whole(order.quantity),
                        plain=False,
                    )
                    deny(order, "order lists aren't sent")
                return
            elif isinstance(command, ModifyOrder):
                order = cache.order(command.client_order_id)
                shares = _whole(command.quantity) if command.quantity is not None else None
                if order is None:
                    return
                verdict = judge(
                    order,
                    shares if shares is not None else _whole(order.quantity),
                    command.price,
                )
                if not verdict.passed:
                    msgbus.send(
                        endpoint="ExecEngine.process",
                        msg=OrderModifyRejected(
                            trader_id=order.trader_id,
                            strategy_id=order.strategy_id,
                            instrument_id=order.instrument_id,
                            client_order_id=order.client_order_id,
                            venue_order_id=order.venue_order_id,
                            account_id=order.account_id,
                            reason=f"order gate: {verdict.reason}"[:250],
                            event_id=UUID4(),
                            ts_event=clock.timestamp_ns(),
                            ts_init=clock.timestamp_ns(),
                        ),
                    )
                    return
            forward(command)

        def reject(ref: str, reason: str) -> None:
            """The wire level dropped an order the engine had already submitted."""
            order = find(ref)
            if order is None or order.is_closed:
                return
            if order.status == OrderStatus.INITIALIZED:
                # The adapter calls placeOrder before it marks the order submitted.
                deny(order, reason)
                return
            if order.account_id is None:
                return
            msgbus.send(
                endpoint="ExecEngine.process",
                msg=OrderRejected(
                    trader_id=order.trader_id,
                    strategy_id=order.strategy_id,
                    instrument_id=order.instrument_id,
                    client_order_id=order.client_order_id,
                    account_id=order.account_id,
                    reason=f"order gate: {reason}"[:250],
                    event_id=UUID4(),
                    ts_event=clock.timestamp_ns(),
                    ts_init=clock.timestamp_ns(),
                ),
            )

        self._reject = reject
        msgbus.deregister(endpoint="ExecEngine.execute", handler=forward)
        msgbus.register(endpoint="ExecEngine.execute", handler=execute)


def _whole(quantity) -> Any:
    """A Nautilus quantity as an int when it is whole, else the Decimal (which the gate drops)."""
    d = quantity.as_decimal()
    return int(d) if d == d.to_integral_value() else d


def _plain_ib(order) -> bool:
    return (
        not getattr(order, "parentId", 0)
        and not getattr(order, "ocaGroup", "")
        and not getattr(order, "orderComboLegs", None)
        and not getattr(order, "conditions", None)
        and not getattr(order, "algoStrategy", "")
        and getattr(order, "transmit", True) is not False
    )

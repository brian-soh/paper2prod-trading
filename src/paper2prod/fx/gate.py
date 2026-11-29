"""The forex order gate: the last check before a forex order leaves the process.

It is the forex rule set, beside the stock one in ``paper2prod.node.gate`` (whose rule is not
changed and not used here). It sits in the same two places: in front of NautilusTrader's
execution engine, and around ``EClient.placeOrder`` on the forex node's own IBKR connection.
It never creates, enlarges or re-sends an order: it answers "pass" or "drop".

The rule, for every order:

- A spot forex pair the node trades (at the wire: an IBKR ``CASH`` contract on ``IDEALPRO``),
  a positive whole number of units, a plain market or limit order, for the configured paper
  account. Order lists, brackets and **modifications** are dropped: an order is sent once.
- If the order would **reduce** the position the engine's own records show (not the strategy's
  bookkeeping), it is an exit. It passes only up to the position, less the exits already
  working, so it can never turn a long into a short or the reverse.
- Any other order is an **entry**, long or short. It passes only if the forex risk layer
  approved that very order (by its client order ID), in that pair and direction, for at least
  that many units, at market or at no worse than the approved limit.
- In shadow mode nothing passes the wire, whatever the engine level let through.
- Once the kill script has fired, entries are dropped; while it is closing positions itself,
  everything is.

Cancels are never gated: they can only reduce risk.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from paper2prod.fx.pairs import VENUE, is_pair
from paper2prod.node.gate import ORDER_TYPES, Level, Mode, OrderGate, Verdict, _plain_ib


@dataclass(frozen=True)
class FxApproval:
    strategy: str
    pair: str
    side: str  # BUY or SELL
    units: int
    limit: Decimal | None = None  # the limit the decision was made at; None: at market


class FxOrderGate(OrderGate):
    """``position(pair)`` is the node's position in that pair, signed, from the engine's record
    of the venue's fills."""

    def __init__(
        self,
        *,
        mode: Mode,
        account: str,
        pairs: set[str] | list[str],
        position: Callable[[str], int],
        on_verdict: Callable[[Verdict], None] | None = None,
        stop_entries: Callable[[], str | None] | None = None,
        stop_all: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(
            mode=mode,
            account=account,
            held=lambda _symbol: 0,  # the stock rule's input; nothing here reads it
            on_verdict=on_verdict,
            stop_buys=stop_entries,
            stop_all=stop_all,
        )
        self.pairs = frozenset(pairs)
        self.position = position
        self._fx_approved: dict[str, FxApproval] = {}
        self._exits: dict[str, tuple[str, str, int]] = {}  # working exits: pair, side, left
        self._seen: dict[str, set[str]] = {"engine": set(), "wire": set()}

    # --- what the risk layer and the order events tell the gate --------------------------------

    def approve(  # type: ignore[override]
        self,
        ref: str,
        strategy: str,
        symbol: str,
        units: int,
        limit: Decimal | None = None,
        *,
        side: str,
    ) -> None:
        """The forex risk layer allowed this entry, for at most ``units``, in this direction.
        An approval can't be raised or replaced afterwards."""
        if units <= 0 or ref in self._fx_approved:
            return
        way = "BUY" if str(side).upper().startswith("B") else "SELL"
        self._fx_approved[ref] = FxApproval(strategy, symbol, way, int(units), limit)

    def on_fill(self, ref: str, side: str, shares: int) -> None:
        if ref in self._exits:
            pair, way, left = self._exits[ref]
            left -= int(shares)
            if left > 0:
                self._exits[ref] = (pair, way, left)
            else:
                self._exits.pop(ref, None)

    def order_done(self, ref: str) -> None:
        self._fx_approved.pop(ref, None)
        self._exits.pop(ref, None)

    # --- the rule ------------------------------------------------------------------------------

    def check(  # type: ignore[override]
        self,
        level: Level,
        ref: str,
        symbol: str,
        side: str,
        shares: Any,
        *,
        order_type: str = "MKT",
        sec_type: str = "CASH",
        account: str | None = None,
        plain: bool = True,
        limit_price: Any = None,
        exchange: str = VENUE,
    ) -> Verdict:
        side = "BUY" if str(side).upper().startswith("B") else "SELL"
        self._prune()
        reason, exit_units = self._why_not_fx(
            level,
            ref,
            symbol,
            side,
            shares,
            order_type,
            sec_type,
            account,
            plain,
            limit_price,
            exchange,
        )
        try:
            n = int(shares)
        except (TypeError, ValueError):
            n = 0
        verdict = Verdict(level, ref, symbol, side, n, reason is None, reason or "")
        if ref:
            self._seen[level].add(ref)
        if verdict.passed and exit_units:
            self._exits[ref] = (symbol, side, exit_units)
        self.verdicts.append(verdict)
        if self.on_verdict is not None:
            self.on_verdict(verdict)
        return verdict

    def _prune(self) -> None:
        if self._order_state is None:
            return
        for ref in list(self._exits):
            known = self._order_state(ref)
            if known is None:
                continue
            over, left = known
            if over or left <= 0:
                self._exits.pop(ref, None)
            else:
                pair, way, _ = self._exits[ref]
                self._exits[ref] = (pair, way, left)

    def _why_not_fx(
        self,
        level,
        ref,
        pair,
        side,
        units,
        order_type,
        sec_type,
        account,
        plain,
        limit_price,
        exchange,
    ) -> tuple[str | None, int]:
        """(why the order is dropped or None, the units it would close if it is an exit)."""
        if level == "wire":
            if self.mode != "orders":
                return "shadow mode sends nothing to IBKR", 0
            if account != self.account:
                return (
                    f"order names account {account or 'none'}, not the configured paper account",
                    0,
                )
            if sec_type != "CASH" or exchange != VENUE:
                return f"only spot forex on {VENUE} is sent, not {sec_type} on {exchange}", 0
        try:
            n = int(units)
        except (TypeError, ValueError):
            return f"quantity {units!r} isn't a whole number of units", 0
        if n != units or n <= 0:
            return f"quantity {units!r} isn't a positive whole number of units", 0
        if not is_pair(pair) or pair not in self.pairs:
            return f"{pair} isn't a pair this node trades", 0
        if order_type not in ORDER_TYPES:
            return f"only market and limit orders are sent, not {order_type}", 0
        if not plain:
            return "only single, plain orders are sent (no lists, brackets or attached orders)", 0
        if not ref:
            return "the order carries no client order ID", 0
        if ref in self._seen[level]:
            return "a forex order is sent once: modifications and re-sends are dropped", 0
        everything = self.stop_all() if self.stop_all is not None else None
        if everything:
            return everything, 0

        held = int(self.position(pair))
        if held != 0 and (held > 0) != (side == "BUY"):
            # An exit: it can close what is held, less what other exits are already closing.
            others = sum(
                left
                for r, (p, way, left) in self._exits.items()
                if p == pair and way == side and r != ref
            )
            if n + others > abs(held):
                return (
                    f"{side} {n} with {others} already working would pass through the "
                    f"{abs(held)} held: an exit never flips a position"
                ), 0
            return None, n

        # An entry, long or short: only what the forex risk layer approved.
        stopped = self.stop_buys() if self.stop_buys is not None else None
        if stopped:
            return stopped, 0
        ok = self._fx_approved.get(ref)
        if ok is None:
            return "the forex risk layer didn't approve this order", 0
        if ok.pair != pair:
            return f"approved for {ok.pair}, not {pair}", 0
        if ok.side != side:
            return f"approved to {ok.side}, not to {side}", 0
        if n > ok.units:
            return f"{n} units is more than the {ok.units} the forex risk layer approved", 0
        if ok.limit is None:
            if order_type != "MKT":
                return "approved as a market order, not a limit order", 0
            return None, 0
        if order_type != "LMT":
            return f"approved as a limit order at {ok.limit}, not a market order", 0
        try:
            price = Decimal(str(limit_price))
        except (InvalidOperation, TypeError, ValueError):
            return "the limit order carries no readable price", 0
        worse = price > ok.limit if side == "BUY" else price < ok.limit
        if not price.is_finite() or price <= 0 or worse:
            return f"limit {price} is worse than the {ok.limit} the forex risk layer approved", 0
        return None, 0

    # --- wire level: EClient.placeOrder --------------------------------------------------------

    def install(self, eclient) -> None:
        """Wrap ``eclient.placeOrder`` on the forex node's connection. A dropped order is
        simply not sent."""
        if getattr(eclient, "_p2p_gate", None) is self:
            return
        send = eclient.placeOrder

        def place_order(order_id, contract, order):
            ref = str(getattr(order, "orderRef", "") or "")
            suffix = f":{order_id}"
            if ref.endswith(suffix):  # NautilusTrader appends the IBKR order ID
                ref = ref[: -len(suffix)]
            base = str(getattr(contract, "symbol", ""))
            quote = str(getattr(contract, "currency", ""))
            verdict = self.check(
                "wire",
                ref,
                f"{base}/{quote}",
                str(getattr(order, "action", "")),
                getattr(order, "totalQuantity", 0),
                order_type=str(getattr(order, "orderType", "")),
                sec_type=str(getattr(contract, "secType", "")),
                account=getattr(order, "account", None) or None,
                plain=_plain_ib(order),
                limit_price=getattr(order, "lmtPrice", None),
                exchange=str(getattr(contract, "exchange", "")),
            )
            if not verdict.passed:
                self._exits.pop(ref, None)
                if self._reject is not None:
                    self._reject(ref, verdict.reason)
                return None
            return send(order_id, contract, order)

        eclient.placeOrder = place_order
        eclient._p2p_gate = self

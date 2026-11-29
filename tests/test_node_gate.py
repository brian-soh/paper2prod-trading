"""The order gate and the risk wiring: nothing leaves at more than the risk layer allowed.

Two levels are tested. The engine level runs real strategies (including ones that try to skip
the risk layer) through ``NodeCore`` in a backtest engine whose venue would fill anything. The
wire level drives NautilusTrader's own ``place_order`` code against a fake ``EClient`` that
records every ``placeOrder`` call.
"""

import random
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from ibapi.contract import Contract
from ibapi.order import Order
from nautilus_trader.adapters.interactive_brokers.client.order import (
    InteractiveBrokersClientOrderMixin,
)
from nautilus_trader.model.enums import OrderStatus

from paper2prod.node.events import read_events
from paper2prod.node.gate import OrderGate
from paper2prod.risk import RiskLayer
from paper2prod.settlement import SettledCash

from . import node_harness as h
from .test_backtest import catalog  # noqa: F401 (fixture)

# --- engine level: real strategies, a venue that would fill anything ------------------------------


def events(s, kind):
    return [e for e in read_events(s.core.dirs.events(s.core.session)) if e["kind"] == kind]


def test_a_shrunk_buy_reaches_the_venue_only_at_the_shrunk_size(tmp_path, catalog):  # noqa: F811
    # Budget 20% of 10,000 = 2,000: far fewer than the 500 shares asked for.
    s = h.run(
        h.start(tmp_path, catalog, [h.runnable("big-buyer")], h.risk_config({"big-buyer": "0.2"}))
    )
    decisions = events(s, "risk")
    assert [d["payload"]["action"] for d in decisions] == ["shrink"]
    allowed = decisions[0]["payload"]["allowed"]
    assert 0 < allowed < 500
    buys = [o for o in s.orders() if o.side.name == "BUY"]
    assert [int(o.quantity.as_decimal()) for o in buys] == [allowed]
    assert s.filled("BUY") == allowed and s.filled("SELL") == allowed
    assert not events(s, "gate_denied")


def test_a_blocked_buy_never_becomes_an_order(tmp_path, catalog):  # noqa: F811
    s = h.start(tmp_path, catalog, [h.runnable("big-buyer")], h.risk_config({"big-buyer": "0.2"}))
    s.core.risk.halt_entries("test halt")
    h.run(s)
    assert [d["payload"]["action"] for d in events(s, "risk")] == ["block"]
    assert s.orders() == [] and s.filled() == 0


@pytest.mark.parametrize("sid", ["rogue-direct", "rogue-private", "rogue-inflate"])
def test_an_order_that_skips_the_risk_layer_is_dropped_at_the_gate(tmp_path, catalog, sid):  # noqa: F811
    s = h.run(h.start(tmp_path, catalog, [h.runnable(sid)], h.risk_config({sid: "0.2"})))
    assert s.filled() == 0 and s.position() == 0
    assert [o.status for o in s.orders()] == [OrderStatus.DENIED]
    denied = events(s, "gate_denied")
    assert len(denied) == 1 and denied[0]["payload"]["shares"] == 500
    assert not s.core.clean  # the session can't count as a clean shadow session
    assert any(e["payload"]["level"] == "critical" for e in events(s, "alert"))


def test_a_buy_cannot_be_enlarged_after_it_was_approved(tmp_path, catalog):  # noqa: F811
    s = h.run(
        h.start(
            tmp_path, catalog, [h.runnable("rogue-modify")], h.risk_config({"rogue-modify": "0.2"})
        )
    )
    (order,) = s.orders()
    assert int(order.quantity.as_decimal()) == 1  # never 500
    denied = events(s, "gate_denied")
    assert (
        len(denied) == 1
        and "more than the 1 the risk layer approved" in denied[0]["payload"]["reason"]
    )


def test_no_short_sale_reaches_the_venue(tmp_path, catalog):  # noqa: F811
    s = h.run(
        h.start(
            tmp_path, catalog, [h.runnable("rogue-short")], h.risk_config({"rogue-short": "0.2"})
        )
    )
    assert s.filled("BUY") == 2 and s.filled("SELL") == 2
    assert s.position() == 0
    reasons = [e["payload"]["reason"] for e in events(s, "gate_denied")]
    assert len(reasons) == 2 and all("no short sales" in r for r in reasons)


def test_two_strategies_cannot_spend_the_same_settled_cash(tmp_path, catalog):  # noqa: F811
    # Each has a budget of 90% of the capital, but there is only one ledger.
    risk = h.risk_config({"big-buyer": "0.5", "hold-session": "0.5"})
    object.__setattr__(risk.limits, "max_position_share", Decimal(1))
    s = h.start(tmp_path, catalog, [h.runnable("big-buyer")], risk)
    layer: RiskLayer = s.core.risk
    ledger: SettledCash = s.core.ledger
    at = datetime(2024, 5, 21, 14, 0, tzinfo=UTC)
    layer.mark("SPY", Decimal(100), at, quote=True)
    layer.mark("QQQ", Decimal(100), at, quote=True)
    asked = dict(price=Decimal(100), cost_of=lambda n: Decimal(100) * n, limit=None, at=at)
    # Both strategies pass in the whole ledger as "their" settled cash.
    first = layer.check_entry("big-buyer", "SPY", 50, settled_available=ledger.settled, **asked)
    layer.on_order(
        at,
        key="O-1",
        strategy="big-buyer",
        symbol="SPY",
        shares=first.shares,
        cost=Decimal(100) * first.shares,
    )
    second = layer.check_entry("hold-session", "QQQ", 80, settled_available=ledger.settled, **asked)
    assert first.shares == 50 and second.shares == 50  # 10,000 - 5,000 already set aside
    assert (first.shares + second.shares) * 100 <= ledger.settled


def test_an_approval_is_for_one_order_only(tmp_path, catalog):  # noqa: F811
    s = h.start(tmp_path, catalog, [h.runnable("big-buyer")], h.risk_config({"big-buyer": "0.5"}))
    layer, gate = s.core.risk, s.core.gate
    at = datetime(2024, 5, 21, 14, 0, tzinfo=UTC)
    layer.mark("SPY", Decimal(100), at, quote=True)
    d = layer.check_entry(
        "big-buyer",
        "SPY",
        10,
        price=Decimal(100),
        cost_of=lambda n: Decimal(100) * n,
        settled_available=Decimal(10000),
        limit=None,
        at=at,
    )
    assert d.shares == 10
    layer.on_order(at, key="O-1", strategy="big-buyer", symbol="SPY", shares=10, cost=Decimal(1000))
    layer.on_order(at, key="O-2", strategy="big-buyer", symbol="SPY", shares=10, cost=Decimal(1000))
    assert gate.check("engine", "O-1", "SPY", "BUY", 10).passed
    assert not gate.check("engine", "O-2", "SPY", "BUY", 10).passed  # the decision was used up
    assert not gate.check("engine", "O-1", "SPY", "BUY", 11).passed  # and can't grow
    # A decision for more shares than the order doesn't approve a bigger order either.
    layer.check_entry(
        "big-buyer",
        "SPY",
        5,
        price=Decimal(100),
        cost_of=lambda n: Decimal(100) * n,
        settled_available=Decimal(10000),
        limit=None,
        at=at,
    )
    layer.on_order(at, key="O-3", strategy="big-buyer", symbol="SPY", shares=6, cost=Decimal(600))
    assert not gate.check("engine", "O-3", "SPY", "BUY", 6).passed


# --- wire level: NautilusTrader's place_order against a fake EClient ------------------------------


class FakeEClient:
    def __init__(self):
        self.sent = []

    def placeOrder(self, order_id, contract, order):
        self.sent.append((order_id, contract.symbol, order.action, int(order.totalQuantity)))


def ib_order(
    ref, action, shares, *, order_id=1, account=h.ACCOUNT, kind="MKT", symbol="SPY", sec="STK"
):
    c = Contract()
    c.symbol, c.secType, c.exchange, c.currency = symbol, sec, "SMART", "USD"
    o = Order()
    o.orderId, o.action, o.totalQuantity, o.orderType = order_id, action, Decimal(shares), kind
    o.orderRef, o.account, o.contract = ref, account, c
    return o


def nautilus_client(eclient):
    """Just enough of NautilusTrader's IBKR client to run its real place_order code."""
    return SimpleNamespace(
        _eclient=eclient,
        _order_id_to_order_ref={},
        _log=SimpleNamespace(debug=lambda *a, **k: None),
    )


def place(client, order):
    InteractiveBrokersClientOrderMixin.place_order(client, order)


def wire(mode="orders", held=0):
    eclient = FakeEClient()
    gate = OrderGate(mode=mode, account=h.ACCOUNT, held=lambda symbol: held)
    gate.install(eclient)
    return gate, eclient, nautilus_client(eclient)


def test_wire_sends_an_approved_buy_and_nothing_larger():
    gate, eclient, client = wire()
    gate.approve("O-1", "s", "SPY", 10)
    place(client, ib_order("O-1", "BUY", 10, order_id=7))
    assert eclient.sent == [(7, "SPY", "BUY", 10)]
    place(client, ib_order("O-1", "BUY", 11, order_id=7))  # a modification upward
    place(client, ib_order("O-2", "BUY", 1, order_id=8))  # never approved
    place(client, ib_order("O-1", "BUY", 10, order_id=7, symbol="QQQ"))
    assert eclient.sent == [(7, "SPY", "BUY", 10)]
    assert [v.passed for v in gate.verdicts] == [True, False, False, False]


def test_wire_sends_nothing_in_shadow_mode():
    gate, eclient, client = wire(mode="shadow", held=100)
    gate.approve("O-1", "s", "SPY", 10)
    place(client, ib_order("O-1", "BUY", 10))
    place(client, ib_order("O-2", "SELL", 5))
    assert eclient.sent == []
    assert all("shadow mode" in v.reason for v in gate.verdicts)


def test_wire_refuses_another_account_other_instruments_and_attached_orders():
    gate, eclient, client = wire(held=100)
    for ref in ("O-1", "O-2", "O-3", "O-4", "O-5"):
        gate.approve(ref, "s", "SPY", 10)
    place(client, ib_order("O-1", "BUY", 10, account="U7654321"))
    place(client, ib_order("O-2", "BUY", 10, account=""))
    place(client, ib_order("O-3", "BUY", 10, sec="OPT"))
    place(client, ib_order("O-4", "BUY", 10, kind="STP"))
    child = ib_order("O-5", "BUY", 10)
    child.parentId = 3
    place(client, child)
    assert eclient.sent == []


def test_wire_sells_never_exceed_the_position():
    _gate, eclient, client = wire(held=5)
    place(client, ib_order("O-1", "SELL", 6, order_id=1))
    place(client, ib_order("O-2", "SELL", 3, order_id=2))
    place(client, ib_order("O-3", "SELL", 3, order_id=3))  # 3 already working: 6 > 5
    place(client, ib_order("O-4", "SELL", 2, order_id=4))
    assert eclient.sent == [(2, "SPY", "SELL", 3), (4, "SPY", "SELL", 2)]


def test_order_lists_go_through_the_same_gate():
    gate, eclient, client = wire()
    gate.approve("O-1", "s", "SPY", 10)
    orders = [ib_order("O-1", "BUY", 10, order_id=1), ib_order("O-2", "BUY", 500, order_id=2)]
    InteractiveBrokersClientOrderMixin.place_order_list(client, orders)
    assert eclient.sent == [(1, "SPY", "BUY", 10)]


def test_installing_twice_does_not_stack_and_cancels_are_untouched():
    gate, eclient, _client = wire()
    first = eclient.placeOrder
    gate.install(eclient)
    assert eclient.placeOrder is first
    assert not hasattr(FakeEClient, "cancelOrder")  # the gate wraps placeOrder and nothing else


def test_property_no_buy_is_sent_above_its_approval():
    """Random approvals, orders, upward modifications and endings, checked against a model:
    a buy is sent only within the approval standing for that order, and the sells sent never
    add up to more than the position."""
    rng = random.Random(20261128)
    for _ in range(300):
        held = rng.randint(0, 20)
        gate, eclient, client = wire(held=held)
        approved: dict[str, int] = {}  # the model: order -> shares approved
        for i in range(rng.randint(1, 25)):
            ref = f"O-{rng.randint(1, 8)}"
            action = rng.choice(["approve", "buy", "buy", "sell", "done"])
            before = len(eclient.sent)
            if action == "approve":
                n = rng.randint(1, 50)
                gate.approve(ref, "s", "SPY", n)
                approved.setdefault(ref, n)  # the first approval stands; it can't be raised
            elif action == "buy":
                n = rng.randint(1, 80)
                place(client, ib_order(ref, "BUY", n, order_id=i))
                should_send = ref in approved and n <= approved[ref]
                assert (len(eclient.sent) == before + 1) == should_send
            elif action == "sell":
                place(client, ib_order(f"S-{i}", "SELL", rng.randint(1, 30), order_id=i))
            else:
                gate.order_done(ref)
                approved.pop(ref, None)
            assert sum(n for _id, _sym, side, n in eclient.sent if side == "SELL") <= held


# --- found by the independent review --------------------------------------------------------------


def test_an_approved_limit_buy_cannot_be_repriced_above_its_limit(tmp_path, catalog):  # noqa: F811
    sid = "rogue-reprice"
    s = h.run(h.start(tmp_path, catalog, [h.runnable(sid)], h.risk_config({sid: "0.2"})))
    assert s.filled() == 0  # it stayed below the market and never filled
    (denied,) = events(s, "gate_denied")
    assert "is above the" in denied["payload"]["reason"]


def test_orders_put_on_the_bus_directly_emulated_or_in_a_list_are_dropped(tmp_path, catalog):  # noqa: F811
    sid = "rogue-bus"
    s = h.run(h.start(tmp_path, catalog, [h.runnable(sid)], h.risk_config({sid: "0.2"})))
    assert s.filled() == 0 and s.position() == 0
    reasons = [e["payload"]["reason"] for e in events(s, "gate_denied")]
    assert len(reasons) == 4  # the direct order, the emulated order, and both of the list
    assert all(o.status == OrderStatus.DENIED for o in s.orders()) and len(s.orders()) == 4


def test_the_risk_layer_does_not_take_a_strategys_word_for_price_or_cost(tmp_path, catalog):  # noqa: F811
    sid = "rogue-cheap"
    s = h.run(h.start(tmp_path, catalog, [h.runnable(sid)], h.risk_config({sid: "0.2"})))
    (decision,) = events(s, "risk")
    # Claimed: US$0.01 a share and no cost. Judged at the last price the platform saw instead.
    assert decision["payload"]["action"] == "shrink"
    assert Decimal(decision["payload"]["price"]) > 100
    assert Decimal(decision["payload"]["cost"]) <= Decimal("2000")
    assert s.filled() == 0 and len(events(s, "gate_denied")) == 1  # and the 500 were dropped


def test_wire_holds_an_approval_to_its_order_type_and_limit():
    gate, eclient, client = wire()
    gate.approve("O-1", "s", "SPY", 10, Decimal("500.00"))
    gate.approve("O-2", "s", "SPY", 10)  # approved at market

    def limit(ref, price, oid):
        o = ib_order(ref, "BUY", 10, order_id=oid, kind="LMT")
        o.lmtPrice = price
        return o

    place(client, ib_order("O-1", "BUY", 10, order_id=1))  # a market order instead
    place(client, limit("O-1", 500.01, 1))
    place(client, limit("O-1", float("nan"), 1))
    place(client, limit("O-2", 400.0, 2))  # a limit order where a market one was approved
    assert eclient.sent == []
    place(client, limit("O-1", 500.0, 1))
    place(client, limit("O-1", 499.5, 1))  # re-pricing downward is fine
    place(client, ib_order("O-2", "BUY", 10, order_id=2))
    assert eclient.sent == [(1, "SPY", "BUY", 10), (1, "SPY", "BUY", 10), (2, "SPY", "BUY", 10)]


def test_wire_quantities_as_the_adapter_sends_them():
    gate, eclient, client = wire()
    gate.approve("O-1", "s", "SPY", 10)
    for qty in (10.0, Decimal("10")):  # the adapter's modify path sends a float
        o = ib_order("O-1", "BUY", 10, order_id=1)
        o.totalQuantity = qty
        place(client, o)
    for qty in (10.5, Decimal("0.5"), 0, -3, float("nan"), "ten"):
        o = ib_order("O-1", "BUY", 10, order_id=1)
        o.totalQuantity = qty
        client._eclient.placeOrder(1, o.contract, o)
    assert len(eclient.sent) == 2


def test_a_sell_dropped_at_the_wire_does_not_count_as_working():
    _gate, eclient, client = wire(held=3)
    place(client, ib_order("O-1", "SELL", 3, order_id=1, account="DU0000000"))  # dropped
    place(client, ib_order("O-2", "SELL", 3, order_id=2))
    assert eclient.sent == [(2, "SPY", "SELL", 3)]


def test_working_sells_follow_the_engines_record_of_each_order():
    held = {"n": 10}
    gate = OrderGate(mode="shadow", account=h.ACCOUNT, held=lambda symbol: held["n"])
    state = {}
    gate._order_state = state.get
    assert gate.check("engine", "S-1", "SPY", "SELL", 6).passed
    assert not gate.check("engine", "S-2", "SPY", "SELL", 5).passed  # 6 + 5 > 10
    # S-1 fills 4: the position is 6 and S-1 has 2 left, so 4 more can be sold, not 5.
    held["n"], state["S-1"] = 6, (False, 2)
    assert not gate.check("engine", "S-3", "SPY", "SELL", 5).passed
    assert gate.check("engine", "S-4", "SPY", "SELL", 4).passed
    # S-1 is cancelled: its 2 shares are free again, with no event needed to say so.
    state["S-1"], state["S-4"] = (True, 0), (False, 4)
    assert gate.check("engine", "S-5", "SPY", "SELL", 2).passed
    assert not gate.check("engine", "S-6", "SPY", "SELL", 1).passed


class Book:
    """The truth the property test checks the gate against: the position and each sell's rest."""

    def __init__(self, position: int) -> None:
        self.position = position
        self.working: dict[str, int] = {}

    def held(self, symbol: str) -> int:
        return self.position

    def state(self, ref: str) -> tuple[bool, int]:
        return ref not in self.working, self.working.get(ref, 0)


def test_property_sells_never_exceed_the_position_through_fills_and_cancels():
    rng = random.Random(4002)
    for _ in range(300):
        book = Book(rng.randint(0, 30))
        gate = OrderGate(mode="shadow", account=h.ACCOUNT, held=book.held)
        gate._order_state = book.state
        for i in range(rng.randint(1, 30)):
            move = rng.choice(["sell", "sell", "fill", "cancel"])
            if move == "sell":
                n = rng.randint(1, 15)
                ref = f"S-{i}"
                book.working[ref] = n  # the engine knows the order from when it is checked
                if not gate.check("engine", ref, "SPY", "SELL", n).passed:
                    del book.working[ref]
            elif book.working:
                ref = rng.choice(sorted(book.working))
                if move == "fill":
                    n = rng.randint(1, book.working[ref])
                    book.working[ref] -= n
                    book.position -= n
                    if book.working[ref] == 0:
                        del book.working[ref]
                else:
                    del book.working[ref]
            assert sum(book.working.values()) <= book.position  # never more on offer than held
            assert book.position >= 0

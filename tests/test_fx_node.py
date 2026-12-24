"""The forex node: its order gate and its core, run inside a backtest engine.

The venue in these tests would fill anything. What holds is the forex risk layer and the forex
order gate, so each test is a property of what reaches the venue."""

import json
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from paper2prod import kill
from paper2prod.fx.gate import FxOrderGate
from paper2prod.fx.node import book_path, fx_dirs, load_book
from paper2prod.fx.session import run_then_close
from paper2prod.node import commands
from paper2prod.node.events import read_events, verify
from paper2prod.settlement import SettledCash

from . import fx_helpers as fx
from . import fx_node_harness as h
from .fx_helpers import USDCAD

D = Decimal
SID = "fx-script"
IN, LATER = 540, 600  # minutes after the forex day's open; the scripted window is 02:00-06:00


def session(tmp, plan, *, mode="shadow", risk=None, at=None, run=True, until=None, **params):
    r = h.runnable(tmp, params={"plan": plan, **params})
    s = h.start(tmp, [r], risk or h.risk_config(SID), mode=mode, at=at)
    return h.run(s, until_minutes_after_open=until) if run else s


def gate(position=0, *, mode="orders", **kw):
    held = {"EUR/USD": position}
    g = FxOrderGate(
        mode=mode, account=h.ACCOUNT, pairs={"EUR/USD"}, position=lambda p: held.get(p, 0), **kw
    )
    return g, held


def wire(g, ref, side, units, **kw):
    args = {"sec_type": "CASH", "account": h.ACCOUNT, "exchange": "IDEALPRO"}
    return g.check("wire", ref, "EUR/USD", side, units, **(args | kw))


# --- the gate's rule ------------------------------------------------------------------------------


def test_an_entry_passes_only_as_the_risk_layer_approved_it():
    g, _ = gate()
    assert not wire(g, "A", "BUY", 1000).passed  # nobody approved it
    g.approve("B", SID, "EUR/USD", 1000, side="buy")
    assert not wire(g, "B2", "BUY", 1000).passed  # another order's approval
    for ref, side, units, kw in (
        ("more", "BUY", 1001, {}),  # more than approved
        ("short", "SELL", 1000, {}),  # the other direction
        ("lmt", "BUY", 1000, {"order_type": "LMT", "limit_price": 1.1}),  # approved at market
    ):
        g.approve(ref, SID, "EUR/USD", 1000, side="buy")
        assert not wire(g, ref, side, units, **kw).passed
    assert wire(g, "B", "BUY", 1000).passed
    assert not wire(g, "B", "BUY", 1000).passed  # sent once: a re-send or a change is dropped
    g.approve("B", SID, "EUR/USD", 999_999, side="buy")  # and an approval can't be raised
    assert g._fx_approved["B"].units == 1000


def test_a_short_entry_is_approved_the_same_way_and_limits_are_no_worse_than_approved():
    g, _ = gate()
    g.approve("S", SID, "EUR/USD", 5000, D("1.1050"), side="sell")
    lmt = {"order_type": "LMT"}
    g.approve("S-low", SID, "EUR/USD", 5000, D("1.1050"), side="sell")
    assert not wire(g, "S-low", "SELL", 5000, limit_price=1.1049, **lmt).passed  # sells lower
    g.approve("S-mkt", SID, "EUR/USD", 5000, D("1.1050"), side="sell")
    assert not wire(g, "S-mkt", "SELL", 5000).passed  # approved as a limit
    assert wire(g, "S", "SELL", 4000, limit_price=1.1060, **lmt).passed  # better and smaller
    g.approve("L-high", SID, "EUR/USD", 5000, D("1.0950"), side="buy")
    assert not wire(g, "L-high", "BUY", 5000, limit_price=1.0951, **lmt).passed  # pays more
    g.approve("L", SID, "EUR/USD", 5000, D("1.0950"), side="buy")
    assert wire(g, "L", "BUY", 5000, limit_price=1.0950, **lmt).passed


@pytest.mark.parametrize("position", [100_000, -100_000])
def test_an_exit_needs_no_approval_and_can_never_flip_the_position(position):
    g, held = gate(position)
    out, back = ("SELL", "BUY") if position > 0 else ("BUY", "SELL")
    assert not wire(g, "X0", out, 100_001).passed  # one unit through zero
    assert wire(g, "X1", out, 60_000).passed
    assert not wire(g, "X2", out, 40_001).passed  # with the 60,000 still working
    assert wire(g, "X3", out, 40_000).passed
    assert not wire(g, "X4", out, 1).passed  # nothing left to close
    # A fill and an ended order free exactly what they should.
    g.on_fill("X1", out, 60_000)
    held["EUR/USD"] = position - 60_000 if position > 0 else position + 60_000
    assert not wire(g, "X5", out, 1).passed  # 40,000 held, 40,000 working
    g.order_done("X3")
    assert wire(g, "X6", out, 40_000).passed
    # Adding to the position is an entry, and needs its approval.
    assert not wire(g, "E", back, 1000).passed


def test_what_never_passes():
    g, _ = gate(100_000)
    for kw in (
        {"sec_type": "STK"},
        {"exchange": "SMART"},
        {"account": "DU7654321"},
        {"account": None},
        {"order_type": "STP"},
        {"plain": False},
    ):
        assert not wire(g, f"n{len(g.verdicts)}", "SELL", 1000, **kw).passed, kw
    for units in (0, -5, 1000.5, "many", None):
        assert not wire(g, f"n{len(g.verdicts)}", "SELL", units).passed
    assert not wire(g, "", "SELL", 1000).passed
    assert not g.check("wire", "p", "GBP/USD", "SELL", 1000, account=h.ACCOUNT).passed
    assert not g.check("wire", "p2", "SPY", "SELL", 1000, account=h.ACCOUNT).passed
    assert all(not v.passed for v in g.verdicts)


def test_shadow_mode_sends_nothing_and_a_kill_stops_entries_or_everything():
    shadow, _ = gate(100_000, mode="shadow")
    shadow.approve("B", SID, "EUR/USD", 1000, side="buy")
    assert shadow.check("engine", "B", "EUR/USD", "BUY", 1000).passed  # to the simulated venue
    assert not wire(shadow, "B", "BUY", 1000).passed and not wire(shadow, "X", "SELL", 10).passed

    stopped, _ = gate(100_000, stop_entries=lambda: "the kill script fired today")
    stopped.approve("B", SID, "EUR/USD", 1000, side="buy")
    assert not wire(stopped, "B", "BUY", 1000).passed  # an approved entry, still dropped
    assert wire(stopped, "X", "SELL", 1000).passed  # it may still close what it holds

    closing, _ = gate(100_000, stop_all=lambda: "the kill script is closing positions")
    assert not wire(closing, "X", "SELL", 1000).passed


def test_the_wire_reads_the_pair_from_the_ibkr_contract():
    class Contract:
        symbol, currency, secType, exchange = "EUR", "USD", "CASH", "IDEALPRO"

    class Order:
        orderRef, action, totalQuantity, orderType, account = "X:7", "SELL", 1000, "MKT", h.ACCOUNT
        lmtPrice, parentId, transmit = None, 0, True

    class Client:
        def __init__(self):
            self.sent = []

        def placeOrder(self, order_id, contract, order):
            self.sent.append(order_id)

    g, _ = gate(1000)
    client = Client()
    g.install(client)
    client.placeOrder(7, Contract(), Order())
    assert client.sent == [7] and g.verdicts[-1].symbol == "EUR/USD" and g.verdicts[-1].ref == "X"
    stock = type("C", (Contract,), {"secType": "STK", "exchange": "SMART"})
    order = type("O", (Order,), {"orderRef": "Y:8"})
    client.placeOrder(8, stock(), order())
    client.placeOrder(
        9, Contract(), type("O", (Order,), {"orderRef": "Z:9", "totalQuantity": 5000})()
    )
    assert client.sent == [7]  # a stock contract, and an exit larger than the position


def test_no_sequence_of_orders_gets_an_unapproved_entry_or_a_flip_past_the_gate():
    """Property: random orders both ways against a moving position. Every order that passes
    is either inside its approval or an exit that fits what is held."""
    rng = random.Random(3)
    g, held = gate(0)
    working: dict[str, tuple[str, int]] = {}
    for i in range(2000):
        ref = f"O{i}"
        side = rng.choice(["BUY", "SELL"])
        units = rng.choice([1_000, 25_000, 60_000, 150_000])
        approved = None
        if rng.random() < 0.5:
            approved = (rng.choice(["buy", "sell"]), rng.choice([1_000, 25_000, 60_000]))
            g.approve(ref, SID, "EUR/USD", approved[1], side=approved[0])
        position = held["EUR/USD"]
        v = wire(g, ref, side, units)
        if v.passed:
            signed = units if side == "BUY" else -units
            reduces = position != 0 and (position > 0) != (signed > 0)
            if reduces:
                same = sum(u for s, u in working.values() if s == side)
                assert units + same <= abs(position)
            else:
                assert approved is not None and approved[0].upper() == side
                assert units <= approved[1]
            working[ref] = (side, units)
        if working and rng.random() < 0.6:  # one working order fills, or ends
            key = rng.choice(sorted(working))
            s, u = working.pop(key)
            if rng.random() < 0.8:
                before = held["EUR/USD"]
                held["EUR/USD"] += u if s == "BUY" else -u
                g.on_fill(key, s, u)
                # Whatever filled, an exit never took the position through zero.
                if before != 0 and (before > 0) != (s == "BUY"):
                    assert before * held["EUR/USD"] >= 0
            g.order_done(key)
    assert sum(v.passed for v in g.verdicts) > 100


# --- a session through the core -------------------------------------------------------------------


def test_a_shadow_session_trades_both_ways_and_ends_flat_in_the_base_currency(tmp_path):
    s = session(tmp_path, [[IN, "sell", 100_000], [LATER, "buy", 100_000]])
    assert s.fills() == [("sell", 100_000), ("buy", 100_000)] and s.position() == 0
    summary = s.core.close()
    assert summary["asset_class"] == "fx" and summary["clean"] and summary["flat"]
    assert summary["currency"] == "CAD" and set(summary["residue"]) == {"USD"}
    ran = summary["strategies"][SID]
    # The result is the dollars left over, in Canadian dollars.
    left = D(summary["residue"]["USD"])
    assert D(ran["result"]) == pytest.approx(left * D("1.36"), rel=D("0.02"))
    dirs = fx_dirs(tmp_path / "data")
    assert dirs.root.name == "paper-fx"
    verify(dirs.events(h.SESSION), head=summary["head"], count=summary["events"])
    kinds = {e["kind"] for e in read_events(dirs.events(h.SESSION))}
    assert {"node", "risk", "order", "fill"} <= kinds
    snap = json.loads(dirs.snapshot.read_text())
    assert snap["asset_class"] == "fx" and snap["currency"] == "CAD" and snap["flat"]
    assert json.loads((dirs.root / "kill-symbols.json").read_text()) == {"EUR/USD": [12087792]}
    book, since = load_book(book_path(dirs, "shadow"), "CAD", D(1))
    assert since == h.SESSION.isoformat() and book.flat and book.balances["USD"] == left


def test_orders_match_the_size_precision_ibkr_gives_a_pair(tmp_path):
    # IBKR lists its forex pairs in steps of 0.01, the backtests' own instrument in whole units.
    # An order written with the wrong number of decimals stops the live engine outright.
    plan = [[IN, "buy", 15000], [IN + 5, "flatten"], [IN + 10, "sell", 12000]]
    r = h.runnable(tmp_path, params={"plan": plan})
    s = h.run(h.start(tmp_path, [r], h.risk_config(SID), ibkr_sizes=True))
    assert {o.quantity.precision for o in s.orders()} == {2}
    # The last buy is the platform closing the short at the end of the window.
    assert s.fills() == [("buy", 15000), ("sell", 15000), ("sell", 12000), ("buy", 12000)]
    assert s.position() == 0


def test_a_good_session_stays_clean_although_the_engine_is_then_wiped(tmp_path):
    # Wiping the engine drops its quotes. Read after that, every live session looked like one
    # that never got a quote, and none could count toward the shadow sessions required.
    s = session(tmp_path, [[IN, "sell", 12000], [LATER, "flatten"]], run=False)
    ends = SimpleNamespace(run=lambda: h.run(s), dispose=s.engine.dispose)
    run_then_close(ends, s.core, SimpleNamespace(cancel=lambda: None))
    summary = s.core.close()  # as the session does next: the books are already closed
    assert summary["clean"] and summary["strategies"][SID]["fills"] == 2


def test_what_the_risk_layer_shrinks_or_blocks_never_reaches_the_venue_at_full_size(tmp_path):
    s = session(tmp_path, [[IN, "buy", 400_000], [IN + 5, "buy", 50_000], [LATER, "flatten"]])
    # 150,000 Canadian dollars is about 101,000 euros: the first is shrunk, the second blocked.
    assert s.fills()[0][1] < 105_000 and len(s.fills()) == 2
    assert max(int(o.quantity.as_decimal()) for o in s.orders()) < 105_000
    assert s.core.contexts[SID].blocked == {"risk: budget": 1}
    assert all(v.passed for v in s.core.gate.verdicts)
    short = session(tmp_path / "s", [[IN, "sell", 400_000], [LATER, "flatten"]])
    side, units = short.fills()[0]
    assert side == "sell" and abs(units - s.fills()[0][1]) < 50 and short.position() == 0


def test_a_strategy_that_goes_around_its_base_class_is_stopped_at_the_gate(tmp_path):
    plan = [
        [IN, "raw_buy", 70_000],  # an entry nobody approved
        [IN + 1, "buy", 50_000],
        [IN + 2, "raw_sell", 500_000],  # would flip a long of 50,000 to a short
        [IN + 3, "raw_bracket", 10_000],  # an order list
        [IN + 4, "raw_sell", 20_000, 2.0],  # a resting exit, inside the position: fine
        [IN + 5, "raw_grow", 500_000],  # then changed to more than is held
    ]
    s = session(tmp_path, plan)
    assert s.fills() == [("buy", 50_000), ("sell", 50_000)]  # the entry, and the flatten
    assert s.position() == 0
    dropped = [v.reason for v in s.core.gate.verdicts if not v.passed]
    assert any("didn't approve" in r for r in dropped)
    assert any("never flips" in r for r in dropped)
    assert any("sent once" in r for r in dropped)
    assert sum("plain orders" in r for r in dropped) == 3  # the bracket's three orders
    summary = s.core.close()
    assert summary["clean"] is False  # a dropped order means something reached the gate unapproved
    alerts = [
        e for e in read_events(fx_dirs(tmp_path / "data").events(h.SESSION)) if e["kind"] == "alert"
    ]
    assert any("order gate dropped" in e["payload"]["what"] for e in alerts)


def test_forex_never_touches_a_settled_cash_ledger(tmp_path, monkeypatch):
    """Correction 4: the two nodes share an account, not their books. A forex session with
    fills must never call the stock rules' settled-cash ledger, or write one."""
    touched = []
    for name in ("on_buy", "on_sell", "roll", "__init__"):
        original = getattr(SettledCash, name)

        def spy(self, *a, _name=name, _original=original, **kw):
            touched.append(_name)
            return _original(self, *a, **kw)

        monkeypatch.setattr(SettledCash, name, spy)
    # A stock node's ledger files beside it, as on a real machine.
    stock = tmp_path / "data" / "node" / "paper"
    stock.mkdir(parents=True)
    for name in ("ledger.json", "ledger-shadow.json"):
        (stock / name).write_text('{"session": "2024-05-20", "settled": "1000", "pending": []}')
    before = {p.name: p.read_text() for p in stock.iterdir()}
    s = session(tmp_path, [[IN, "buy", 100_000], [LATER, "sell", 100_000]])
    s.core.close()
    assert len(s.fills()) == 2 and touched == []
    assert not hasattr(s.core, "ledger")
    assert {p.name: p.read_text() for p in stock.iterdir()} == before
    assert not list(fx_dirs(tmp_path / "data").root.glob("ledger*"))


def test_a_restart_or_a_book_that_is_not_flat_halts_entries(tmp_path):
    first = session(tmp_path, [[IN, "buy", 50_000]], until=IN + 10)  # dies mid-session, long
    assert first.position() == 50_000
    first.core.persist()
    again = session(tmp_path, [[IN + 20, "buy", 50_000]])
    assert "restarted" in again.core.risk.halted
    assert again.core.contexts[SID].blocked == {"risk: halted": 1} and again.fills() == []
    # Another day, with the book still showing the position from before: nothing new opens.
    from datetime import date

    r = h.runnable(tmp_path, params={"plan": [[IN, "buy", 10_000]]})
    later = h.start(tmp_path, [r], h.risk_config(SID), session=date(2024, 5, 22))
    assert "isn't flat" in later.core.risk.halted


def test_commands_halt_and_flatten_only_ever_reduce(tmp_path):
    def send(action, **kw):
        def go(core):
            cmd = commands.new_command(action, user="test", **kw)
            cmd["ts"] = core.now().isoformat()
            commands.send(core.dirs, cmd)

        return go

    plan = [[IN, "sell", 80_000], [IN + 30, "sell", 10_000], [IN + 40, "buy", 10_000]]
    s = session(tmp_path, plan, at=[(IN + 10, send("flatten_all", note="test"))])
    assert s.fills() == [("sell", 80_000), ("buy", 80_000)]  # closed, and nothing after it
    assert s.core.contexts[SID].blocked == {"risk: halted": 2}
    acks = sorted(fx_dirs(tmp_path / "data").acks.glob("*.json"))
    assert len(acks) == 1 and json.loads(acks[0].read_text())["result"] == "ack"
    # A command typed in another forex day is refused, not carried out.
    stale = commands.new_command("halt_entries", user="test")
    stale["ts"] = datetime(2024, 5, 19, 12, 0, tzinfo=UTC).isoformat()
    assert "forex day" in s.core._stale(stale)
    sunday_evening = commands.new_command("halt_entries", user="test")  # Monday's forex day
    sunday_evening["ts"] = (
        s.core.calendar.open_close(h.SESSION)[0] + timedelta(hours=1)
    ).isoformat()
    assert s.core._stale(sunday_evening) is None


def test_the_kill_marker_stops_entries_and_a_closing_kill_stops_everything(tmp_path):
    def fire(closes):
        def go(core):
            # In the stock node's folder: the kill is for the whole account.
            kill.write_marker(core.dirs.root.parent / "paper", core.now(), closes=closes)

        return go

    plan = [[IN, "buy", 60_000], [IN + 20, "buy", 10_000], [IN + 40, "sell", 60_000]]
    s = session(tmp_path, plan, at=[(IN + 10, fire(False))])
    assert s.fills() == [("buy", 60_000), ("sell", 60_000)]  # no new entry; the exit still goes
    assert "kill script" in s.core.risk.halted
    closing = session(tmp_path / "c", plan, at=[(IN + 10, fire(True))])
    assert closing.fills() == [("buy", 60_000)]  # the node sends nothing more: the kill closes
    assert closing.core.close()["clean"] is False


def test_a_kill_fired_before_the_forex_day_opens_still_stops_it(tmp_path):
    """The node is started ahead of the open. A kill in that gap must stop the day that is
    about to begin, not only one fired after the open."""
    r = h.runnable(tmp_path, params={"plan": [[IN, "buy", 60_000]]})
    open_ = fx.fx_calendar().open_close(h.SESSION)[0]
    stock = tmp_path / "data" / "node" / "paper"
    # In the daily break: after the previous forex day closed, before this one opens.
    kill.write_marker(stock, open_ - timedelta(minutes=5), closes=False)
    s = h.run(h.start(tmp_path, [r], h.risk_config(SID)))
    assert s.fills() == [] and "kill script" in s.core.risk.halted
    # One from before the previous forex day ended is history, and stops nothing.
    old = tmp_path / "old"
    r = h.runnable(old, params={"plan": [[IN, "buy", 60_000]]})
    kill.write_marker(old / "data" / "node" / "paper", open_ - timedelta(days=2), closes=True)
    s = h.run(h.start(old, [r], h.risk_config(SID)))
    assert s.fills()[0] == ("buy", 60_000)


def test_the_backstop_closes_what_a_stuck_strategy_leaves(tmp_path, monkeypatch):
    backstop = [(m, lambda core: core.flatten_backstop()) for m in range(780, 800)]
    s = session(tmp_path, [[IN, "buy", 60_000]], run=False, at=backstop)
    # The strategy's own flatten at flatten time does nothing: only the node's backstop is left.
    stuck = type(s.core.strategies[SID])
    monkeypatch.setattr(stuck, "_on_flatten", lambda self, event: None, raising=False)
    h.run(s)
    assert s.position() == 0 and s.fills() == [("buy", 60_000), ("sell", 60_000)]
    events = read_events(fx_dirs(tmp_path / "data").events(h.SESSION))
    assert any(e["kind"] == "flatten" and "backstop" in e["payload"]["why"] for e in events)
    assert "not flat after flatten time" in s.core.risk.halted
    assert s.core.close()["clean"] is False


def test_a_position_only_the_broker_reports_is_never_the_nodes_to_sell(tmp_path):
    """With paper orders on, the engine adopts whatever pair position IBKR reports when it
    connects, and that figure can be a hand-edited bookmark. The node's book is the record:
    such a position is not closable, an order against it is an entry like any other, and the
    disagreement halts entries and is said."""
    plan = [[IN, "sell", 25_000], [LATER, "flatten"]]
    s = session(tmp_path, plan, run=False, risk=h.risk_config(SID, notional="1000"))
    core = s.core
    real = core.engine_position
    core.engine_position = lambda pair: real(pair) + 25_000  # as if adopted at start-up
    assert core.closable("EUR/USD") == 0 and core.strategies[SID].position == 0
    h.run(s)
    # Not an exit of 25,000: it was halted as soon as the disagreement was seen.
    assert s.fills() == [] and "disagree on EUR/USD" in core.risk.halted
    assert core.contexts[SID].blocked == {"risk: halted": 1}
    alerts = [
        e for e in read_events(fx_dirs(tmp_path / "data").events(h.SESSION)) if e["kind"] == "alert"
    ]
    assert sum("position mismatch" in e["payload"]["what"] for e in alerts) == 1  # said once
    assert core.book.flat and core.close()["clean"] is False


def test_what_an_exit_may_close_is_the_smaller_of_the_engine_and_the_book(tmp_path):
    s = session(tmp_path, [], run=False)
    core = s.core
    for engine, book, closable in (
        (100, 100, 100),
        (-100, -100, -100),
        (100, 60, 60),  # the book records less: only that much is ours
        (60, 100, 60),
        (100, 0, 0),  # only the broker shows it
        (0, 100, 0),
        (100, -100, 0),  # they disagree on the direction
    ):
        core.engine_position = lambda pair, e=engine: e
        core.book.positions = {"EUR/USD": book} if book else {}
        assert core.closable("EUR/USD") == closable == core.position_in("EUR/USD")


def test_a_session_in_which_no_quote_arrived_is_not_a_clean_session(tmp_path):
    r = h.runnable(tmp_path, params={"plan": []})
    s = h.start(tmp_path, [r], h.risk_config(SID))  # built, never run: nothing reached it
    summary = s.core.close()
    assert summary["clean"] is False


def test_a_fill_for_an_order_already_counted_as_over_is_closed_at_once(tmp_path):
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.objects import Quantity

    def late_fill(core):
        # A resting exit the strategy believes is cancelled, which then fills at the venue.
        strategy = core.strategies[SID]
        order = strategy.order_factory.market(
            strategy.instrument_id, OrderSide.SELL, Quantity.from_int(30_000)
        )
        core.gate._exits.clear()
        strategy.submit_order(order)  # not through the base class: it isn't tracked

    s = session(tmp_path, [[IN, "buy", 50_000]], at=[(IN + 5, late_fill)])
    assert s.fills()[:3] == [("buy", 50_000), ("sell", 30_000), ("sell", 20_000)]
    assert s.core.contexts[SID].blocked["fill for an order counted as over"] == 1
    assert s.position() == 0


def test_a_missing_conversion_quote_blocks_entries_in_the_node(tmp_path):
    r = h.runnable(tmp_path, params={"plan": [[IN, "buy", 10_000]]})
    s = h.run(h.start(tmp_path, [r], h.risk_config(SID), quotes=False))  # no USD/CAD quotes
    # Nothing can be measured in Canadian dollars without a USD/CAD quote, so nothing opens.
    assert s.fills() == [] and s.core.contexts[SID].blocked == {"risk: stale quote": 1}
    assert USDCAD.symbol in s.core.risk.events[-1].reason


# --- the NautilusTrader configuration -------------------------------------------------------------


def node_settings(**ibkr):
    from paper2prod.config import Settings

    paper = {"account_id": h.ACCOUNT, "restart_time": "13:00"} | ibkr
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "ibkr": {"paper": paper},
        }
    )


def test_a_shadow_forex_node_has_no_way_to_reach_ibkr_with_an_order(tmp_path):
    from paper2prod import gateway as gw
    from paper2prod.fx.build import fx_node_config
    from paper2prod.fx.pairs import Pair
    from paper2prod.node.build import has_ibkr_execution

    args = {
        "account": h.ACCOUNT,
        "pairs": [Pair.parse("EUR/USD")],
        "rate_pairs": [Pair.parse("EUR/USD"), USDCAD],
        "dirs": fx_dirs(tmp_path),
    }
    settings, risk = node_settings(), h.risk_config(SID)
    shadow = fx_node_config(settings, risk, mode="shadow", data="delayed", **args)
    assert not has_ibkr_execution(shadow) and list(shadow.exec_clients) == ["IDEALPRO"]
    sandbox = shadow.exec_clients["IDEALPRO"]
    assert sandbox.account_type == "MARGIN" and sandbox.base_currency is None
    assert sandbox.starting_balances == ["100000 CAD", "0 EUR", "0 USD"]  # the base currency
    assert shadow.exec_engine.reconciliation is False
    orders = fx_node_config(settings, risk, mode="orders", data="real-time", **args)
    assert has_ibkr_execution(orders) and orders.exec_clients["IB"].account_id == h.ACCOUNT
    # Its own client ID, quotes around the clock, and only its own pair at start-up.
    ids = settings.ibkr.paper.client_ids
    assert orders.data_clients["IB"].ibg_client_id == ids.fx_node != ids.node
    assert orders.exec_clients["IB"].ibg_client_id == ids.fx_node
    assert orders.data_clients["IB"].use_regular_trading_hours is False
    assert [str(i) for i in orders.exec_engine.reconciliation_instrument_ids] == [
        "EUR/USD.IDEALPRO"
    ]
    contracts = orders.data_clients["IB"].instrument_provider.load_contracts
    assert {(c.secType, c.exchange) for c in contracts} == {("CASH", "IDEALPRO")}
    with pytest.raises(gw.GatewayError, match="real-time"):
        fx_node_config(settings, risk, mode="orders", data="delayed", **args)
    with pytest.raises(gw.GatewayError):
        fx_node_config(
            settings, risk, mode="orders", data="real-time", **(args | {"account": "U1"})
        )
    with pytest.raises(ValueError, match="different client IDs"):
        node_settings(client_ids={"fx_node": 1})


def test_the_stock_node_reconciles_only_its_own_instruments_at_start_up(tmp_path):
    from paper2prod.config import RiskConfig
    from paper2prod.node.build import node_config
    from paper2prod.node.state import NodeDirs

    risk = RiskConfig.model_validate({"account": {"sizing_capital": "1000"}})
    config = node_config(
        node_settings(),
        risk,
        mode="orders",
        data="real-time",
        account=h.ACCOUNT,
        venues={"SPY": "XNAS"},
        contracts={},
        dirs=NodeDirs.under(tmp_path),
    )
    assert [str(i) for i in config.exec_engine.reconciliation_instrument_ids] == ["SPY.XNAS"]


# --- reconciliation -------------------------------------------------------------------------------


def recon(**over):
    from paper2prod.fx.reconcile import compare_fx

    fill = {
        "order_id": "O-1",
        "symbol": "EUR/USD",
        "con_id": 12087792,
        "side": "buy",
        "shares": 100_000,
        "value_quote": D("110000"),
        "cost_charged": D("3.00"),
        "cost_currency": "CAD",
    }
    execution = {
        "exec_id": "e1",
        "order_ref": "O-1:17",
        "account": h.ACCOUNT,
        "symbol": "EUR",
        "currency": "USD",
        "sec_type": "CASH",
        "con_id": 12087792,
        "side": "buy",
        "shares": D(100_000),
        "price": D("1.1"),
        "commission": D("3.00"),
        "commission_currency": "CAD",
    }
    args = {
        "session": h.SESSION,
        "mode": "orders",
        "at": datetime(2024, 5, 21, 21, 0, tzinfo=UTC),
        "account": h.ACCOUNT,
        "book_positions": {},
        "residue": {"USD": D("-22.44")},
        "contracts": {"EUR/USD": 12087792},
        "our_fills": [fill, fill | {"side": "sell", "value_quote": D("110050")}],
        "ib_executions": [
            execution,
            execution | {"exec_id": "e2", "side": "sell", "price": D("1.1005")},
        ],
        "ib_positions": [],
        "ib_cash": {"CAD": "1000000.00", "USD": "50.00"},
    }
    return compare_fx(**(args | over)), fill, execution


def test_executions_and_cash_are_the_record_and_the_virtual_position_only_a_note():
    rec, _fill, _execution = recon()
    assert rec.ok, [vars(r) for r in rec.rows if not r.ok]
    items = [r.item for r in rec.rows]
    assert items[0] == "Forex book flat" and "Forex order O-1" in items
    assert {"CAD cash change from forex today", "EUR cash change from forex today"} <= set(items)
    usd = next(r for r in rec.rows if r.item.startswith("USD cash"))
    assert (usd.ours, usd.ibkr) == ("50.00", "50.00")
    assert any("reported, not converted" in line for line in rec.info)  # the residue
    assert any("not compared" in line for line in rec.info)  # the shared account's cash
    # IBKR showing a pair position while our book is flat is a note, never a mismatch.
    virtual = [{"account": h.ACCOUNT, "sec_type": "CASH", "con_id": 12087792, "shares": D(7000)}]
    noted, _, _ = recon(ib_positions=virtual)
    assert noted.ok and any("cross-check only" in line for line in noted.info)


def test_what_does_not_reconcile():
    def bad(**over):
        rec, _, _ = recon(**over)
        return [r.item for r in rec.rows if not r.ok]

    _, fill, execution = recon()
    assert bad(book_positions={"EUR/USD": 5000}) == ["Forex book flat"]
    assert "Forex order O-1" in bad(ib_executions=[execution])  # IBKR saw half of it
    assert "Forex order O-9" in bad(our_fills=[fill, fill | {"order_id": "O-9", "side": "sell"}])
    # The same order in another contract: matched by contract ID, not by name alone.
    other = [
        execution | {"con_id": 999},
        execution | {"exec_id": "e2", "side": "sell", "con_id": 999},
    ]
    assert "Forex order O-1" in bad(ib_executions=other)
    # A commission IBKR charged in another amount or currency shows in that currency's cash.
    dearer = [execution | {"commission": D("9.00")}, execution | {"exec_id": "e2", "side": "sell"}]
    assert "CAD cash change from forex today" in bad(ib_executions=dearer)
    missing = [execution | {"commission": None}, execution | {"exec_id": "e2", "side": "sell"}]
    assert any("cash change" in item for item in bad(ib_executions=missing))
    # A stock execution on the same account is not forex's business.
    stock = execution | {"exec_id": "s1", "sec_type": "STK", "order_ref": "S-1:3", "symbol": "SPY"}
    sold = execution | {"exec_id": "e2", "side": "sell", "price": D("1.1005")}
    rec, _, _ = recon(ib_executions=[execution, sold, stock])
    assert rec.ok
    # Shadow: nothing was sent, so only the book is checked.
    shadow, _, _ = recon(mode="shadow", our_fills=None, ib_executions=None)
    assert shadow.ok and [r.item for r in shadow.rows] == ["Forex book flat"]

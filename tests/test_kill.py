"""The kill script: it works without the node, cancels first, and only ever reduces positions.

Everything runs against a fake IBKR session that records what was sent. No gateway is involved.
"""

import json
import random
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from paper2prod import gateway as gw
from paper2prod import kill
from paper2prod.cli import app as cli_app
from paper2prod.config import Settings
from paper2prod.node.session import node_dirs

ACCOUNT = "DU1234567"
NOW = datetime(2024, 5, 21, 15, 0, tzinfo=UTC)


def settings(tmp_path, **paper) -> Settings:
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "research": {"db_path": str(tmp_path / "data" / "p2p.db")},
            "ibkr": {"paper": {"account_id": ACCOUNT, **paper}, "manual_username": "second-user"},
        }
    )


class FakeIb:
    """A paper account's book. Orders placed are recorded and (unless told otherwise) fill.

    ``positions`` maps a symbol to shares, or to a dict with shares, currency, sec_type and
    con_id. ``before_place`` is called just before each closing order reaches the book, to play
    the part of a node that is still trading.
    """

    def __init__(self, positions=None, orders=None, **over):
        self.accounts_list = [ACCOUNT]
        self.rows: dict[int, dict] = {}  # con_id -> position row
        for n, (symbol, held) in enumerate((positions or {}).items(), start=1):
            row = dict(held) if isinstance(held, dict) else {"shares": held}
            row = {"symbol": symbol, "currency": "USD", "sec_type": "STK", "con_id": 7000 + n} | row
            self.rows[row["con_id"] or -n] = row
        self.other = {}  # positions of another account
        self.orders = list(orders or [])  # open orders: {"symbol", "action", "qty", "status"}
        self.cancel_clears = True
        self.fills = True
        self.fail: set[str] = set()
        self.calls: list[str] = []
        self.placed: list[tuple] = []
        self.cancelled: list[int] = []
        self.status: dict[int, str] = {}
        self.before_place = None
        self.closed = False
        self.__dict__.update(over)

    @property
    def book(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.rows.values():
            out[row["symbol"]] = out.get(row["symbol"], 0) + int(Decimal(str(row["shares"])))
        return out

    def _maybe_fail(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise gw.GatewayError(f"{name} failed")

    def accounts(self):
        self._maybe_fail("accounts")
        return list(self.accounts_list)

    def global_cancel(self):
        self._maybe_fail("global_cancel")
        if self.cancel_clears:
            self.orders = []

    def open_orders(self):
        self._maybe_fail("open_orders")
        return [dict(o) for o in self.orders]

    def positions_detail(self):
        self._maybe_fail("positions_detail")
        rows = [
            {**row, "account": ACCOUNT, "shares": Decimal(str(row["shares"]))}
            for row in self.rows.values()
        ]
        rows += [
            {
                "account": "DU7654321",
                "symbol": s,
                "sec_type": "STK",
                "currency": "USD",
                "con_id": 9000 + i,
                "shares": Decimal(n),
            }
            for i, (s, n) in enumerate(self.other.items())
        ]
        return rows

    def place_market(self, con_id, action, shares, account, ref):
        symbol = self.rows[con_id]["symbol"]
        self._maybe_fail(f"place:{symbol}")
        if self.before_place is not None:
            self.before_place(self, con_id)
        oid = 100 + len(self.placed)
        self.placed.append((symbol, action, shares, account, ref))
        if self.fills:
            row = self.rows[con_id]
            row["shares"] = Decimal(str(row["shares"])) + (shares if action == "BUY" else -shares)
            self.status[oid] = "Filled"
        else:
            self.status[oid] = "PreSubmitted"
        return oid

    def cancel(self, order_id):
        self._maybe_fail("cancel")
        self.cancelled.append(order_id)

    def wait_status(self, order_id, statuses, timeout):
        return self.status.get(order_id) if self.status.get(order_id) in statuses else None

    def order_progress(self, order_id):
        done = self.status.get(order_id) == "Filled"
        shares = self.placed[order_id - 100][2]
        return {"filled": Decimal(shares if done else 0), "price": Decimal("500.25") if done else 0}

    def order_messages(self, order_id):
        return []

    def close(self):
        self.closed = True


def run(ib, **kw):
    args = {"account": ACCOUNT, "symbols": ["SPY"], "cancel_wait": 0, "fill_wait": 0} | kw
    return kill.run_kill(ib, now=lambda: NOW, sleep=lambda s: None, **args)


def on_read(ib, method, nth, change):
    """Run ``change(ib)`` just before the nth call of ``ib.<method>``: something else trading
    between two of the kill's reads."""
    real, calls = getattr(ib, method), []

    def wrapped():
        calls.append(1)
        if len(calls) == nth:
            change(ib)
        return real()

    setattr(ib, method, wrapped)


WORKING_SELL = {"symbol": "SPY", "action": "SELL", "qty": 3, "status": "Submitted"}

# --- what it does ---------------------------------------------------------------------------------


def test_it_cancels_everything_then_closes_the_nodes_position():
    ib = FakeIb({"SPY": 3}, [WORKING_SELL])
    rep = run(ib)
    assert rep.ok and rep.cancel_sent
    assert ib.placed == [("SPY", "SELL", 3, ACCOUNT, kill.REF)]
    assert ib.book == {"SPY": 0}
    assert [s.step for s in rep.steps] == ["global cancel", "account", "open orders", "positions"]
    assert rep.closed[0].status == "Filled" and rep.closed[0].price == "500.25"
    assert "read again afterwards" in rep.steps[-1].detail
    assert rep.account == "DU•••4567"  # the report never carries the full account ID
    assert ACCOUNT not in json.dumps(kill.asdict(rep))


def test_the_global_cancel_is_sent_before_anything_else_is_read_or_placed():
    ib = FakeIb({"SPY": 3})
    run(ib)
    assert ib.calls[:2] == ["accounts", "global_cancel"]
    assert ib.calls.index("global_cancel") < ib.calls.index("positions_detail")


@pytest.mark.parametrize("broken", ["open_orders", "positions_detail", "place:SPY"])
def test_the_global_cancel_still_goes_out_when_a_later_step_fails(broken):
    ib = FakeIb({"SPY": 3}, fail={broken})
    rep = run(ib)
    assert rep.cancel_sent and "global_cancel" in ib.calls
    assert not rep.ok and any(not s.ok for s in rep.steps)


def test_a_failed_global_cancel_is_reported_and_nothing_is_sold_beside_a_working_order():
    ib = FakeIb({"SPY": 3}, [WORKING_SELL], fail={"global_cancel"})
    rep = run(ib)
    assert not rep.cancel_sent and not rep.ok
    assert ib.placed == []  # the sell is still working: a second one could oversell
    assert "still open" in rep.left[0]["why"]


def test_only_the_nodes_symbols_are_closed_unless_all_is_asked_for():
    ib = FakeIb({"SPY": 3, "QQQ": 7})
    rep = run(ib)
    assert ib.placed == [("SPY", "SELL", 3, ACCOUNT, kill.REF)] and ib.book["QQQ"] == 7
    assert rep.ok  # a position that isn't the node's is not a failure
    ib = FakeIb({"SPY": 3, "QQQ": 7})
    run(ib, close_all=True)
    assert sorted(p[0] for p in ib.placed) == ["QQQ", "SPY"] and ib.book == {"SPY": 0, "QQQ": 0}


def test_cancel_only_closes_nothing():
    ib = FakeIb({"SPY": 3}, [{**WORKING_SELL, "action": "BUY"}])
    rep = run(ib, cancel_only=True)
    assert rep.ok and ib.placed == [] and ib.book == {"SPY": 3}
    assert "positions_detail" not in ib.calls


def test_unknown_symbols_cancel_and_close_nothing_and_say_how_to_close_everything():
    ib = FakeIb({"SPY": 3})
    rep = run(ib, symbols=None)
    assert rep.cancel_sent and ib.placed == [] and not rep.ok
    assert "--all" in rep.steps[-1].detail and rep.left[0]["symbol"] == "SPY"
    ib = FakeIb({"SPY": 3})
    assert run(ib, symbols=None, close_all=True).ok and ib.book == {"SPY": 0}
    # With nothing held there is nothing to be unsure about.
    assert run(FakeIb({}), symbols=None).ok


def test_a_short_is_bought_back_by_exactly_its_size():
    ib = FakeIb({"SPY": -4})
    assert run(ib).ok
    assert ib.placed == [("SPY", "BUY", 4, ACCOUNT, kill.REF)] and ib.book == {"SPY": 0}


@pytest.mark.parametrize("status", ["PendingCancel", "Inactive", "", None, "Submitted"])
def test_a_symbol_with_an_order_still_open_is_left_alone(status):
    ib = FakeIb({"SPY": 3}, [{**WORKING_SELL, "status": status}])
    ib.cancel_clears = False  # the cancel isn't confirmed in time
    rep = run(ib)
    assert ib.placed == [] and not rep.ok
    assert rep.still_open and "could oversell" in rep.left[0]["why"]


def test_one_position_that_cannot_be_closed_does_not_stop_the_others():
    ib = FakeIb({"AAA": 1, "SPY": 3, "ZZZ": 2}, fail={"place:SPY"})
    rep = run(ib, symbols=["AAA", "SPY", "ZZZ"])
    assert [p[0] for p in ib.placed] == ["AAA", "ZZZ"]
    assert not rep.ok and [item["symbol"] for item in rep.left] == ["SPY"]


def test_options_fractions_and_other_accounts_are_never_touched():
    ib = FakeIb({"SPY": 3, "OPT": {"shares": 1, "sec_type": "OPT"}, "FRAC": "0.5"})
    ib.other = {"SPY": 100}
    rep = run(ib, close_all=True)
    assert ib.placed == [("SPY", "SELL", 3, ACCOUNT, kill.REF)]
    assert sorted(item["symbol"] for item in rep.left) == ["FRAC", "OPT"]


def test_an_order_that_does_not_fill_is_cancelled_and_reported_as_left():
    ib = FakeIb({"SPY": 3})
    ib.fills = False  # the market is closed
    rep = run(ib)
    assert not rep.ok and ib.cancelled == [100]  # not left to fill at tomorrow's open
    (left,) = rep.left
    assert left["symbol"] == "SPY" and left["shares"] == "3" and "still held" in left["why"]
    assert "not filled" in rep.closed[0].problem and "was cancelled" in rep.closed[0].problem
    assert rep.steps[-1].detail.startswith("0 of 1 closed, 1 left")


def test_a_second_run_finds_nothing_to_do():
    ib = FakeIb({"SPY": 3})
    run(ib)
    again = run(ib)
    assert again.ok and len(ib.placed) == 1
    assert again.steps[-1].detail.startswith("nothing to close")


# --- the exact contract, and a node that is still trading -----------------------------------------


def test_a_position_in_another_currency_is_closed_in_its_own_contract():
    """RY held in CAD and traded by the node: it is closed, by the contract IBKR reported it in
    (never by a US-dollar order built from the name, which would open a short elsewhere)."""
    seen = []
    ib = FakeIb({"RY": {"shares": 100, "currency": "CAD", "con_id": 4458}})
    real = ib.place_market
    ib.place_market = lambda con_id, *a: seen.append(con_id) or real(con_id, *a)
    rep = run(ib, symbols={"RY": [4458]})
    assert rep.ok and seen == [4458] and ib.book == {"RY": 0}
    assert run(FakeIb({"RY": {"shares": 100, "currency": "CAD"}}), close_all=True).ok


def test_the_same_name_in_another_listing_is_not_the_nodes():
    """The node trades the US listing of RY; the Canadian one is somebody else's position."""
    ib = FakeIb({"RY": {"shares": 5, "con_id": 1111}})
    ib.rows[2222] = {"symbol": "RY", "currency": "CAD", "sec_type": "STK", "con_id": 2222} | {
        "shares": 100
    }
    rep = run(ib, symbols={"RY": [1111]})
    assert rep.ok and [p[0:3] for p in ib.placed] == [("RY", "SELL", 5)]
    assert ib.rows[1111]["shares"] == 0 and ib.rows[2222]["shares"] == 100
    # Only the other listing held: nothing of the node's to close, and nothing is touched.
    other = FakeIb({"RY": {"shares": 100, "currency": "CAD", "con_id": 2222}})
    assert run(other, symbols={"RY": [1111]}).ok and other.placed == []


def test_a_symbol_held_in_two_listings_is_left_alone_when_the_nodes_contract_is_unknown():
    ib = FakeIb({"SPY": 3})
    ib.rows[8888] = {"symbol": "SPY", "currency": "USD", "sec_type": "STK", "con_id": 8888} | {
        "shares": 10
    }
    rep = run(ib)  # symbols=["SPY"]: the name only
    assert ib.placed == [] and not rep.ok
    assert len(rep.left) == 2 and all("more than one listing" in x["why"] for x in rep.left)
    # With --all there is nothing to be unsure about: each is closed in its own contract.
    assert run(ib, close_all=True).ok and ib.book == {"SPY": 0}


def test_the_closing_order_names_the_contract_ibkr_reported():
    seen = []
    ib = FakeIb({"SPY": 3})
    real = ib.place_market
    ib.place_market = lambda con_id, *a: seen.append(con_id) or real(con_id, *a)
    run(ib)
    assert seen == [7001]
    no_id = FakeIb({"SPY": {"shares": 3, "con_id": 0}})
    rep = run(no_id)
    assert not rep.ok and no_id.placed == [] and "no contract ID" in rep.left[0]["why"]


def test_a_position_that_changed_since_the_first_read_is_not_sold_at_the_old_size():
    """The node sold 2 of the 3 between the kill's two reads: selling 3 would go short."""
    ib = FakeIb({"SPY": 3})
    on_read(ib, "positions_detail", 2, lambda ib: ib.rows[7001].update(shares=1))
    rep = run(ib)
    assert ib.placed == [] and ib.book == {"SPY": 1} and not rep.ok
    assert "changed from 3 to 1" in rep.left[0]["why"]


def test_a_position_closed_by_something_else_in_the_meantime_needs_no_order():
    ib = FakeIb({"SPY": 3})  # the node's own flatten got there first
    on_read(ib, "positions_detail", 2, lambda ib: ib.rows[7001].update(shares=0))
    rep = run(ib)
    assert ib.placed == [] and rep.ok


def test_an_order_that_appears_just_before_the_close_stops_it():
    ib = FakeIb({"SPY": 3})  # the node re-sent its exit after the global cancel
    on_read(ib, "open_orders", 2, lambda ib: ib.orders.append(dict(WORKING_SELL)))
    rep = run(ib)
    assert ib.placed == [] and not rep.ok and "still open" in rep.left[0]["why"]


def test_a_sell_that_slips_in_at_the_last_instant_is_reported_not_called_complete():
    """The one race the kill can't close: the final read still tells you the account is short."""

    def node_sells_too(ib, con_id):
        ib.rows[con_id]["shares"] = Decimal(str(ib.rows[con_id]["shares"])) - 3

    ib = FakeIb({"SPY": 3}, before_place=node_sells_too)
    rep = run(ib)
    assert ib.book == {"SPY": -3} and not rep.ok
    assert "CHANGED SIGN" in rep.left[0]["why"] and rep.left[0]["shares"] == "-3"


def test_positions_that_cannot_be_read_again_afterwards_make_it_incomplete():
    ib = FakeIb({"SPY": 3})

    def fail(ib):
        raise gw.GatewayError("timed out")

    on_read(ib, "positions_detail", 3, fail)
    rep = run(ib)
    assert ib.book == {"SPY": 0} and not rep.ok
    assert "could NOT be read again" in rep.steps[-1].detail


# --- paper only -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reported, configured",
    [
        (["U7654321"], ACCOUNT),
        ([ACCOUNT, "U7654321"], ACCOUNT),
        (["DU7654321"], ACCOUNT),
        ([ACCOUNT], None),
        ([], ACCOUNT),
    ],
)
def test_no_position_is_closed_off_the_configured_paper_account(reported, configured):
    ib = FakeIb({"SPY": 3}, accounts_list=reported)
    rep = run(ib, account=configured)
    assert ib.placed == [] and not rep.ok and "positions_detail" not in ib.calls
    paper_login = bool(reported) and all(a.startswith("DU") for a in reported)
    # A paper-only login is still cancelled, whatever settings say about the account: a typo
    # in the account ID must not hold the cancel back. Any live account, and nothing is sent.
    assert rep.cancel_sent is paper_login
    assert ("global_cancel" in ib.calls) is paper_login
    assert "7654321" not in json.dumps(kill.asdict(rep))


@pytest.mark.parametrize("paper", [{"port": 4001}, {"host": "10.0.0.5"}])
def test_settings_cannot_point_the_kill_at_anything_but_the_paper_gateway(tmp_path, paper):
    with pytest.raises(ValueError):
        settings(tmp_path, **paper)


def test_the_real_session_refuses_live_before_connecting(monkeypatch, tmp_path):
    monkeypatch.setenv("P2P_ENV", "live")
    with pytest.raises(gw.GatewayError, match="only 'paper'"):
        kill.kill(settings(tmp_path), tmp_path)
    monkeypatch.delenv("P2P_ENV")
    with pytest.raises(gw.GatewayError, match="only the paper port"):
        gw.ib_session("127.0.0.1", 4001, 2)


def test_the_real_closing_order_carries_the_account_and_the_contract_id(monkeypatch):
    """The real session's place_market, with ibapi's socket stubbed out."""
    from ibapi.client import EClient

    sent = []
    monkeypatch.setattr(gw, "port_open", lambda host, port: True)
    monkeypatch.setattr(EClient, "connect", lambda self, host, port, cid: self.nextValidId(40))
    monkeypatch.setattr(EClient, "run", lambda self: None)
    monkeypatch.setattr(EClient, "isConnected", lambda self: False)
    monkeypatch.setattr(EClient, "reqIds", lambda self, n: self.wrapper.nextValidId(41))
    monkeypatch.setattr(
        EClient,
        "placeOrder",
        lambda self, oid, contract, order: sent.append((oid, contract, order)),
    )
    monkeypatch.setattr(gw.time, "sleep", lambda s: None)
    session = gw.ib_session("127.0.0.1", 4002, 2)
    oid = session.place_market(756733, "SELL", 3, ACCOUNT, kill.REF)
    ((sent_id, contract, order),) = sent
    assert sent_id == oid == 41
    assert (contract.conId, contract.exchange, contract.symbol) == (756733, "SMART", "")
    assert (order.action, order.orderType, order.totalQuantity) == ("SELL", "MKT", 3)
    assert (order.account, order.orderRef, order.tif) == (ACCOUNT, kill.REF, "DAY")
    for bad in ((0, "SELL", 3, ACCOUNT), (1, "SHORT", 3, ACCOUNT), (1, "SELL", 0, ACCOUNT)):
        with pytest.raises(gw.GatewayError):
            session.place_market(*bad, kill.REF)
    with pytest.raises(gw.GatewayError):
        session.place_market(1, "SELL", 3, "", kill.REF)
    assert len(sent) == 1
    # A status for another client's order with the same number is not taken for ours.
    session.ib.orderStatus(41, "Cancelled", 0, 3, 0.0, 1, 0, 0.0, 1, "", 0.0)  # client 1
    assert session.ib.status.get(41) is None
    session.ib.orderStatus(41, "Filled", 3, 0, 500.25, 1, 0, 500.25, 2, "", 0.0)  # ours
    assert session.order_progress(41)["filled"] == Decimal("3")


# --- it only reduces ------------------------------------------------------------------------------


def test_property_every_order_is_opposite_to_its_position_and_no_larger():
    """Random books (other currencies, options, a node trading between the kill's reads):
    every order placed is opposite to the position as it stood when the order went, exactly its
    size, a stock, in scope; and a kill that calls itself complete left nothing."""
    rng = random.Random(4002)
    names = ["AAA", "BBB", "CCC", "DDD", "SPY", "QQQ"]
    for _ in range(600):
        book = {
            s: {
                "shares": rng.randint(-50, 50),
                "currency": rng.choice(["USD", "USD", "USD", "CAD"]),
                "sec_type": rng.choice(["STK", "STK", "STK", "OPT"]),
            }
            for s in rng.sample(names, rng.randint(0, 6))
        }
        ib = FakeIb(book)
        ib.other = {"SPY": rng.randint(1, 50)}
        ib.fills = rng.random() < 0.8
        if rng.random() < 0.3:  # a node that trades something between two reads

            def meddle(ib, rng=rng):
                if ib.rows:
                    row = rng.choice(list(ib.rows.values()))
                    row["shares"] = int(Decimal(str(row["shares"]))) + rng.randint(-5, 5)

            on_read(ib, "positions_detail", rng.randint(2, 4), meddle)
        symbols = rng.choice([None, rng.sample(names, rng.randint(0, 6))])
        close_all = rng.random() < 0.3
        seen: list[tuple] = []
        place = ib.place_market

        def record(con_id, action, shares, account, ref, ib=ib, seen=seen, place=place):
            held_now = int(Decimal(str(ib.rows[con_id]["shares"])))
            seen.append((con_id, action, shares, account, held_now))
            return place(con_id, action, shares, account, ref)

        ib.place_market = record
        rep = run(ib, symbols=symbols, close_all=close_all, cancel_only=rng.random() < 0.1)
        assert len({s[0] for s in seen}) == len(seen)  # one order per contract at most
        for con_id, action, shares, account, held_now in seen:
            row = ib.rows[con_id]
            assert account == ACCOUNT and row["sec_type"] == "STK"
            assert shares == abs(held_now) and held_now != 0  # the size just read, exactly
            assert action == ("SELL" if held_now > 0 else "BUY")
            assert close_all or row["symbol"] in (symbols or [])
        if rep.ok:
            for con_id, *_rest in seen:
                assert int(Decimal(str(ib.rows[con_id]["shares"]))) == 0


# --- independent of the node ----------------------------------------------------------------------


def test_the_kill_script_loads_nothing_from_the_node_or_nautilus(tmp_path):
    code = (
        "import sys\n"
        "from paper2prod import kill\n"
        "from paper2prod.cli import app\n"
        "import typer.main\n"
        "typer.main.get_command(app).commands['kill']\n"
        "bad = [m for m in sys.modules if m.startswith(('nautilus_trader', 'paper2prod.node',"
        " 'paper2prod.backtest', 'paper2prod.promotion', 'paper2prod.strategy'))]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout


def test_it_uses_its_own_client_id_and_the_same_folder_as_the_node(tmp_path):
    s = settings(tmp_path)
    ids = s.ibkr.paper.client_ids
    assert ids.kill not in (ids.node, ids.check)
    assert kill.fallback_client_id(ids) not in (ids.node, ids.kill, ids.check)
    assert kill.node_root(s, tmp_path) == node_dirs(s, tmp_path).root
    with pytest.raises(ValueError):
        settings(tmp_path, client_ids={"node": 1, "kill": 1, "check": 9})


@pytest.mark.parametrize(
    "wreck",
    [
        lambda root: None,  # the node never ran: no files at all
        lambda root: (root / "state.json").write_text("{corrupt"),
        lambda root: (root / "heartbeat.json").write_text('{"ts": "2020-01-01T00:00:00+00:00"}'),
        lambda root: (
            (root / "events").mkdir() or (root / "events" / "x.jsonl").write_bytes(b"\xff")
        ),
        lambda root: (root / "kill.json").write_text("not json"),
    ],
)
def test_it_runs_whatever_state_the_node_left_behind(tmp_path, wreck):
    s = settings(tmp_path)
    root = kill.node_root(s, tmp_path)
    root.mkdir(parents=True)
    wreck(root)
    kill.remember_symbols(root, ["SPY"])
    ib = FakeIb({"SPY": 3})
    opened = []
    rep = kill.kill(s, tmp_path, open_session=lambda cid: opened.append(cid) or ib, now=lambda: NOW)
    assert rep.ok and ib.book == {"SPY": 0} and ib.closed and opened == [2]
    assert kill.read_marker(root) == (NOW, True) and rep.steps[0].step == "marker"
    saved = json.loads(next((root / "kills").glob("*.json")).read_text())
    assert saved["ok"] is True and ACCOUNT not in json.dumps(saved)
    assert saved["at"] == NOW.isoformat()  # the report and the marker name the same moment


def test_the_marker_is_left_even_when_the_gateway_cannot_be_reached(tmp_path):
    s = settings(tmp_path)

    def nothing_answers(client_id):
        raise gw.GatewayError("nothing answers on 127.0.0.1:4002")

    with pytest.raises(gw.GatewayError):
        kill.kill(s, tmp_path, open_session=nothing_answers, now=lambda: NOW)
    assert kill.fired_at(kill.node_root(s, tmp_path)) == NOW  # the node stops regardless


def test_the_kill_goes_on_when_the_marker_cannot_be_written(tmp_path):
    """A full or read-only disk may be why the node went wrong: the cancel must still go out."""
    s = settings(tmp_path)
    (tmp_path / "data").write_text("a file where the data folder should be")
    ib = FakeIb({"SPY": 3})
    rep = kill.kill(s, tmp_path, close_all=True, open_session=lambda cid: ib, now=lambda: NOW)
    assert "global_cancel" in ib.calls and ib.book == {"SPY": 0}
    assert not rep.ok and not rep.steps[0].ok and "MAY KEEP TRADING" in rep.steps[0].detail


def test_a_client_id_still_held_by_a_hung_connection_does_not_stop_the_kill(tmp_path):
    s = settings(tmp_path)
    kill.remember_symbols(kill.node_root(s, tmp_path), ["SPY"])
    ib, tried = FakeIb({"SPY": 3}), []

    def open_session(client_id):
        tried.append(client_id)
        if client_id == 2:
            raise gw.ClientIdInUse("IBKR client ID 2 is already connected")
        return ib

    assert kill.kill(s, tmp_path, open_session=open_session, now=lambda: NOW).ok
    assert tried == [2, 1002] and ib.book == {"SPY": 0}


def test_cancel_only_leaves_a_marker_that_lets_the_node_keep_its_flatten(tmp_path):
    s = settings(tmp_path)
    kill.kill(s, tmp_path, cancel_only=True, open_session=lambda cid: FakeIb({}), now=lambda: NOW)
    assert kill.read_marker(kill.node_root(s, tmp_path)) == (NOW, False)


# --- the symbols list and the marker --------------------------------------------------------------


def test_the_symbols_record_only_grows_and_an_unreadable_one_is_unknown(tmp_path):
    assert kill.read_symbols(tmp_path) is None
    kill.remember_symbols(tmp_path, ["SPY"])
    kill.remember_symbols(tmp_path, {"QQQ": 320227571, "SPY": None})
    assert kill.read_symbols(tmp_path) == {"QQQ": [320227571], "SPY": []}
    kill.remember_symbols(tmp_path, {"SPY": 756733, "QQQ": 320227571})
    kill.remember_symbols(tmp_path, ["SPY"])  # a later start without the ID loses nothing
    assert kill.read_symbols(tmp_path) == {"QQQ": [320227571], "SPY": [756733]}
    kill.symbols_path(tmp_path).write_text('["SPY", "QQQ"]')  # an older, names-only record
    assert kill.read_symbols(tmp_path) == {"QQQ": [], "SPY": []}
    for junk in ("{", '{"SPY": 1}', '["SPY", 3]', '[""]', '{"SPY": ["x"]}', '{"SPY": [true]}'):
        kill.symbols_path(tmp_path).write_text(junk)
        assert kill.read_symbols(tmp_path) is None


def test_an_unreadable_marker_counts_as_a_kill_that_only_stops_buys(tmp_path):
    assert kill.read_marker(tmp_path) is None and kill.fired_at(tmp_path) is None
    kill.marker_path(tmp_path).write_text("garbage")
    at, closes = kill.read_marker(tmp_path)
    assert at is not None and closes is False  # the node keeps its own flatten
    kill.marker_path(tmp_path).write_text('{"at": "2024-05-21T15:00:00"}')  # no zone: UTC
    assert kill.read_marker(tmp_path) == (NOW, True)


# --- the self-test --------------------------------------------------------------------------------


def test_the_self_test_only_reads():
    for ib in (FakeIb({"SPY": 3}), FakeIb({}, [WORKING_SELL])):
        ok, detail = kill.self_test(ib, ACCOUNT)
        assert ok and "own client ID" in detail
        assert ib.calls == ["accounts", "open_orders", "positions_detail"]  # no cancel, no order
        assert ib.placed == [] and len(ib.orders) in (0, 1)
    assert "1 open orders" in kill.self_test(FakeIb({}, [WORKING_SELL]), ACCOUNT)[1]
    for broken in (FakeIb(fail={"open_orders"}), FakeIb(accounts_list=["U1"])):
        assert kill.self_test(broken, ACCOUNT)[0] is False


# --- CLI ------------------------------------------------------------------------------------------


def cli(tmp_path, monkeypatch, ib, *args, text=None):
    s = settings(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NTFY_SERVER", raising=False)
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: s)

    def session(host, port, client_id, timeout=15.0):
        assert (host, port, client_id) == ("127.0.0.1", 4002, 2)
        if ib is None:
            raise gw.GatewayError("nothing answers on 127.0.0.1:4002")
        return ib

    monkeypatch.setattr(gw, "ib_session", session)
    return CliRunner().invoke(cli_app, ["kill", *args], input=text)


def test_cli_asks_first_and_does_nothing_on_no_or_without_a_terminal(tmp_path, monkeypatch):
    for answer in ("n\n", None):
        ib = FakeIb({"SPY": 3})
        res = cli(tmp_path, monkeypatch, ib, text=answer)
        assert res.exit_code == 1 and ib.calls == []
        assert kill.fired_at(kill.node_root(settings(tmp_path), tmp_path)) is None


def test_cli_kills_reports_each_step_and_never_prints_the_account(tmp_path, monkeypatch):
    root = kill.node_root(settings(tmp_path), tmp_path)
    kill.remember_symbols(root, ["SPY"])
    (root / "state.json").write_text("{}")  # a node has run from this folder
    ib = FakeIb({"SPY": 3})
    res = cli(tmp_path, monkeypatch, ib, "--yes")
    assert res.exit_code == 0, res.output
    assert "SELL 3 SPY: filled 3 at 500.25" in res.output and "Kill complete" in res.output
    assert "sends no more orders today" in res.output and "no phone alert" in res.output
    assert "PAPER" in res.output and ACCOUNT not in res.output
    last = cli(tmp_path, monkeypatch, ib, "--last")
    assert '"ok": true' in last.output


def test_cli_warns_when_no_node_has_run_from_this_folder(tmp_path, monkeypatch):
    res = cli(tmp_path, monkeypatch, FakeIb({}), "--yes", "--cancel-only")
    assert res.exit_code == 0 and "WARNING  no node files under" in res.output
    assert "sends no more" not in res.output


def test_cli_points_to_ibkr_mobile_when_the_gateway_is_down(tmp_path, monkeypatch):
    res = cli(tmp_path, monkeypatch, None, "--yes")
    assert res.exit_code == 1 and "IBKR Mobile" in res.output and "second-user" in res.output


def test_cli_incomplete_kill_exits_non_zero(tmp_path, monkeypatch):
    res = cli(tmp_path, monkeypatch, FakeIb({"SPY": 3}), "--yes")  # no symbols list was written
    assert res.exit_code == 1 and "INCOMPLETE" in res.output and "--all" in res.output
    both = cli(tmp_path, monkeypatch, FakeIb({}), "--yes", "--all", "--cancel-only")
    assert both.exit_code == 1


def test_cli_self_test_reads_only(tmp_path, monkeypatch):
    ib = FakeIb({}, [WORKING_SELL])
    res = cli(tmp_path, monkeypatch, ib, "--self-test")
    assert res.exit_code == 0 and "own client ID" in res.output and ib.closed
    assert "global_cancel" not in ib.calls and len(ib.orders) == 1

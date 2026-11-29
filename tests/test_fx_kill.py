"""The kill script's forex rule set: it closes a pair only where the forex node's book and
IBKR's own figure agree, for the smaller of the two, and it never opens or enlarges anything.
The stock rule beside it is unchanged and never sees a forex position."""

import json
import random
from decimal import Decimal

import pytest

from paper2prod import kill
from paper2prod.fx import kill as fx_kill

from .test_kill import ACCOUNT, NOW, FakeIb, settings

EURUSD, USDCAD, EURGBP = 12087792, 15016062, 12087797
SCOPE = {"EUR/USD": [EURUSD], "USD/CAD": [USDCAD]}


class FakeFxIb(FakeIb):
    """The paper account with forex rows. ``fx`` maps a pair to IBKR's own pair position."""

    def __init__(self, fx=None, positions=None, **over):
        super().__init__(positions, **over)
        ids = {"EUR/USD": EURUSD, "USD/CAD": USDCAD, "GBP/USD": 12345, "EUR/GBP": EURGBP}
        for pair, units in (fx or {}).items():
            base, quote = pair.split("/")
            self.rows[ids[pair]] = {
                "symbol": base,
                "currency": quote,
                "sec_type": "CASH",
                "con_id": ids[pair],
                "shares": units,
            }
        self.fx_placed: list[tuple] = []
        self.echo_own_orders = False

    def place_fx_market(self, con_id, action, units, account, ref):
        self._maybe_fail(f"fxplace:{con_id}")
        if self.before_place is not None:
            self.before_place(self, con_id)
        oid = 100 + len(self.placed)
        self.placed.append((con_id, action, units, account, ref))
        self.fx_placed.append((con_id, action, units))
        if self.echo_own_orders:
            # As IBKR does: the placing client is sent its own order back as an open order.
            row = self.rows[con_id]
            self.orders.append(
                {"id": oid, "symbol": row["symbol"], "con_id": con_id, "status": "Submitted"}
            )
        if self.fills:
            row = self.rows[con_id]
            row["shares"] = Decimal(str(row["shares"])) + (units if action == "BUY" else -units)
            self.status[oid] = "Filled"
        else:
            self.status[oid] = "PreSubmitted"
        return oid

    def account_summary(self):
        return [
            (ACCOUNT, "TotalCashValue", "999000.00", "CAD"),
            (ACCOUNT, "TotalCashValue", "-41.20", "USD"),
        ]

    def units(self, con_id=EURUSD) -> Decimal:
        return Decimal(str(self.rows[con_id]["shares"])) if con_id in self.rows else Decimal(0)


def project(tmp_path, book=None, scope=SCOPE, stock=None):
    """Write what the nodes leave behind: the forex node's book and contracts, and the stock
    node's symbols."""
    root = tmp_path / "data" / "node"
    (root / "paper-fx").mkdir(parents=True, exist_ok=True)
    (root / "paper").mkdir(parents=True, exist_ok=True)
    if scope is not None:
        (root / "paper-fx" / "kill-symbols.json").write_text(json.dumps(scope))
    if book is not None:
        data = {"base": "CAD", "balances": {"CAD": "100000"}, "positions": book}
        (root / "paper-fx" / "book.json").write_text(json.dumps(data))
    if stock is not None:
        (root / "paper" / "kill-symbols.json").write_text(json.dumps(stock))
    return settings(tmp_path)


def run(tmp_path, ib, **kw):
    return kill.kill(
        kw.pop("settings"), tmp_path, open_session=lambda cid: ib, now=lambda: NOW, **kw
    )


def step(rep, name):
    return next(s for s in rep.steps if s.step == name)


# --- what it closes -------------------------------------------------------------------------------


@pytest.mark.parametrize("held, action", [(100_000, "SELL"), (-100_000, "BUY")])
def test_a_pair_the_book_and_ibkr_agree_on_is_closed_in_its_own_contract(tmp_path, held, action):
    s = project(tmp_path, book={"EUR/USD": held})
    ib = FakeFxIb({"EUR/USD": held})
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [(EURUSD, action, 100_000)] and ib.units() == 0
    assert ib.placed[0][3:] == (ACCOUNT, fx_kill.FX_REF)
    assert rep.ok and step(rep, "forex positions").detail.startswith("1 of 1 closed")
    # What the trades left in other currencies is reported, and nothing converts it.
    cash = step(rep, "cash balances")
    assert "USD -41.20" in cash.detail and "nothing is converted" in cash.detail
    # The global cancel went out before any forex order.
    assert ib.calls.index("global_cancel") < ib.calls.index(f"fxplace:{EURUSD}")


def test_where_the_sizes_differ_the_smaller_is_closed_and_the_rest_reported(tmp_path):
    s = project(tmp_path, book={"EUR/USD": 100_000})
    ib = FakeFxIb({"EUR/USD": 60_000})  # IBKR shows less: close 60,000, which leaves it at zero
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [(EURUSD, "SELL", 60_000)] and ib.units() == 0 and rep.ok
    s = project(tmp_path / "b", book={"EUR/USD": 60_000})
    ib = FakeFxIb({"EUR/USD": 100_000})  # IBKR shows more than the node ever recorded
    rep = run(tmp_path / "b", ib, settings=s)
    assert ib.fx_placed == [(EURUSD, "SELL", 60_000)] and ib.units() == 40_000
    assert not rep.ok and rep.left[0]["symbol"] == "EUR/USD" and "still held" in rep.left[0]["why"]


@pytest.mark.parametrize(
    "book, ibkr, why",
    [
        ({"EUR/USD": 100_000}, {}, "IBKR shows no pair position"),
        ({}, {"EUR/USD": 100_000}, "the forex node's book shows none"),
        ({"EUR/USD": 100_000}, {"EUR/USD": -100_000}, "they disagree"),
        ({"EUR/USD": 100_000}, {"EUR/USD": "100000.5"}, "fractional"),
    ],
)
def test_where_the_two_figures_do_not_agree_nothing_is_sent(tmp_path, book, ibkr, why):
    s = project(tmp_path, book=book)
    ib = FakeFxIb(ibkr)
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [] and not rep.ok
    assert rep.left[0]["symbol"] == "EUR/USD" and why in rep.left[0]["why"]
    assert rep.cancel_sent  # the orders were still cancelled


def test_what_stops_a_close(tmp_path):
    def left(ib, **project_kw):
        nonlocal n
        n += 1
        s = project(tmp_path / str(n), **({"book": {"EUR/USD": 100_000}} | project_kw))
        rep = run(tmp_path / str(n), ib, settings=s)
        assert ib.fx_placed == [] and not rep.ok
        return rep

    n = 0
    working = {"symbol": "EUR", "con_id": EURUSD, "status": "Submitted"}
    rep = left(FakeFxIb({"EUR/USD": 100_000}, orders=[working], cancel_clears=False))
    assert "still open" in rep.left[0]["why"]
    rep = left(FakeFxIb({"EUR/USD": 100_000}), scope={"EUR/USD": []})
    assert "contract for it isn't on record" in rep.left[0]["why"]
    # The forex node's files can't be read: nothing is closed on a guess.
    bad = left(FakeFxIb({"EUR/USD": 100_000}), scope=None)
    (tmp_path / str(n) / "data/node/paper-fx/kill-symbols.json").write_text("not json")
    assert "can't be read" in step(bad, "forex positions").detail or bad.left
    s = project(tmp_path / "corrupt", book={"EUR/USD": 100_000})
    (tmp_path / "corrupt/data/node/paper-fx/book.json").write_text("{not json")
    ib = FakeFxIb({"EUR/USD": 100_000})
    rep = run(tmp_path / "corrupt", ib, settings=s)
    assert ib.fx_placed == [] and "book can't be read" in rep.left[0]["why"]


def test_ibkrs_figure_changing_while_the_kill_runs_stops_the_close(tmp_path):
    s = project(tmp_path, book={"EUR/USD": 100_000})
    ib = FakeFxIb({"EUR/USD": 100_000})
    real, calls = ib.positions_detail, []

    def moving():
        calls.append(1)
        if len(calls) == 3:  # the stock rule's read, the forex rule's first, then just before
            ib.rows[EURUSD]["shares"] = 40_000
        return real()

    ib.positions_detail = moving
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [] and "changed from 100000 to 40000" in rep.left[0]["why"]


def test_an_order_that_does_not_fill_is_cancelled_and_reported(tmp_path):
    s = project(tmp_path, book={"EUR/USD": -50_000})
    ib = FakeFxIb({"EUR/USD": -50_000}, fills=False)
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [(EURUSD, "BUY", 50_000)] and ib.cancelled == [100]
    assert not rep.ok and rep.left[0]["symbol"] == "EUR/USD"


def test_cancel_only_and_a_wrong_account_send_no_forex_order(tmp_path):
    s = project(tmp_path, book={"EUR/USD": 100_000})
    ib = FakeFxIb({"EUR/USD": 100_000})
    run(tmp_path, ib, settings=s, cancel_only=True)
    assert ib.fx_placed == [] and "global_cancel" in ib.calls
    other = FakeFxIb({"EUR/USD": 100_000}, accounts_list=["DU7654321"])
    rep = run(tmp_path, other, settings=s)
    assert other.fx_placed == [] and not rep.ok and "global_cancel" in other.calls
    live = FakeFxIb({"EUR/USD": 100_000}, accounts_list=["U1234567"])
    run(tmp_path, live, settings=s)
    assert live.fx_placed == [] and "global_cancel" not in live.calls  # not a paper login


# --- the two rule sets, side by side --------------------------------------------------------------


def test_stocks_and_forex_are_each_closed_by_their_own_rule(tmp_path):
    s = project(tmp_path, book={"EUR/USD": 100_000}, stock={"SPY": [7001]})
    ib = FakeFxIb({"EUR/USD": 100_000, "GBP/USD": 5_000}, positions={"SPY": 10})
    rep = run(tmp_path, ib, settings=s)
    assert ("SPY", "SELL", 10, ACCOUNT, kill.REF) in ib.placed  # the stock rule, as before
    assert ib.fx_placed == [(EURUSD, "SELL", 100_000)]
    assert ib.book["SPY"] == 0 and ib.units() == 0 and rep.ok
    assert ib.units(12345) == 5_000  # a pair the forex node doesn't trade is not its to close
    assert [s.step for s in rep.steps if s.step.endswith("positions")] == [
        "positions",
        "other forex positions",
        "forex positions",
    ]
    assert "GBP/USD 5000" in step(rep, "other forex positions").detail  # said, never touched
    # The forex node didn't see the kill's fill: the report says how to set its book flat.
    assert "p2p node --asset fx reconcile --clear" in step(rep, "forex book").detail


def test_the_stock_rule_never_sees_a_forex_row_even_with_all(tmp_path):
    s = project(tmp_path, book={"EUR/USD": 100_000}, stock={"SPY": [7001]})
    ib = FakeFxIb({"EUR/USD": 100_000}, positions={"SPY": 10})
    rep = run(tmp_path, ib, settings=s, close_all=True)
    assert rep.ok and not any("stocks only" in str(item.get("why")) for item in rep.left)
    assert sorted(c.symbol for c in rep.closed) == ["EUR/USD", "SPY"]
    # With no forex node on the machine at all, the kill is what it always was.
    plain = settings(tmp_path / "plain")
    (tmp_path / "plain/data/node/paper").mkdir(parents=True)
    (tmp_path / "plain/data/node/paper/kill-symbols.json").write_text(json.dumps({"SPY": [7001]}))
    ib = FakeFxIb({}, positions={"SPY": 10})
    rep = run(tmp_path / "plain", ib, settings=plain)
    assert (
        rep.ok and ib.fx_placed == [] and "nothing to close" in step(rep, "forex positions").detail
    )


# --- the property ---------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_whatever_the_book_and_ibkr_say_the_kill_only_ever_reduces(tmp_path, seed):
    rng = random.Random(seed)
    sizes = [0, 0, 10_000, 60_000, 100_000, -10_000, -60_000, -100_000]
    book = {p: rng.choice(sizes) for p in ("EUR/USD", "USD/CAD")}
    ibkr = {p: rng.choice(sizes) for p in ("EUR/USD", "USD/CAD")}
    s = project(tmp_path, book={p: u for p, u in book.items() if u})
    ib = FakeFxIb({p: u for p, u in ibkr.items() if u}, fills=rng.random() < 0.8)
    rep = run(tmp_path, ib, settings=s)
    for pair, con_id in (("EUR/USD", EURUSD), ("USD/CAD", USDCAD)):
        before, after = Decimal(ibkr[pair]), ib.units(con_id)
        assert abs(after) <= abs(before) and before * after >= 0  # smaller, never through zero
        placed = [u for c, _a, u in ib.fx_placed if c == con_id]
        assert sum(placed) <= min(abs(book[pair]), abs(ibkr[pair]))
    flat = all(ib.units(c) == 0 for c in (EURUSD, USDCAD))
    agreed = all(not book[p] or book[p] * ibkr[p] > 0 for p in book) and all(
        not ibkr[p] or book[p] for p in book
    )
    if rep.ok:
        assert flat or not agreed
        assert flat  # a report that says ok means IBKR shows nothing left in the node's pairs


# --- found by the review --------------------------------------------------------------------------


def test_two_pairs_with_the_same_first_currency_are_both_closed(tmp_path):
    """The kill's own closing order for EUR/USD comes back from IBKR as an open order in "EUR".
    It must not be taken for somebody else's order in EUR/GBP."""
    scope = SCOPE | {"EUR/GBP": [EURGBP]}
    s = project(tmp_path, book={"EUR/USD": 100_000, "EUR/GBP": 50_000}, scope=scope)
    ib = FakeFxIb({"EUR/USD": 100_000, "EUR/GBP": 50_000})
    ib.echo_own_orders = True
    rep = run(tmp_path, ib, settings=s)
    assert sorted(ib.fx_placed) == [(EURUSD, "SELL", 100_000), (EURGBP, "SELL", 50_000)]
    assert ib.units(EURUSD) == 0 and ib.units(EURGBP) == 0 and rep.ok


def test_a_forex_position_outside_the_nodes_contracts_is_always_said(tmp_path):
    s = project(tmp_path, book={})
    rep = run(tmp_path, FakeFxIb({"GBP/USD": 5_000}), settings=s)
    assert rep.ok and "GBP/USD 5000" in step(rep, "other forex positions").detail
    # With --all it is something the kill was asked to deal with and didn't: not ok.
    ib = FakeFxIb({"GBP/USD": 5_000})
    rep = run(tmp_path, ib, settings=s, close_all=True)
    assert not rep.ok and ib.fx_placed == [] and rep.left[0]["symbol"] == "GBP/USD"
    # A forex folder with no contracts file and no book, and IBKR holding a pair: said too.
    bare = project(tmp_path / "bare", scope=None)
    ib = FakeFxIb({"EUR/USD": 100_000})
    rep = run(tmp_path / "bare", ib, settings=bare)
    assert ib.fx_placed == [] and "EUR/USD 100000" in step(rep, "other forex positions").detail


def test_files_that_do_not_make_sense_close_nothing(tmp_path):
    twice = {"EUR/USD": [EURUSD], "USD/CAD": [EURUSD]}  # one contract under two pairs
    s = project(tmp_path, book={"EUR/USD": 100_000, "USD/CAD": 100_000}, scope=twice)
    ib = FakeFxIb({"EUR/USD": 100_000})
    rep = run(tmp_path, ib, settings=s)
    assert ib.fx_placed == [] and not rep.ok
    assert "one contract under two pairs" in step(rep, "forex positions").detail
    for bad in (True, "100000", 1.5):
        s = project(tmp_path / str(bad), book={"EUR/USD": bad})
        ib = FakeFxIb({"EUR/USD": 100_000})
        rep = run(tmp_path / str(bad), ib, settings=s)
        assert ib.fx_placed == [] and not rep.ok, bad

"""Forex on the gateway: pairs, the read-only check, and the order test against a fake session.
No gateway is involved; the fake records every call."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from paper2prod import gateway as gw
from paper2prod.cli import app as cli_app
from paper2prod.config import Settings
from paper2prod.fx import gateway as fxgw
from paper2prod.fx.pairs import Pair, PairError, is_pair

ACCOUNT = "DU1234567"
EURUSD = Pair.parse("EUR/USD")


class FakeFx:
    """A paper gateway for forex. ``reject`` names legs IBKR refuses; ``fill`` legs that fill."""

    def __init__(self, **over):
        self.accounts_list = [ACCOUNT]
        self.bid, self.ask = Decimal("1.09345"), Decimal("1.09355")
        self.kind = "real-time"
        self.reject: set[str] = set()
        self.fill: set[str] = set()
        self.cancel_works = True
        self.calls: list[str] = []
        self.placed: list[tuple] = []
        self.status: dict[int, str] = {}
        self.cancelled: list[int] = []
        self.global_cancels = 0
        self.__dict__.update(over)

    def accounts(self):
        self.calls.append("accounts")
        return list(self.accounts_list)

    def account_summary(self):
        self.calls.append("account_summary")
        return [(ACCOUNT, "TotalCashValue", "1000.00", "CAD")]

    def positions_detail(self):
        self.calls.append("positions_detail")
        return []

    def fx_contract(self, base, quote):
        self.calls.append("fx_contract")
        return {"con_id": 1, "sec_type": "CASH", "exchange": "IDEALPRO", "min_tick": 5e-05}

    def fx_quote(self, base, quote):
        self.calls.append("fx_quote")
        return {"kind": self.kind, "bid": self.bid, "ask": self.ask}

    def fx_head(self, base, quote, what="MIDPOINT"):
        self.calls.append("fx_head")
        return "20050309-04:30:00"

    def fx_bars(self, base, quote, **kw):
        self.calls.append("fx_bars")
        return [{"time": "1", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}]

    def place_fx_limit(self, base, quote, action, units, price, account):
        self.calls.append(f"place:{action}")
        oid = 500 + len(self.placed)
        self.placed.append((f"{base}/{quote}", action, units, price, account))
        self.status[oid] = (
            "Inactive"
            if action in self.reject
            else "Filled"
            if action in self.fill
            else "Submitted"
        )
        return oid

    def wait_status(self, order_id, statuses, timeout):
        return self.status.get(order_id) if self.status.get(order_id) in statuses else None

    def order_messages(self, order_id):
        return ["IBKR 201: Order rejected"] if self.status.get(order_id) == "Inactive" else []

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        if self.cancel_works:
            self.status[order_id] = "Cancelled"

    def global_cancel(self):
        self.global_cancels += 1

    def open_orders(self):
        return [{"id": oid, "status": st} for oid, st in self.status.items() if st == "Submitted"]

    def close(self):
        pass


def order_test(ib, **kw):
    args = {"units": 1000, "away": Decimal("0.05"), "expected_account": ACCOUNT, "timeout": 0}
    return fxgw.run_fx_order_test(ib, EURUSD, **(args | kw))


# --- pairs ----------------------------------------------------------------------------------------


def test_pairs_are_written_base_slash_quote():
    for text in ("EUR/USD", "eur.usd", " EUR/USD "):
        assert Pair.parse(text) == Pair("EUR", "USD")
    assert (EURUSD.symbol, EURUSD.slug, EURUSD.currencies) == ("EUR/USD", "EURUSD", ("EUR", "USD"))
    assert EURUSD.pip == Decimal("0.0001") and Pair.parse("USD/JPY").pip == Decimal("0.01")
    for bad in ("EURUSD", "EUR/EUR", "SPY", "EUR/US", "EUR-USD", ""):
        assert not is_pair(bad) or bad == "EUR/EUR"
        with pytest.raises(PairError):
            Pair.parse(bad)


# --- the order test -------------------------------------------------------------------------------


def test_the_far_prices_sit_away_from_the_market_on_the_venues_price_step():
    prices = fxgw.far_prices(
        Decimal("1.09345"), Decimal("1.09355"), Decimal("0.05"), Decimal("0.00005")
    )
    assert prices == {"BUY": Decimal("1.03875"), "SELL": Decimal("1.14825")}
    assert prices["BUY"] <= Decimal("1.09345") * Decimal("0.95")  # never nearer than asked
    assert prices["SELL"] >= Decimal("1.09355") * Decimal("1.05")
    assert all(p % Decimal("0.00005") == 0 for p in prices.values())
    for bad in (Decimal(0), Decimal(1), Decimal("-0.1"), Decimal("1.5")):
        with pytest.raises(gw.GatewayError):
            fxgw.far_prices(Decimal(1), Decimal(1), bad, Decimal("0.00005"))


def test_one_order_each_way_is_placed_far_away_and_cancelled():
    ib = FakeFx()
    rep = order_test(ib)
    assert rep.ok
    assert [(p[1], p[2], p[4]) for p in ib.placed] == [
        ("BUY", 1000, ACCOUNT),
        ("SELL", 1000, ACCOUNT),
    ]
    buy, sell = ib.placed[0][3], ib.placed[1][3]
    assert buy < ib.bid * Decimal("0.951") and sell > ib.ask * Decimal("1.049")
    assert ib.cancelled == [500, 501] and ib.global_cancels == 0
    assert "open orders afterwards: none" in rep.steps


@pytest.mark.parametrize("leg", ["BUY", "SELL"])
def test_a_leg_ibkr_refuses_fails_the_test_and_cancels_nothing_else(leg):
    ib = FakeFx(reject={leg})
    rep = order_test(ib)
    assert not rep.ok and rep.legs[leg]["acknowledged"] == "Inactive"
    assert len(ib.placed) == 2 and ib.global_cancels == 0
    assert len(ib.cancelled) == 1  # only the leg that was working


def test_an_unexpected_fill_stops_the_test_and_says_so():
    ib = FakeFx(fill={"BUY"})
    rep = order_test(ib)
    assert not rep.ok and len(ib.placed) == 1 and ib.cancelled == []
    assert any("IT FILLED" in s for s in rep.steps)


def test_a_cancel_that_is_not_confirmed_falls_back_to_a_global_cancel():
    ib = FakeFx(cancel_works=False)
    rep = order_test(ib)
    assert not rep.ok and ib.global_cancels == 2
    assert any("STILL OPEN" in s for s in rep.steps)


@pytest.mark.parametrize(
    "accounts, expected",
    [
        (["U7654321"], ACCOUNT),
        ([ACCOUNT, "U7654321"], ACCOUNT),
        (["DU7654321"], ACCOUNT),
        ([], ACCOUNT),
    ],
)
def test_the_order_test_is_refused_off_the_configured_paper_account(accounts, expected):
    ib = FakeFx(accounts_list=accounts)
    with pytest.raises(gw.GatewayError, match="refused"):
        order_test(ib, expected_account=expected)
    assert ib.placed == []


def test_no_quote_or_bad_units_places_nothing():
    for ib, kw in (
        (FakeFx(bid=None), {}),
        (FakeFx(), {"units": 0}),
        (FakeFx(), {"away": Decimal(2)}),
    ):
        with pytest.raises(gw.GatewayError):
            order_test(ib, **kw)
        assert ib.placed == []
    two = FakeFx(accounts_list=[ACCOUNT, "DU7654321"])
    with pytest.raises(gw.GatewayError, match="account_id"):
        order_test(two, expected_account=None)


# --- the read-only check --------------------------------------------------------------------------


def test_the_check_only_reads():
    ib = FakeFx()
    rep = fxgw.run_fx_check(
        ib,
        [EURUSD, Pair.parse("USD/CAD")],
        expected_account=ACCOUNT,
        now=datetime(2026, 1, 5, tzinfo=UTC),
    )
    assert rep.paper_only and rep.account_ok and len(rep.pairs) == 2
    assert rep.pairs[0].head["BID"] and rep.pairs[0].day["ASK"]["bars"] == 1
    assert len(rep.pairs[0].depth) == len(fxgw.PROBE_DAYS)
    assert not any(c.startswith("place") for c in ib.calls) and ib.cancelled == []


def test_the_real_session_builds_a_cash_contract_on_the_forex_venue():
    c = gw._fx("EUR", "USD")
    assert (c.symbol, c.secType, c.exchange, c.currency) == ("EUR", "CASH", "IDEALPRO", "USD")
    stock = gw._stock("SPY")  # and the stock contract is what it always was
    assert (stock.secType, stock.exchange, stock.currency) == ("STK", "SMART", "USD")


# --- CLI ------------------------------------------------------------------------------------------


def cli(monkeypatch, tmp_path, ib, *args, text=None):
    settings = Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "ibkr": {"paper": {"account_id": ACCOUNT}},
        }
    )
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings)
    monkeypatch.setattr("paper2prod.cli._session", lambda s: ib)
    return CliRunner().invoke(cli_app, ["gateway", *args], input=text)


def test_cli_order_test_asks_first_needs_its_values_and_never_prints_the_account(
    monkeypatch, tmp_path
):
    ib = FakeFx()
    base = ["fx-order-test", "--pair", "EUR/USD", "--units", "1000", "--away", "0.05"]
    assert cli(monkeypatch, tmp_path, ib, *base, text="n\n").exit_code == 1 and ib.placed == []
    assert cli(monkeypatch, tmp_path, ib, "fx-order-test", "--pair", "EUR/USD").exit_code == 2
    res = cli(monkeypatch, tmp_path, ib, *base, "--yes")
    assert res.exit_code == 0 and "accepted and cancelled" in res.output
    assert "PAPER" in res.output and ACCOUNT not in res.output
    bad = cli(monkeypatch, tmp_path, FakeFx(reject={"SELL"}), *base, "--yes")
    assert bad.exit_code == 1 and "did NOT accept" in bad.output


def test_cli_check_masks_the_account_in_its_output_and_its_file(monkeypatch, tmp_path):
    out = tmp_path / "findings.json"
    res = cli(monkeypatch, tmp_path, FakeFx(), "fx-check", "--pair", "EUR/USD", "--save", str(out))
    assert res.exit_code == 0, res.output
    assert ACCOUNT not in res.output and ACCOUNT not in out.read_text()
    assert "DU•••4567" in res.output and "earliest BID" in res.output


def test_open_orders_drops_rows_ibkr_sent_before_the_request(monkeypatch):
    """IBKR sends an open-order row, unasked, when this client places an order. Read later,
    those rows made the forex order test report two cancelled orders as still open."""
    from ibapi.client import EClient
    from ibapi.contract import Contract
    from ibapi.order import Order
    from ibapi.order_state import OrderState

    from paper2prod import gateway as gw

    def row(wrapper, oid, status):
        contract, order, state = Contract(), Order(), OrderState()
        contract.symbol, contract.secType, contract.currency = "EUR", "CASH", "USD"
        state.status = status
        wrapper.openOrder(oid, contract, order, state)

    def answer(self):  # what IBKR holds now: one order, still working
        row(self.wrapper, 7, "Submitted")
        self.wrapper.openOrderEnd()

    monkeypatch.setattr(gw, "port_open", lambda host, port: True)
    monkeypatch.setattr(EClient, "connect", lambda self, host, port, cid: self.nextValidId(1))
    monkeypatch.setattr(EClient, "run", lambda self: None)
    monkeypatch.setattr(EClient, "isConnected", lambda self: False)
    monkeypatch.setattr(EClient, "reqAllOpenOrders", answer)
    session = gw.ib_session("127.0.0.1", 4002, 2)
    row(session.ib, 1, "Submitted")  # sent when order 1 was placed; since cancelled
    row(session.ib, 2, "PreSubmitted")
    assert [(o["id"], o["status"]) for o in session.open_orders()] == [(7, "Submitted")]
    assert [o["id"] for o in session.open_orders()] == [7]

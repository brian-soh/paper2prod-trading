"""The forex risk layer. It can only block or shrink, measures everything in the account's base
currency, and never stands in the way of an exit."""

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import yaml

from paper2prod.backtest.runner import BacktestError, RunRequest, run_backtest
from paper2prod.config import ForexRisk, RiskConfig
from paper2prod.fx.book import FxBook
from paper2prod.fx.rates import Rates
from paper2prod.fx.risk import FxRiskLayer
from paper2prod.risk import RiskConfigError, RiskLayer

from . import fx_helpers as fx
from .fx_helpers import EURUSD, USDCAD

D = Decimal
T0 = datetime(2024, 5, 21, 8, 0, tzinfo=UTC)
# Test values only. Every amount is in the base currency (Canadian dollars here).
LIMITS = {
    "sizing_capital": "100000",
    "max_daily_loss": "1500",
    "max_leverage": "3",
    "max_pair_notional": "250000",
    "max_currency_exposure": "220000",
    "max_orders_per_minute": 5,
    "price_band_pct": "0.01",
    "max_quote_age_seconds": 30,
    "strategies": {"a": {"max_notional": "150000"}, "b": {"max_notional": "150000"}},
}
EURCAD = D("1.1") * D("1.36")  # 1.496: one euro in Canadian dollars at the test quotes


class Gate:
    def __init__(self):
        self.approved = []

    def approve(self, key, strategy, symbol, units, limit, *, side):
        self.approved.append((key, strategy, symbol, side, units, limit))


def world(quotes=None, **over):
    quotes = (
        quotes
        if quotes is not None
        else {
            "EUR/USD": (D("1.0999"), D("1.1001")),
            "USD/CAD": (D("1.3599"), D("1.3601")),
        }
    )
    book = FxBook.starting("CAD", D(100_000))
    rates = Rates([EURUSD, USDCAD], lambda p: quotes.get(p.symbol))
    layer = FxRiskLayer(
        ForexRisk.model_validate(LIMITS | over), book=book, rates=rates, gate=Gate()
    )
    layer.on_session_open(date(2024, 5, 21))
    layer.mark("EUR/USD", T0)
    layer.mark("USD/CAD", T0)
    return layer, book, quotes


def enter(layer, book, side, units, *, strategy="a", pair=EURUSD, at=T0, fill=True, key=None):
    """Ask, send what was allowed, and fill it (as the strategy and the venue would)."""
    price = D("1.1001") if pair == EURUSD else D("1.3601")
    d = layer.check_entry(strategy, pair, side, units, price=price, limit=None, at=at)
    if not d.allowed:
        return d
    key = key or f"O-{len(layer.gate.approved) + len(layer.events)}-{random.random()}"
    layer.on_order(at, key=key, strategy=strategy, pair=pair, side=side, units=d.units, price=price)
    if fill:
        book.on_fill(pair, side, d.units, price, D(0))
        layer.on_fill(strategy, pair, side, d.units, price, key, at)
    return d


# --- each rule ------------------------------------------------------------------------------------


def test_the_layer_refuses_to_run_with_any_forex_limit_unset():
    book, rates = FxBook.starting("CAD", D(1)), Rates([], lambda p: None)
    with pytest.raises(RiskConfigError, match=r"forex\.max_leverage"):
        FxRiskLayer(
            ForexRisk.model_validate(LIMITS | {"max_leverage": None}), book=book, rates=rates
        )
    with pytest.raises(RiskConfigError, match=r"forex\.sizing_capital.*forex\.max_daily_loss"):
        FxRiskLayer(ForexRisk(), book=book, rates=rates)


def test_the_strategy_budget_is_measured_in_the_base_currency_and_shrinks():
    layer, book, _ = world()
    # 150,000 Canadian dollars buys 100,267 euros at 1.496, not 150,000 of them.
    d = enter(layer, book, "buy", 150_000)
    value = D("1.1001") * D("1.36")
    assert d.action == "shrink" and d.rule == "budget" and d.units == int(D(150_000) / value)
    assert d.units * value <= D(150_000) < (d.units + 1) * value
    assert enter(layer, book, "buy", 1000).rule == "budget"  # nothing left
    assert layer.events[-1].action == "block"
    # A short is held to the same budget.
    other, book2, _ = world()
    assert enter(other, book2, "sell", 150_000).units == d.units


def test_the_pair_limit_counts_every_strategy_and_working_entries():
    layer, book, _ = world(max_currency_exposure="900000")
    assert enter(layer, book, "buy", 90_000, strategy="a").action == "allow"
    d = enter(layer, book, "buy", 90_000, strategy="b", fill=False)  # still working
    assert d.rule == "pair notional" and d.action == "shrink"
    assert (90_000 + d.units) * D("1.1001") * D("1.36") <= D(250_000)
    assert enter(layer, book, "buy", 5_000, strategy="b").rule == "pair notional"


def test_leverage_is_all_forex_positions_over_the_sizing_capital():
    layer, book, _ = world(max_pair_notional="900000", max_currency_exposure="900000")
    layer.config.strategies["a"]  # 150,000 each
    enter(layer, book, "buy", 100_000, strategy="a")
    enter(layer, book, "sell", 100_000, strategy="b", pair=USDCAD)  # 136,000 more
    assert layer.leverage() < 3
    wide = world(
        max_pair_notional="900000",
        max_currency_exposure="900000",
        max_leverage="1",
        strategies={"a": {"max_notional": "900000"}},
    )
    d = enter(wide[0], wide[1], "buy", 100_000)
    assert d.rule == "leverage" and d.units * D("1.1001") * D("1.36") <= D(100_000)


def test_currency_exposure_counts_leftover_balances_and_lets_an_entry_reduce_it():
    layer, book, _ = world(strategies={"a": {"max_notional": "900000"}}, max_pair_notional="900000")
    # Buying euros sells dollars. The dollar leg is the larger of the two (it is priced at the
    # ask), so it reaches 220,000 Canadian dollars first: 147,045 euros' worth.
    d = enter(layer, book, "buy", 200_000)
    assert d.rule == "currency exposure"
    assert d.units == int(D(220_000) / (D("1.1001") * D("1.36"))) < int(D(220_000) / EURCAD)
    exposure = {c: v * layer.rates.rate(c, "CAD") for c, v in layer.currency_exposure().items()}
    assert all(abs(v) <= D(220_000) for v in exposure.values())
    # A leftover dollar balance counts: with 150,000 dollars already held (204,000 CAD), a
    # short euro entry, which would add dollars, has almost no room.
    held, book2, _ = world(strategies={"a": {"max_notional": "900000"}}, max_pair_notional="900000")
    book2.balances["USD"] = D(150_000)
    short = enter(held, book2, "sell", 100_000)
    assert short.rule == "currency exposure" and short.units < 11_000
    # But a long euro entry spends dollars: it brings that exposure down, so it is not held back.
    held2, book3, _ = world(
        strategies={"a": {"max_notional": "900000"}}, max_pair_notional="900000"
    )
    book3.balances["USD"] = D(150_000)
    assert enter(held2, book3, "buy", 100_000).action == "allow"


def test_the_daily_loss_is_in_the_base_currency_and_halts_only_entries():
    layer, book, quotes = world()
    enter(layer, book, "buy", 100_000)
    assert layer.day_result() == pytest.approx(D("-13.6"), abs=D(1))  # half the spread
    # The euro falls a cent: 1,000 dollars, which is 1,360 Canadian dollars. Not yet 1,500.
    quotes["EUR/USD"] = (D("1.0899"), D("1.0901"))
    assert enter(layer, book, "buy", 1_000, strategy="b").action == "allow"
    quotes["EUR/USD"] = (D("1.0879"), D("1.0881"))  # 1,632 Canadian dollars down
    d = enter(layer, book, "buy", 1_000, strategy="b")
    assert d.rule == "halted" and "CAD" in layer.halted and layer.events[-2].action == "halt"
    assert layer.check_exit("a", EURUSD, 100_000, at=T0).allowed  # an exit is never blocked
    # A second strategy reporting the same day's open (or one starting part-way through it)
    # must not lift the halt or move the day's starting point.
    layer.on_session_open(date(2024, 5, 21))
    assert layer.halted and enter(layer, book, "buy", 1_000, strategy="b").rule == "halted"
    layer.on_session_open(date(2024, 5, 22))  # a new forex day starts over
    assert layer.halted is None


def test_order_rate_price_band_stale_quote_halt_and_pause():
    layer, book, _ = world()
    late = T0 + timedelta(seconds=31)
    assert enter(layer, book, "buy", 1000, at=late).rule == "stale quote"
    assert layer.check_entry("a", EURUSD, "buy", 1000, price=D(1), limit=D("1.2"), at=T0).rule == (
        "price band"
    )
    assert layer.check_entry("a", EURUSD, "buy", 1000, price=D(1), limit=D("1.095"), at=T0).allowed
    for _ in range(5):
        layer.on_order(T0)  # exits count toward the rate
    assert enter(layer, book, "buy", 1000).rule == "order rate"
    assert enter(layer, book, "buy", 1000, at=T0 + timedelta(seconds=61)).rule == "stale quote"
    layer.mark("EUR/USD", T0 + timedelta(seconds=61))
    # The pair that converts dollars to the base currency must be fresh too.
    d = enter(layer, book, "buy", 1000, at=T0 + timedelta(seconds=61))
    assert d.rule == "stale quote" and "USD/CAD" in d.reason
    layer.mark("USD/CAD", T0 + timedelta(seconds=61))
    assert enter(layer, book, "buy", 1000, at=T0 + timedelta(seconds=61)).allowed
    # A limit entry is measured against the same quotes, so it needs them fresh as well.
    old = T0 + timedelta(hours=5)
    stale = layer.check_entry("b", EURUSD, "buy", 1000, price=D(1), limit=D("1.0990"), at=old)
    assert stale.rule == "stale quote"
    layer.pause("a")
    assert enter(layer, book, "buy", 1000, at=T0 + timedelta(seconds=61)).rule == "paused"
    layer.halt_entries("you said so")
    assert enter(layer, book, "buy", 1000, strategy="b").rule == "halted"
    assert enter(layer, book, "buy", 1000, strategy="zzz").rule == "halted"


def test_no_rate_no_entry_and_an_unknown_strategy_has_no_budget():
    layer, book, quotes = world()
    assert enter(layer, book, "buy", 1000, strategy="nobody").rule == "budget"
    del quotes["USD/CAD"]  # nothing converts dollars to Canadian dollars now
    d = enter(layer, book, "buy", 1000)
    assert d.rule == "no rate" and not d.allowed and "CAD" in d.reason


# --- the handshake with the order gate ------------------------------------------------------------


def test_only_the_entry_just_allowed_is_approved_and_for_no_more():
    layer, _book, _ = world(max_orders_per_minute=100)
    d = layer.check_entry("a", EURUSD, "buy", 150_000, price=D("1.1001"), limit=None, at=T0)
    assert d.action == "shrink"
    px = D("1.1001")
    # Sent larger than allowed: no approval.
    layer.on_order(T0, key="big", strategy="a", pair=EURUSD, side="buy", units=150_000, price=px)
    assert layer.gate.approved == []
    # The grant is used up: a second order rides on nothing.
    layer.on_order(T0, key="again", strategy="a", pair=EURUSD, side="buy", units=d.units, price=px)
    assert layer.gate.approved == []
    for key in ("big", "again"):
        layer.release(key)
    # The other direction, another pair or another strategy than the one allowed: nothing.
    d = layer.check_entry("a", EURUSD, "buy", 1000, price=px, limit=None, at=T0)
    layer.on_order(T0, key="short", strategy="a", pair=EURUSD, side="sell", units=1000, price=px)
    layer.check_entry("a", EURUSD, "buy", 1000, price=px, limit=None, at=T0)
    layer.on_order(T0, key="pair", strategy="a", pair=USDCAD, side="buy", units=1000, price=px)
    layer.check_entry("a", EURUSD, "buy", 1000, price=px, limit=None, at=T0)
    layer.on_order(T0, key="thief", strategy="b", pair=EURUSD, side="buy", units=1000, price=px)
    assert layer.gate.approved == []
    for key in ("short", "pair", "thief"):
        layer.release(key)
    # Withdrawn, or blocked: nothing. Exactly as allowed: approved once, with its limit.
    layer.check_entry("a", EURUSD, "buy", 1000, price=px, limit=None, at=T0)
    layer.withdraw("a")
    layer.on_order(T0, key="gone", strategy="a", pair=EURUSD, side="buy", units=1000, price=px)
    layer.release("gone")
    layer.check_entry("a", EURUSD, "sell", 1000, price=px, limit=D("1.1050"), at=T0)
    layer.on_order(T0, key="ok", strategy="a", pair=EURUSD, side="sell", units=1000, price=px)
    assert layer.gate.approved == [("ok", "a", "EUR/USD", "sell", 1000, D("1.1050"))]
    layer.on_order(T0, strategy="a")  # an exit: counted for the rate, approved by nobody here
    assert len(layer.gate.approved) == 1


# --- properties -----------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_no_sequence_of_entries_and_exits_takes_the_account_past_a_limit(seed):
    """Random entries in both directions and both pairs from two strategies, with exits and
    cancels mixed in. After every step, each limit holds on what is held plus what is working."""
    rng = random.Random(seed)
    layer, book, _ = world()
    cfg = layer.config
    held: dict[tuple[str, str], int] = {}
    working: dict[str, tuple] = {}
    at = T0
    for step in range(300):
        at += timedelta(seconds=20)
        layer.mark("EUR/USD", at)
        layer.mark("USD/CAD", at)
        strategy, pair = rng.choice(["a", "b"]), rng.choice([EURUSD, USDCAD])
        price = D("1.1001") if pair == EURUSD else D("1.3601")
        roll = rng.random()
        position = held.get((strategy, pair.symbol), 0)
        if roll < 0.25 and position:  # an exit: always goes, and only shrinks the position
            units = rng.randint(1, abs(position))
            side = "sell" if position > 0 else "buy"
            assert layer.check_exit(strategy, pair, units, at=at).allowed
            layer.on_order(at, strategy=strategy)
            book.on_fill(pair, side, units, price, D(0))
            layer.on_fill(strategy, pair, side, units, price, f"X{step}", at)
            held[(strategy, pair.symbol)] = position - units if position > 0 else position + units
        elif roll < 0.35 and working:  # a working entry fills, or is cancelled
            key, (s, p, side, units, px) = working.popitem()
            if rng.random() < 0.5:
                book.on_fill(p, side, units, px, D(0))
                layer.on_fill(s, p, side, units, px, key, at)
                held[(s, p.symbol)] = held.get((s, p.symbol), 0) + (
                    units if side == "buy" else -units
                )
            else:
                layer.release(key)
        else:  # an entry, in the direction of the position if there is one
            side = ("buy" if position > 0 else "sell") if position else rng.choice(["buy", "sell"])
            units = rng.choice([5_000, 40_000, 120_000, 400_000])
            before = layer.currency_exposure()
            d = layer.check_entry(strategy, pair, side, units, price=price, limit=None, at=at)
            assert d.units <= units
            if d.allowed:
                key = f"E{step}"
                layer.on_order(
                    at, key=key, strategy=strategy, pair=pair, side=side, units=d.units, price=price
                )
                working[key] = (strategy, pair, side, d.units, price)
            # No entry leaves a currency's net exposure past the limit, unless it was already
            # past it and the entry made it smaller.
            for ccy, amount in layer.currency_exposure().items():
                to_base = layer.rates.rate(ccy, "CAD")
                was = abs(before.get(ccy, D(0)) * to_base)
                assert abs(amount * to_base) <= max(cfg.max_currency_exposure, was) + D(2)
        # The other limits, on the layer's own figures (held plus working), in Canadian dollars.
        assert layer.gross_value() <= cfg.max_leverage * cfg.sizing_capital
        for p in (EURUSD, USDCAD):
            value = layer._unit_value(p)
            assert layer.pair_units(p) * value <= cfg.max_pair_notional + value
            for s in ("a", "b"):
                assert layer.strategy_units(s, p) * value <= D(150_000) + value
    assert len(layer.events) > 20  # the limits were actually reached


def test_an_exit_is_never_blocked_even_when_it_removes_a_hedge():
    """Known and intended: exposure is net per currency, so two positions can offset each other,
    and closing one of them raises the net figure. The layer still lets the exit through: a
    risk rule never strands a position. Entries are then held back until exposure is back."""
    layer, book, _ = world(
        strategies={"a": {"max_notional": "400000"}}, max_pair_notional="400000", max_leverage="10"
    )
    enter(layer, book, "buy", 140_000)  # euros bought with 154,000 dollars
    enter(layer, book, "buy", 150_000, pair=USDCAD)  # 150,000 dollars bought: the dollar is flat
    net = layer.currency_exposure()["USD"] * D("1.36")
    assert abs(net) < D(10_000)
    assert enter(layer, book, "buy", 10_000, pair=USDCAD).action == "allow"
    assert layer.check_exit("a", USDCAD, 160_000, at=T0).allowed
    book.on_fill(USDCAD, "sell", 160_000, D("1.3599"), D(0))
    layer.on_fill("a", USDCAD, "sell", 160_000, D("1.3599"), "exit", T0)
    assert abs(layer.currency_exposure()["USD"] * D("1.36")) > D(200_000)  # the hedge is gone
    assert enter(layer, book, "buy", 20_000).rule == "currency exposure"  # no more of that


# --- with the backtest ----------------------------------------------------------------------------


def risk_file(tmp, **over) -> None:
    limits = LIMITS | {"strategies": {"fx-script": {"max_notional": "150000"}}} | over
    (tmp / "risk.yaml").write_text(yaml.safe_dump({"forex": limits}))


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("fxrisk")
    settings = fx.fx_settings(tmp)
    fx.build(settings.forex.synthetic_catalog_path, fx.synth(), fx.synth(USDCAD))
    fx.scripted(tmp)
    return tmp, settings


def backtest(project, plan, **params):
    import pandas as pd

    tmp, settings = project
    req = RunRequest(
        "fx-script", data="synthetic", costs="1x", with_risk=True, params={"plan": plan, **params}
    )
    res = run_backtest(
        req, settings, base_dir=tmp, costs_path=fx.costs_file(tmp), risk_path=tmp / "risk.yaml"
    )
    fills = pd.read_parquet(res.folder / "fills.parquet").to_dict("records")
    return res, fills


def test_a_backtest_with_the_risk_layer_never_fills_more_than_it_allowed(project):
    tmp, _ = project
    risk_file(tmp)
    res, fills = backtest(project, [[540, "buy", 400_000], [600, "sell", 400_000]])
    assert res.run.status == "ok", res.run.error
    assert any("FOREX RISK LAYER ON" in w for w in res.run.warnings)
    assert res.run.metrics["risk"]["shrinks"] == 10 and (res.folder / "risk_events.json").exists()
    entries = [f for f in fills if f["side"] == "buy"]
    # 150,000 Canadian dollars at about 1.48: every entry was shrunk to about 101,000 euros.
    assert all(95_000 < f["shares"] < 105_000 for f in entries)
    assert all(D(f["value"]) <= D(150_000) for f in entries)
    # The 400,000 sell is larger than the position: the strategy guard refuses it, and the
    # platform's flatten closes exactly what is held. Nothing ever goes short.
    pos = 0
    for f in fills:
        pos += f["shares"] if f["side"] == "buy" else -f["shares"]
        assert pos >= 0


def test_a_halt_stops_entries_and_never_an_exit(project):
    tmp, _ = project
    risk_file(tmp, max_daily_loss="0.01")  # the first cent of spread and commission trips it
    res, fills = backtest(
        project, [[540, "buy", 50_000], [545, "buy", 50_000], [600, "flatten"]], every_day=False
    )
    assert res.run.status == "ok", res.run.error
    assert res.run.metrics["blocked_orders"] == {"risk: halted": 1}
    assert [(f["side"], f["shares"]) for f in fills] == [("buy", 50_000), ("sell", 50_000)]
    assert res.run.metrics["risk"]["halts"] == 1


def test_with_risk_refuses_until_the_forex_limits_are_set(project):
    tmp, settings = project
    req = RunRequest("fx-script", data="synthetic", costs="none", with_risk=True)

    def refuses(match):
        with pytest.raises(BacktestError, match=match):
            run_backtest(req, settings, base_dir=tmp, risk_path=tmp / "risk.yaml")

    (tmp / "risk.yaml").unlink(missing_ok=True)
    refuses("copy config/risk.example.yaml")
    # A complete stock section is no use to a forex run.
    (tmp / "risk.yaml").write_text(yaml.safe_dump({"account": {"sizing_capital": "1000"}}))
    refuses(r"forex\.sizing_capital")
    risk_file(tmp, strategies={})
    refuses(r"forex\.strategies\.fx-script\.max_notional")


# --- the stock layer is untouched -----------------------------------------------------------------


def test_forex_limits_change_nothing_about_the_stock_limits():
    stock = {
        "account": {"sizing_capital": "1000"},
        "limits": {
            "max_daily_loss": "50",
            "max_open_positions": 1,
            "max_position_share": "0.5",
            "max_orders_per_minute": 5,
            "price_band_pct": "0.05",
            "max_quote_age_seconds": 30,
        },
        "strategies": {"s": {"cash_share": "0.5"}},
    }
    plain = RiskConfig.model_validate(stock)
    both = RiskConfig.model_validate(stock | {"forex": LIMITS})
    assert plain.missing(["s"]) == both.missing(["s"]) == []
    assert (plain.account, plain.limits, plain.strategies) == (
        both.account,
        both.limits,
        both.strategies,
    )
    # The stock layer starts from either; a blank forex section doesn't stop it.
    assert RiskLayer(plain).config.limits == RiskLayer(both).config.limits
    # And huge forex limits don't make room in a stock limit: they aren't read by it at all.
    loose = RiskConfig.model_validate(stock | {"forex": LIMITS | {"max_leverage": "1000"}})
    assert loose.limits == plain.limits and loose.account == plain.account
    # A forex-only file leaves every stock value unset, so stock trading still refuses.
    assert RiskConfig.model_validate({"forex": LIMITS}).missing() == RiskConfig().missing()

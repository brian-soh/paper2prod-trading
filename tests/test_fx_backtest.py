"""Forex backtests: the book, rates and costs, the strategy guards, and whole runs.

The guards are tested as properties of what reaches the simulated venue: whatever a strategy
asks for, an exit never flips a position, an entry stays inside its window and its margin, and
the day ends flat.
"""

from datetime import date
from decimal import Decimal

import pytest
import yaml

from paper2prod.backtest.runner import BacktestError, RunRequest, run_backtest
from paper2prod.backtest.strategies import StrategyDef
from paper2prod.config import ForexCosts
from paper2prod.costs import CostsError
from paper2prod.fx.book import FxBook
from paper2prod.fx.costs import FxCommissionModel
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import NoRate, Rates, conversion_pairs, route

from . import fx_helpers as fx
from .fx_helpers import EURUSD, USDCAD

D = Decimal
QUOTES = {"EUR/USD": (D("1.0999"), D("1.1001")), "USD/CAD": (D("1.3599"), D("1.3601"))}


def rates(*pairs, quotes=QUOTES):
    return Rates(list(pairs) or [EURUSD, USDCAD], lambda p: quotes.get(p.symbol))


# --- rates ----------------------------------------------------------------------------------------


def test_rates_convert_directly_upside_down_and_through_another_pair():
    r = rates()
    assert r.rate("EUR", "USD") == D("1.1") and r.rate("USD", "CAD") == D("1.36")
    assert r.rate("USD", "EUR") == 1 / D("1.1")
    assert r.rate("EUR", "CAD") == D("1.1") * D("1.36")  # through the dollar
    assert r.convert(D(100), "CAD", "CAD") == D(100)
    assert [p.symbol for p, _ in route("EUR", "CAD", [EURUSD, USDCAD])] == ["EUR/USD", "USD/CAD"]


def test_rates_never_guess():
    with pytest.raises(NoRate):
        rates(EURUSD).rate("USD", "CAD")  # no pair links them
    with pytest.raises(NoRate):
        rates(quotes={}).rate("EUR", "USD")  # no quote yet
    with pytest.raises(NoRate):
        rates(quotes={"EUR/USD": (D("1.2"), D("1.1"))}).rate("EUR", "USD")  # a crossed quote
    with pytest.raises(NoRate, match=r"forex\.pairs"):
        conversion_pairs([("USD", "CAD")], [EURUSD])
    assert conversion_pairs([("USD", "CAD"), ("EUR", "CAD")], [EURUSD, USDCAD]) == [USDCAD, EURUSD]


# --- the book -------------------------------------------------------------------------------------


def test_a_fill_moves_two_balances_and_the_cost_comes_out_of_the_base_currency():
    book = FxBook.starting("CAD", D(100_000))
    book.on_fill(EURUSD, "buy", 100_000, D("1.1000"), D("4.50"))
    assert book.balances == {"CAD": D("99995.50"), "EUR": D(100_000), "USD": D(-110_000)}
    assert book.position(EURUSD) == 100_000 and not book.flat and book.residue() == {}
    book.on_fill(EURUSD, "sell", 100_000, D("1.1010"), D("4.50"))
    assert book.flat and book.balances["EUR"] == 0
    # Flat, and the profit sits in US dollars: the residue. Nothing converts it.
    assert book.residue() == {"USD": D(100)} and book.balances["CAD"] == D("99991.00")
    assert book.equity(rates()) == D("99991.00") + D(100) * D("1.36")
    assert book.exposure(rates()) == {"USD": D(136)}
    assert book.commission_paid == D(9)


def test_a_short_is_the_mirror_image_and_the_book_refuses_nonsense():
    book = FxBook.starting("CAD", D(1000))
    book.on_fill(EURUSD, "sell", 50_000, D("1.1"), D(0))
    assert book.position(EURUSD) == -50_000 and book.balances["USD"] == D(55_000)
    for side, units, price in (("hold", 1, D(1)), ("buy", 0, D(1)), ("buy", 1, D(0))):
        with pytest.raises(ValueError):
            book.on_fill(EURUSD, side, units, price, D(0))


# --- costs ----------------------------------------------------------------------------------------


def costs_model():
    return FxCommissionModel(ForexCosts.model_validate(yaml.safe_load(fx.COSTS)["forex"]))


def test_the_minimum_and_the_odd_lot_penalty_are_always_charged():
    m = costs_model()
    big = m.order_cost(D(200_000), "1x")
    assert (big.commission, big.odd_lot) == (D("6.00000"), 0)  # 0.3 bps, over the minimum
    small = m.order_cost(D(10_000), "1x")
    assert small.commission == D("2.50")  # the minimum, not 0.30
    assert small.odd_lot == D("1.5")  # 1.5 bps of 10,000: under the odd-lot line
    assert m.order_cost(D(30_000), "1x").odd_lot == 0  # at the line is a full lot
    twice = m.order_cost(D(10_000), "2x")
    assert (twice.commission, twice.odd_lot) == (D("5.00"), D("3.0"))
    assert m.order_cost(D(10_000), "none").total == 0


def test_blank_forex_costs_are_refused_by_name():
    with pytest.raises(CostsError, match=r"forex\.min_per_order.*forex\.odd_lot_below"):
        FxCommissionModel(ForexCosts(currency="USD", commission_rate="0.00002"))
    with pytest.raises(ValueError):
        ForexCosts(commission_rate=0.00002)  # a float


# --- strategy.yaml --------------------------------------------------------------------------------

BASE = {"id": "x", "entry": "strategy:X", "config": "strategy:XC"}


def test_a_forex_strategy_names_a_pair_and_a_window_and_a_stock_one_cannot():
    fx_def = BASE | {"asset_class": "fx", "symbol": "EUR/USD"}
    good = StrategyDef.model_validate(fx_def | {"window": {"start": "02:00", "end": "06:00"}})
    assert good.asset_class == "fx"
    assert StrategyDef.model_validate(BASE).asset_class == "equity"  # the default is unchanged
    for bad in (
        fx_def,  # no window
        fx_def | {"symbol": "SPY", "window": {"start": "02:00", "end": "06:00"}},
        fx_def | {"window": {"start": "02:00", "end": "02:00"}},
        fx_def | {"window": {"start": "2am", "end": "06:00"}},
        BASE | {"window": {"start": "02:00", "end": "06:00"}},  # a stock with a window
        BASE | {"asset_class": "futures"},
    ):
        with pytest.raises(ValueError):
            StrategyDef.model_validate(bad)


# --- whole runs -----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("fx")
    settings = fx.fx_settings(tmp)
    fx.build(settings.forex.synthetic_catalog_path, fx.synth(), fx.synth(USDCAD))
    fx.scripted(tmp)
    return tmp, settings


def run(world, plan, *, costs="none", strategy="fx-script", settings=None, **params):
    tmp, default = world
    req = RunRequest(strategy, data="synthetic", costs=costs, params={"plan": plan, **params})
    res = run_backtest(req, settings or default, base_dir=tmp, costs_path=fx.costs_file(tmp))
    assert res.run.status == "ok", res.run.error
    import pandas as pd

    fills = pd.read_parquet(res.folder / "fills.parquet").to_dict("records")
    daily = pd.read_parquet(res.folder / "daily.parquet").to_dict("records")
    return res.run, fills, daily


# Minutes after the forex day opens (17:15 New York). The scripted window is 02:00 to 06:00.
BEFORE, IN, LATER, AFTER = 300, 540, 600, 800


def positions(fills):
    """The running position after each fill."""
    out, pos = [], 0
    for f in fills:
        pos += f["shares"] if f["side"] == "buy" else -f["shares"]
        out.append(pos)
    return out


def test_long_and_short_round_trips_are_measured_in_the_base_currency(world):
    run_, _fills, daily = run(world, [[IN, "buy", 100_000], [LATER, "sell", 100_000]])
    assert run_.asset_class == "fx" and run_.currency == "CAD"
    assert run_.metrics["currency"] == "CAD" and run_.metrics["trades"] == len(daily) == 10
    assert all(d["position"] == 0 for d in daily)
    short, short_fills, _ = run(world, [[IN, "sell", 100_000], [LATER, "buy", 100_000]])
    assert [f["side"] for f in short_fills[:2]] == ["sell", "buy"]
    assert min(positions(short_fills)) == -100_000 and max(positions(short_fills)) == 0
    # The same prices the other way round: one's profit is the other's loss, less the spread.
    total = D(run_.metrics["pnl"]) + D(short.metrics["pnl"])
    assert total < 0 and abs(total) < D(400)
    # The result is left in US dollars and reported, never converted.
    assert set(run_.metrics["residue"]) == {"USD"}
    assert any("not converted" in w for w in run_.warnings)
    assert daily[-1]["residue"].startswith("USD ")


def test_an_exit_can_never_flip_or_exceed_the_position(world):
    plan = [[IN, "buy", 100_000], [LATER, "sell", 150_000], [LATER + 5, "sell", 60_000]]
    plan += [[LATER + 6, "sell", 60_000], [LATER + 20, "sell", 40_000]]
    run_, fills, _daily = run(world, plan, every_day=False)
    # 150,000 would flip it; the second 60,000 is more than the 40,000 left.
    assert run_.metrics["blocked_orders"] == {"exit larger than the position": 2}
    assert positions(fills) == [100_000, 40_000, 0]
    assert min(positions(fills)) >= 0


def test_entries_only_inside_the_window_exits_until_the_close(world):
    plan = [[BEFORE, "buy", 100_000], [IN, "sell", 100_000], [AFTER, "sell", 50_000]]
    run_, fills, daily = run(world, plan, every_day=False)
    # The early buy is refused. The short entry at IN stands; the late "sell" would add to it.
    assert run_.metrics["blocked_orders"] == {"entry outside the window": 2}
    assert positions(fills) == [-100_000, 0]
    assert fills[1]["tag"] == "forced_flatten" and run_.metrics["forced_flattens"] == 1
    assert daily[0]["position"] == 0 and run_.metrics["not_flat_sessions"] == 0


def test_the_platform_flattens_at_the_windows_end_well_before_the_close(world):
    tmp, settings = world
    _, fills, _ = run(world, [[IN, "buy", 100_000]], every_day=False)
    from paper2prod.fx.calendar import FxCalendar

    cal = FxCalendar.from_settings(settings)
    flat = cal.at(fx.START, "06:00")
    assert fills[-1]["tag"] == "forced_flatten"
    assert fills[-1]["ts"] == int(flat.timestamp()) * 10**9
    # With a window that runs to the close, the lead time from config decides instead.
    fx.scripted(tmp, id="fx-late", end="16:59")
    _late, late_fills, _ = run(world, [[IN, "buy", 100_000]], strategy="fx-late", every_day=False)
    close = cal.open_close(fx.START)[1]
    assert late_fills[-1]["ts"] == int(cal.flatten_time(fx.START).timestamp()) * 10**9
    assert close.timestamp() - late_fills[-1]["ts"] / 1e9 == 60 * 60  # the configured lead


def test_an_entry_the_account_cannot_margin_is_blocked(world):
    # 100,000 CAD at 5% margin carries about 1.3 million euros; 5 million needs far more.
    run_, fills, _ = run(world, [[IN, "buy", 5_000_000], [IN + 1, "buy", 1_000_000]])
    assert run_.metrics["blocked_orders"] == {"margin": 10}
    assert max(positions(fills)) == 1_000_000
    # And a second entry on top counts what is already held.
    more, fills2, _ = run(world, [[IN, "sell", 1_000_000], [IN + 1, "sell", 1_000_000]])
    assert more.metrics["blocked_orders"] == {"margin": 10} and min(positions(fills2)) == -1_000_000


def test_no_entry_while_an_opposite_order_is_working(world):
    # A resting sell limit far above the market, then a buy: the buy would be an entry against it.
    plan = [[IN, "sell", 100_000, 2.0], [IN + 1, "buy", 100_000]]
    run_, fills, _ = run(world, plan, every_day=False)
    assert run_.metrics["blocked_orders"] == {"entry while an opposite order is working": 1}
    assert fills == []  # the limit never fills and is cancelled at flatten time


def test_costs_small_orders_pay_the_minimum_and_the_odd_lot_penalty(world):
    plan = [[IN, "buy", 10_000], [LATER, "sell", 10_000]]  # about 11,000 dollars: an odd lot
    free, _, _ = run(world, plan, costs="none")
    one, fills, _ = run(world, plan, costs="1x")
    two, _, _ = run(world, plan, costs="2x")
    assert one.metrics["odd_lot_fills"] == 20 and D(one.metrics["odd_lot_penalty"]) > 0
    # Each order pays the 2.50 dollar minimum, in Canadian dollars at about 1.36.
    assert all(D("3.2") < D(f["commission"]) < D("3.6") for f in fills)
    assert all(D(f["odd_lot"]) > 0 for f in fills)
    assert D(free.metrics["pnl"]) > D(one.metrics["pnl"]) > D(two.metrics["pnl"])
    # Double, to within the cent each fill is rounded to.
    assert abs(D(two.metrics["commission"]) - 2 * D(one.metrics["commission"])) < D("0.25")
    big, _big_fills, _ = run(world, [[IN, "buy", 100_000], [LATER, "sell", 100_000]], costs="1x")
    assert big.metrics["odd_lot_fills"] == 0 and D(big.metrics["odd_lot_penalty"]) == 0


def test_a_strategy_that_asks_for_anything_never_breaks_the_rules(world):
    """Property: a pile of orders in both directions, at every time of day. Whatever is asked,
    no single fill crosses zero, nothing fills outside the forex day, and every day ends flat."""
    import random

    rng = random.Random(11)
    plan = []
    for _ in range(60):
        minute = rng.randrange(0, 1400)
        action = rng.choice(["buy", "sell", "buy", "sell", "flatten"])
        plan.append(
            [minute, action]
            if action == "flatten"
            else [minute, action, rng.choice([20_000, 100_000, 300_000, 3_000_000])]
        )
    plan.sort(key=lambda s: s[0])
    run_, fills, daily = run(world, plan, costs="1x")
    assert len(fills) > 20
    pos = 0
    for f in fills:
        new = pos + (f["shares"] if f["side"] == "buy" else -f["shares"])
        assert pos * new >= 0, "a fill took the position through zero"
        pos = new
    assert all(d["position"] == 0 for d in daily) and run_.metrics["not_flat_sessions"] == 0
    from datetime import UTC, datetime

    from paper2prod.fx.calendar import FxCalendar

    cal = FxCalendar.from_settings(world[1])
    for f in fills:  # nothing fills in the weekend or the daily break
        assert cal.session_of(datetime.fromtimestamp(f["ts"] / 1e9, tz=UTC)) is not None
    # Every entry (a fill that grew the position) sat inside the window.
    pos = 0
    for f in fills:
        new = pos + (f["shares"] if f["side"] == "buy" else -f["shares"])
        if abs(new) > abs(pos):
            at = datetime.fromtimestamp(f["ts"] / 1e9, tz=UTC)
            day = cal.session_of(at)
            assert cal.at(day, "02:00") <= at < cal.at(day, "06:00")
        pos = new


def test_a_forex_run_refuses_until_its_settings_and_data_are_there(world, tmp_path):
    tmp, settings = world
    req = RunRequest("fx-script", data="synthetic", costs="none")

    def refuses(match, s=settings, r=req, costs=fx.COSTS, base=tmp):
        with pytest.raises(BacktestError, match=match):
            run_backtest(r, s, base_dir=base, costs_path=fx.costs_file(tmp_path, costs))

    blank = fx.fx_settings(tmp, forex={"margin_rate": None, "roll_time": None})
    refuses(r"forex\.roll_time, forex\.margin_rate", s=blank)
    refuses(
        "forex.currency",
        r=RunRequest("fx-script", data="synthetic", costs="1x"),
        costs="schedule: fixed\n",
    )
    refuses(
        "stocks only", r=RunRequest("fx-script", data="synthetic", costs="none", bars_only=True)
    )
    refuses("no forex catalog", r=RunRequest("fx-script", data="real", costs="none"))
    # Results are in Canadian dollars: with no pair linking the dollar to them, the run refuses.
    alone = fx.fx_settings(tmp_path)
    fx.build(alone.forex.synthetic_catalog_path, fx.synth())
    fx.scripted(tmp_path)
    refuses("measured in CAD", s=alone, base=tmp_path)
    # With a US-dollar base the one pair is enough.
    usd = fx.fx_settings(tmp_path, base_currency="USD")
    req2 = RunRequest(
        "fx-script", data="synthetic", costs="none", params={"plan": [[IN, "buy", 1000]]}
    )
    res = run_backtest(req2, usd, base_dir=tmp_path, costs_path=fx.costs_file(tmp_path))
    assert res.run.status == "ok" and res.run.currency == "USD" and res.run.metrics["residue"] == {}


def test_a_stock_strategy_class_cannot_be_loaded_as_forex(world):
    tmp, settings = world
    folder = tmp / "strategies" / "fx-wrong"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "strategy.yaml").write_text(
        fx.SCRIPT_YAML.format(id="fx-wrong", symbol="EUR/USD", start="02:00", end="06:00")
    )
    (folder / "strategy.py").write_text(
        "from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy\n"
        "class ScriptedConfig(Paper2ProdConfig, frozen=True):\n    plan: list = []\n"
        "class Scripted(Paper2ProdStrategy):\n    pass\n"
    )
    with pytest.raises(BacktestError, match="Paper2ProdFxStrategy"):
        run_backtest(RunRequest("fx-wrong", data="synthetic", costs="none"), settings, base_dir=tmp)
    import shutil

    shutil.rmtree(folder)


def test_the_demo_finds_the_planted_edge_and_nothing_without_it(tmp_path):
    from pathlib import Path

    results = {}
    for effect in ("3", "0"):
        tmp = tmp_path / effect
        settings = fx.fx_settings(tmp)
        span = {"start": date(2024, 1, 1), "end": date(2024, 2, 29), "effect": D(effect)}
        fx.build(
            settings.forex.synthetic_catalog_path,
            fx.synth(**span),
            fx.synth(USDCAD, **span | {"effect": D(0)}),
        )
        req = RunRequest("fx-momentum-demo", data="synthetic", costs="1x")
        res = run_backtest(req, settings, base_dir=Path.cwd(), costs_path=fx.costs_file(tmp))
        assert res.run.status == "ok" and res.run.demo and res.run.synthetic
        results[effect] = res.run.metrics
    assert results["3"]["win_rate"] > 0.7 and results["3"]["sharpe"] > 3
    assert results["0"]["sharpe"] < 3
    assert Pair.parse("EUR/USD") == EURUSD


def test_the_run_page_and_its_chart_show_a_forex_run_in_its_own_currency(world):
    from fastapi.testclient import TestClient

    from paper2prod.web.app import create_app

    tmp, settings = world
    run_, fills, _ = run(world, [[IN, "sell", 100_000], [LATER, "buy", 100_000]], costs="1x")
    client = TestClient(create_app(settings, allowed_hosts={"testserver"}, base_dir=tmp))
    page = client.get(f"/runs/{run_.id}")
    assert page.status_code == 200
    assert "CAD 100,000.00" in page.text and "Units" in page.text and "Odd-lot penalty" in page.text
    assert "US$" not in page.text.split("Results")[1].split("</dl>")[0]
    chart = client.get(f"/runs/{run_.id}/chart/{fx.START.isoformat()}").json()
    assert len(chart["price"]) > 1400 and len(chart["fills"]) == 2  # a mid a minute, from quotes
    assert chart["fills"][0]["side"] == "sell" and chart["symbol"] == "EUR/USD"
    assert client.get(f"/runs/{run_.id}/chart").status_code == 200
    assert client.get("/runs").status_code == 200
    # A Saturday is not a forex day.
    assert "not a forex session" in client.get(f"/runs/{run_.id}/chart/2024-05-25").text
    assert len(fills) == 20


# --- found by the order-path review ---------------------------------------------------------------


def test_nothing_the_strategy_does_during_a_flatten_can_hold_it_back(world):
    """Long, with an entry and an exit resting far from the market. At flatten time both are
    cancelled, and on each cancel the strategy tries to rest a new exit. If that were allowed,
    the close-out would wait for it for ever and the position would be carried past the close."""
    plan = [[IN, "buy", 100_000], [IN + 1, "buy", 10_000, 0.5], [IN + 2, "sell", 50_000, 2.0]]
    run_, fills, daily = run(world, plan, every_day=False, on_cancel=["sell", 50_000, 2.0])
    # First cancel: refused, a flatten is in progress. Second cancel: the close-out has just
    # gone out for the whole position, so there is nothing left for an exit to close.
    assert run_.metrics["blocked_orders"] == {
        "flatten in progress": 1,
        "exit larger than the position": 1,
    }
    assert positions(fills) == [100_000, 0] and fills[-1]["tag"] == "forced_flatten"
    assert daily[0]["position"] == 0 and run_.metrics["not_flat_sessions"] == 0


def test_an_entry_right_after_a_flatten_waits_for_the_flatten(world):
    # A resting entry, then flatten and a new entry in the same minute: the new entry is refused
    # until the cancel is confirmed and the position is closed.
    plan = [[IN, "buy", 50_000], [IN + 1, "buy", 30_000, 0.5], [IN + 2, "flatten"]]
    plan += [[IN + 2, "buy", 45_000]]
    run_, fills, _ = run(world, plan, every_day=False)
    assert run_.metrics["blocked_orders"] == {"flatten in progress": 1}
    assert positions(fills) == [50_000, 0]


def test_a_limit_order_pays_the_extra_spread_at_2x_like_a_market_order(world):
    market = [[IN, "buy", 100_000], [LATER, "sell", 100_000]]
    limits = [[IN, "buy", 100_000, 2.0], [LATER, "sell", 100_000, 0.5]]  # both take liquidity
    a, fa, _ = run(world, market, costs="2x", every_day=False)
    b, fb, _ = run(world, limits, costs="2x", every_day=False)
    assert all(D(f["spread"]) > 0 for f in fa + fb)
    assert D(b.metrics["spread_adjustment"]) == D(a.metrics["spread_adjustment"])


def test_a_window_that_never_opens_and_a_week_that_closes_after_the_roll_are_refused(world):
    tmp, settings = world
    fx.scripted(tmp, id="fx-never", start="16:30", end="16:45")  # after flatten time (16:00)
    with pytest.raises(BacktestError, match="never opens"):
        run_backtest(RunRequest("fx-never", data="synthetic", costs="none"), settings, base_dir=tmp)
    with pytest.raises(ValueError, match="roll_time"):
        fx.forex(week_close="Fri 17:10", daily_break_end="17:15")

"""The risk layer: every rule blocks or shrinks, never adds; exits always go through."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from typer.testing import CliRunner

from paper2prod.backtest.runner import BacktestError, RunRequest, run_backtest
from paper2prod.calendar import TradingCalendar
from paper2prod.cli import app as cli_app
from paper2prod.config import RiskConfig
from paper2prod.risk import RiskConfigError, RiskLayer, load_ledger, nautilus_backstop, save_ledger
from paper2prod.settlement import SettledCash

from .test_backtest import catalog, project, settings  # noqa: F401 (fixtures)

T0 = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)

# Test values only: the user sets their own in config/risk.yaml.
VALUES = {
    "account": {"sizing_capital": "1000"},
    "limits": {
        "max_daily_loss": "50",
        "max_open_positions": 2,
        "max_position_share": "0.4",
        "max_orders_per_minute": 3,
        "price_band_pct": "0.05",
        "max_quote_age_seconds": 60,
    },
    "strategies": {"s1": {"cash_share": "0.5"}, "s2": {"cash_share": "0.5"}},
}


def layer(**over) -> RiskLayer:
    data = json.loads(json.dumps(VALUES))
    for key, value in over.items():
        section, name = key.split("__")
        data[section][name] = value
    r = RiskLayer(RiskConfig.model_validate(data))
    r.on_session_open(date(2026, 11, 30))
    return r


def entry(
    r, shares=1, *, strategy="s1", symbol="SPY", price=D(100), settled=D(1000), limit=None, at=T0
):
    if limit is None:
        r.mark(symbol, price, at, quote=True)
    return r.check_entry(
        strategy,
        symbol,
        shares,
        price=price,
        cost_of=lambda n: price * n,
        settled_available=settled,
        limit=limit,
        at=at,
    )


# --- config --------------------------------------------------------------------------------------


def test_unset_values_refuse_to_start():
    with pytest.raises(RiskConfigError) as e:
        RiskLayer(RiskConfig.model_validate({}))
    msg = str(e.value)
    assert "account.sizing_capital" in msg and "limits.price_band_pct" in msg


def test_cash_shares_adding_up_to_more_than_all_the_cash_are_refused():
    from pydantic import ValidationError

    data = json.loads(json.dumps(VALUES))
    data["strategies"] = {"s1": {"cash_share": "0.6"}, "s2": {"cash_share": "0.5"}, "s3": {}}
    with pytest.raises(ValidationError, match="cash shares total 110%"):
        RiskConfig.model_validate(data)
    data["strategies"]["s2"]["cash_share"] = "0.4"  # exactly all of it is fine
    assert RiskConfig.model_validate(data).strategies["s2"].cash_share == D("0.4")


def test_missing_lists_strategy_shares():
    cfg = RiskConfig.model_validate(VALUES)
    assert cfg.missing(["s1"]) == []
    assert cfg.missing(["other"]) == ["strategies.other.cash_share"]


# --- shrink rules --------------------------------------------------------------------------------


def test_a_buy_that_fits_is_allowed_unchanged():
    d = entry(layer(), 3)
    assert d.action == "allow" and d.shares == 3


def test_the_strategy_budget_shrinks_a_buy():
    # position share 0.4 x 1000 = 400 binds before the 0.5 x 1000 = 500 budget
    d = entry(layer(limits__max_position_share="1"), 10)
    assert d.action == "shrink" and d.shares == 5 and d.rule == "budget"


def test_the_position_share_shrinks_a_buy():
    d = entry(layer(), 10)
    assert d.action == "shrink" and d.shares == 4 and d.rule == "position share"


def test_settled_cash_shrinks_a_buy():
    d = entry(layer(), 10, settled=D(250))
    assert d.action == "shrink" and d.shares == 2 and d.rule == "settled cash"


def test_no_room_blocks():
    r = layer()
    r.on_fill("s1", "SPY", "buy", 4, D(100), D(0), T0)
    d = entry(r, 1)
    assert d.action == "block" and d.rule == "position share"


def test_fees_count_toward_the_budget():
    r = layer()
    r.mark("SPY", D(100), T0, quote=True)
    d = r.check_entry(
        "s1",
        "SPY",
        4,
        price=D(100),
        cost_of=lambda n: D(100) * n + D(5),
        settled_available=D(1000),
        limit=None,
        at=T0,
    )
    assert d.shares == 3  # 4 x 100 + 5 > 400


# --- block rules ---------------------------------------------------------------------------------


def test_open_positions_block_a_new_symbol_but_not_adding():
    r = layer(limits__max_position_share="1")
    r.on_fill("s1", "AAA", "buy", 1, D(10), D(0), T0)
    r.on_fill("s2", "BBB", "buy", 1, D(10), D(0), T0)
    assert entry(r, 1, symbol="CCC").rule == "open positions"
    assert entry(r, 1, symbol="AAA").allowed


def test_order_rate():
    r = layer()
    for i in range(3):
        r.on_order(T0 + timedelta(seconds=i))
    assert entry(r, 1, at=T0 + timedelta(seconds=10)).rule == "order rate"
    assert entry(r, 1, at=T0 + timedelta(seconds=62)).allowed


def test_price_band():
    r = layer()
    r.mark("SPY", D(100), T0, quote=True)
    assert entry(r, 1, limit=D(104)).allowed
    blocked = entry(r, 1, limit=D(50))
    assert blocked.rule == "price band" and "more than 5.00%" in blocked.reason
    assert entry(layer(), 1, symbol="NEW", limit=D(10)).rule == "price band"  # no price yet


def test_stale_quote_blocks_market_orders():
    r = layer()
    r.mark("SPY", D(100), T0, quote=True)
    d = r.check_entry(
        "s1",
        "SPY",
        1,
        price=D(100),
        cost_of=lambda n: D(100) * n,
        settled_available=D(1000),
        limit=None,
        at=T0 + timedelta(seconds=61),
    )
    assert d.rule == "stale quote" and "61s old" in d.reason
    fresh = layer()
    fresh.mark("SPY", D(100))  # a bar's price, but no quote ever seen
    d = fresh.check_entry(
        "s1",
        "SPY",
        1,
        price=D(100),
        cost_of=lambda n: D(100) * n,
        settled_available=D(1000),
        limit=None,
        at=T0,
    )
    assert d.rule == "stale quote" and "no quote yet" in d.reason


def test_daily_loss_halts_entries_for_the_day_only():
    r = layer()
    r.on_fill("s1", "SPY", "buy", 4, D(100), D(1), T0)
    r.on_fill("s1", "SPY", "sell", 4, D(88), D(1), T0)  # -48 - 2 fees = -50
    assert r.halted and "reached the 50 limit" in r.halted
    assert entry(r, 1).rule == "halted"
    assert r.check_exit("s1", "SPY", 1, at=T0).allowed  # exits still go through
    r.on_session_open(date(2026, 12, 1))
    assert not r.halted and entry(r, 1).allowed


def test_open_losses_count_toward_the_daily_loss():
    r = layer()
    r.on_fill("s1", "SPY", "buy", 4, D(100), D(0), T0)
    r.mark("SPY", D(87))
    assert r.day_result() == D(-52)
    # No fill is needed: the next entry is checked against the day's result as it stands.
    blocked = entry(r, 1, strategy="s2", symbol="QQQ", price=D(50))
    assert blocked.rule == "halted" and r.halted
    assert [e.action for e in r.events] == ["halt", "block"]


def test_manual_halt_and_pause():
    r = layer()
    r.pause("s1")
    assert entry(r, 1).rule == "paused" and entry(r, 1, strategy="s2").allowed
    r.halt_entries("monitor: halt entries")
    assert entry(r, 1, strategy="s2").rule == "halted"


def test_only_blocks_shrinks_and_halts_are_recorded():
    r = layer()
    entry(r, 1)
    entry(r, 10)
    r.pause("s1")
    entry(r, 1)
    assert [(e.action, e.rule) for e in r.events] == [
        ("shrink", "position share"),
        ("block", "paused"),
    ]
    assert r.events[0].requested == 10 and r.events[0].allowed == 4


def test_never_more_than_asked():
    r = layer(limits__max_position_share="1")
    for want in (1, 2, 3, 5, 50):
        d = entry(r, want)
        assert d.shares <= want


# --- the ledger and the backstop -----------------------------------------------------------------


def test_ledger_round_trips_between_sessions(tmp_path):
    cal = TradingCalendar()
    path = tmp_path / "risk" / "paper-ledger.json"
    ledger, last = load_ledger(path, cal, seed=D("1000"))
    assert last is None and ledger.settled == D("1000") and ledger.pending == []
    ledger.on_buy(D("400"))
    ledger.on_sell(date(2026, 11, 27), D("410"))
    save_ledger(path, ledger, date(2026, 11, 27))
    again, last = load_ledger(path, cal, seed=D("999999"))
    assert last == date(2026, 11, 27) and again.settled == D("600")
    assert again.pending == ledger.pending and isinstance(again, SettledCash)


def test_nautilus_backstop():
    cfg = RiskConfig.model_validate(VALUES)
    out = nautilus_backstop(cfg, ["SPY.XNAS"])
    assert out == {
        "max_order_submit_rate": "3/00:01:00",
        "max_notional_per_order": {"SPY.XNAS": 400},
    }


# --- in a backtest -------------------------------------------------------------------------------


def risk_file(project, **limits):  # noqa: F811
    data = json.loads(json.dumps(VALUES))
    data["limits"].update(limits)
    data["strategies"] = {"hold-session": {"cash_share": "0.5"}}
    import yaml

    path = project / "risk.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def run(project, risk_path=None, **params):  # noqa: F811
    req = RunRequest(
        "hold-session", data="synthetic", params=params, with_risk=risk_path is not None
    )
    return run_backtest(
        req,
        settings(project),
        base_dir=project,
        costs_path=project / "costs.yaml",
        risk_path=risk_path,
    )


def test_backtests_ignore_the_risk_layer_by_default(project):  # noqa: F811
    result = run(project, shares=50)
    assert result.run.status == "ok" and "risk" not in result.run.metrics


def test_with_risk_shrinks_big_buys(project):  # noqa: F811
    result = run(project, risk_file(project, max_position_share="1"), shares=50)
    assert result.run.status == "ok", result.run.error
    m = result.run.metrics
    assert m["risk"]["shrinks"] > 0
    assert any(w.startswith("RISK LAYER ON") for w in result.run.warnings)
    events = json.loads((result.folder / "risk_events.json").read_text())
    assert events[0]["rule"] == "budget" and events[0]["requested"] == 50
    # 0.5 x 1000 of budget: no buy is ever above it
    import pandas as pd

    fills = pd.read_parquet(result.folder / "fills.parquet")
    buys = fills[fills["side"] == "buy"]
    assert (buys["value"].astype(float) <= 500).all()


def test_with_risk_halts_after_the_daily_loss(project):  # noqa: F811
    result = run(
        project, risk_file(project, max_daily_loss="0.01", max_position_share="1"), shares=1
    )
    assert result.run.status == "ok", result.run.error
    assert result.run.metrics["risk"]["halts"] >= 1


def test_with_risk_needs_every_value(project):  # noqa: F811
    path = project / "risk.yaml"
    path.write_text('account: {sizing_capital: "1000"}\n')
    with pytest.raises(BacktestError, match=r"set these in .* first: limits\.max_daily_loss"):
        run(project, path)


def test_cli_risk_show(tmp_path, monkeypatch):
    import yaml

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "risk.yaml").write_text(yaml.safe_dump(VALUES))
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    out = CliRunner().invoke(cli_app, ["risk", "show"])
    assert out.exit_code == 0 and "price_band_pct" in out.output and "All set." in out.output
    (cfg / "risk.yaml").write_text("account: {sizing_capital: null}\n")
    out = CliRunner().invoke(cli_app, ["risk", "show"])
    assert out.exit_code == 1 and "Unset: account.sizing_capital" in out.output


# --- working orders count toward the caps ------------------------------------------------------


def test_a_working_buy_counts_toward_the_budget_and_the_position_share():
    r = layer()
    assert entry(r, 4).shares == 4  # $400 of a $500 budget and a $400 symbol cap
    r.on_order(T0, key="o1", strategy="s1", symbol="SPY", shares=4, cost=D(400))
    second = entry(r, 4)  # the first hasn't filled yet
    assert second.action == "block" and second.rule == "position share"
    r.release("o1")  # cancelled or rejected: the room comes back
    assert entry(r, 4).shares == 4


def test_a_working_buy_counts_as_an_open_position():
    r = layer(limits__max_open_positions=1)
    r.on_order(T0, key="o1", strategy="s1", symbol="SPY", shares=1, cost=D(100))
    assert entry(r, 1, strategy="s2", symbol="QQQ").rule == "open positions"
    assert entry(r, 1, strategy="s2", symbol="SPY").allowed  # adding to the same symbol


def test_a_fill_moves_a_working_buy_into_the_position_without_double_counting():
    r = layer()
    r.on_order(T0, key="o1", strategy="s1", symbol="SPY", shares=4, cost=D(400))
    r.release("o1", cost=D(200))  # half filled: 200 still working
    r.on_fill("s1", "SPY", "buy", 2, D(100), D(0), T0)
    assert r.strategy_value("s1") == D(400)
    r.release("o1")
    r.on_fill("s1", "SPY", "buy", 2, D(100), D(0), T0)
    assert r.strategy_value("s1") == D(400)


def test_with_risk_two_buys_on_one_bar_stay_within_the_budget(project):  # noqa: F811
    import shutil
    from pathlib import Path

    import pandas as pd
    import yaml

    extra = Path(__file__).resolve().parent / "strategies_extra" / "double-buyer"
    shutil.copytree(extra, project / "strategies" / "double-buyer")
    data = json.loads(json.dumps(VALUES))
    data["limits"].update(max_position_share="0.5", max_orders_per_minute=10)
    data["strategies"] = {"double-buyer": {"cash_share": "0.5"}}
    (project / "risk.yaml").write_text(yaml.safe_dump(data))
    result = run_backtest(
        RunRequest("double-buyer", data="synthetic", costs="none", with_risk=True),
        settings(project),
        base_dir=project,
        costs_path=project / "costs.yaml",
        risk_path=project / "risk.yaml",
    )
    assert result.run.status == "ok", result.run.error
    fills = pd.read_parquet(result.folder / "fills.parquet")
    bought = (
        fills[fills["side"] == "buy"]
        .groupby("session")["value"]
        .apply(lambda v: sum(map(float, v)))
    )
    assert len(bought) > 0 and (bought <= 500).all()  # 0.5 x 1000: budget and position cap

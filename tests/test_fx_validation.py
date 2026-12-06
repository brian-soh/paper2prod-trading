"""Gate 1 for forex: the quote shuffle, a whole validation, and the promotion checks."""

import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from paper2prod.backtest.runner import _session_windows
from paper2prod.backtest.runs import RunStore
from paper2prod.config import RiskConfig, load_gates
from paper2prod.data.manifest import load_manifest, save_manifest
from paper2prod.fx.backtest import load_fx_data
from paper2prod.fx.shuffle import permute_fx, prepare_fx
from paper2prod.promotion import PromotionError, log_for, promote, review
from paper2prod.research.store import PaperStore
from paper2prod.validation.run import ValidationRequest, run_validation

from . import fx_helpers as fx
from .fx_helpers import EURUSD, USDCAD
from .test_validation import small_gates

ROOT = Path(__file__).resolve().parents[1]
SID = "fx-val"
SPAN = {"start": date(2024, 1, 1), "end": date(2024, 4, 30)}
# Test values only: the user sets their own in config/risk.yaml.
FOREX_RISK = {
    "sizing_capital": "100000",
    "max_daily_loss": "2000",
    "max_leverage": "3",
    "max_pair_notional": "250000",
    "max_currency_exposure": "250000",
    "max_orders_per_minute": 10,
    "price_band_pct": "0.01",
    "max_quote_age_seconds": 30,
    "strategies": {SID: {"max_notional": "200000"}},
}
RISK = RiskConfig.model_validate({"forex": FOREX_RISK})


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def strategy(tmp: Path, units: int = 20_000) -> None:
    """The demo's rule as a plain (not demo) test strategy, so it can be validated for a gate."""
    folder = tmp / "strategies" / SID
    folder.mkdir(parents=True, exist_ok=True)
    demo = ROOT / "examples" / "fx-momentum-demo"
    shutil.copy(demo / "strategy.py", folder / "strategy.py")
    text = (demo / "strategy.yaml").read_text()
    text = text.replace("id: fx-momentum-demo", f"id: {SID}").replace("demo: true", "demo: false")
    (folder / "strategy.yaml").write_text(text.replace("units: 100000", f"units: {units}"))


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """A project in git with one finished forex validation on (relabelled) real data."""
    tmp = tmp_path_factory.mktemp("fxval")
    settings = fx.fx_settings(tmp)
    synthetic = settings.forex.synthetic_catalog_path
    fx.build(synthetic, fx.synth(effect=Decimal(3), **SPAN), fx.synth(USDCAD, **SPAN))
    shutil.copytree(synthetic, settings.forex.catalog_path)  # relabel it, to run the real path
    m = load_manifest(settings.forex.catalog_path)
    save_manifest(
        settings.forex.catalog_path, m.model_copy(update={"synthetic": False, "generator": None})
    )
    strategy(tmp)
    fx.costs_file(tmp)
    (tmp / "src").mkdir()
    (tmp / "src" / "platform.py").write_text("# stands in for the platform code\n")
    (tmp / ".gitignore").write_text("data/\nfx-real/\nfx-synthetic/\nlibrary/\n__pycache__/\n")
    git(tmp, "init", "-q")
    git(tmp, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    git(tmp, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "init")
    v = run_validation(
        ValidationRequest(SID, data="real", workers=0, n_permutations=3),
        settings,
        small_gates(),
        base_dir=tmp,
        costs_path=tmp / "costs.yaml",
        library=PaperStore(tmp / "library"),
    )
    assert v.status == "ok", v.error
    return tmp, v


@pytest.fixture
def proj(tmp_path, template):
    dst = tmp_path / "proj"
    shutil.copytree(template[0], dst)
    return dst


def kw(proj, risk=RISK):
    return {
        "base_dir": proj,
        "library": PaperStore(proj / "library"),
        "risk": risk,
        "gates": load_gates(ROOT / "config" / "gates.yaml"),
    }


# --- the shuffle ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def loaded(template):
    tmp, _ = template
    settings = fx.fx_settings(tmp)
    cal = fx.fx_calendar()
    sessions = cal.sessions(date(2024, 1, 1), date(2024, 1, 31))
    data = load_fx_data(
        settings.forex.synthetic_catalog_path, EURUSD, cal, sessions, base="CAD", model=None
    )
    opens, _ = _session_windows(cal, sessions)
    return data, prepare_fx(data, opens), sessions


def mids(data):
    q = data.quotes["EUR/USD"]
    return np.array([(float(x.bid_price) + float(x.ask_price)) / 2 for x in q])


def test_a_shuffle_keeps_the_moves_and_the_spreads_and_changes_only_their_order(loaded):
    data, prepared, sessions = loaded
    a, b, other = permute_fx(prepared, 1), permute_fx(prepared, 1), permute_fx(prepared, 2)
    real, shuffled = data.quotes["EUR/USD"], a.quotes["EUR/USD"]
    assert len(prepared.days) == len(sessions)
    assert [q.ts_event for q in shuffled] == [q.ts_event for q in real]  # times stay put
    assert mids(a).tolist() == mids(b).tolist() and mids(a).tolist() != mids(other).tolist()
    assert mids(a)[0] == pytest.approx(mids(data)[0], abs=1e-4)  # starts where the real one does
    assert not np.allclose(mids(a), mids(data))
    # The same set of moves between quotes, in a different order.
    assert sorted(np.round(np.diff(np.log(mids(data))), 5)) == pytest.approx(
        sorted(np.round(np.diff(np.log(mids(a))), 5)), abs=1e-4
    )

    def spreads(quotes):
        return sorted(round(float(q.ask_price) - float(q.bid_price), 5) for q in quotes)

    assert spreads(real) == spreads(shuffled)
    tick = Decimal("0.00005")
    assert all(q.bid_price.as_decimal() % tick == 0 for q in shuffled[::97])
    # The pair that converts the result into the base currency is left alone.
    assert a.quotes["USD/CAD"] is prepared.data.quotes["USD/CAD"]


def test_a_shuffle_breaks_the_planted_edge(loaded):
    data, prepared, _ = loaded
    cfg = fx.synth()

    def link(d):
        m = mids(d)
        leads, follows = [], []
        for minutes in prepared.days:
            first = minutes[0][0]
            a, b, c = (
                m[first + 4 * minute - 1]  # the last quote of that minute of the day
                for minute in (
                    cfg.anchor,
                    cfg.anchor + cfg.lead,
                    cfg.anchor + cfg.lead + cfg.follow,
                )
            )
            leads.append(b - a)
            follows.append(c - b)
        return np.corrcoef(leads, follows)[0, 1]

    assert link(data) > 0.6
    assert abs(np.mean([link(permute_fx(prepared, s)) for s in range(1, 6)])) < 0.3


# --- a whole validation ---------------------------------------------------------------------------


def test_a_forex_validation_runs_all_eight_tests_in_the_base_currency(template):
    tmp, v = template
    assert v.gate_eligible and not v.synthetic and v.permutations_done == 3
    assert set(v.result["tests"]) >= {"walk_forward", "cost_stress", "in_sample_permutation"}
    assert len(v.result["tests"]) == 8
    runs = RunStore(fx.fx_settings(tmp).research.db_path)
    logged = [runs.get(r) for r in v.run_ids]
    assert all(r.asset_class == "fx" and r.currency == "CAD" for r in logged)
    # The planted edge beats every shuffle.
    card = v.result["tests"]["in_sample_permutation"]["detail"]
    assert card["real"] > max(card["permuted"]) + 5 and card["p"] == 0.25  # 1 of (3 + 1)


def test_the_cost_stress_charges_the_minimum_and_the_odd_lot_penalty(template):
    """Correction 9: at 20,000 euros a trade the order is an odd lot and pays the minimum, and
    the Gate 1 cost stress must show both, doubled at 2x."""
    tmp, v = template
    runs = RunStore(fx.fx_settings(tmp).research.db_path)
    by_level = {r.cost_level: r for r in (runs.get(i) for i in v.run_ids)}
    assert set(by_level) == {"none", "1x", "2x"}
    one, two = by_level["1x"].metrics, by_level["2x"].metrics
    assert one["odd_lot_fills"] == one["fills"] > 0
    assert Decimal(two["odd_lot_penalty"]) > Decimal(one["odd_lot_penalty"]) > 0
    per_order = Decimal(one["commission"]) / one["fills"]
    assert Decimal("3.2") < per_order < Decimal("3.6")  # the 2.50 dollar minimum, in CAD
    table = v.result["tests"]["cost_stress"]["detail"]
    assert Decimal(by_level["none"].metrics["pnl"]) > Decimal(one["pnl"]) > Decimal(two["pnl"])
    assert table  # the card carries the three levels


# --- promotion ------------------------------------------------------------------------------------


def test_a_forex_promotion_needs_every_forex_limit_and_no_stock_one(proj, template):
    settings = fx.fx_settings(proj)
    ok = review(SID, settings, **kw(proj))
    assert ok.ok, ok.refusals
    setup = {row["k"]: row["v"] for row in ok.setup}
    assert setup["Forex sizing capital (fixed setting)"] == "CAD 100,000.00"
    assert setup["Largest position value"] == "CAD 200,000.00" and setup["Pair"] == "EUR/USD"
    assert "paper account only" in setup["Account"]
    assert "02:00 to 06:00" in setup["Trading window"]

    blank = review(SID, settings, **kw(proj, RiskConfig()))
    text = "; ".join(blank.refusals)
    for name in (*FOREX_RISK, f"strategies.{SID}.max_notional"):
        if name != "strategies":
            assert f"forex.{name} isn't set" in text
    assert "account.sizing_capital" not in text and "cash_share" not in text  # not a stock's
    assert not review(SID, settings, **kw(proj, None)).ok

    # Stock limits alone don't let a forex strategy through, and forex ones leave stock's blank.
    stock_only = RiskConfig.model_validate({"account": {"sizing_capital": "1000"}})
    assert not review(SID, settings, **kw(proj, stock_only)).ok
    assert "account.sizing_capital" in RISK.missing() and stock_only.forex.missing()

    unset = fx.fx_settings(proj, forex={"roll_time": None, "pairs": ["USD/CAD"]})
    refusals = "; ".join(review(SID, unset, **kw(proj)).refusals)
    assert "forex.roll_time" in refusals and "EUR/USD isn't in forex.pairs" in refusals


def test_only_the_user_promotes_and_the_record_says_it_is_forex(proj):
    settings = fx.fx_settings(proj)
    acks = {a.key for a in review(SID, settings, **kw(proj)).acks}
    with pytest.raises(PromotionError, match="type the strategy ID"):
        promote(SID, settings, note="why", typed_id="nope", acknowledged=acks, **kw(proj))
    with pytest.raises(PromotionError, match="write a note"):
        promote(SID, settings, note=" ", typed_id=SID, acknowledged=acks, **kw(proj))
    with pytest.raises(PromotionError, match=r"forex\.max_leverage"):
        promote(SID, settings, note="n", typed_id=SID, acknowledged=acks, **kw(proj, RiskConfig()))
    rec = promote(SID, settings, note="tested", typed_id=SID, acknowledged=acks, **kw(proj))
    assert rec["asset_class"] == "fx" and rec["to_stage"] == "paper_trading"
    assert rec["setup"] == rec["setup"] | {
        "asset_class": "fx",
        "pair": "EUR/USD",
        "window": ["02:00", "06:00"],
        "currency": "CAD",
        "sizing_capital": "100000",
        "max_notional": "200000",
    }
    from paper2prod.backtest.runner import Paths

    log = log_for(Paths(proj, settings))
    log.verify()
    assert log.active()[SID]["asset_class"] == "fx"


def test_the_report_is_written_for_a_forex_validation(template):
    from paper2prod.backtest.runner import Paths
    from paper2prod.report.data import build, report_path

    tmp, v = template
    settings = fx.fx_settings(tmp)
    data = build(v.id, settings, base_dir=tmp, library=PaperStore(tmp / "library"))
    assert data["fx"] and data["currency"] == "CAD" and data["side"] == "Long and short"
    labels = [s.name for s in data["series"]]
    assert labels == ["Long and short, after costs", "Holding EUR/USD, same window"]
    assert data["benchmark_note"].startswith("02:00 to 06:00")
    assert len(data["series"][1].values) == len(data["series"][0].values)
    page = report_path(Paths(tmp, settings), v.id).read_text()
    assert "measured in CAD" in page and "Long-only" not in page


# --- the forex node's session: what starts, in which mode, and what refuses -----------------------

from datetime import UTC, datetime, timedelta  # noqa: E402

from paper2prod import gateway as gw  # noqa: E402
from paper2prod.fx.session import (  # noqa: E402
    fx_eligible,
    fx_node_dirs,
    restart_inside,
    run_fx_session,
)
from paper2prod.node.eligibility import eligible  # noqa: E402
from paper2prod.node.events import read_events  # noqa: E402
from paper2prod.node.session import NodeError  # noqa: E402
from paper2prod.node.state import load_state  # noqa: E402
from paper2prod.promotion import revoke  # noqa: E402

ACCOUNT = "DU1234567"
DAY = date(2024, 3, 12)
# Test values only: every one of these is the user's to choose in their own config.
NODE = {"shadow_sessions_required": 2, "max_clock_drift_seconds": "2", "flatten_grace_seconds": 60}


def node_settings(proj, *, restart="13:00", paper_orders=False, **forex):
    data = fx.fx_settings(proj, forex={"paper_orders": paper_orders, **forex}).model_dump()
    data["ibkr"] = {"paper": {"account_id": ACCOUNT, "restart_time": restart}}
    data["node"] = NODE
    return type(fx.fx_settings(proj)).model_validate(data)


class FakeFxGateway:
    """An IBKR session that reports what the test tells it to. It has no way to place an order."""

    def __init__(self, **over):
        self.accounts_list = [ACCOUNT]
        self.kind = "real-time"
        self.virtual: list[dict] = []
        self.execs: list[dict] = []
        self.opened: list[int] = []
        self.fail_on_open: set[int] = set()
        self.clock = None
        self.__dict__.update(over)

    def open(self, client_id: int):
        if client_id in self.fail_on_open:
            raise gw.GatewayError("nothing answers on 127.0.0.1:4002")
        self.opened.append(client_id)
        return self

    def accounts(self):
        return list(self.accounts_list)

    def fx_contract(self, base, quote):
        ids = {"EUR/USD": 12087792, "USD/CAD": 15016062}
        return {"con_id": ids[f"{base}/{quote}"], "sec_type": "CASH", "min_tick": 5e-05}

    def fx_quote(self, base, quote):
        return {"kind": self.kind, "bid": Decimal("1.1"), "ask": Decimal("1.1001")}

    def positions_detail(self):
        return list(self.virtual)

    def open_orders(self):
        return list(getattr(self, "working", []))

    def server_time(self):
        return self.clock()

    def account_summary(self):
        return [(ACCOUNT, "TotalCashValue", "1000000.00", "CAD")]

    def executions(self):
        return list(self.execs)

    def close(self):
        pass


@pytest.fixture
def env(proj, monkeypatch):
    """A project with the forex strategy promoted to paper trading and a complete config folder."""
    cfg = proj / "config"
    cfg.mkdir(exist_ok=True)
    import yaml

    (cfg / "risk.yaml").write_text(yaml.safe_dump({"forex": FOREX_RISK}))
    (cfg / "costs.yaml").write_text(fx.COSTS)
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("P2P_ENV", raising=False)
    settings = fx.fx_settings(proj)
    acks = {a.key for a in review(SID, settings, **kw(proj)).acks}
    promote(SID, settings, note="ok", typed_id=SID, acknowledged=acks, **kw(proj))
    return proj


def promoted_hash(proj) -> str:
    from paper2prod.backtest.runner import Paths

    return log_for(Paths(proj, fx.fx_settings(proj))).active()[SID]["code_hash"]


def early(day=DAY) -> datetime:
    """Half an hour before the strategy's window opens (02:00 New York)."""
    return fx.fx_calendar().at(day, "02:00") - timedelta(minutes=30)


def drive(settings, clock: list):
    """A stand-in for the live node: the session's core wired into a backtest engine and run
    over that forex day's quotes, as the tests of the core do."""

    def run_node(core, *, settings=settings, risk, pairs, rate_pairs, now):
        from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
        from nautilus_trader.config import LoggingConfig
        from nautilus_trader.model.currencies import CAD, EUR, USD
        from nautilus_trader.model.enums import AccountType, OmsType
        from nautilus_trader.model.identifiers import Venue
        from nautilus_trader.model.objects import Money

        cal = core.calendar
        data = load_fx_data(
            settings.forex.catalog_path, pairs[0], cal, [core.session], base="CAD", model=None
        )
        engine = BacktestEngine(
            BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR", bypass_logging=True))
        )
        engine.add_venue(
            Venue("IDEALPRO"),
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            base_currency=None,
            starting_balances=[Money(10**9, c) for c in (CAD, USD, EUR)],
        )
        for inst in data.instruments.values():
            engine.add_instrument(inst)
        for ticks in data.quotes.values():
            engine.add_data(ticks)
        clock.append(engine.kernel.clock.utc_now)
        core.wire(
            engine.kernel.msgbus,
            engine.kernel.exec_engine,
            engine.cache,
            engine.portfolio,
            engine.kernel.clock,
        )
        for strategy in core.strategies.values():
            engine.add_strategy(strategy)
        open_, close = cal.open_close(core.session)
        engine.run(start=open_ - timedelta(minutes=1), end=close + timedelta(minutes=1))
        core.tick()

    return run_node


def fx_session(proj, gateway=None, *, at=None, settings=None, check_only=False):
    settings = settings or node_settings(proj)
    gateway = gateway or FakeFxGateway()
    clock: list = []
    start = at or early()

    def now():
        return max(clock[-1](), start) if clock else start

    gateway.clock = now
    out = run_fx_session(
        settings,
        proj,
        open_session=gateway.open,
        run_node=drive(settings, clock),
        now=now,
        check_only=check_only,
    )
    return out, gateway, settings


def test_a_promoted_forex_strategy_runs_a_shadow_session_and_reconciles(env):
    out, gateway, settings = fx_session(env)
    assert out.ok and out.started and out.mode == "shadow", (out.problem, out.checks)
    assert out.shadow_because == ["forex.paper_orders is false"]
    assert out.session == DAY.isoformat() and out.checks.ok
    summary = out.summary
    assert summary["asset_class"] == "fx" and summary["flat"] and summary["currency"] == "CAD"
    assert summary["strategies"][SID]["fills"] == 2 and summary["strategies"][SID]["flat"]
    assert out.recon.ok and out.recon.rows[0].item == "Forex book flat"
    dirs = fx_node_dirs(settings, env)
    assert dirs.root.name == "paper-fx" and not (dirs.root.parent / "paper").exists()
    state = load_state(dirs.state)
    assert state.sessions[DAY.isoformat()]["reconciled"] is True
    # The kill script's self-test, the checks and the reconciliation each used their own ID;
    # the forex node's own ID was never opened by the session code (shadow sends nothing).
    ids = settings.ibkr.paper.client_ids
    assert set(gateway.opened) == {ids.kill, ids.check} and ids.fx_node not in gateway.opened
    names = [c.name for c in out.checks.checks]
    assert "Forex book is flat" in names and "No gateway restart during the session" in names


def test_each_node_runs_only_its_own_asset_class(env):
    settings = node_settings(env)
    from paper2prod.config import load_risk

    risk = load_risk()
    stock_ok, stock_refused = eligible(settings, env, risk)
    assert stock_ok == [] and stock_refused == []  # the stock node doesn't even list it
    fx_ok, fx_refused = fx_eligible(settings, env, risk, fx.fx_calendar(), DAY)
    assert [r.id for r in fx_ok] == [SID] and fx_refused == []
    assert fx_ok[0].params == fx_ok[0].promotion["setup"]["chosen_params"]


def test_a_window_or_a_session_that_contains_the_gateway_restart_is_refused(env):
    # 23:45 in Vancouver is 02:45 in New York: inside the strategy's 02:00 to 06:00 window.
    inside = node_settings(env, restart="23:45")
    out, gateway, _ = fx_session(env, settings=inside)
    assert not out.started and out.problem == "no promoted forex strategy can run"
    assert "gateway's daily restart" in out.refusals[0].reasons[0] and gateway.opened == []
    # 22:15 in Vancouver is 01:15 in New York: before the window, but after a node started at
    # 01:00 would already be running. The strategy is fine; the session must start later.
    before = node_settings(env, restart="22:15")
    cal = fx.fx_calendar()
    at = cal.at(DAY, "02:00") - timedelta(minutes=60)
    out, _, _ = fx_session(env, settings=before, at=at)
    assert not out.started and "start the forex node after the restart" in out.problem
    out, _, _ = fx_session(env, settings=before, at=at + timedelta(minutes=30))
    assert out.started and out.ok
    start, end = datetime(2024, 3, 12, 5, 0, tzinfo=UTC), datetime(2024, 3, 12, 9, 0, tzinfo=UTC)
    assert restart_inside(inside, start, end) == datetime(2024, 3, 12, 6, 45, tzinfo=UTC)
    assert restart_inside(inside, start, start + timedelta(hours=1)) is None
    # The loop itself never runs into a restart either: it stops a minute before one that
    # falls between the planned end and the forex day's close.
    from paper2prod.fx.session import hard_stop_for

    close = cal.open_close(DAY)[1]
    afternoon = node_settings(env, restart="13:30")  # 16:30 in New York, before the 17:00 close
    assert hard_stop_for(afternoon, at, close) == close - timedelta(minutes=31)
    assert hard_stop_for(node_settings(env, restart="15:00"), at, close) == close


def test_what_refuses_a_forex_session(env):
    def refused(settings=None, gateway=None, **kw):
        out, gateway, _ = fx_session(env, gateway, settings=settings, **kw)
        assert not out.started
        return out, gateway

    out, _ = refused(node_settings(env, pairs=["USD/CAD"]))
    assert "EUR/USD isn't in forex.pairs" in out.refusals[0].reasons[0]
    out, _ = refused(gateway=FakeFxGateway(kind="none"))
    assert "Forex quotes" in out.problem
    out, _ = refused(gateway=FakeFxGateway(accounts_list=["U1234567"]))
    assert "IB Gateway up and logged in" in out.problem
    out, gateway = refused(gateway=FakeFxGateway(fail_on_open={9}))
    assert "nothing answers" in out.problem
    # After the window: nothing left to trade today.
    late = fx.fx_calendar().at(DAY, "06:00") + timedelta(minutes=5)
    out, _ = refused(at=late)
    assert "already over" in out.problem
    # Unset config stops everything before any connection.
    for settings, match in (
        (node_settings(env, restart=None), "ibkr.paper.restart_time"),
        (node_settings(env, margin_rate=None), "forex.margin_rate"),
        (node_settings(env, roll_time=None), "forex.roll_time"),
    ):
        gateway = FakeFxGateway()
        with pytest.raises(NodeError, match=match):
            fx_session(env, gateway, settings=settings)
        assert gateway.opened == []
    (env / "config" / "risk.yaml").write_text("forex: {sizing_capital: '100000'}\n")
    with pytest.raises(NodeError, match=r"forex\.max_daily_loss"):
        fx_session(env)


def test_delayed_quotes_are_shadow_only_and_orders_need_finished_shadow_sessions(env):
    out, _, _ = fx_session(env, FakeFxGateway(kind="delayed"), check_only=True)
    assert out.checks.ok and out.data == "delayed" and out.mode == "shadow"
    wants = node_settings(env, paper_orders=True)
    out, _, _ = fx_session(env, settings=wants, check_only=True)
    assert out.mode == "shadow"
    assert out.shadow_because == [f"{SID} has 0 of 2 clean shadow sessions at its promoted code"]
    # One real shadow session counts; the stock node's orders switch is a different setting.
    fx_session(env, settings=wants)
    out, _, _ = fx_session(env, settings=wants, check_only=True, at=early(date(2024, 3, 13)))
    assert out.shadow_because == [f"{SID} has 1 of 2 clean shadow sessions at its promoted code"]
    assert "orders" not in type(wants.forex).model_fields or wants.node.paper.orders is False


def test_revoked_or_changed_code_never_runs(env):
    settings = node_settings(env)
    strategy_file = env / "strategies" / SID / "strategy.py"
    original = strategy_file.read_text()
    strategy_file.write_text(original + "\n# edited after the promotion\n")
    out, gateway, _ = fx_session(env)
    assert not out.started and gateway.opened == []
    assert any("changed" in r or "hash" in r for r in out.refusals[0].reasons)
    events = read_events(fx_node_dirs(settings, env).events(DAY))
    assert [e["kind"] for e in events] == ["refused", "node"]
    strategy_file.write_text(original)
    revoke(SID, fx.fx_settings(env), note="stop", base_dir=env)
    out, gateway, _ = fx_session(env)
    assert not out.started and out.refusals == [] and gateway.opened == []


def test_a_book_that_is_not_flat_blocks_the_next_session_until_cleared(env, monkeypatch):
    import json

    from typer.testing import CliRunner

    from paper2prod.cli import app as cli_app
    from paper2prod.fx.node import book_path

    settings = node_settings(env)
    dirs = fx_node_dirs(settings, env)
    path = book_path(dirs, "shadow")
    path.parent.mkdir(parents=True, exist_ok=True)
    book = {"session": "2024-03-11", "base": "CAD", "commission_paid": "0"}
    book |= {"balances": {"CAD": "100000", "EUR": "5000", "USD": "-5500"}}
    path.write_text(json.dumps(book | {"positions": {"EUR/USD": 5000}}))
    out, _, _ = fx_session(env)
    assert not out.started and "Forex book is flat" in out.problem
    assert "EUR/USD +5,000" in out.problem
    # IBKR's own pair position never decides what is held. In shadow mode a disagreement is a
    # note. With paper orders on, the engine would adopt IBKR's figure when it connects, so
    # the session does not start until the two agree.
    virtual = [{"account": ACCOUNT, "symbol": "EUR", "currency": "USD", "sec_type": "CASH"}]
    virtual[0] |= {"con_id": 12087792, "shares": Decimal(5000)}
    path.write_text(json.dumps(book | {"positions": {}}))
    out, _, _ = fx_session(env, FakeFxGateway(virtual=virtual), check_only=True)
    note = next(c for c in out.checks.checks if "against our book" in c.name)
    assert out.checks.ok and not note.ok and not note.blocking and "EUR/USD 5000" in note.detail
    state = {"sessions": {}}
    for day in ("2024-03-07", "2024-03-08"):  # two clean shadow sessions on record
        ran = {SID: {"mode": "shadow", "code_hash": promoted_hash(env)}}
        state["sessions"][day] = {"mode": "shadow", "data": "real-time", "clean": True}
        state["sessions"][day] |= {"reconciled": True, "strategies": ran}
    dirs.state.write_text(json.dumps(state))
    orders = node_settings(env, paper_orders=True)
    out, _, _ = fx_session(env, FakeFxGateway(virtual=virtual), settings=orders, check_only=True)
    blocked = next(c for c in out.checks.checks if "against our book" in c.name)
    assert out.mode == "orders" and blocked.blocking and not out.checks.ok
    assert "does not start" in blocked.detail
    out, _, _ = fx_session(env, settings=orders, check_only=True)
    assert out.mode == "orders" and out.checks.ok  # they agree: both show nothing
    dirs.state.unlink()
    # A forex order left working at IBKR by an earlier run blocks any session, shadow too.
    stray = {"sec_type": "CASH", "con_id": 12087792, "action": "BUY", "qty": 1000}
    out, _, _ = fx_session(env, FakeFxGateway(working=[stray | {"status": "Submitted"}]))
    assert not out.started and "No forex order left open" in out.problem
    stock_order = {"sec_type": "STK", "con_id": 756733, "action": "BUY", "status": "Submitted"}
    out, _, _ = fx_session(env, FakeFxGateway(working=[stock_order]), check_only=True)
    assert out.checks.ok  # the stock node's orders are not the forex node's business
    # The node commands reach the forex node's own folder with --asset fx, and the stock
    # node's without it.
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings)
    monkeypatch.chdir(env)
    # After the kill script (or you, in IBKR) closed what the book still records, the book is
    # set flat by a typed command with a note, and the next session can start.
    path.write_text(json.dumps(book | {"positions": {"EUR/USD": 5000}}))
    clear = ["node", "--asset", "fx", "reconcile", "--clear"]
    assert CliRunner().invoke(cli_app, clear).exit_code == 1  # no note
    done = CliRunner().invoke(cli_app, [*clear, "--note", "closed by the kill script"])
    assert done.exit_code == 0 and "set to flat" in done.output
    saved = json.loads(path.read_text())
    assert saved["positions"] == {} and saved["balances"] == book["balances"]  # balances kept
    kept = json.loads((dirs.root / "book-cleared.jsonl").read_text().splitlines()[0])
    assert kept["was"] == {"EUR/USD": 5000} and kept["note"] == "closed by the kill script"
    assert CliRunner().invoke(cli_app, [*clear, "--note", "again"]).exit_code == 1  # nothing left
    fx_session(env)  # a session on record
    status = CliRunner().invoke(cli_app, ["node", "--asset", "fx", "status"])
    assert status.exit_code == 0 and DAY.isoformat() in status.output
    stock = CliRunner().invoke(cli_app, ["node", "status"])
    assert stock.exit_code == 0 and DAY.isoformat() not in stock.output
    assert CliRunner().invoke(cli_app, ["node", "--asset", "bonds", "status"]).exit_code == 2


def test_the_check_says_no_strategy_can_run_rather_than_blaming_the_day(env):
    out, _, _ = fx_session(env, settings=node_settings(env, pairs=["USD/CAD"]), check_only=True)
    day = next(c for c in out.checks.checks if c.name == "Forex day found")
    assert not day.ok and day.detail == "no forex strategy can run, so there is no trading window"

"""The backtest runner on small synthetic catalogs: costs, fills, guards and the runs log."""

import shutil
from datetime import date
from decimal import Decimal as D
from itertools import pairwise
from pathlib import Path

import pandas as pd
import pytest

from paper2prod.backtest.runner import BacktestError, RunRequest, run_backtest
from paper2prod.backtest.runs import RunStore
from paper2prod.calendar import TradingCalendar
from paper2prod.config import Settings
from paper2prod.data.catalog import read_quotes
from paper2prod.data.manifest import load_manifest, save_manifest
from paper2prod.data.synthetic import SynthConfig, build_catalog
from paper2prod.research.store import PaperMeta, PaperStore

HERE = Path(__file__).resolve().parent
# Spans the T+2 -> T+1 settlement switch on 2024-05-28.
START, END = date(2024, 5, 20), date(2024, 6, 7)
COSTS = (
    "schedule: fixed\n"
    'fixed: {per_share: "0.005", min_per_order: "1.00", max_pct_of_trade: "0.01"}\n'
)


@pytest.fixture(scope="module")
def catalog(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("cat") / "synthetic"
    build_catalog(SynthConfig(seed=7, start=START, end=END), TradingCalendar(), path)
    return path


@pytest.fixture
def project(tmp_path, catalog) -> Path:
    shutil.copytree(HERE / "strategies", tmp_path / "strategies")
    (tmp_path / "examples").mkdir()
    shutil.copytree(catalog, tmp_path / "synthetic")
    (tmp_path / "costs.yaml").write_text(COSTS)
    return tmp_path


def settings(project: Path, **backtest) -> Settings:
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "data": {
                "catalog_path": str(project / "real"),
                "synthetic_catalog_path": str(project / "synthetic"),
            },
            "research": {"library_path": str(project / "library"), "db_path": "data/p2p.db"},
            "backtest": {"starting_cash": "25000"} | backtest,
        }
    )


def run(project, *, costs="1x", data="synthetic", settings_=None, **params):
    req = RunRequest("hold-session", data=data, costs=costs, params=params)
    return run_backtest(
        req,
        settings_ or settings(project),
        base_dir=project,
        costs_path=project / "costs.yaml",
        library=PaperStore(project / "library"),
    )


def fills(result) -> pd.DataFrame:
    return pd.read_parquet(result.folder / "fills.parquet")


# --- fills and costs -----------------------------------------------------------------------


def test_market_orders_fill_at_the_quote_of_the_signal_minute(project):
    result = run(project)
    assert result.run.status == "ok", result.run.error
    quotes = {q.ts_event: q for q in read_quotes(project / "synthetic", "SPY", "XNAS")}
    f = fills(result)
    for _, row in f.iterrows():
        q = quotes[row.ts]  # a quote exists at exactly the fill time: the signal bar's close
        expected = q.ask_price if row.side == "buy" else q.bid_price
        assert D(row.price) == expected.as_decimal()


def test_cost_levels_reconcile_exactly(project):
    none, one, two = (run(project, costs=c).run.metrics for c in ("none", "1x", "2x"))
    pnl = {k: D(m["pnl"]) for k, m in (("none", none), ("1x", one), ("2x", two))}
    # 1x pays commission and the half spread that "none" credits back.
    assert pnl["none"] - pnl["1x"] == D(one["commission"]) - D(none["spread_adjustment"])
    assert D(one["commission"]) == D("1.00") * one["fills"]  # 10 shares: the minimum each time
    # 2x: double commission, another half spread, and a one-tick slip on every 10-share fill.
    slip = D("0.01") * 10 * two["fills"]
    assert pnl["1x"] - pnl["2x"] == D(one["commission"]) + D(two["spread_adjustment"]) + slip


def test_cost_levels_other_than_none_need_costs_filled(project):
    (project / "costs.yaml").write_text("schedule: fixed\n")
    with pytest.raises(BacktestError, match=r"fixed\.per_share"):
        run(project, costs="1x")
    assert run(project, costs="none").run.status == "ok"


# --- guards --------------------------------------------------------------------------------


def test_platform_flattens_at_flatten_time(project):
    result = run(project, sell_after_minutes=0)
    m = result.run.metrics
    assert m["forced_flattens"] == m["sessions"] and m["not_flat_sessions"] == 0
    f = fills(result)
    assert set(f[f.side == "sell"].tag) == {"forced_flatten"}
    cal = TradingCalendar(flatten_minutes_before_close=5)
    for _, row in f[f.side == "sell"].iterrows():
        assert pd.Timestamp(row.ts, tz="UTC") == pd.Timestamp(cal.flatten_time(row.session))
    assert any("flattened by the platform" in w for w in result.run.warnings)


def test_long_only_guard_blocks_selling_more_than_held(project):
    m = run(project, sells_per_session=3).run.metrics
    assert m["blocked_orders"] == {"long only": 2 * m["sessions"]}


def test_settled_cash_t2_then_t1(project):
    # All-in every session: proceeds must settle before the next buy.
    result = run(project, shares=0)
    f = fills(result)
    buy_days = sorted(set(f[f.side == "buy"].session))
    before = [d for d in buy_days if d < date(2024, 5, 28)]
    after = [d for d in buy_days if d >= date(2024, 5, 29)]
    cal = TradingCalendar()
    # Before the switch, a buy's proceeds settle 2 sessions later: every other session.
    assert all(cal.session_after(a, 2) == b for a, b in pairwise(before))
    # After it, proceeds settle the next session: every session.
    assert after == cal.sessions(date(2024, 5, 29), END)
    assert result.run.metrics["blocked_orders"] == {}


def test_limit_orders_that_never_cross_are_cancelled_at_flatten(project):
    result = run(project, limit_offset="50.00")
    assert result.run.status == "ok", result.run.error
    assert result.run.metrics["fills"] == 0


# --- the runs log --------------------------------------------------------------------------


def test_every_run_is_recorded_with_what_it_ran_on(project):
    result = run(project, costs="2x", shares=5)
    r = RunStore(project / "data" / "p2p.db").get(result.run.id)
    manifest = load_manifest(project / "synthetic")
    assert r.status == "ok" and r.synthetic and r.data_kind == "synthetic"
    assert r.snapshot_id == manifest.snapshot_id
    assert (r.cost_level, r.commission_plan, r.starting_cash) == ("2x", "fixed", "25000")
    assert r.params["shares"] == 5 and r.code_hash.startswith("sha256:")
    assert r.costs_hash.startswith("sha256:") and r.nautilus_version == "1.230.0"
    assert r.start == "2024-05-20" and r.end == "2024-06-07"
    assert any("SYNTHETIC" in w for w in r.warnings)
    daily = pd.read_parquet(result.folder / "daily.parquet")
    assert len(daily) == r.metrics["sessions"] == len(TradingCalendar().sessions(START, END))


def test_failed_runs_are_recorded_too(project):
    result = run(project, shares=-1)
    assert result.run.status == "failed" and "positive" in result.run.error
    assert RunStore(project / "data" / "p2p.db").count(strategy="hold-session") == 1


def test_refuses_without_starting_cash(project):
    with pytest.raises(BacktestError, match="starting_cash"):
        run(project, settings_=settings(project, starting_cash=None))


def test_refuses_a_catalog_that_changed_since_its_manifest(project):
    victim = next((project / "synthetic" / "data").rglob("*.parquet"))
    victim.write_bytes(victim.read_bytes() + b"x")
    with pytest.raises(BacktestError, match="changed since its manifest"):
        run(project)


def test_unknown_strategy_lists_the_known_ones(project):
    with pytest.raises(BacktestError, match="hold-session"):
        run_backtest(RunRequest("nope", data="synthetic"), settings(project), base_dir=project)


def test_bad_params_fail_the_run_with_a_reason(project):
    result = run(project, no_such_param=1)
    assert result.run.status == "failed" and "params" in result.run.error


# --- paper status ----------------------------------------------------------------------------


def _as_real(project: Path) -> None:
    """Relabel the synthetic catalog as real, to exercise the real-data path offline."""
    shutil.copytree(project / "synthetic", project / "real")
    m = load_manifest(project / "real")
    save_manifest(project / "real", m.model_copy(update={"synthetic": False, "generator": None}))


def _library(project: Path) -> PaperStore:
    store = PaperStore(project / "library")
    paper = store.create(PaperMeta(title="A test paper", authors=["Testpaper"], published="2020"))
    assert paper.id == "testpaper2020"  # the paper_id in the test strategy.yaml
    return store


def test_first_real_run_marks_the_paper_backtested(project):
    store = _library(project)
    run(project)  # synthetic: no change
    assert store.get("testpaper2020").status == "to_read"
    _as_real(project)
    result = run(project, data="real")
    paper = store.get("testpaper2020")
    assert paper.status == "backtested" and result.run.id in paper.history[-1].reason
    run(project, data="real")  # already backtested: no second transition
    assert len(store.get("testpaper2020").history) == len(paper.history)


def test_demo_strategies_never_mark_a_paper(project):
    yml = project / "strategies" / "hold-session" / "strategy.yaml"
    yml.write_text(yml.read_text().replace("demo: false", "demo: true"))
    store = _library(project)
    _as_real(project)
    assert run(project, data="real").run.demo
    assert store.get("testpaper2020").status == "to_read"


def test_all_in_buys_larger_than_the_displayed_ask_never_overdraw(project):
    # ~7,500 shares against asks showing 100-2,000: most of each buy fills a tick worse.
    big = settings(project, starting_cash="2000000")
    for costs in ("1x", "2x"):
        result = run(project, costs=costs, settings_=big, shares=0)
        assert result.run.status == "ok", result.run.error
        assert result.run.metrics["sessions"] == len(TradingCalendar().sessions(START, END))


def test_a_run_the_engine_stops_early_is_failed(project, monkeypatch):
    from paper2prod.strategy import Paper2ProdStrategy

    # A guard that ignores book depth and fees (the original bug) lets a big buy overdraw:
    # Nautilus checks the order at the ask, then fills most of it a tick worse, and stops.
    monkeypatch.setattr(
        Paper2ProdStrategy, "_buy_cost", lambda self, shares, price, limit=None: price * shares
    )
    result = run(project, shares=0, settings_=settings(project, starting_cash="2000000"))
    assert result.run.status == "failed" and "stopped early" in result.run.error


def test_a_market_order_at_the_open_never_fills_at_yesterdays_quote(project):
    # In on_session_open the newest quote is the previous session's close. Filling against it
    # would hand the strategy the overnight gap, so the order is blocked: no price yet.
    shutil.copytree(HERE / "strategies_extra" / "open-buyer", project / "strategies" / "open-buyer")
    req = RunRequest("open-buyer", data="synthetic", costs="none")
    result = run_backtest(
        req, settings(project), base_dir=project, costs_path=project / "costs.yaml"
    )
    assert result.run.status == "ok", result.run.error
    sessions = len(TradingCalendar().sessions(START, END))
    assert result.run.metrics["fills"] == 0
    assert result.run.metrics["blocked_orders"] == {"no price yet": sessions}


def test_code_hash_covers_every_file_a_strategy_could_read(tmp_path):
    from paper2prod.backtest.strategies import code_hash

    folder = tmp_path / "s"
    shutil.copytree(HERE / "strategies" / "hold-session", folder)
    base = code_hash(folder)
    # Bytecode caches and Finder's .DS_Store are not code: they never change the hash.
    (folder / "__pycache__").mkdir(exist_ok=True)
    (folder / "__pycache__" / "strategy.cpython-312.pyc").write_bytes(b"x")
    (folder / "stale.pyc").write_bytes(b"x")
    (folder / ".DS_Store").write_bytes(b"x")
    assert code_hash(folder) == base
    # A data file the strategy could load its thresholds from does.
    (folder / "weights.csv").write_text("a,1\n")
    with_weights = code_hash(folder)
    assert with_weights != base
    (folder / "weights.csv").write_text("a,2\n")
    assert code_hash(folder) not in (base, with_weights)


def test_a_strategy_can_import_helper_modules_from_its_own_folder(tmp_path):
    from paper2prod.backtest.strategies import discover, load_classes

    for sid, shares in (("with-helper-a", 3), ("with-helper-b", 7)):
        folder = tmp_path / "strategies" / sid
        shutil.copytree(HERE / "strategies" / "hold-session", folder)
        (folder / "helper.py").write_text(f"DEFAULT_SHARES = {shares}\n")
        code = (folder / "strategy.py").read_text()
        code = code.replace(
            "from paper2prod.strategy import",
            "from .helper import DEFAULT_SHARES\nfrom paper2prod.strategy import",
        ).replace("shares: int = 10 ", "shares: int = DEFAULT_SHARES ")
        (folder / "strategy.py").write_text(code)
        yml = (folder / "strategy.yaml").read_text().replace("hold-session", sid)
        (folder / "strategy.yaml").write_text(yml)
    found, problems = discover([tmp_path / "strategies"])
    assert not problems
    # Each strategy gets its own helper, even though both files are called helper.py.
    for sid, shares in (("with-helper-a", 3), ("with-helper-b", 7)):
        _, config_cls = load_classes(found[sid])
        assert config_cls().shares == shares

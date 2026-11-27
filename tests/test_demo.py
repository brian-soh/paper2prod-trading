"""The gao2018-demo example: its timing, its signal rule, and the planted effect."""

import shutil
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from paper2prod.backtest.runner import RunRequest, run_backtest
from paper2prod.calendar import TradingCalendar
from paper2prod.data.synthetic import SynthConfig, build_catalog

from .test_backtest import COSTS, settings

ROOT = Path(__file__).resolve().parents[1]
# Includes the early close on 2024-07-03 (13:00 ET).
START, END = date(2024, 6, 10), date(2024, 7, 12)
NS = 1_000_000_000


@pytest.fixture(scope="module")
def catalogs(tmp_path_factory):
    out = {}
    for effect in ("0", "0.5"):
        path = tmp_path_factory.mktemp(f"demo{effect}") / "synthetic"
        cfg = SynthConfig(seed=11, start=START, end=END, effect=Decimal(effect))
        build_catalog(cfg, TradingCalendar(), path)
        out[effect] = path
    return out


def run_demo(tmp_path, catalog):
    project = tmp_path / catalog.parent.name
    shutil.copytree(ROOT / "examples", project / "examples")
    (project / "strategies").mkdir()
    shutil.copytree(catalog, project / "synthetic")
    (project / "costs.yaml").write_text(COSTS)
    result = run_backtest(
        RunRequest("gao2018-demo", data="synthetic"),
        settings(project),
        base_dir=project,
        costs_path=project / "costs.yaml",
    )
    assert result.run.status == "ok", result.run.error
    return result


@pytest.fixture(scope="module")
def runs(catalogs, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("demoruns")
    return {effect: run_demo(tmp, path) for effect, path in catalogs.items()}


def _utc(ns) -> pd.Timestamp:
    return pd.Timestamp(int(ns), tz="UTC")


def test_buys_at_the_last_half_hour_and_sells_before_flatten(runs):
    cal = TradingCalendar()
    result = runs["0.5"]
    fills = pd.read_parquet(result.folder / "fills.parquet")
    assert len(fills) > 0 and set(fills["tag"]) == {"strategy"}
    m = result.run.metrics
    assert m["forced_flattens"] == 0 and m["blocked_orders"] == {} and m["not_flat_sessions"] == 0
    for row in fills.itertuples():
        session = pd.Timestamp(row.session).date()
        _, close = cal.open_close(session)
        if row.side == "buy":
            assert _utc(row.ts) == pd.Timestamp(close - timedelta(minutes=30))
        else:
            assert _utc(row.ts) == pd.Timestamp(cal.flatten_time(session) - timedelta(minutes=1))


def test_early_close_moves_entry_and_exit(runs):
    fills = pd.read_parquet(runs["0.5"].folder / "fills.parquet")
    day = fills[fills["session"].map(lambda s: pd.Timestamp(s).date()) == date(2024, 7, 3)]
    if day.empty:
        pytest.skip("no signal on the early-close day with this seed")
    et = [_utc(t).tz_convert("America/New_York").strftime("%H:%M") for t in day["ts"]]
    assert et == ["12:30", "12:54"]


def test_trades_only_when_the_first_half_hour_is_up(runs):
    result = runs["0.5"]
    sig = pd.read_parquet(result.folder / "signals.parquet")
    assert set(sig["name"]) == {"first_half_hour_ret"} and not sig["on_price"].any()
    fills = pd.read_parquet(result.folder / "fills.parquet")
    bought = {pd.Timestamp(s).date() for s in fills.loc[fills["side"] == "buy", "session"]}
    cal = TradingCalendar()
    for ts, value in zip(sig["ts"], sig["value"], strict=True):
        session = _utc(ts).tz_convert("America/New_York").date()
        assert (session in bought) == (value > 0), session
    # one signal per session, except the first (no previous close)
    assert len(sig) == len(cal.sessions(START, END)) - 1


def test_the_planted_effect_shows_up_and_no_effect_does_not_help(runs):
    with_effect = runs["0.5"].run.metrics
    without = runs["0"].run.metrics
    assert with_effect["trades"] == without["trades"]  # the signal doesn't depend on the effect
    assert with_effect["total_return"] > without["total_return"]
    assert with_effect["total_return"] > 0


def test_the_demo_is_flagged(runs):
    run = runs["0.5"].run
    assert run.demo and run.synthetic and run.strategy == "gao2018-demo"

"""Run charts: record() and signals.parquet, the chart JSON, and the runs-log migration."""

import math
import shutil
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from paper2prod.backtest.runs import (
    PROMOTIONS_SCHEMA,
    SCHEMA,
    V5_COLUMNS,
    VALIDATIONS_SCHEMA,
    RunStore,
)
from paper2prod.calendar import TradingCalendar
from paper2prod.data.synthetic import SynthConfig, build_catalog
from paper2prod.strategy import Paper2ProdStrategy, StrategyError, TradingContext
from paper2prod.web.app import create_app

from .test_backtest import END, HERE, START, run, settings

NS = 1_000_000_000


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    path = tmp_path_factory.mktemp("chartcat") / "synthetic"
    build_catalog(SynthConfig(seed=7, start=START, end=END), TradingCalendar(), path)
    return path


@pytest.fixture
def project(tmp_path, catalog):
    shutil.copytree(HERE / "strategies", tmp_path / "strategies")
    (tmp_path / "examples").mkdir()
    shutil.copytree(catalog, tmp_path / "synthetic")
    (tmp_path / "costs.yaml").write_text(
        'schedule: fixed\nfixed: {per_share: "0.005", min_per_order: "1.00"}\n'
    )
    return tmp_path


@pytest.fixture
def done(project):
    """A finished run, and a client for an app that reads the same runs log."""
    result = run(project)
    assert result.run.status == "ok", result.run.error
    app = create_app(settings(project), allowed_hosts={"testserver"}, base_dir=project)
    return result, TestClient(app)


# --- record() ------------------------------------------------------------------------------


def fake_strategy(now_ns: int = 5 * NS):
    ctx = TradingContext(
        calendar=TradingCalendar(), sessions=[], ledger=None, estimate_fees=lambda *a: 0
    )
    clock = SimpleNamespace(timestamp_ns=lambda: now_ns)
    return SimpleNamespace(p2p=ctx, clock=clock), ctx


def test_record_logs_name_value_and_time():
    s, ctx = fake_strategy()
    Paper2ProdStrategy.record(s, "zscore", 1.5)
    Paper2ProdStrategy.record(s, "vwap", 512, on_price=True)
    Paper2ProdStrategy.record(s, "zscore", None)  # a gap
    assert ctx.signals[:2] == [(5 * NS, "zscore", 1.5), (5 * NS, "vwap", 512.0)]
    assert math.isnan(ctx.signals[2][2])
    assert ctx.signal_on_price == {"zscore": False, "vwap": True}


@pytest.mark.parametrize(
    ("name", "value", "kw"),
    [
        ("1bad", 1.0, {}),
        ("has space", 1.0, {}),
        ("x" * 41, 1.0, {}),
        ("ok", "abc", {}),
        ("ok", math.inf, {}),
    ],
)
def test_record_refuses_bad_names_and_values(name, value, kw):
    s, _ = fake_strategy()
    with pytest.raises(StrategyError):
        Paper2ProdStrategy.record(s, name, value, **kw)


def test_record_keeps_a_signal_on_one_panel():
    s, _ = fake_strategy()
    Paper2ProdStrategy.record(s, "vwap", 1.0, on_price=True)
    with pytest.raises(StrategyError, match="on_price=True"):
        Paper2ProdStrategy.record(s, "vwap", 1.0)


def test_runs_save_recorded_signals(done):
    result, _ = done
    sig = pd.read_parquet(result.folder / "signals.parquet")
    assert set(sig["name"]) == {"minutes_open", "avg_close"}
    assert sig.groupby("name")["on_price"].first().to_dict() == {
        "avg_close": True,
        "minutes_open": False,
    }
    # one value per bar per signal; the first bar of each session is minute 1
    assert (sig[sig["name"] == "minutes_open"]["value"] >= 1).all()
    assert result.run.symbol == "SPY"


# --- the chart JSON ------------------------------------------------------------------------


def test_overview_lists_sessions_trades_and_signals(done):
    result, client = done
    body = client.get(f"/runs/{result.run.id}/chart").json()
    assert body["sessions"][0] == "2024-05-20" and body["sessions"][-1] == "2024-06-07"
    assert body["sessions_traded"] == body["sessions"]  # hold-session trades every day
    assert body["default_session"] == "2024-05-20"
    assert body["synthetic"] is True and body["timezone"] == "America/Vancouver"
    assert {s["name"] for s in body["signals"]} == {"minutes_open", "avg_close"}
    assert len(body["daily"]["x"]) == len(body["daily"]["equity"]) == len(body["sessions"])


def test_session_chart_has_price_fills_and_signals(done):
    result, client = done
    body = client.get(f"/runs/{result.run.id}/chart/2024-05-21").json()
    assert body["symbol"] == "SPY" and body["notes"] == []
    assert len(body["x"]) == 390 and None not in body["price"]  # a full session of bars
    assert body["x"] == sorted(body["x"]) and body["open"] < body["x"][0] <= body["close"]
    assert [o["name"] for o in body["overlays"]] == ["avg_close"]
    assert [p["name"] for p in body["panels"]] == ["minutes_open"]
    assert body["panels"][0]["values"][:3] == [1.0, 2.0, 3.0]
    sides = [f["side"] for f in body["fills"]]
    assert sides == ["buy", "sell"] and body["fills"][0]["shares"] == 10
    # fills are on the bar of the signal minute, and keep their exact decimal prices
    assert body["fills"][0]["t"] in body["x"] and isinstance(body["fills"][0]["price"], str)
    assert body["prev_traded"] == "2024-05-20" and body["next_traded"] == "2024-05-22"
    assert body["open"] < body["flatten"] < body["close"]


def test_session_chart_refuses_days_it_cant_show(done):
    result, client = done
    rid = result.run.id
    assert "not a XNYS session" in client.get(f"/runs/{rid}/chart/2024-05-25").json()["error"]
    assert "outside this run" in client.get(f"/runs/{rid}/chart/2024-07-01").json()["error"]
    assert client.get(f"/runs/{rid}/chart/2024-05-25").status_code == 404
    assert client.get(f"/runs/{rid}/chart/yesterday").status_code == 400
    assert client.get("/runs/nope/chart").status_code == 404


def test_failed_runs_have_no_chart(project):
    result = run(project, shares=-1)
    assert result.run.status == "failed"
    app = create_app(settings(project), allowed_hosts={"testserver"}, base_dir=project)
    client = TestClient(app)
    assert "finished OK" in client.get(f"/runs/{result.run.id}/chart").json()["error"]
    assert 'id="run-chart"' not in client.get(f"/runs/{result.run.id}").text


def test_older_runs_chart_without_signals_or_symbol(done, project):
    result, client = done
    (result.folder / "signals.parquet").unlink()
    with sqlite3.connect(project / "data" / "p2p.db") as con:
        con.execute("UPDATE runs SET symbol = NULL")
    body = client.get(f"/runs/{result.run.id}/chart/2024-05-21").json()
    assert body["symbol"] == "SPY"  # from the strategy's strategy.yaml
    assert body["overlays"] == [] and body["panels"] == [] and len(body["fills"]) == 2


def test_chart_warns_when_the_catalog_changed(done, project):
    result, client = done
    with sqlite3.connect(project / "data" / "p2p.db") as con:
        con.execute("UPDATE runs SET snapshot_id = 'sha256:old'")
    notes = client.get(f"/runs/{result.run.id}/chart/2024-05-21").json()["notes"]
    assert len(notes) == 1 and "catalog changed since this run" in notes[0]


def test_run_page_has_the_chart(done):
    result, client = done
    page = client.get(f"/runs/{result.run.id}").text
    assert 'id="run-chart"' in page and "/static/vendor/uplot/uPlot.iife.min.js" in page
    assert client.get("/static/run_chart.js").status_code == 200


# --- the runs log ----------------------------------------------------------------------------


def test_v1_runs_log_is_migrated(tmp_path):
    db = tmp_path / "p2p.db"
    v1 = (
        SCHEMA.replace(VALIDATIONS_SCHEMA, "")
        .replace(V5_COLUMNS, "")
        .replace(PROMOTIONS_SCHEMA, "")
        .replace(
            "    symbol           TEXT,                    -- from v2; null on older runs\n", ""
        )
        .replace(
            "    replication_mode INTEGER NOT NULL DEFAULT 0, -- research-only: the paper's own "
            "version\n",
            "",
        )
    )
    assert "symbol" not in v1 and "replication_mode" not in v1 and "validations" not in v1
    with sqlite3.connect(db) as con:
        con.executescript(v1)
        con.execute("PRAGMA user_version = 1")
    store = RunStore(db)
    assert store.list() == []
    with sqlite3.connect(db) as con:
        cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
        assert {"symbol", "replication_mode"} <= cols and "paper_mode" not in cols
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"validations", "promotions"} <= tables
        assert con.execute("PRAGMA user_version").fetchone()[0] == 5

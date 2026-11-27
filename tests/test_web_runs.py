import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from paper2prod.backtest.runs import Run, RunStore

from .test_web_research import add_gao, make_client

HERE = Path(__file__).resolve().parent


def record(store: RunStore, run_id: str, *, paper_id="gao2018", synthetic=True, status="ok"):
    run = Run(
        id=run_id,
        strategy="gao-test",
        paper_id=paper_id,
        demo=False,
        status="running",
        created_at=datetime(2026, 11, 27, 15, 0, tzinfo=UTC),
        data_kind="synthetic" if synthetic else "real",
        synthetic=synthetic,
        catalog="data/catalog-synthetic",
        snapshot_id="sha256:abcd",
        start="2024-05-20",
        end="2024-06-07",
        cost_level="1x",
        commission_plan="fixed",
        costs_hash="sha256:ef01",
        bars_only=False,
        starting_cash="25000",
        params={"shares": 10},
        git_commit="0" * 40,
        git_dirty=True,
        git_diff_hash="sha256:1234",
        code_hash="sha256:5678",
        strategy_commit=None,
        strategy_dirty=False,
        nautilus_version="1.230.0",
        p2p_version="0.0.1",
    )
    store.start(run, Path("strategies/gao-test"))
    metrics = {
        "sessions": 14,
        "starting_cash": "25000.00",
        "ending_equity": "24990.00",
        "pnl": "-10.00",
        "total_return": -0.0004,
        "sharpe": -1.5,
        "max_drawdown": -0.001,
        "trades": 14,
        "win_rate": 0.5,
        "avg_trade_bps": -2.0,
        "fills": 28,
        "traded_value": "74000.00",
        "commission": "28.00",
        "sell_fees": "0.00",
        "spread_adjustment": "0.00",
        "total_costs": "28.00",
        "commission_pct_of_traded": 0.00038,
        "sessions_traded": 14,
        "blocked_orders": {"long only": 2},
        "forced_flattens": 0,
        "not_flat_sessions": 0,
    }
    store.finish(
        run_id,
        status=status,
        metrics=metrics if status == "ok" else None,
        warnings=["SYNTHETIC data: not evidence about any market"] if synthetic else [],
        error=None if status == "ok" else "ValueError: boom",
    )


@pytest.fixture
def client(tmp_path):
    strategies = tmp_path / "strategies"
    shutil.copytree(HERE / "strategies", strategies)
    yml = strategies / "hold-session" / "strategy.yaml"
    yml.write_text(yml.read_text().replace("testpaper2020", "gao2018"))
    return make_client(tmp_path, strategies_path=str(strategies), db_path=str(tmp_path / "p2p.db"))


def store_of(client) -> RunStore:
    return client.app.state.runs


def test_runs_page_empty_then_listed(client):
    assert "No runs yet" in client.get("/runs").text
    record(store_of(client), "20261127-150000-aaaa")
    record(store_of(client), "20261127-150100-bbbb", status="failed")
    page = client.get("/runs").text
    assert "20261127-150000-aaaa" in page and "SYNTHETIC" in page and "Failed" in page


def test_run_page_shows_what_it_ran_on(client):
    record(store_of(client), "20261127-150000-aaaa")
    page = client.get("/runs/20261127-150000-aaaa").text
    assert "SYNTHETIC data." in page and "sha256:abcd" in page and "uncommitted changes" in page
    assert "long only \u00d72" in page and "US$24,990.00" in page  # the page shows a times sign
    assert client.get("/runs/nope").status_code == 404


def test_paper_runs_tab_and_strategy_link(client):
    pid = add_gao(client)
    assert pid == "gao2018"
    record(store_of(client), "20261127-150000-aaaa")
    page = client.get(f"/papers/{pid}?tab=runs").text
    assert 'Runs <span class="mono faint">1</span>' in page and "20261127-150000-aaaa" in page
    assert 'href="/runs?strategy=hold-session"' in page  # the strategy pointing at this paper
    library = client.get("/papers?holding=any").text
    assert "hold-session" in library


def test_paper_runs_tab_empty_state_names_the_command(client):
    pid = add_gao(client)
    page = client.get(f"/papers/{pid}?tab=runs").text
    assert "p2p backtest run hold-session" in page

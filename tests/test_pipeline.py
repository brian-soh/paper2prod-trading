"""The Pipeline home page and the validation page."""

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from paper2prod.backtest.runs import Run
from paper2prod.research.store import PaperMeta
from paper2prod.validation.store import Validation, ValidationStore
from paper2prod.web.pipeline import _num, paper_label, when_label

from .test_web_research import make_client

HERE = Path(__file__).resolve().parent
T0 = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)


@pytest.fixture
def client(tmp_path):
    strategies = tmp_path / "strategies"
    shutil.copytree(HERE / "strategies", strategies)
    yml = strategies / "hold-session" / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data.update(paper_id="tester2020", description="Hold through the session")
    yml.write_text(yaml.safe_dump(data))
    return make_client(tmp_path, strategies_path=str(strategies), db_path=str(tmp_path / "p2p.db"))


def add_paper(client, title, authors, published, status=None, reason=None):
    store = client.app.state.store
    p = store.create(
        PaperMeta.model_validate({"title": title, "authors": authors, "published": published})
    )
    if status == "rejected":
        store.reject(p.id, reason or "a reason")
    elif status:
        store.set_status(p.id, status)
    return p.id


FIGURES = {  # what every finished run saves
    "sessions": 125,
    "starting_cash": "25000.00",
    "ending_equity": "26250.00",
    "pnl": "1250.00",
    "max_drawdown": -0.02,
    "trades": 14,
    "win_rate": 0.5,
    "avg_trade_bps": 2.0,
    "fills": 28,
    "traded_value": "74000.00",
    "commission": "28.00",
    "sell_fees": "0.00",
    "spread_adjustment": "0.00",
    "total_costs": "28.00",
    "commission_pct_of_traded": 0.00038,
    "sessions_traded": 14,
    "blocked_orders": {},
    "forced_flattens": 0,
    "not_flat_sessions": 0,
}


def run(client, run_id, *, params=None, sharpe=1.5, status="ok", synthetic=False, at=T0, **over):
    """A run in the log. ``over`` sets any other field; status "running" leaves it going."""
    store = client.app.state.runs
    r = Run(
        id=run_id,
        strategy="hold-session",
        symbol="SPY",
        paper_id="tester2020",
        demo=False,
        status="running",
        created_at=at,
        data_kind="synthetic" if synthetic else "real",
        synthetic=synthetic,
        catalog="data/catalog",
        snapshot_id="sha256:abcd",
        start="2024-01-02",
        end="2024-06-28",
        cost_level="1x",
        commission_plan="fixed",
        costs_hash=None,
        bars_only=False,
        starting_cash="25000",
        params=params or {"shares": 10},
        git_commit=None,
        git_dirty=False,
        git_diff_hash=None,
        code_hash="sha256:1",
        strategy_commit=None,
        strategy_dirty=False,
        nautilus_version="1.230.0",
        p2p_version="0.0.1",
    ).model_copy(update=over)
    store.start(r, Path("strategies/hold-session"))
    if status == "running":
        return
    store.finish(
        run_id,
        status=status,
        metrics=FIGURES | {"sharpe": sharpe, "total_return": 0.05} if status == "ok" else None,
    )


def validation(
    client, vid, *, status="ok", eligible=True, done=10, chosen="r1", at=T0, made=(), failed=()
):
    """``made``: the runs it made besides the chosen one. ``failed``: the tests that failed."""
    tests = {
        k: {"state": "pass", "result": "fine", "rule": "rule", "detail": {}}
        for k in (
            "replication",
            "in_sample_permutation",
            "walk_forward",
            "walk_forward_permutation",
            "post_publication",
            "cost_stress",
            "deflated_sharpe",
        )
    }
    tests["replication"] = {
        "state": "partial",
        "result": "Not compared: no target",
        "rule": "r",
        "detail": {},
    }
    for k in failed:
        tests[k] = {"state": "fail", "result": f"{k} is negative", "rule": "r", "detail": {}}
    tests["trade_reshuffle"] = {"state": "info", "result": "band", "rule": "none", "detail": {}}
    vs = ValidationStore(client.app.state.runs)
    vs.start(
        Validation(
            id=vid,
            strategy="hold-session",
            paper_id="tester2020",
            demo=False,
            synthetic=not eligible,
            quick=False,
            gate_eligible=eligible,
            status="running",
            created_at=at,
            data_kind="real" if eligible else "synthetic",
            gates_version="0.4",
            n_permutations=10,
            permutations_done=done,
        )
    )
    if status == "ok":
        result = {
            "passed": 6 - len(failed),
            "of": 7,
            "tests": tests,
            "chosen_run_id": chosen,
            "variants": 1,
            "snapshot_id": "s",
        }
        vs.finish(
            vid, status="ok", result=result, run_ids=[chosen, *made], chosen_params={"shares": 10}
        )


def sharpe_fig(value: str) -> str:
    """The Sharpe figure on a Backtest card."""
    return (
        f'<span class="mono">{value}</span>'
        '<span class="pcard-fig-label">Sharpe, long-only, 1x costs</span>'
    )


def stat(label: str, n: int) -> str:
    """One number in the page head's stats."""
    return f'<dt>{label}</dt><dd class="mono">{n}</dd>'


# --- helpers ---------------------------------------------------------------------------------


def test_paper_label_and_when_label():
    from types import SimpleNamespace

    p = SimpleNamespace(authors=["Gao, Lei", "Yufeng Han", "Li", "Zhou"], published="2018-08")
    assert paper_label(p) == "Gao, Han, Li & Zhou (2018)"
    tz = ZoneInfo("America/New_York")
    assert when_label(T0 - timedelta(seconds=30), T0, tz) == "Just now"
    assert when_label(T0 - timedelta(hours=2), T0, tz) == "2h ago"
    assert when_label(T0 - timedelta(days=2), T0, tz) == "Nov 25"
    assert when_label(T0 - timedelta(days=400), T0, tz) == "Oct 23, 2025"
    assert (_num(0.5), _num(-0.123), _num(None)) == ("0.50", "\u22120.12", "—")


# --- the page --------------------------------------------------------------------------------


def test_home_is_the_pipeline_with_every_stage_and_gate(client):
    page = client.get("/").text
    assert 'aria-current="page">Pipeline' in page
    for title in ("Spec", "Code", "Backtest", "Paper trading", "Small live", "Scale up"):
        assert f">{title}</h2>" in page
    for gate in ("GATE 1", "GATE 2", "GATE 3"):
        assert gate in page
    assert 'env-tag-paper">PAPER' in page and page.count('env-tag-live">LIVE') == 2
    assert "Opens after a strategy passes Gate 2" in page and "v0.4" in page


def test_cards_land_in_spec_code_and_backtest(client):
    reading = add_paper(
        client, "A paper I'm reading", ["Zarattini", "Aziz"], "2023", status="reading"
    )
    add_paper(client, "Not started", ["Nobody"], "2020")  # To read: not on the pipeline
    page = client.get("/").text
    assert "A paper I&#39;m reading" in page and "Reading" in page
    assert '<span class="mono">0/5</span>' in page and "Spec check: 6 errors" in page
    assert "Not started" not in page
    assert "Hold through the session" in page and "Not run yet" in page  # Code column
    assert f'href="/papers/{reading}"' in page

    run(client, "r1", params={"shares": 10}, sharpe=1.23)
    run(client, "r2", params={"shares": 20}, sharpe=0.5, at=T0 + timedelta(minutes=1))
    run(client, "r3", params={"shares": 20}, status="failed")
    page = client.get("/").text
    assert sharpe_fig("0.50") in page and "2 variants" in page
    assert stat("Runs logged", 3) in page and "Runs failed" not in page
    assert stat("Open strategies", 1) in page and stat("Open papers", 1) in page


def test_validation_flags_and_the_gate_banner(client):
    run(client, "r1", sharpe=1.23)
    validation(client, "v-run", status="running", done=3)
    page = client.get("/").text
    assert "Validating · 3/10 shuffles" in page and "Gate 1 review waiting" not in page

    validation(client, "v-ok", eligible=True)
    ValidationStore(client.app.state.runs).finish("v-run", status="failed")
    page = client.get("/").text
    assert "Ready for Gate 1" in page and "Gate 1 review waiting" in page
    assert (
        'met <span class="mono">6</span> of' in page
        and "Replication: Not compared: no target" in page
    )
    assert 'href="/reports/v-ok"' in page
    assert sharpe_fig("1.23") in page  # from the validation's chosen run


def test_synthetic_only_and_demo_flags(client, tmp_path):
    run(client, "r1", synthetic=True)
    validation(client, "v-syn", eligible=False)
    assert "Synthetic only" in client.get("/").text
    yml = tmp_path / "strategies" / "hold-session" / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data["demo"] = True
    yml.write_text(yaml.safe_dump(data))
    page = client.get("/").text
    assert "Demo · can&#39;t be promoted" in page and "Ready for Gate 1" not in page


def test_rejected_papers_take_their_strategies_with_them(client):
    store = client.app.state.store
    pid = add_paper(client, "Tester paper", ["Tester"], "2020")
    folder = store.folder(pid)
    folder.rename(folder.parent / "tester2020")
    meta = yaml.safe_load((folder.parent / "tester2020" / "paper.yaml").read_text())
    meta["id"] = "tester2020"
    (folder.parent / "tester2020" / "paper.yaml").write_text(yaml.safe_dump(meta))
    store.reject("tester2020", "Failed post-publication after costs")
    page = client.get("/").text
    assert "Rejected" in page and "Failed post-publication after costs" in page
    assert 'strategy <a class="mono" href="/strategies/hold-session">hold-session</a>' in page
    assert stat("Open strategies", 0) in page and stat("Open papers", 0) in page


# --- the validation page --------------------------------------------------------------------------


def test_finished_validations_redirect_to_their_report(client):
    run(client, "r1")
    validation(client, "v-ok", eligible=False)
    resp = client.get("/validations/v-ok", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/reports/v-ok"
    assert client.get("/validations/nope").status_code == 404


def test_running_and_failed_validations_have_a_status_page(client):
    validation(client, "v-run", status="running", done=3)
    page = client.get("/validations/v-run").text
    assert "3 of 10 shuffles saved" in page
    ValidationStore(client.app.state.runs).finish(
        "v-run", status="failed", error="ValueError: boom"
    )
    page = client.get("/validations/v-run").text
    assert "ValueError: boom" in page and "--resume v-run" in page


def test_reports_list(client):
    assert "No reports yet" in client.get("/reports").text
    run(client, "r1")
    validation(client, "v-ok", eligible=True)
    page = client.get("/reports").text
    assert 'href="/reports/v-ok"' in page and "6 of 7" in page
    assert "1 partial" in page and "Full validation on real data" in page
    assert 'aria-current="page">Reports' in page

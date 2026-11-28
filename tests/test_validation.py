"""Gate 1 validation: the statistics, the shuffles, the walk-forward, and a full small run."""

import json
import math
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from paper2prod.backtest.runner import (
    RunRequest,
    _session_windows,
    load_market_data,
    run_backtest,
)
from paper2prod.backtest.runs import RunStore
from paper2prod.calendar import TradingCalendar
from paper2prod.config import GatesConfig, load_gates
from paper2prod.data.synthetic import SynthConfig, build_catalog
from paper2prod.research.store import PaperMeta, PaperStore
from paper2prod.validation import run as vrun
from paper2prod.validation import stats
from paper2prod.validation.run import (
    ValidationRequest,
    evaluate,
    run_validation,
    walk_forward_windows,
)
from paper2prod.validation.shuffle import permute, prepare
from paper2prod.validation.store import ValidationStore

from .test_backtest import COSTS, settings

ROOT = Path(__file__).resolve().parents[1]
START, END = date(2024, 1, 2), date(2024, 6, 28)


# --- statistics ------------------------------------------------------------------------------


def test_sharpe_and_total_return():
    r = np.array([0.01, -0.005, 0.02, 0.0])
    assert stats.sharpe(r) == pytest.approx(r.mean() / r.std(ddof=1) * math.sqrt(252))
    assert stats.sharpe([0.01]) is None and stats.sharpe([0.01, 0.01]) is None
    assert stats.total_return([0.1, -0.1]) == pytest.approx(-0.01)


def test_p_value_counts_the_real_result_and_treats_no_result_as_worse():
    assert stats.p_value(1.0, [0.5, 0.2, 2.0, None]) == pytest.approx(2 / 5)
    assert stats.p_value(1.0, [0.0] * 99) == pytest.approx(0.01)
    assert stats.p_value(None, [1.0]) is None


def test_deflated_sharpe_falls_as_more_variants_are_tried():
    rng = np.random.default_rng(0)
    r = rng.normal(0.001, 0.01, 500)
    one = stats.deflated_sharpe(r, n_trials=1, var_sharpe=0.0)
    many = stats.deflated_sharpe(r, n_trials=100, var_sharpe=0.002)
    assert one["sr0"] == 0.0 and many["sr0"] > 0
    assert 0 < many["dsr"] < one["dsr"] < 1
    assert one["kurtosis"] == pytest.approx(3, abs=0.6)


def test_expected_max_sharpe_grows_with_trials():
    v = 0.001
    assert stats.expected_max_sharpe(1, v) == 0.0
    assert 0 < stats.expected_max_sharpe(10, v) < stats.expected_max_sharpe(1000, v)


def test_max_drawdown_and_band():
    assert stats.max_drawdown([0.1, -0.5, 0.2]) == pytest.approx(-0.5)
    assert stats.max_drawdown([0.01, 0.02]) == 0.0
    rng = np.random.default_rng(1)
    band = stats.drawdown_band(
        rng.normal(0.001, 0.01, 200), n=200, band=(5, 95), pause_pct=95, seed=3
    )
    assert band["high"] <= band["median"] <= band["low"] <= 0  # deeper is more negative
    assert band["auto_pause"] == band["high"]


# --- walk-forward windows ------------------------------------------------------------------------


def test_walk_forward_windows_roll_by_months():
    cal = TradingCalendar()
    sessions = cal.sessions(date(2022, 1, 3), date(2024, 12, 31))
    wins = walk_forward_windows(sessions, train_months=24, test_months=6, step_months=6)
    assert len(wins) == 2
    (tr, te), (tr2, te2) = wins
    assert sessions[tr.start] == date(2022, 1, 3) and sessions[te.start] == date(2024, 1, 2)
    assert sessions[te.stop - 1] == date(2024, 6, 28) and sessions[te2.stop - 1] == date(
        2024, 12, 31
    )
    assert sessions[tr2.start] == date(2022, 7, 1)
    assert walk_forward_windows(sessions[:100], train_months=24, test_months=6, step_months=6) == []


def test_evaluate_picks_the_best_variant_in_each_training_window():
    good_early = np.r_[np.full(10, 0.01) + np.linspace(0, 1e-4, 10), np.full(10, -0.01)]
    good_late = np.r_[np.full(10, -0.01), np.full(10, 0.01) + np.linspace(0, 1e-4, 10)]
    wins = [(slice(0, 10), slice(10, 15)), (slice(10, 15), slice(15, 20))]
    ev = evaluate([good_early, good_late], wins)
    assert [w["variant"] for w in ev["wf_windows"]] == [0, 1]
    assert ev["wf_windows"][0]["total_return"] < 0 < ev["wf_windows"][1]["total_return"]


# --- shuffles ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    path = tmp_path_factory.mktemp("valcat") / "synthetic"
    build_catalog(
        SynthConfig(seed=5, start=START, end=END, effect=Decimal("0.5")), TradingCalendar(), path
    )
    return path


@pytest.fixture(scope="module")
def loaded(catalog):
    cal = TradingCalendar()
    sessions = cal.sessions(START, date(2024, 2, 29))
    data = load_market_data(catalog, "SPY", cal, sessions)
    opens, _ = _session_windows(cal, sessions)
    return data, prepare(data, opens), sessions


def _arrays(data):
    o = np.array([float(b.open) for b in data.bars])
    c = np.array([float(b.close) for b in data.bars])
    return o, c


def test_shuffle_keeps_times_and_shapes_but_breaks_the_order(loaded):
    data, prepared, sessions = loaded
    a = permute(prepared, 7)
    b = permute(prepared, 7)
    other = permute(prepared, 8)
    assert [x.ts_event for x in a.bars] == [x.ts_event for x in data.bars]
    assert [x.ts_event for x in a.quotes] == [x.ts_event for x in a.bars]
    assert [float(x.close) for x in a.bars] == [float(x.close) for x in b.bars]  # seeded
    assert [float(x.close) for x in a.bars] != [float(x.close) for x in other.bars]
    assert all(x.low <= min(x.open, x.close) and x.high >= max(x.open, x.close) for x in a.bars)
    assert all(q.bid_price < q.ask_price for q in a.quotes)
    o0, c0 = _arrays(data)
    o1, c1 = _arrays(a)
    assert o1[0] == o0[0]  # the path starts where the real one does
    # the same set of bar moves, in a different order
    assert sorted(np.round(np.log(c0 / o0), 3)) == pytest.approx(
        sorted(np.round(np.log(c1 / o1), 3)), abs=2e-3
    )
    assert not np.allclose(c0, c1)
    assert len(prepared.sessions) == len(sessions)


def test_shuffle_breaks_the_planted_edge(loaded):
    """Real data: first half hour predicts the last; shuffled: it doesn't."""
    data, prepared, _ = loaded

    def link(d):
        o, c = _arrays(d)
        firsts, lasts = [], []
        for s, e in prepared.sessions:
            firsts.append(math.log(c[s + 29] / o[s]))
            lasts.append(math.log(c[e - 1] / c[e - 31]))
        return np.corrcoef(firsts, lasts)[0, 1]

    assert link(data) > 0.3
    shuffled = [link(permute(prepared, s)) for s in range(1, 6)]
    assert abs(np.mean(shuffled)) < 0.2


# --- a whole validation, small -------------------------------------------------------------------


def small_gates(**permutation) -> GatesConfig:
    raw = load_gates(ROOT / "config" / "gates.yaml").model_dump()
    raw["gate1"]["walk_forward"].update(train_months=2, test_months=1, step_months=1)
    raw["gate1"]["trade_reshuffle"]["n_reshuffles"] = 50
    raw["gate1"]["permutation"].update(permutation)
    return GatesConfig.model_validate(raw)


@pytest.fixture
def project(tmp_path, catalog):
    shutil.copytree(ROOT / "examples", tmp_path / "examples")
    shutil.copytree(ROOT / "tests" / "strategies", tmp_path / "strategies")
    shutil.copytree(catalog, tmp_path / "synthetic")
    (tmp_path / "costs.yaml").write_text(COSTS)
    lib = PaperStore(tmp_path / "library")
    paper = lib.create(
        PaperMeta.model_validate(
            {
                "title": "T",
                "authors": ["Gao"],
                "published": "2024-03",
                "sample": {"start": "2024-01", "end": "2024-02"},
            }
        )
    )
    folder = tmp_path / "library" / paper.id
    folder.rename(tmp_path / "library" / "gao2018")
    meta = yaml.safe_load((tmp_path / "library/gao2018/paper.yaml").read_text())
    meta["id"] = "gao2018"
    (tmp_path / "library/gao2018/paper.yaml").write_text(yaml.safe_dump(meta))
    spec_file = tmp_path / "library/gao2018/spec.yaml"  # the renamed folder's files name it
    if spec_file.exists():
        data = yaml.safe_load(spec_file.read_text())
        data["paper_id"] = "gao2018"
        spec_file.write_text(yaml.safe_dump(data))
    spec = lib.get_spec("gao2018")
    spec.replication.sharpe = 4.0
    lib.save_spec(spec)
    return tmp_path


def validate(project, strategy="gao2018-demo", gates=None, **kw):
    req = ValidationRequest(
        strategy, data="synthetic", workers=0, n_permutations=kw.pop("n", 4), **kw
    )
    return run_validation(
        req,
        settings(project),
        gates or small_gates(),
        base_dir=project,
        costs_path=project / "costs.yaml",
        library=PaperStore(project / "library"),
    )


def test_a_full_validation_scores_all_eight_tests(project):
    v = validate(project)
    assert v.status == "ok", v.error
    r = v.result
    assert list(r["tests"]) == list(vrun.TESTS) and r["of"] == 7
    states = {k: c["state"] for k, c in r["tests"].items()}
    assert states["trade_reshuffle"] == "info"
    assert states["cost_stress"] == "pass" and states["walk_forward"] == "pass"  # planted edge
    assert r["tests"]["in_sample_permutation"]["detail"]["p"] == pytest.approx(
        1 / 5
    )  # 4 shuffles, all worse
    assert set(r["tests"]["cost_stress"]["detail"]["table"]) == {"none", "1x", "2x"}
    rep = r["tests"]["replication"]["detail"]
    assert rep["paper_version"] and rep["covered"] == ["2024-01-02", "2024-02-29"]
    post = r["tests"]["post_publication"]["detail"]
    assert post["from"] == "2024-04-01"
    # synthetic, demo: scored, but can never count toward a gate
    assert v.synthetic and v.demo and not v.gate_eligible
    # every real run it made is logged; the shuffles are not
    runs = RunStore(project / "data" / "p2p.db")
    assert sorted(v.run_ids) == sorted(r.id for r in runs.list(strategy="gao2018-demo"))
    assert len(v.run_ids) == 4  # the fit, none, 2x, the paper version
    paper_runs = [x for x in runs.list(strategy="gao2018-demo") if x.replication_mode]
    assert len(paper_runs) == 1 and paper_runs[0].start == "2024-01-02"
    assert paper_runs[0].cost_level == "none" and rep["costs"] == "none"  # like the paper's Sharpe
    folder = project / "data" / "validations" / v.id
    assert len((folder / "perms.jsonl").read_text().splitlines()) == 4
    assert json.loads((folder / "result.json").read_text())["passed"] == r["passed"]
    assert ValidationStore(runs).list()[0].id == v.id


def test_replication_mode_shorts_and_the_tradable_version_never_does(project):
    s = settings(project)
    kw = {"base_dir": project, "costs_path": project / "costs.yaml"}
    paper = run_backtest(
        RunRequest(
            "gao2018-demo", data="synthetic", replication_mode=True, params={"long_only": False}
        ),
        s,
        **kw,
    )
    tradable = run_backtest(
        RunRequest("gao2018-demo", data="synthetic", params={"long_only": False}), s, **kw
    )
    first_side = pd.read_parquet(paper.folder / "fills.parquet").groupby("session")["side"].first()
    assert (first_side == "sell").any()  # opened shorts
    assert paper.run.replication_mode and any("REPLICATION MODE" in w for w in paper.run.warnings)
    t_first = pd.read_parquet(tradable.folder / "fills.parquet").groupby("session")["side"].first()
    assert (t_first == "buy").all()  # long_only False alone can't short outside replication mode


def test_resume_carries_on_without_redoing_the_real_runs(project, monkeypatch):
    real_task = vrun._worker_task
    calls = {"n": 0}

    def flaky(seed):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("interrupted")
        return real_task(seed)

    monkeypatch.setattr(vrun, "_worker_task", flaky)
    v = validate(project, n=4)
    assert v.status == "failed" and "interrupted" in v.error
    folder = project / "data" / "validations" / v.id
    assert len((folder / "perms.jsonl").read_text().splitlines()) == 2
    runs_before = len(RunStore(project / "data" / "p2p.db").list())
    monkeypatch.setattr(vrun, "_worker_task", real_task)
    done = validate(project, resume=v.id)
    assert done.id == v.id and done.status == "ok" and done.permutations_done == 4
    assert len(RunStore(project / "data" / "p2p.db").list()) == runs_before


def test_search_grid_variants_are_runs_and_trials(project):
    yml = project / "examples" / "gao2018-demo" / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data["search"] = {"threshold": [0.0, 0.002]}
    yml.write_text(yaml.safe_dump(data))
    v = validate(project, n=2)
    assert v.status == "ok", v.error
    assert v.result["variants"] == 2 and len(v.run_ids) == 5
    assert v.result["tests"]["deflated_sharpe"]["detail"]["n_trials"] == 2
    assert v.chosen_params["threshold"] in (0.0, 0.002)


def test_quick_uses_fewer_shuffles_and_never_counts(project):
    v = validate(
        project, gates=small_gates(quick_permutations=5, n_permutations=50), quick=True, n=None
    )
    assert v.status == "ok" and v.n_permutations == 5 and v.quick and not v.gate_eligible


def test_unknown_strategy_is_refused(project):
    with pytest.raises(vrun.ValidationError, match="no strategy"):
        validate(project, strategy="nope")


def test_post_publication_variant_is_chosen_on_pre_publication_data_only():
    # Variant 1 is the best over the whole sample only because of its post-publication run.
    sessions = [date(2024, 1, d) for d in range(2, 12)] + [date(2024, 2, d) for d in range(1, 11)]
    pre = np.array([0.01, 0.012, 0.009, 0.011, 0.01, 0.012, 0.009, 0.011, 0.01, 0.012])
    steady = np.concatenate([pre, -pre])  # good before publication, bad after
    late = np.concatenate([-pre / 10, pre * 5])  # poor before, lucky after
    variants = [{"k": 1}, {"k": 2}]
    best = evaluate([steady, late], [])["best"]
    assert best == 1  # the fit's choice has seen the post-publication sessions
    post = vrun.post_publication(sessions, [steady, late], variants, best, "2024-01")
    assert post["variant"] == 0 and post["params"] == {"k": 1}
    assert post["selected_on"] == "pre-publication"
    assert post["sessions"] == 10 and post["total_return"] < 0
    # One variant: nothing to choose, nothing to leak.
    one = vrun.post_publication(sessions, [late], [{"k": 2}], 0, "2024-01")
    assert one["variant"] == 0 and one["total_return"] > 0
    # No sessions before publication: the fit's choice is all there is, and it is flagged.
    none_before = vrun.post_publication(sessions, [steady, late], variants, best, "2023")
    assert none_before["variant"] == 1 and none_before["selected_on"] == "full sample"


def test_shuffle_keeps_a_quote_stamped_at_the_open(loaded):
    # Real bbo-1m data has a quote at each session's open; a shuffle must keep one there, or an
    # order at the open would be priced differently in the shuffles than in the real run.
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    from paper2prod.backtest.runner import MarketData

    data, _, sessions = loaded
    opens, _closes = _session_windows(TradingCalendar(), sessions)
    first_open = {b.ts_event - 60 * 10**9: float(b.open) for b in data.bars}
    at_open = [
        QuoteTick(
            data.instrument.id,
            Price(first_open[o] - 0.03, 2),
            Price(first_open[o] + 0.02, 2),
            Quantity(300, 0),
            Quantity(400, 0),
            o,
            o,
        )
        for o in opens.tolist()
    ]
    quotes = sorted(data.quotes + at_open, key=lambda q: q.ts_event)
    shuffled = permute(
        prepare(MarketData(data.instrument, data.venue, data.bars, quotes), opens), 5
    )
    assert [q.ts_event for q in shuffled.quotes] == [q.ts_event for q in quotes]
    opening = {q.ts_event: q for q in shuffled.quotes if q.ts_event in set(opens.tolist())}
    bars = {b.ts_event - 60 * 10**9: b for b in shuffled.bars}
    for o in opens.tolist():  # same offset from the (shuffled) first open, same spread and sizes
        q = opening[o]
        assert float(q.bid_price) == pytest.approx(float(bars[o].open) - 0.03, abs=1e-9)
        assert float(q.ask_price) - float(q.bid_price) == pytest.approx(0.05, abs=1e-9)
        assert (int(q.bid_size), int(q.ask_size)) == (300, 400)


def test_replication_runs_the_papers_parameters_not_the_fitted_ones():
    from paper2prod.backtest.strategies import StrategyDef

    d = StrategyDef.model_validate(
        {
            "id": "x",
            "entry": "strategy:X",
            "config": "strategy:XConfig",
            "params": {"lookback": 30, "long_only": True},
            "search": {"lookback": [20, 30, 60]},
            "paper_version": {"params": {"long_only": False}},
        }
    )
    fitted = {"lookback": 60, "long_only": True}
    # The paper's version: the strategy's defaults with paper_version on top, never the fit.
    assert vrun.replication_params(d, fitted) == {"lookback": 30, "long_only": False}
    # No paper_version: the comparison is the long-only strategy as chosen (and scored Partial).
    plain = d.model_copy(update={"paper_version": None})
    assert vrun.replication_params(plain, fitted) == fitted


def test_replication_on_part_of_the_papers_sample_is_partial():
    rep = {
        "sharpe": 1.0,
        "paper_sharpe": 1.1,
        "paper_version": True,
        "costs": "none",
        "explanation": "",
        "sample": ["1993-01-01", "2013-12-31"],
        "covered": ["2018-05-01", "2018-12-31"],
    }
    card = vrun.replication_card(rep, 0.25)
    assert card["state"] == "partial"
    assert "2018-05-01 to 2018-12-31 of the paper's 1993-01-01 to 2013-12-31" in card["result"]
    whole = vrun.replication_card(rep | {"covered": rep["sample"]}, 0.25)
    assert whole["state"] == "pass"
    assert (
        vrun.replication_card(rep | {"covered": rep["sample"], "sharpe": 0.5}, 0.25)["state"]
        == "fail"
    )


def _trial_run(sharpe, *, code="c1", params=None, kind="real", cost="1x", sessions=500, **over):
    from types import SimpleNamespace

    return SimpleNamespace(
        **(
            {
                "status": "ok",
                "replication_mode": False,
                "data_kind": kind,
                "cost_level": cost,
                "code_hash": code,
                "params": params or {"k": 1},
                "metrics": {"sharpe": sharpe, "sessions": sessions},
            }
            | over
        )
    )


def test_trials_count_code_changes_and_ignore_other_data():
    runs = [
        _trial_run(1.0),
        _trial_run(1.2, code="c2"),  # same params, edited strategy.py: a new trial
        _trial_run(0.4, params={"k": 2}),
        _trial_run(9.9, kind="synthetic", params={"k": 3}),  # another data kind: not a trial here
        _trial_run(5.0, cost="none"),  # the same trial at another cost level
        _trial_run(3.0, sessions=40),  # the same trial over a short sub-period
        _trial_run(2.0, replication_mode=True, params={"k": 4}),
        _trial_run(2.0, status="failed", params={"k": 5}),
    ]
    t = vrun.trials(runs, data_kind="real", n_variants=1)
    assert t["n_trials"] == 3
    per_period = sorted(round(s * math.sqrt(252), 6) for s in t["sharpes"])
    assert per_period == [0.4, 1.0, 1.2]  # each trial's longest 1x run speaks for it
    assert t["var_sharpe"] == pytest.approx(np.var([0.4, 1.0, 1.2], ddof=1) / 252)
    assert t["enough"]


def test_trials_without_a_sharpe_still_count_and_block_a_zero_deflation():
    # Five variants tried, one traded: N is 5, but there is no spread of Sharpes to deflate by.
    runs = [_trial_run(1.0)] + [_trial_run(None, params={"k": k}) for k in range(2, 6)]
    t = vrun.trials(runs, data_kind="real", n_variants=5)
    assert t["n_trials"] == 5 and t["var_sharpe"] == 0.0 and not t["enough"]
    assert vrun.trials([_trial_run(1.0)], data_kind="real", n_variants=1)["enough"]  # one trial
    card = vrun.deflated_sharpe_card({"dsr": 0.99, "n_trials": 5, "enough": False}, 0.95)
    assert card["state"] == "partial" and "can't be deflated" in card["result"]
    ok = vrun.deflated_sharpe_card({"dsr": 0.99, "n_trials": 5, "enough": True}, 0.95)
    assert ok["state"] == "pass"

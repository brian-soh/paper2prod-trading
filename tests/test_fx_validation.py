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

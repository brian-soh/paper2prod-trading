"""Which strategies the node may run: promoted, at the pinned code, never a demo."""

import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest
import yaml

from paper2prod.backtest.runner import Paths
from paper2prod.backtest.strategies import code_hash
from paper2prod.config import RiskConfig
from paper2prod.node import eligibility
from paper2prod.node.eligibility import Refusal, Runnable, eligible, load
from paper2prod.promotion import PromotionError, log_for, promote, revoke
from paper2prod.research.store import PaperStore
from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy

from .test_backtest import settings
from .test_promotion import (  # noqa: F401 (fixtures)
    RISK,
    ROOT,
    SID,
    all_acks,
    catalog,
    git,
    kw,
    proj,
    template,
)

COMMIT = ("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q")
# Test values only: the user sets their own in config/risk.yaml. ``RISK`` (from test_promotion)
# holds the sizing capital and hold-session's cash share; the node also needs every limit set.
LIMITS = {
    "max_daily_loss": "500",
    "max_open_positions": 3,
    "max_position_share": "0.5",
    "max_orders_per_minute": 10,
    "price_band_pct": "0.02",
    "max_quote_age_seconds": 120,
}
NODE_RISK = RiskConfig.model_validate(RISK.model_dump(mode="json") | {"limits": LIMITS})


def do_promote(proj) -> dict:  # noqa: F811
    return promote(
        SID,
        settings(proj),
        note="Passes after costs.",
        typed_id=SID,
        acknowledged=all_acks(proj),
        **kw(proj),
    )


def check(proj, risk=NODE_RISK):  # noqa: F811
    return eligible(settings(proj), proj, risk)


def refused(proj, risk=NODE_RISK) -> tuple[str, ...]:  # noqa: F811
    """The reasons hold-session is refused; asserts nothing is runnable."""
    ok, refusals = check(proj, risk)
    assert ok == []
    (refusal,) = refusals
    assert isinstance(refusal, Refusal) and refusal.strategy == SID and refusal.reasons
    return refusal.reasons


# --- promoted or not ----------------------------------------------------------------------------


def test_nothing_promoted_means_nothing_runs_and_nothing_is_refused(proj):  # noqa: F811
    assert check(proj) == ([], [])


def test_a_promoted_strategy_is_runnable_with_the_promoted_parameters(proj):  # noqa: F811
    rec = do_promote(proj)
    ok, refusals = check(proj)
    assert refusals == []
    (r,) = ok
    assert isinstance(r, Runnable) and r.id == SID and r.symbol == "SPY"
    assert r.params == rec["setup"]["chosen_params"]
    assert r.code_hash == rec["code_hash"] == code_hash(proj / "strategies" / SID)
    assert r.promotion == rec
    assert r.found.folder == (proj / "strategies" / SID).resolve()
    # the record's parameters are copied, not shared
    r.params["shares"] = 10_000
    assert check(proj)[0][0].params == rec["setup"]["chosen_params"]


def test_eligibility_is_checked_again_on_every_call(proj):  # noqa: F811
    do_promote(proj)
    assert len(check(proj)[0]) == 1
    path = proj / "strategies" / SID / "strategy.py"
    original = path.read_bytes()  # bytes, so putting it back keeps the file's line endings
    path.write_bytes(original + b"\n# changed\n")
    assert check(proj)[0] == []
    path.write_bytes(original)
    assert len(check(proj)[0]) == 1


def test_a_revoked_strategy_is_not_runnable(proj):  # noqa: F811
    do_promote(proj)
    revoke(
        SID,
        settings(proj),
        note="Changed my mind.",
        base_dir=proj,
        library=PaperStore(proj / "library"),
    )
    assert check(proj) == ([], [])


# --- the pinned code ----------------------------------------------------------------------------


def test_a_strategy_edited_after_promotion_is_refused(proj):  # noqa: F811
    do_promote(proj)
    path = proj / "strategies" / SID / "strategy.py"
    path.write_text(path.read_text() + "\n# changed\n")
    reasons = refused(proj)
    assert any("the strategy's code changed since the validation" in r for r in reasons)


def test_a_new_file_in_the_strategy_folder_is_refused(proj):  # noqa: F811
    do_promote(proj)
    (proj / "strategies" / SID / "weights.csv").write_text("a,b\n1,2\n")
    assert any("code changed" in r for r in refused(proj))


def test_an_uncommitted_platform_edit_is_refused(proj):  # noqa: F811
    do_promote(proj)
    (proj / "src" / "platform.py").write_text("# edited\n")
    reasons = refused(proj)
    assert any("uncommitted changes in src/" in r for r in reasons)


def test_a_new_untracked_platform_file_is_refused(proj):  # noqa: F811
    do_promote(proj)
    (proj / "src" / "extra.py").write_text("# new\n")
    assert any("uncommitted changes in src/" in r for r in refused(proj))


def test_a_committed_platform_edit_is_refused(proj):  # noqa: F811
    do_promote(proj)
    (proj / "src" / "platform.py").write_text("# edited\n")
    git(proj, *COMMIT, "-am", "edit")
    reasons = refused(proj)
    assert any(
        "platform code changed since commit" in r and "src/platform.py" in r for r in reasons
    )
    assert not any("uncommitted changes" in r for r in reasons)


def test_a_docs_only_commit_does_not_refuse(proj):  # noqa: F811
    do_promote(proj)
    (proj / "NOTES.md").write_text("docs\n")
    git(proj, "add", "NOTES.md")
    git(proj, *COMMIT, "-m", "docs")
    ok, refusals = check(proj)
    assert [r.id for r in ok] == [SID] and refusals == []


# --- the promotions log -------------------------------------------------------------------------


def test_a_tampered_promotions_log_refuses_everything(proj):  # noqa: F811
    do_promote(proj)
    path = proj / "data" / "promotions.jsonl"
    (line,) = path.read_text().splitlines()
    rec = json.loads(line)
    rec["setup"]["chosen_params"] = {"shares": 10_000}
    path.write_text(json.dumps(rec, sort_keys=True) + "\n")
    ok, refusals = check(proj)
    assert ok == []
    (refusal,) = refusals
    assert refusal.strategy == "*" and len(refusal.reasons) == 1
    assert refusal.reasons[0].startswith("the promotions log can't be trusted: ")


def test_a_tampered_log_refuses_even_after_a_revoke(proj):  # noqa: F811
    do_promote(proj)
    revoke(SID, settings(proj), note="r", base_dir=proj)
    path = proj / "data" / "promotions.jsonl"
    lines = path.read_text().splitlines()
    path.write_text(lines[0] + "\n")  # the revoke removed by hand
    ok, refusals = check(proj)
    assert ok == [] and [r.strategy for r in refusals] == ["*"]


def test_a_hand_written_promotion_is_refused(proj):  # noqa: F811
    rec = do_promote(proj)
    revoke(SID, settings(proj), note="r", base_dir=proj)
    path = proj / "data" / "promotions.jsonl"
    lines = path.read_text().splitlines()
    # A third line with the right hash of the line before it: the chain alone would accept it.
    prev = "sha256:" + hashlib.sha256(lines[-1].encode()).hexdigest()
    forged = {**rec, "id": "prom-forged", "prev": prev}
    path.write_text("\n".join([*lines, json.dumps(forged, sort_keys=True)]) + "\n")
    with pytest.raises(PromotionError):
        log_for(Paths(proj, settings(proj))).active()
    ok, refusals = check(proj)
    assert ok == [] and [r.strategy for r in refusals] == ["*"]


def test_a_deleted_promotions_log_runs_nothing(proj):  # noqa: F811
    do_promote(proj)
    (proj / "data" / "promotions.jsonl").unlink()
    ok, refusals = check(proj)
    assert ok == [] and [r.strategy for r in refusals] == ["*"]


# --- risk values --------------------------------------------------------------------------------


def test_no_risk_config_is_refused(proj):  # noqa: F811
    do_promote(proj)
    assert "config/risk.yaml is missing" in refused(proj, risk=None)


def test_a_risk_config_without_the_cash_share_is_refused(proj):  # noqa: F811
    do_promote(proj)
    no_share = RiskConfig.model_validate({"account": {"sizing_capital": "1000"}, "limits": LIMITS})
    reasons = refused(proj, risk=no_share)
    assert reasons == (f"not set in config/risk.yaml: strategies.{SID}.cash_share",)
    other = RiskConfig.model_validate(
        {
            "account": {"sizing_capital": "1000"},
            "limits": LIMITS,
            "strategies": {"another": {"cash_share": "0.5"}, SID: {}},
        }
    )
    assert any(f"strategies.{SID}.cash_share" in r for r in refused(proj, risk=other))


def test_unset_limits_or_capital_are_refused(proj):  # noqa: F811
    do_promote(proj)
    (reason,) = refused(proj, risk=RISK)  # the share and capital, but no limits
    assert reason.startswith("not set in config/risk.yaml: ") and "limits.max_daily_loss" in reason
    assert "cash_share" not in reason
    (reason,) = refused(proj, risk=RiskConfig.model_validate({}))
    assert "account.sizing_capital" in reason and f"strategies.{SID}.cash_share" in reason


# --- demos and missing folders ------------------------------------------------------------------


def test_a_strategy_marked_demo_after_promotion_is_refused(proj):  # noqa: F811
    do_promote(proj)
    yml = proj / "strategies" / SID / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data["demo"] = True
    yml.write_text(yaml.safe_dump(data))
    reasons = refused(proj)
    assert "it is a demo strategy (demo: true): demos never trade" in reasons
    assert any("code changed" in r for r in reasons)  # the edit also breaks the pin


def test_a_run_marked_demo_or_synthetic_is_refused(proj, monkeypatch):  # noqa: F811
    rec = do_promote(proj)
    from paper2prod.backtest.runs import RunStore

    real_get = RunStore.get
    for flag in ("demo", "synthetic"):
        monkeypatch.setattr(
            RunStore,
            "get",
            lambda self, run_id, flag=flag: real_get(self, run_id).model_copy(update={flag: True}),
        )
        assert f"the run it was promoted on is {flag}" in refused(proj)
    monkeypatch.setattr(RunStore, "get", lambda self, run_id: None)
    assert refused(proj) == ("the run it was promoted on is missing from the runs log",)
    monkeypatch.setattr(RunStore, "get", real_get)
    assert [r.id for r in check(proj)[0]] == [SID] and rec["run_id"]


def test_a_deleted_strategy_folder_is_refused(proj):  # noqa: F811
    do_promote(proj)
    shutil.rmtree(proj / "strategies" / SID)
    reasons = refused(proj)
    assert reasons == ("its folder isn't in research.strategies_path or examples/",)


# --- loading ------------------------------------------------------------------------------------


def test_load_returns_the_strategy_and_config_classes(proj):  # noqa: F811
    do_promote(proj)
    ((r,), _) = check(proj)
    strategy_cls, config_cls = load(r)
    assert isinstance(strategy_cls, type) and issubclass(strategy_cls, Paper2ProdStrategy)
    assert isinstance(config_cls, type) and issubclass(config_cls, Paper2ProdConfig)
    assert (strategy_cls.__name__, config_cls.__name__) == ("HoldSession", "HoldSessionConfig")


def test_load_refuses_code_edited_after_the_eligibility_check(proj):  # noqa: F811
    do_promote(proj)
    ((r,), _) = check(proj)
    path = proj / "strategies" / SID / "strategy.py"
    path.write_text(path.read_text() + "\n# changed between the check and the import\n")
    with pytest.raises(PromotionError, match="code changed while the node was starting"):
        load(r)


def test_load_refuses_a_file_added_after_the_eligibility_check(proj):  # noqa: F811
    do_promote(proj)
    ((r,), _) = check(proj)
    (proj / "strategies" / SID / "weights.csv").write_text("a,b\n1,2\n")
    with pytest.raises(PromotionError, match=SID):
        load(r)


# --- one strategy per symbol --------------------------------------------------------------------


def two_on_spy(proj, monkeypatch, extra=()):  # noqa: F811
    """Two (or more) standing promotions for strategies found on disk, with every other
    reason switched off, so only the one-per-symbol rule decides."""
    shutil.copytree(
        ROOT / "tests" / "strategies_extra" / "open-buyer", proj / "strategies" / "open-buyer"
    )
    ids = [SID, "open-buyer", *extra]
    records = {
        sid: {
            "id": f"prom-test-{sid}",
            "kind": "promote",
            "to_stage": "paper_trading",
            "strategy": sid,
            "code_hash": code_hash(proj / "strategies" / sid),
            "setup": {"chosen_params": {"shares": 1}},
        }
        for sid in ids
    }
    monkeypatch.setattr(eligibility, "_reasons", lambda *a, **k: [])
    monkeypatch.setattr(
        eligibility, "log_for", lambda paths: SimpleNamespace(active=lambda: dict(records))
    )
    return records


def test_two_strategies_on_one_symbol_are_both_refused(proj, monkeypatch):  # noqa: F811
    two_on_spy(proj, monkeypatch)
    ok, refusals = check(proj)
    assert ok == []
    assert sorted(r.strategy for r in refusals) == [SID, "open-buyer"]
    for refusal in refusals:
        (reason,) = refusal.reasons
        assert "all trade SPY" in reason and "one strategy per symbol" in reason
        assert SID in reason and "open-buyer" in reason


def test_a_strategy_on_its_own_symbol_still_runs_beside_a_shared_one(proj, monkeypatch):  # noqa: F811
    folder = proj / "strategies" / "qqq-holder"
    shutil.copytree(proj / "strategies" / SID, folder)
    data = yaml.safe_load((folder / "strategy.yaml").read_text())
    data.update({"id": "qqq-holder", "symbol": "QQQ"})
    (folder / "strategy.yaml").write_text(yaml.safe_dump(data))
    two_on_spy(proj, monkeypatch, extra=["qqq-holder"])
    ok, refusals = check(proj)
    assert [(r.id, r.symbol) for r in ok] == [("qqq-holder", "QQQ")]
    assert sorted(r.strategy for r in refusals) == [SID, "open-buyer"]
    assert all("SPY" in r.reasons[0] and "qqq-holder" not in r.reasons[0] for r in refusals)


def test_one_strategy_on_a_symbol_runs(proj, monkeypatch):  # noqa: F811
    records = two_on_spy(proj, monkeypatch)
    del records["open-buyer"]
    monkeypatch.setattr(
        eligibility, "log_for", lambda paths: SimpleNamespace(active=lambda: dict(records))
    )
    ok, refusals = check(proj)
    assert [r.id for r in ok] == [SID] and refusals == []
    assert ok[0].params == {"shares": 1}


def test_a_strategy_refused_for_another_reason_does_not_take_the_symbol(proj, monkeypatch):  # noqa: F811
    two_on_spy(proj, monkeypatch)
    monkeypatch.setattr(
        eligibility,
        "_reasons",
        lambda sid, *a, **k: ["its code changed"] if sid == "open-buyer" else [],
    )
    ok, refusals = check(proj)
    assert [r.id for r in ok] == [SID]
    assert refusals == [Refusal("open-buyer", ("its code changed",))]


def test_a_strategy_folder_with_a_symbolic_link_is_refused(proj, tmp_path):  # noqa: F811
    """The code hash doesn't follow a linked folder, so code behind it could change unseen."""
    do_promote(proj)
    outside = tmp_path / "helpers"
    outside.mkdir()
    (outside / "helper.py").write_text("X = 1\n")
    folder = proj / "strategies" / SID
    before = code_hash(folder)
    (folder / "helpers").symlink_to(outside, target_is_directory=True)
    assert code_hash(folder) == before  # the hash alone would not have noticed
    reasons = refused(proj)
    assert any("symbolic links (helpers)" in r for r in reasons)

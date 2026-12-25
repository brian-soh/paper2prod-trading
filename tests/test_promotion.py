"""Gate 1 promotion: refusals, acknowledgements, the append-only log, revoke, CLI and app."""

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from paper2prod.backtest.runner import Paths
from paper2prod.backtest.runs import RunStore
from paper2prod.cli import app as cli_app
from paper2prod.config import RiskConfig, load_gates
from paper2prod.promotion import PromotionError, log_for, promote, review, revoke
from paper2prod.research.store import PaperStore
from paper2prod.validation.run import ValidationRequest, run_validation
from paper2prod.web.app import create_app

from .test_backtest import _as_real, settings
from .test_validation import ROOT, catalog, project, small_gates  # noqa: F401 (fixtures)

SID = "hold-session"
# Test values only: the user sets their own in config/risk.yaml.
RISK = RiskConfig.model_validate(
    {"account": {"sizing_capital": "1000"}, "strategies": {SID: {"cash_share": "0.5"}}}
)


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def template(tmp_path_factory, catalog):  # noqa: F811
    """A project with one finished, Gate-1-eligible validation of hold-session, in git."""
    tmp = tmp_path_factory.mktemp("promo")
    proj = tmp / "proj"
    shutil.copytree(ROOT / "examples", proj / "examples")
    shutil.copytree(ROOT / "tests" / "strategies", proj / "strategies")
    shutil.copytree(catalog, proj / "synthetic")
    _as_real(proj)  # relabelled as real data, to exercise the real path offline
    (proj / "costs.yaml").write_text(
        'schedule: fixed\nfixed: {per_share: "0.005", min_per_order: "1.00"}\n'
    )
    (proj / "src").mkdir()
    (proj / "src" / "platform.py").write_text("# stands in for the platform code\n")
    (proj / ".gitignore").write_text("data/\nreal/\nsynthetic/\nlibrary/\n__pycache__/\n")
    lib = PaperStore(proj / "library")
    from paper2prod.research.store import PaperMeta

    lib.create(PaperMeta(title="A test paper", authors=["Testpaper"], published="2020"))
    git(proj, "init", "-q")
    git(proj, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    git(proj, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "init")
    v = run_validation(
        ValidationRequest(SID, data="real", workers=0, n_permutations=3),
        settings(proj),
        small_gates(),
        base_dir=proj,
        costs_path=proj / "costs.yaml",
        library=lib,
    )
    assert v.status == "ok" and v.gate_eligible, v.error
    return proj, v.id


@pytest.fixture
def proj(tmp_path, template):
    src, _ = template
    dst = tmp_path / "proj"
    shutil.copytree(src, dst)
    return dst


@pytest.fixture
def vid(template):
    return template[1]


def kw(proj, **extra):
    return {
        "base_dir": proj,
        "library": PaperStore(proj / "library"),
        "risk": RISK,
        "gates": load_gates(ROOT / "config" / "gates.yaml"),
    } | extra


def all_acks(proj):
    rv = review(SID, settings(proj), **kw(proj))
    return {a.key for a in rv.acks}


# --- the review -------------------------------------------------------------------------------


def test_an_eligible_validation_can_be_reviewed(proj, vid):
    rv = review(SID, settings(proj), **kw(proj))
    assert rv.ok, rv.refusals
    assert rv.validation.id == vid
    assert all(a.state in ("partial", "fail") for a in rv.acks)
    assert {a.key for a in rv.acks} == {
        k for k, c in rv.validation.result["tests"].items() if c["state"] in ("partial", "fail")
    }
    setup = {row["k"]: row["v"] for row in rv.setup}
    assert setup["Sizing capital (fixed setting)"].startswith("US$1,000.00")
    assert setup["Share of settled cash"] == "50% · US$500.00"
    assert rv.pin["git_commit"] and rv.pin["code_hash"].startswith("sha256:")


def test_unset_risk_values_refuse(proj):
    assert any(
        "risk.yaml doesn't exist" in r
        for r in review(SID, settings(proj), **kw(proj, risk=None)).refusals
    )
    blank = RiskConfig.model_validate({})
    refusals = review(SID, settings(proj), **kw(proj, risk=blank)).refusals
    assert any("sizing_capital isn't set" in r for r in refusals)
    assert any(f"strategies.{SID}.cash_share isn't set" in r for r in refusals)


def test_stale_strategy_code_refuses(proj):
    (proj / "strategies" / SID / "strategy.py").write_text(
        (proj / "strategies" / SID / "strategy.py").read_text() + "\n# changed\n"
    )
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("strategy's code changed since the validation" in r for r in refusals)


def test_changed_platform_code_refuses(proj):
    (proj / "src" / "platform.py").write_text("# edited\n")
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("uncommitted changes in src/" in r for r in refusals)
    git(proj, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qam", "edit")
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any(
        "platform code changed since commit" in r and "src/platform.py" in r for r in refusals
    )


def test_docs_only_commits_are_not_stale(proj):
    (proj / "NOTES.md").write_text("docs\n")
    git(proj, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "NOTES.md")
    git(proj, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "docs")
    assert review(SID, settings(proj), **kw(proj)).ok


def test_demo_synthetic_and_quick_validations_refuse(proj):
    from paper2prod.validation.store import ValidationStore

    vs = ValidationStore(RunStore(proj / "data" / "p2p.db"))
    v = vs.list(strategy=SID)[0]
    vs.update(v.id, synthetic=True, quick=True)
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("synthetic data" in r for r in refusals) and any("--quick" in r for r in refusals)
    yml = proj / "strategies" / SID / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data["demo"] = True
    yml.write_text(yaml.safe_dump(data))
    assert any("demo strategy" in r for r in review(SID, settings(proj), **kw(proj)).refusals)


def test_only_the_latest_validation_can_be_promoted(proj, vid):
    from datetime import UTC, datetime

    from paper2prod.validation.store import ValidationStore

    vs = ValidationStore(RunStore(proj / "data" / "p2p.db"))
    newer = vs.get(vid).model_copy(update={"id": "zzz-newer", "created_at": datetime.now(UTC)})
    vs.start(newer)
    vs.finish("zzz-newer", status="ok", result=newer.result)
    refusals = review(SID, settings(proj), validation_id=vid, **kw(proj)).refusals
    assert any("a newer validation exists (zzz-newer)" in r for r in refusals)


# --- promote and revoke ------------------------------------------------------------------------


def test_promote_needs_acks_a_note_and_the_typed_id(proj):
    acks = all_acks(proj)
    with pytest.raises(PromotionError) as e:
        promote(SID, settings(proj), note=" ", typed_id="hold", acknowledged=set(), **kw(proj))
    msg = str(e.value)
    assert "write a note" in msg and "type the strategy ID exactly" in msg
    if acks:
        assert "acknowledge each result that didn't pass" in msg
    assert log_for(Paths(proj, settings(proj))).records() == []


def test_promote_logs_pins_and_moves_the_paper(proj, vid):
    rec = promote(
        SID,
        settings(proj),
        note="Passes after costs.",
        typed_id=SID,
        acknowledged=all_acks(proj),
        **kw(proj),
    )
    assert rec["kind"] == "promote" and rec["gate"] == 1 and rec["to_stage"] == "paper_trading"
    assert (
        rec["validation_id"] == vid and rec["prev"] is None and rec["note"] == "Passes after costs."
    )
    assert rec["report_sha256"].startswith("sha256:") and (proj / rec["report"]).exists()
    assert rec["setup"]["sizing_capital"] == "1000" and rec["setup"]["cash_share"] == "0.5"
    assert len(rec["acknowledged"]) == len(all_acks(proj))
    log = log_for(Paths(proj, settings(proj)))
    assert list(log.active()) == [SID]
    with sqlite3.connect(proj / "data" / "p2p.db") as con:
        assert con.execute("SELECT kind, strategy FROM promotions").fetchall() == [("promote", SID)]
    assert PaperStore(proj / "library").get("testpaper2020").status == "paper_trading"
    # once promoted, not again
    assert any("already promoted" in r for r in review(SID, settings(proj), **kw(proj)).refusals)

    back = revoke(
        SID,
        settings(proj),
        note="Changed my mind.",
        base_dir=proj,
        library=PaperStore(proj / "library"),
    )
    assert back["kind"] == "revoke" and back["revokes"] == rec["id"] and back["prev"]
    assert log.active() == {}
    assert PaperStore(proj / "library").get("testpaper2020").status == "backtested"
    with pytest.raises(PromotionError, match="isn't promoted"):
        revoke(SID, settings(proj), note="again", base_dir=proj)


def test_an_edited_log_is_detected(proj):
    promote(SID, settings(proj), note="n", typed_id=SID, acknowledged=all_acks(proj), **kw(proj))
    revoke(SID, settings(proj), note="r", base_dir=proj)
    path = proj / "data" / "promotions.jsonl"
    lines = path.read_text().splitlines()
    first = json.loads(lines[0])
    first["note"] = "rewritten"
    path.write_text(json.dumps(first, sort_keys=True) + "\n" + lines[1] + "\n")
    log = log_for(Paths(proj, settings(proj)))
    with pytest.raises(PromotionError, match="history was edited"):
        log.verify()
    assert any("history was edited" in r for r in review(SID, settings(proj), **kw(proj)).refusals)


def test_cash_shares_cannot_pass_100_percent(proj):
    log = log_for(Paths(proj, settings(proj)))
    log.append(
        {
            "id": "prom-x",
            "at": "2026-11-28T00:00:00+00:00",
            "kind": "promote",
            "gate": 1,
            "from_stage": "backtest",
            "to_stage": "paper_trading",
            "strategy": "other",
            "note": "x",
        }
    )
    # risk.yaml itself refuses shares over 100% now; the review keeps its own check as a
    # second line, exercised here with a config built without validation.
    from paper2prod.config import RiskAccount, StrategyRisk

    risk = RiskConfig.model_construct(
        account=RiskAccount.model_validate({"sizing_capital": "1000"}),
        limits=RISK.limits,
        strategies={
            SID: StrategyRisk.model_validate({"cash_share": "0.5"}),
            "other": StrategyRisk.model_validate({"cash_share": "0.6"}),
        },
    )
    refusals = review(SID, settings(proj), **kw(proj, risk=risk)).refusals
    assert any("cash shares would total 110%" in r for r in refusals)


# --- CLI and app ---------------------------------------------------------------------------


def config_dir(proj: Path) -> Path:
    cfg = proj / "config"
    cfg.mkdir(exist_ok=True)
    shutil.copy(ROOT / "config" / "gates.yaml", cfg / "gates.yaml")
    (cfg / "risk.yaml").write_text(
        f'account: {{sizing_capital: "1000"}}\nstrategies: {{{SID}: {{cash_share: "0.5"}}}}\n'
    )
    return cfg


def test_cli_promote_and_revoke(proj, monkeypatch):
    monkeypatch.setenv("P2P_CONFIG_DIR", str(config_dir(proj)))
    monkeypatch.chdir(proj)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings(proj))
    monkeypatch.setattr("paper2prod.cli._paper_store", lambda s: PaperStore(proj / "library"))
    runner = CliRunner()
    acks = [arg for k in sorted(all_acks(proj)) for arg in ("--ack", k)]
    wrong = runner.invoke(cli_app, ["promote", SID, "--note", "n", "--confirm", "nope", *acks])
    assert wrong.exit_code == 1 and "type the strategy ID exactly" in wrong.output
    ok = runner.invoke(cli_app, ["promote", SID, "--note", "Ready.", "--confirm", SID, *acks])
    assert ok.exit_code == 0, ok.output
    assert "Promoted hold-session to IBKR paper trading" in ok.output
    listed = runner.invoke(cli_app, ["promotions"])
    assert "promote" in listed.output and "history intact" in listed.output
    again = runner.invoke(cli_app, ["promote", SID])
    assert again.exit_code == 1 and "already promoted" in again.output
    rv = runner.invoke(cli_app, ["promote", SID, "--revoke", "--note", "Pausing."])
    assert rv.exit_code == 0 and "Revoked" in rv.output


def test_cli_refuses_without_risk_values(proj, monkeypatch):
    cfg = config_dir(proj)
    (cfg / "risk.yaml").unlink()
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    monkeypatch.chdir(proj)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings(proj))
    monkeypatch.setattr("paper2prod.cli._paper_store", lambda s: PaperStore(proj / "library"))
    out = CliRunner().invoke(cli_app, ["promote", SID, "--note", "n", "--confirm", SID])
    assert (
        out.exit_code == 1 and "REFUSED" in out.output and "risk.yaml doesn't exist" in out.output
    )


def test_app_review_promote_pipeline_and_revoke(proj, vid, monkeypatch):
    monkeypatch.setenv("P2P_CONFIG_DIR", str(config_dir(proj)))
    client = TestClient(create_app(settings(proj), allowed_hosts={"testserver"}, base_dir=proj))
    page = client.get(f"/reports/{vid}/promote").text
    assert "Move" in page and "to paper trading" in page and "Promote to paper trading" in page
    assert "can&#39;t be promoted" not in page and "This can't be promoted" not in page
    report = client.get(f"/reports/{vid}").text.split("<main")[1]  # the sidebar links to it too
    assert report.count(f'href="/reports/{vid}/promote"') == 1
    origin = {"origin": "http://testserver"}
    bad = client.post(f"/reports/{vid}/promote", data={"note": "", "confirm": "x"}, headers=origin)
    assert bad.status_code == 422 and "write a note" in bad.text
    form = {"note": "Ready.", "confirm": SID, "ack": sorted(all_acks(proj))}
    resp = client.post(f"/reports/{vid}/promote", data=form, headers=origin, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == f"/reports/{vid}?done=promoted"
    report = client.get(f"/reports/{vid}?done=promoted").text
    assert "Promoted to IBKR paper trading" in report and "PROMOTED" in report
    pipeline = client.get("/").text
    assert "In shadow" in pipeline and "Promoted " in pipeline
    assert "clean shadow sessions" in pipeline and "arrives in phase 2" not in pipeline
    assert (
        client.post(
            f"/reports/{vid}/promote", data=form, headers={"origin": "http://evil.example"}
        ).status_code
        == 403
    )
    out = client.post(
        f"/strategies/{SID}/revoke",
        data={"note": "Pause.", "back": f"/reports/{vid}"},
        headers=origin,
        follow_redirects=False,
    )
    assert out.status_code == 303 and log_for(Paths(proj, settings(proj))).active() == {}


def test_review_page_shows_refusals(proj, vid, monkeypatch):
    cfg = config_dir(proj)
    (cfg / "risk.yaml").unlink()
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    client = TestClient(create_app(settings(proj), allowed_hosts={"testserver"}, base_dir=proj))
    page = client.get(f"/reports/{vid}/promote").text
    assert "This can&#39;t be promoted" in page or "This can't be promoted" in page
    assert "risk.yaml doesn&#39;t exist" in page or "risk.yaml doesn't exist" in page


# --- the runs log ------------------------------------------------------------------------------


def test_v3_runs_log_renames_paper_mode(tmp_path):
    from paper2prod.backtest.runs import PROMOTIONS_SCHEMA, SCHEMA, V5_COLUMNS

    db = tmp_path / "p2p.db"
    v3 = (
        SCHEMA.replace(PROMOTIONS_SCHEMA, "")
        .replace(V5_COLUMNS, "")
        .replace("replication_mode INTEGER", "paper_mode INTEGER")
    )
    with sqlite3.connect(db) as con:
        con.executescript(v3)
        con.execute("PRAGMA user_version = 3")
    RunStore(db).list()
    with sqlite3.connect(db) as con:
        cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
        assert "replication_mode" in cols and "paper_mode" not in cols
        assert con.execute("PRAGMA user_version").fetchone()[0] == 5


def test_a_validation_run_on_uncommitted_platform_code_refuses(proj, vid):
    from paper2prod.promotion import stale_reasons
    from paper2prod.validation.store import ValidationStore

    runs = RunStore(proj / "data" / "p2p.db")
    v = ValidationStore(runs).get(vid)
    assert v.result["platform_dirty"] is False  # recorded at validation time
    run = runs.get(v.result["chosen_run_id"])
    folder = proj / "strategies" / SID
    assert stale_reasons(run, folder, proj, False) == []
    assert any("uncommitted platform changes" in r for r in stale_reasons(run, folder, proj, True))


# --- the log's tail and its mirror ----------------------------------------------------------------


def _promote_then_revoke(proj):
    rec = promote(
        SID, settings(proj), note="n", typed_id=SID, acknowledged=all_acks(proj), **kw(proj)
    )
    revoke(SID, settings(proj), note="r", base_dir=proj)
    return rec, proj / "data" / "promotions.jsonl", log_for(Paths(proj, settings(proj)))


def _refused(proj, log):
    with pytest.raises(PromotionError, match="history was edited"):
        log.verify()
    with pytest.raises(PromotionError, match="history was edited"):
        log.active()  # never answers from a log it can't vouch for
    assert any("history was edited" in r for r in review(SID, settings(proj), **kw(proj)).refusals)


def test_a_removed_last_line_is_detected(proj):
    _, path, log = _promote_then_revoke(proj)
    assert log.active() == {}
    path.write_text(path.read_text().splitlines()[0] + "\n")  # drop the revoke
    _refused(proj, log)


def test_an_edited_last_line_is_detected(proj):
    _, path, log = _promote_then_revoke(proj)
    first, last = path.read_text().splitlines()
    edited = json.loads(last) | {"note": "rewritten"}
    path.write_text(first + "\n" + json.dumps(edited, sort_keys=True) + "\n")
    _refused(proj, log)


def test_a_hand_written_line_is_detected(proj):
    rec, path, log = _promote_then_revoke(proj)
    lines = path.read_text().splitlines()
    import hashlib

    prev = "sha256:" + hashlib.sha256(lines[-1].encode()).hexdigest()
    forged = rec | {"id": "forged", "prev": prev}  # chains correctly, but was never logged
    path.write_text("\n".join([*lines, json.dumps(forged, sort_keys=True)]) + "\n")
    _refused(proj, log)


def test_a_deleted_log_is_detected(proj):
    _, path, log = _promote_then_revoke(proj)
    path.unlink()
    _refused(proj, log)
    with pytest.raises(PromotionError, match="history was edited"):
        promote(
            SID, settings(proj), note="n", typed_id=SID, acknowledged=all_acks(proj), **kw(proj)
        )
    assert not path.exists()  # nothing starts a fresh chain over the missing one


# --- the review does not take the database row at its word -------------------------------------


def test_a_validation_marked_not_gate_eligible_refuses(proj):
    from paper2prod.validation.store import ValidationStore

    vs = ValidationStore(RunStore(proj / "data" / "p2p.db"))
    vs.update(vs.list(strategy=SID)[0].id, gate_eligible=False)  # the flags beside it look fine
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("not eligible for a gate" in r for r in refusals)


def test_a_scorecard_edited_in_the_database_refuses(proj, vid):
    with sqlite3.connect(proj / "data" / "p2p.db") as con:
        (raw,) = con.execute("SELECT result FROM validations WHERE id=?", (vid,)).fetchone()
        result = json.loads(raw)
        for card in result["tests"].values():
            if card["state"] in ("fail", "partial"):
                card["state"] = "pass"
        result["passed"] = result["of"]
        con.execute("UPDATE validations SET result=? WHERE id=?", (json.dumps(result), vid))
    rv = review(SID, settings(proj), **kw(proj))
    assert any("doesn't match" in r and "result.json" in r for r in rv.refusals)
    with pytest.raises(PromotionError, match=r"result\.json"):
        promote(SID, settings(proj), note="n", typed_id=SID, acknowledged=set(), **kw(proj))


def test_a_missing_result_file_refuses(proj, vid):
    (proj / "data" / "validations" / vid / "result.json").unlink()
    assert any("result.json" in r for r in review(SID, settings(proj), **kw(proj)).refusals)


def test_a_rejected_paper_refuses_even_when_its_file_cant_be_read(proj):
    lib = PaperStore(proj / "library")
    lib.reject("testpaper2020", "No edge after costs.")
    assert any("is rejected" in r for r in review(SID, settings(proj), **kw(proj)).refusals)
    path = proj / "library" / "testpaper2020" / "paper.yaml"
    path.write_text(path.read_text() + "not_a_field: 1\n")  # now it won't load
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("paper testpaper2020 can't be read" in r for r in refusals)
    shutil.rmtree(proj / "library" / "testpaper2020")  # nor does a missing paper pass
    refusals = review(SID, settings(proj), **kw(proj)).refusals
    assert any("paper testpaper2020 can't be read" in r for r in refusals)


def test_overlap_with_running_strategies_is_not_shown_as_checked(proj):
    def overlap(rv):
        return next(e for e in rv.evidence if e["title"].startswith("Different enough"))

    rv = review(SID, settings(proj), **kw(proj))
    assert overlap(rv)["state"] == "pass" and "overlap" not in {a.key for a in rv.acks}
    log_for(Paths(proj, settings(proj))).append(
        {
            "id": "prom-x",
            "at": "2026-11-28T00:00:00+00:00",
            "kind": "promote",
            "gate": 1,
            "from_stage": "backtest",
            "to_stage": "paper_trading",
            "strategy": "other",
            "note": "x",
        }
    )
    rv = review(SID, settings(proj), **kw(proj))
    # Nothing compares the two strategies yet, so it must not read as a pass.
    assert overlap(rv)["state"] == "partial" and "not checked" in overlap(rv)["detail"]
    ack = next(a for a in rv.acks if a.key == "overlap")
    assert "other" in ack.text
    tests_only = {a.key for a in rv.acks} - {"overlap"}
    with pytest.raises(PromotionError, match="acknowledge"):
        promote(SID, settings(proj), note="n", typed_id=SID, acknowledged=tests_only, **kw(proj))


def test_a_malformed_line_is_a_refusal_not_a_crash(proj):
    _, path, log = _promote_then_revoke(proj)
    with path.open("a") as f:
        f.write("{not json\n")
    with pytest.raises(PromotionError, match="line 3 isn't valid JSON"):
        log.records()
    with pytest.raises(PromotionError, match="line 3 isn't valid JSON"):
        log.verify()
    rv = review(SID, settings(proj), **kw(proj))  # the pages that call this must not crash
    assert any("isn't valid JSON" in r for r in rv.refusals)
    assert log.shown() == {}

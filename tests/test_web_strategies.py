"""The strategy path, sessions, compare, deployment and "Needs you": what they say, and that
nothing on them runs, sends or promotes anything."""

import ast
import json
import re
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paper2prod.fx.node import book_path
from paper2prod.promotion import promote
from paper2prod.web.app import create_app
from paper2prod.web.workspace import NOT_BUILT, STEPS

from .fx_helpers import fx_settings
from .node_harness import LIMITS
from .test_backtest import settings
from .test_pipeline import T0, client, run, validation  # noqa: F401 (client is a fixture)
from .test_promotion import RISK, SID, all_acks, catalog, config_dir, kw, proj, template  # noqa: F401

# Every POST the research app takes. A new screen must not add one: the new pages show status and
# the command to copy, and only you pass a gate.
POSTS = {
    "/papers/new",
    "/papers/import",
    "/papers/{paper_id}/edit",
    "/papers/{paper_id}/status",
    "/papers/{paper_id}/spec",
    "/papers/{paper_id}/strategy",
    "/papers/{paper_id}/notes",
    "/papers/{paper_id}/notes/open",
    "/papers/{paper_id}/pdf",
    "/reports/{validation_id}/promote",
    "/strategies/{strategy_id}/revoke",
}


def main(client, path: str) -> str:  # noqa: F811
    """A page without the sidebar."""
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return r.text.split("<main", 1)[1]


def text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_the_research_app_takes_no_new_posts(client):  # noqa: F811
    found = set()

    def walk(routes):
        for r in routes:
            if "POST" in (getattr(r, "methods", None) or ()):
                found.add(r.path)
            walk(getattr(getattr(r, "original_router", None), "routes", []))

    walk(client.app.routes)
    assert found == POSTS


def test_the_path_shows_every_step_in_the_plans_order_and_what_is_next(client):  # noqa: F811
    page = main(client, "/strategies/hold-session")
    words = text(page)
    at = [words.find(f" {s} ") for s in STEPS]
    assert -1 not in at and at == sorted(at)
    assert words.count("Not built") >= len(NOT_BUILT)
    assert "isn't in your library" in words.replace("&#39;", "'")
    assert "<form" not in page  # nothing here moves a strategy
    assert client.get("/strategies/nope").status_code == 404


def test_the_sidebar_lists_every_strategy_and_keeps_live_marked_not_built(client):  # noqa: F811
    side = client.get("/runs").text.split("<main", 1)[0]
    assert 'href="/strategies/hold-session"' in side
    assert "Live: not built" in text(side) and "RESEARCH" in side


def test_compare_takes_two_or_three_finished_runs_and_never_picks_one(client):  # noqa: F811
    for i, sharpe in enumerate((0.5, 1.2, 0.9, 0.1)):
        run(client, f"r{i}", params={"shares": 10 * (i + 1)}, sharpe=sharpe, at=T0 + timedelta(i))
    run(client, "bad", status="failed")
    page = text(main(client, "/runs/compare?run=r0&run=r1"))
    assert "Compare 2 runs of" in page and "1.20" in page and "0.50" in page
    assert "All 4 variants" in page and "never marks one as best" in page
    assert "Choose at most 3 runs" in text(
        main(client, "/runs/compare?run=r0&run=r1&run=r2&run=r3")
    )
    failed = text(main(client, "/runs/compare?run=r0&run=bad"))
    assert "nothing to compare" in failed
    assert "no run gone" in text(main(client, "/runs/compare?run=r0&run=gone"))


def test_a_demo_or_a_running_validation_asks_nothing_of_you(client):  # noqa: F811
    assert "Nothing waits for a decision" not in text(main(client, "/"))
    validation(client, "v-ok", eligible=True)
    page = main(client, "/")
    assert "Gate 1 review waiting" in page and "/pipeline/refused" not in page


# --- a promoted strategy --------------------------------------------------------------------------


@pytest.fixture
def app(proj, monkeypatch):  # noqa: F811
    """A project with one strategy promoted, whose stock node finished four sessions: two that
    count, one on delayed data and one that ran other code."""
    cfg = config_dir(proj)
    risk = RISK.model_dump(mode="json", exclude_none=True) | {"limits": LIMITS}
    (cfg / "risk.yaml").write_text(json.dumps(risk))  # JSON is YAML too
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    rec = promote(
        SID, settings(proj), note="Ready.", typed_id=SID, acknowledged=all_acks(proj), **kw(proj)
    )
    s = settings(proj)
    s = s.model_copy(
        update={
            "node": s.node.model_copy(update={"shadow_sessions_required": 5}),
            "ibkr": s.ibkr.model_copy(
                update={"paper": s.ibkr.paper.model_copy(update={"account_id": "DU1234567"})}
            ),
        }
    )

    def session(data="real-time", code=rec["code_hash"]):
        ran = {"mode": "shadow", "code_hash": code, "result": "1.50", "fills": 2, "flat": True}
        ran |= {"blocked": {}, "shrinks": 0, "forced_flattens": 0}
        whole = {"mode": "shadow", "data": data, "clean": True, "reconciled": True}
        return whole | {"flat": True, "strategies": {SID: ran}}

    root = proj / "data" / "node" / "paper"
    root.mkdir(parents=True)
    sessions = {
        "2026-12-15": session(),
        "2026-12-16": session(),
        "2026-12-17": session(data="delayed"),
        "2026-12-18": session(code="sha256:other"),
    }
    state = {"session": "2026-12-18", "mode": "shadow", "closed": True, "paused": {}}
    (root / "state.json").write_text(json.dumps(state | {"autopaused": {}, "sessions": sessions}))
    check = {"name": "Gateway and account", "ok": True, "detail": "account DU1234567 answers"}
    checks = root / "checks" / "2026-12-18.json"
    checks.parent.mkdir()
    checks.write_text(json.dumps({"session": "2026-12-18", "checks": [check]}))
    return TestClient(create_app(s, allowed_hosts={"testserver"}, base_dir=proj)), root


def test_shadow_sessions_are_counted_by_the_nodes_own_rule(app):
    web, _ = app
    ws_page = text(main(web, f"/strategies/{SID}"))
    assert "3 more clean shadow sessions" in ws_page
    page = text(main(web, f"/strategies/{SID}/sessions"))
    assert "2 of 5" in page
    assert "Data was delayed, not real-time" in page
    assert "different from the promoted code" in page
    home = main(web, "/")
    assert '<span class="mono">2 of 5</span>' in home and "In shadow" in home


def test_a_changed_strategy_is_shown_as_refused_everywhere(app, proj):  # noqa: F811
    web, _ = app
    assert "The node can run every promoted strategy" in text(web.get("/pipeline/refused").text)
    code = proj / "strategies" / SID / "strategy.py"
    code.write_text(code.read_text() + "\n# changed\n")
    assert "The node would refuse it" in web.get("/pipeline/refused").text
    assert "would refuse it right now" in web.get(f"/strategies/{SID}/checks").text
    assert "Refused" in web.get("/deployment/next").text


def test_an_edited_promotions_log_is_said_out_loud_on_every_page(app, proj):  # noqa: F811
    web, _ = app
    log = proj / "data" / "promotions.jsonl"
    log.write_text(log.read_text().replace("Ready.", "Edited."))
    for path in ("/", f"/strategies/{SID}", "/deployment"):
        page = text(web.get(path).text)
        assert "log failed its check" in page or "fails its check" in page, path
    assert "In shadow" not in main(web, "/")  # nothing counts as promoted


def test_deployment_only_reads(app, proj):  # noqa: F811
    web, _ = app
    before = {p: p.stat().st_mtime_ns for p in (proj / "data").rglob("*") if p.is_file()}
    page, after = main(web, "/deployment"), web.get("/deployment/next").text
    assert "<form" not in page + after
    assert "DU1234567" not in page + after and "DU•••4567" in page + after
    assert "Shadow, nothing sent" in after and "node.paper.orders" in after
    assert "p2p node run" in page and "p2p kill" in page  # commands to copy
    # The journal files sqlite makes and removes as it reads are not the app's own writes.
    now = {p: p.stat().st_mtime_ns for p in (proj / "data").rglob("*") if p.is_file()}
    assert {p: t for p, t in now.items() if "-shm" not in p.name and "-wal" not in p.name} == {
        p: t for p, t in before.items() if "-shm" not in p.name and "-wal" not in p.name
    }


def test_the_decisions_log_shows_each_promotion_with_its_note(app):
    web, _ = app
    page = text(main(web, "/reports"))
    assert "Gate decisions" in page and "Ready." in page and "History intact: 1 record" in page


def test_a_node_file_cut_short_is_reported_not_guessed(app):
    web, root = app
    (root / "state.json").write_text('{"session": "2026-')
    for path in ("/", f"/strategies/{SID}", f"/strategies/{SID}/sessions", "/deployment"):
        assert web.get(path).status_code == 200, path
    assert "be read" in text(web.get("/deployment/next").text)


def test_the_review_says_when_shadow_is_already_done_for_this_code(app, proj):  # noqa: F811
    web, root = app
    state = json.loads((root / "state.json").read_text())
    day = state["sessions"]["2026-12-15"]
    state["sessions"] |= {f"2026-12-{d}": day for d in (10, 11, 14)}
    (root / "state.json").write_text(json.dumps(state))
    vid = next((proj / "data" / "validations").glob("*/")).name
    page = text(main(web, f"/reports/{vid}/promote"))
    # It is promoted already, so this is a refused review: it still says where it would start.
    assert "already promoted" in page
    assert "already has 5" in page and "node.paper.orders" in page


def test_a_review_without_its_strategy_folder_links_nowhere_dead(app, proj):  # noqa: F811
    web, _ = app
    vid = next((proj / "data" / "validations").glob("*/")).name
    (proj / "strategies" / SID).rename(proj / "gone")
    page = main(web, f"/reports/{vid}/promote")
    assert f'href="/strategies/{SID}"' not in page and f'href="/reports/{vid}"' in page
    assert web.get("/reports").status_code == 200


def commands_shown() -> set[str]:
    """Every "uv run p2p …" in the two apps' templates and view code, IDs and notes as X."""
    from paper2prod import monitor, web

    texts, calls = [], []
    for page in Path(web.__file__).parent.rglob("*.html"):
        source = unescape(page.read_text(encoding="utf-8"))
        texts += re.findall(r"'(uv run p2p [^'\n]*)'", source)  # {{ cmd('…') }}
        texts.append(re.sub(r"\{\{.*?\}\}|\{%.*?%\}", "X", source))
    for package in (web, monitor):
        for file in Path(package.__file__).parent.rglob("*.py"):
            for n in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
                parts = n.values if isinstance(n, ast.JoinedStr) else [n]
                says = [str(p.value) if isinstance(p, ast.Constant) else "X" for p in parts]
                texts.append("".join(says))
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_node_cmd":
                    # Built for either node, with or without its --asset flag.
                    calls.append(n.args[1])
    for n in calls:
        parts = n.values if isinstance(n, ast.JoinedStr) else [n]
        says = [str(p.value) if isinstance(p, ast.Constant) else "X" for p in parts]
        texts.append("uv run p2p node " + "".join(says))
    found = set()
    for t in texts:
        t = re.sub(r'<[a-z-]+>|"[^"\n]*"', "X", t)
        found |= {m.strip(" .,;:") for m in re.findall(r"uv run p2p ([^'\"<{\n]*)", t)}
    return {f for f in found if f and not f.startswith("nodeX")}  # that one is in ``calls``


def test_every_command_shown_is_one_the_cli_takes():
    """A command to copy that the CLI refuses is worse than none."""
    from typer.main import get_command

    from paper2prod import cli

    shown = commands_shown()
    assert len(shown) > 30, shown
    for command in sorted(shown):
        node, options, words = get_command(cli.app), set(), command.split()
        assert words[0].strip(".,;:") in node.commands, command
        for word in (w.strip(".,;:)") for w in words):
            if word.startswith("--"):
                assert word in options, (command, word)
            elif word in getattr(node, "commands", {}):
                node = node.commands[word]
                options = {o for p in node.params for o in p.opts + p.secondary_opts}
        if {"resume", "unpause"} & set(words) and words[0] == "node" and "X" in words:
            assert "--confirm" in words and "--note" in words, command  # refused without them


def test_a_kill_halts_the_next_start_only_in_the_session_it_fired_in(tmp_path):
    from paper2prod import kill
    from paper2prod.node.state import NodeDirs
    from paper2prod.web.deployment import starts_halted
    from paper2prod.web.workspace import FX, NodeFiles

    def at(text):
        return datetime.fromisoformat(text)

    s = fx_settings(tmp_path)
    stock = NodeFiles("stock", "Stock node", NodeDirs(tmp_path / "paper"), False, "")
    forex = NodeFiles(FX, "Forex node", NodeDirs(tmp_path / "paper-fx"), False, "")
    morning = at("2024-05-21T14:00:00+00:00")  # 10:00 in New York, a Tuesday
    assert starts_halted(stock, s, morning) == "" == starts_halted(forex, s, morning)
    kill.write_marker(stock.dirs.root, at("2024-05-20T19:00:00+00:00"))  # Monday 15:00
    assert starts_halted(stock, s, at("2024-05-20T19:30:00+00:00"))  # the same session
    assert starts_halted(stock, s, morning) == ""  # under a day later, but a new session
    assert starts_halted(forex, s, at("2024-05-20T19:30:00+00:00"))  # it is for the account
    assert starts_halted(forex, s, morning) == ""
    kill.write_marker(stock.dirs.root, at("2024-05-20T22:00:00+00:00"))  # Monday 18:00
    assert starts_halted(forex, s, morning)  # already Tuesday's forex day
    assert starts_halted(stock, s, morning) == ""
    book = {"positions": {"EUR/USD": 5000, "USD/JPY": 0}}
    forex.dirs.root.mkdir(parents=True, exist_ok=True)
    book_path(forex.dirs, "shadow").write_text(json.dumps(book))
    said = starts_halted(forex, s, at("2024-05-23T14:00:00+00:00"))
    assert "EUR/USD" in said and "USD/JPY" not in said
    assert starts_halted(forex, settings(tmp_path), morning) == said  # its hours aren't set

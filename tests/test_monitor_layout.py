"""The monitor's own layout: which node each part speaks for, and that a refresh never loses what
you are typing or shows a button that no longer applies."""

import json
import re
from datetime import timedelta

import pytest

from paper2prod.monitor.data import masked

from .test_fx_ops import fx_node
from .test_monitor import ACCOUNT, SESSION, Rig, snapshot


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def checked(page: str) -> str:
    """The option picked for you on the kill sheet."""
    return re.search(r'value="(\w+)" checked', page)[1]


def mismatch(dirs) -> None:
    path = dirs.root / "recon" / f"{SESSION}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"item": "Positions", "ours": "7", "ibkr": "0", "ok": False, "note": f"in {ACCOUNT}"}
    rec = {"session": SESSION, "mode": "shadow", "at": f"{SESSION}T21:00:00+00:00", "ran": True}
    path.write_text(json.dumps(rec | {"rows": [row], "info": [], "cleared": None}))


def test_the_band_names_each_node_and_what_it_does_with_an_order(rig):
    rig.session()
    band = rig.view()["env"]["nodes"]
    assert [n["name"] for n in band] == ["Stocks"] and band[0]["shadow"]
    fx_node(rig, mode="orders")
    band = rig.view()["env"]["nodes"]
    assert [(n["name"], n["shadow"]) for n in band] == [("Stocks", True), ("Forex", False)]
    page = rig.get("/paper").text
    assert "SHADOW: nothing is sent to IBKR" in page and "PAPER" in page and "env-live" not in page


def test_the_kill_sheet_picks_flatten_only_when_every_node_answers(rig):
    rig.session()
    assert checked(rig.get("/paper/kill").text) == "flatten"
    fx_node(rig)
    page = rig.get("/paper/kill").text
    assert checked(page) == "flatten" and "Goes to both nodes" in page
    rig.session(beat_ago=60)  # the stock node goes silent, the forex node still answers
    page = rig.get("/paper/kill").text
    assert checked(page) == "kill" and "this reaches only the forex node" in page
    assert " disabled>" not in page.split('value="cancel"')[1][:12]  # still there to choose
    fx_node(rig, beat_ago=60)
    page = rig.get("/paper/kill").text
    assert checked(page) == "kill" and page.count(" disabled>") == 2


def test_a_refresh_leaves_the_buttons_alone_until_they_change(rig):
    paused = {"big-buyer": {"at": f"{SESSION}T15:00:00+00:00", "depth": "-0.06", "band": "-0.05"}}
    rig.session(autopaused=paused)
    page = rig.get("/paper").text
    have = re.search(r'hx-get="/paper/live\?have=(\w+)"', page)[1]
    same = rig.get(f"/paper/live?have={have}").text
    assert 'id="strategies"' not in same and "<textarea" not in same  # a half-typed note survives
    assert 'id="sf-1"' in same and 'id="s-asof"' in same  # its figures still move
    rig.session()  # resumed: the resume form must go
    fresh = rig.get(f"/paper/live?have={have}").text
    assert fresh.count('id="strategies"') == 1 and "<textarea" not in fresh
    assert fresh.count('id="poll"') == 1 and f"have={have}" not in fresh
    assert "Resume after auto-pause" not in fresh


def test_what_needs_you_comes_first_and_links_to_its_fix(rig):
    rig.session()
    assert rig.view()["needs"] == []
    rig.session(autopaused={"big-buyer": {"at": f"{SESSION}T15:00:00+00:00"}})
    mismatch(rig.dirs)
    needs = rig.view()["needs"]
    assert any(n["href"] == "/paper#s-big-buyer" for n in needs)
    assert any(n["href"].startswith("/ops") and SESSION in n["text"] for n in needs)
    page = rig.get("/paper").text
    assert page.index("Needs you") < page.index('id="pos"')


def test_ops_shows_the_forex_nodes_checks_without_a_button(rig):
    rig.session()
    assert "Forex node" not in rig.get("/ops").text
    dirs = fx_node(rig)
    mismatch(dirs)
    page = rig.get("/ops").text
    part = page.split('class="fx-ops"')[1].split("</main>")[0]
    assert "This mismatch is blocking the next forex session" in part
    assert "p2p node --asset fx reconcile --clear" in part
    assert "<form" not in part and "<input" not in part
    assert ACCOUNT not in page


def test_past_sessions_tell_shadow_from_paper_orders(rig):
    def done(mode, result):
        return {"mode": mode, "clean": True, "reconciled": True} | {
            "strategies": {"big-buyer": {"mode": mode, "result": result, "fills": 1}}
        }

    past = {"2024-05-16": done("shadow", "4.00"), "2024-05-17": done("orders", "-6.00")}
    rig.session(sessions=past)
    rows = rig.view()["history"]["rows"]
    assert [(r["date"], r["shadow"]) for r in rows] == [
        ("2024-05-16", True),
        ("2024-05-17", False),
    ]
    page = text(rig.get("/paper").text)
    assert "Shadow, fills simulated" in page and "Paper orders" in page


def test_old_numbers_of_one_node_never_borrow_the_other_nodes_state(rig):
    rig.session(beat_ago=60)
    fx_node(rig)
    page = rig.get("/paper").text
    assert "is-stale" in page and "fx-old" not in page
    rig.session()
    fx_node(rig, beat_ago=600)
    page = rig.get("/paper").text
    assert "live-root is-stale" not in page and "fx-old" in page


def test_forex_only_puts_forex_first(rig):
    fx_node(rig)
    page = rig.get("/paper").text
    assert "fx-first" in page and "The node has not run yet" in page
    assert "No data" in page and "US$0.00" not in page


def test_wrong_typed_files_still_give_a_page(rig):
    rig.session()
    dirs = fx_node(rig)
    rig.write("snapshot.json", snapshot(strategies=[], positions={}, orders=3))
    dirs.snapshot.write_text(json.dumps({"strategies": 7, "positions": "x", "exposure": []}))
    dirs.state.write_text("[]")
    rig.now += timedelta(seconds=1)
    for path in ("/paper", "/paper/live", "/paper/kill", "/ops"):
        assert rig.get(path).status_code == 200, path


def test_the_kill_sheet_never_leaves_the_stock_node_out_unsaid(rig):
    rig.session(closed=True)  # the stock node has finished; only the forex node takes commands
    fx_node(rig)
    page = rig.get("/paper/kill").text
    assert checked(page) == "kill"  # flatten would reach forex only
    ops = text(rig.get("/ops").text)
    assert "Forex node only" in ops
    rig.session()  # and the other way round: forex is done for the day, nothing is silent
    fx_node(rig, closed=True)
    assert checked(rig.get("/paper/kill").text) == "flatten"


def test_a_silent_node_has_no_strategy_running(rig):
    def side(page, kind):
        rest = page.split(f"{kind} strategies<", 1)[1]
        return text(rest.split("</h2>", 1)[1].split("<h2", 1)[0].split("side-none", 1)[0])

    rig.session()
    fx_node(rig, beat_ago=600)
    page = rig.get("/paper").text
    assert "Last known" not in side(page, "Stock") and "Last known" in side(page, "Forex")
    rig.session(beat_ago=60)
    fx_node(rig)
    page = rig.get("/paper").text
    assert "Last known" in side(page, "Stock") and "Last known" not in side(page, "Forex")
    answers = page.split('id="answers-h"', 1)[1].split("</section>", 1)[0]
    assert "Trading node" in answers and "Forex node" in answers


@pytest.mark.parametrize("account", ["DU1234567", "DUM1234567", "U1234567", "F1234567"])
def test_no_form_of_account_number_is_shown(account):
    out = masked(f"paper account {account} on port 4002")
    assert account not in out and "•••" in out and out.endswith("on port 4002")


def test_a_reconciliation_that_cant_be_read_is_said_not_guessed(rig):
    rig.session()
    path = rig.dirs.root / "recon" / f"{SESSION}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"session": "2024-')
    for url in ("/paper", "/ops"):
        page = rig.get(url)
        assert page.status_code == 200 and "be read" in text(page.text), url

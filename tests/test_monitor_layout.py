"""The monitor's own layout: which node each part speaks for, and that a refresh never loses what
you are typing or shows a button that no longer applies."""

import json
import re
from datetime import timedelta

import pytest

from paper2prod.monitor.data import MINUS, masked

from .test_fx_ops import fx_node
from .test_monitor import ACCOUNT, NOW, SESSION, Rig, kill_report, snapshot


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
    # A phone's band has room for the short words only, so its menu repeats the band in full.
    assert [n["short"] for n in band] == ["SHADOW", "paper orders"]
    menu = page.split('class="side-env"')[1].split("</div>")[0]
    assert "gateway :" in menu and "sizing capital" in menu and "•••" in menu
    assert all(n["name"] in menu for n in band) and "orders go to the paper account" in menu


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


def alerter(rig, ago=1.0, **state) -> None:
    """The alerter's own file, saved ``ago`` seconds ago."""
    last = (rig.now - timedelta(seconds=ago)).isoformat()
    rig.write("alerts/state.json", {"last_pass": last, "open": {}, "pending": []} | state)


def test_what_needs_you_comes_first_and_links_to_its_fix(rig):
    rig.session()
    alerter(rig)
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


def test_a_stopped_alerter_is_a_fault_only_while_a_session_is_open(rig):
    def alerts():
        return rig.view()["health"]["alerts"]

    rig.session()
    assert (alerts()["label"], alerts()["tone"]) == ("never started", "critical")
    assert any("no alert reaches your phone" in n["text"] for n in rig.view()["needs"])
    alerter(rig)
    assert alerts()["tone"] == "good" and rig.view()["needs"] == []

    alerter(rig, ago=720, open={"a1": {"title": "Heartbeat lost", "count": 3}})
    assert alerts()["label"] == "stopped 12m 00s ago" and alerts()["tone"] == "critical"
    said = " ".join(n["text"] for n in rig.view()["needs"])
    assert "no longer repeats it" in said and "is repeating" not in said
    ops = text(rig.get("/ops").text)
    assert "Alerter stopped 12m 00s ago" in ops and "p2p alerts run" in ops

    rig.session(closed=True)
    assert alerts()["tone"] == "muted"
    assert not any("isn't running" in n["text"] for n in rig.view()["needs"])
    fx_node(rig)  # a forex session counts as open too
    assert alerts()["tone"] == "critical"


def test_a_halt_says_which_node_got_it_and_which_did_not(rig):
    rig.session(beat_ago=60)
    dirs = fx_node(rig)
    where = rig.post("/paper/halt").headers["location"]
    assert "missed=stock.silent" in where
    assert not rig.commands_sent() and len(list(dirs.commands.glob("*.json"))) == 1
    page = text(rig.get(where).text)
    assert "The stock node did NOT get this" in page and "Forex node, halt entries" in page
    assert "Sent at 07:30:00" in page  # when, in your time, so an old notice can't pass as new

    rig.session()
    where = rig.post("/paper/kill", {"option": "flatten"}).headers["location"]
    page = text(rig.get(where).text)
    assert "missed" not in where and "did NOT get this" not in page
    assert "Stock node, halt, cancel and close all" in page
    fx_node(rig, closed=True)
    page = text(rig.get(rig.post("/paper/halt").headers["location"]).text)
    assert "The forex node did not get this: it has no session open" in page
    # Only the two nodes and the two reasons are ever taken from the address.
    odd = rig.get("/paper?did=x&missed=evil.silent,stock.gone,stock&at=nonsense").text
    assert "evil" not in odd and "did NOT get" not in odd and "Sent:" in text(odd)


def test_the_kill_page_has_one_red_button_and_keeps_its_lines_fresh(rig):
    rig.session()
    alerter(rig)
    page = rig.get("/paper/kill").text
    assert 'class="btn-kill"' not in page and "Halt new entries" in page
    assert (
        'class="btn-kill"' in rig.get("/paper").text and 'class="btn-kill"' in rig.get("/ops").text
    )
    assert "hx-swap-oob" not in page

    rig.session(beat_ago=60)
    poll = rig.get("/paper/kill/status").text
    for part in ("via-cancel", "via-flatten", "via-kill", "kill-now", "health", "band-nodes"):
        assert f'id="{part}" hx-swap-oob' in poll, part
    assert 'data-node="no"' in poll and "can&#39;t be used now" in poll.replace("'", "&#39;")
    assert "<input" not in poll and "<button" not in poll  # never the options or the button


def test_a_kills_result_comes_before_the_form_while_you_wait_for_it(rig):
    def first():
        page = rig.get("/paper/kill").text
        assert page.count('id="kill-status"') == 1
        return page.index('id="kill-status"') < page.index('class="kill-form"')

    rig.session()
    assert not first()
    rig.post("/paper/kill", {"option": "kill"})
    assert first()
    rig.write("kills/20240521-143005.json", kill_report(NOW + timedelta(seconds=5), ok=False))
    rig.now += timedelta(minutes=9)
    assert first()
    rig.now += timedelta(minutes=2)
    assert not first() and "INCOMPLETE" in rig.get("/paper/kill").text


def test_yesterdays_unreported_kill_carries_its_date(rig):
    rig.session()
    rig.post("/paper/kill", {"option": "kill"})
    assert "May 21" not in rig.reader._kill_started(None)["at"]
    rig.now += timedelta(hours=20)
    started = rig.reader._kill_started(None)
    assert started["failed"] and started["first"] and started["at"].startswith("May 21 ")


def test_a_silent_nodes_cards_say_last_known_and_when(rig):
    rig.session()
    column = text(rig.get("/paper").text.split('id="strategies"', 1)[1])
    assert "Running" in column and "Last known" not in column
    rig.session(beat_ago=600)
    column = text(rig.get("/paper").text.split('id="strategies"', 1)[1])
    assert "Last known: Running" in column and "Last known state, from 07:20:00" in column


def test_ops_shows_a_halt_only_while_it_holds_and_in_words(rig):
    halt = {"session": SESSION, "reason": "manual halt", "at": f"{SESSION}T14:31:05+00:00"}
    halt |= {"by": "localhost", "note": ""}

    def blocks():
        page = rig.get("/ops").text
        return text(page.split('id="blk"', 1)[1].split("</section>", 1)[0])

    rig.session(halt=halt, autopaused={"big-buyer": {"at": halt["at"], "depth": "-0.0224"}})
    now = blocks()
    assert "Halted" in now and "since: May 21 07:31" in now and "manual halt" in now
    assert f"drawdown: {MINUS}2.2%" in now and "+00:00" not in now
    assert "A halt ends with its session" in now
    rig.session(halt=halt, closed=True)  # stopped in mid-session: a restart is still halted
    assert "Halted" in blocks()
    assert "Entries are halted" in text(rig.get("/paper").text)
    rig.now += timedelta(hours=9)  # the session is over, so its halt is too
    later = blocks()
    assert "Halted" not in later and "The last one ended with its session" in later
    paper = text(rig.get("/paper").text)
    assert "Entries were halted in the last session" in paper
    assert "Entries are halted" not in paper and "New entries —" in paper
    rig.session(halt=halt | {"session": "2024-05-22"}, closed=True)  # recorded for the next start
    waiting = blocks()
    assert "Halted" in waiting and "session: 2024-05-22" in waiting and "ended" not in waiting


def test_a_refresh_can_give_focus_back(rig):
    rig.session(beat_ago=60)
    page = rig.get("/paper").text
    live = page.split('id="live"', 1)[1].split('id="strategies"', 1)[0]
    links = re.findall(r"<a [^>]*>", live)
    ids = [re.search(r'id="([^"]+)"', a) for a in links]
    assert links and all(ids) and len({m[1] for m in ids}) == len(ids)

"""The monitor: what it can do (and nothing else), who can reach it, and that old numbers never
look live. Everything runs against files in a temp folder; no node, gateway or network."""

import json
import random
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from paper2prod import kill
from paper2prod.calendar import TradingCalendar
from paper2prod.cli import MONITOR_BIND
from paper2prod.cli import app as cli_app
from paper2prod.config import RiskConfig, Settings
from paper2prod.monitor import actions as actions_module
from paper2prod.monitor.app import ROUTES, create_app
from paper2prod.monitor.data import pct, usd
from paper2prod.node import commands, reconcile
from paper2prod.node.state import NodeDirs

from . import node_harness as h
from .test_backtest import catalog  # noqa: F401 (fixture)

HOST = "laptop.tail1234.ts.net"
ACCOUNT = "DU1234567"
LOCAL = "http://127.0.0.1:8100"
TAILNET = f"https://{HOST}"
USER = "me@example.test"
ME = {"Tailscale-User-Login": USER}
SERVE = "http://127.0.0.1:8101"  # what tailscale serve forwards to
HX = {"HX-Request": "true"}  # what the page's own polling sends
SESSION = "2024-05-21"
OPEN = TradingCalendar().open_close(datetime(2024, 5, 21).date())[0]
NOW = OPEN + timedelta(hours=1)
STALE = 10  # a test value: monitor.heartbeat_stale_seconds is the user's to choose
SRC = Path(__file__).resolve().parents[1] / "src" / "paper2prod"

# Test values only: the user sets their own in config/risk.yaml.
RISK = RiskConfig.model_validate(
    {
        "account": {"sizing_capital": "10000"},
        "limits": h.LIMITS,
        "strategies": {"big-buyer": {"cash_share": "0.2"}},
    }
)

POSTS = {
    "/paper/halt": {},
    "/paper/pause": {"strategy": "big-buyer"},
    "/paper/kill": {"option": "flatten"},
    "/paper/resume": {"strategy": "big-buyer", "confirm": "big-buyer", "note": "reviewed"},
    "/ops/reconcile/clear": {"session": SESSION, "note": "looked into it"},
    "/ops/alerts/ack": {},
}
FRAGMENTS = ["/paper/live", "/paper/kill/status", "/paper/command/x"]
PAGES = ["/paper", "/paper/kill", "/ops"]


def settings(tmp_path, **monitor) -> Settings:
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "research": {"db_path": str(tmp_path / "data" / "p2p.db")},
            "ibkr": {"paper": {"account_id": ACCOUNT}, "manual_username": "second-user"},
            "monitor": {"hostname": HOST, "allowed_users": [USER], "heartbeat_stale_seconds": STALE}
            | monitor,
        }
    )


def snapshot(**over) -> dict:
    base = {
        "as_of": NOW.isoformat(),
        "session": SESSION,
        "mode": "shadow",
        "data": "real-time",
        "phase": "running",
        "open": OPEN.isoformat(),
        "flatten": (OPEN + timedelta(hours=6, minutes=25)).isoformat(),
        "close": (OPEN + timedelta(hours=6, minutes=30)).isoformat(),
        "halted": None,
        "killed": None,
        "day_result": "-12.50",
        "sizing_capital": "10000.00",
        "cash": {"currency": "USD", "settled": "8176.71", "unsettled": "0.00", "pending": []},
        "max_open_positions": 3,
        "risk_blocks": 1,
        "strategies": {
            "big-buyer": {
                "state": "running",
                "symbol": "SPY",
                "today": "-12.50",
                "cash_share": "0.2",
                "budget": "2000.00",
                "drawdown": "-0.0125",
                "band": "-0.0500",
                "fills": 1,
                "blocked": 1,
                "shrinks": 0,
                "position": 7,
            }
        },
        "positions": [
            {"strategy": "big-buyer", "symbol": "SPY", "shares": 7, "avg": "260.47"}
            | {"last": "258.68", "unrealized": "-12.50"}
        ],
        "orders": [
            {"strategy": "big-buyer", "order": "O-1", "symbol": "SPY", "side": "SELL", "shares": 7}
            | {"filled": 0, "type": "LIMIT", "limit": "300.00", "status": "ACCEPTED"}
        ],
    }
    return base | over


class Rig:
    """A temp project with the node's files, and the monitor's two apps over it: the local
    port, and the port tailscale serve forwards to."""

    def __init__(self, tmp_path, **monitor):
        self.tmp = tmp_path
        self.settings = settings(tmp_path, **monitor)
        self.dirs = NodeDirs(kill.node_root(self.settings, tmp_path))
        self.now = NOW
        self.port_up = True
        self.kills: list[tuple[Path, Path]] = []
        self.kill_fails: Exception | None = None
        self.app = create_app(
            self.settings,
            base_dir=tmp_path,
            risk=lambda: RISK,
            now=lambda: self.now,
            port_open=lambda host, port: self.port_up,
            start_kill=self._start_kill,
        )
        self.reader, self.actions = self.app.state.reader, self.app.state.actions
        self.reader._probe = None
        self.local = TestClient(self.app, base_url=LOCAL, follow_redirects=False)
        self.tailnet_app = None
        if self.settings.monitor.hostname:
            self.tailnet_app = create_app(
                self.settings, tailnet=True, reader=self.reader, actions=self.actions
            )
            self.phone = TestClient(
                self.tailnet_app, base_url=TAILNET, follow_redirects=False, headers=ME
            )

    def _start_kill(self, base, log):
        if self.kill_fails is not None:
            raise self.kill_fails
        self.kills.append((base, log))

    def write(self, name: str, data) -> None:
        path = self.dirs.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def session(self, *, beat_ago=1.0, snap_ago=None, closed=False, snap=True, **state) -> None:
        """An open paper session: the heartbeat written ``beat_ago`` seconds ago, and the
        snapshot too unless ``snap_ago`` says otherwise."""
        base = {"session": SESSION, "mode": "shadow", "closed": closed, "paused": {}}
        self.write("state.json", base | {"autopaused": {}, "sessions": {}} | state)
        beat = (self.now - timedelta(seconds=beat_ago)).isoformat()
        self.write("heartbeat.json", {"ts": beat, "session": SESSION, "mode": "shadow", "seq": 3})
        if snap:
            taken = self.now - timedelta(seconds=beat_ago if snap_ago is None else snap_ago)
            self.write("snapshot.json", snapshot(as_of=taken.isoformat()))
        self.reader._probe = None

    def get(self, path: str, client=None, **headers):
        """A GET as the page's own polling sends it when the path is a fragment."""
        client = client or self.local
        fragment = any(path.startswith(f.rsplit("/x", 1)[0]) for f in FRAGMENTS)
        return client.get(path, headers=(HX if fragment else {}) | headers)

    def post(self, path: str, data=None, client=None, **headers):
        client = client or self.local
        origin = LOCAL if client is self.local else TAILNET
        return client.post(path, data=data or {}, headers={"Origin": origin} | headers)

    def view(self) -> dict:
        self.reader._probe = None
        return self.reader.paper()

    def commands_sent(self) -> list[dict]:
        folder = self.dirs.commands
        files = sorted(folder.glob("*.json")) if folder.exists() else []
        return [json.loads(f.read_text()) for f in files]

    def audit(self) -> list[dict]:
        path = self.tmp / "data" / "monitor" / "actions.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def files(self) -> dict[str, bytes]:
        return {
            p.relative_to(self.tmp).as_posix(): p.read_bytes()
            for p in self.tmp.rglob("*")
            if p.is_file()
        }


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def error_of(response) -> str:
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(response.headers["location"]).query).get("error", [""])[0]


# --- route level: the monitor has these routes and no others --------------------------------------


def app_routes(app) -> set[tuple[str, str]]:
    out = set()
    for route in app.routes:
        if getattr(route, "name", "") == "static":
            continue
        for method in getattr(route, "methods", None) or []:
            if method not in ("HEAD", "OPTIONS"):
                out.add((method, route.path))
    return out


def test_both_apps_have_exactly_the_documented_routes(rig):
    for app in (rig.app, rig.tailnet_app):
        assert app_routes(app) == {(m, p) for m, p, _what in ROUTES}
        posts = {p for m, p in app_routes(app) if m != "GET"}
        assert posts == set(POSTS)  # every state-changing route, each tested below
        assert not {m for m, _p in app_routes(app)} - {"GET", "POST"}  # no PUT, PATCH, DELETE


def test_there_is_no_live_route_and_no_route_that_could_raise_risk(rig):
    paths = {p for _m, p in app_routes(rig.app)}
    assert not any(p == "/live" or p.startswith("/live/") for p in paths)
    forbidden = re.compile(
        r"order|buy|sell|limit|size|capital|share|promot|mode|unpause|unhalt|config|risk|submit"
    )
    assert [p for p in paths if forbidden.search(p)] == []
    for path in ("/live", "/live/", "/paper/order", "/paper/unpause", "/ops/limits", "/docs"):
        assert rig.local.get(path).status_code == 404
        assert rig.post(path).status_code in (404, 405)
    for path in ("/openapi.json", "/redoc"):
        assert rig.local.get(path).status_code == 404
    for method in ("put", "patch", "delete"):
        assert (
            getattr(rig.local, method)("/paper/halt", headers={"Origin": LOCAL}).status_code == 405
        )


def test_no_get_changes_anything(rig):
    rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
    before = rig.files()
    for path in ("/paper/kill?option=kill", "/paper/halt", "/paper/resume?strategy=big-buyer"):
        rig.local.get(path)
    assert rig.files() == before and rig.kills == []


def test_the_static_folder_serves_only_its_own_files(rig):
    assert rig.local.get("/static/monitor/monitor.js").status_code == 200
    for path in ("/static/../app.py", "/static/%2e%2e/app.py", "/static/..%2f..%2fcli.py"):
        assert rig.local.get(path).status_code == 404


# --- who can reach it -----------------------------------------------------------------------------

PROXY_SHAPES = [
    {"Host": HOST, "X-Forwarded-For": "100.64.0.9"},
    {"Host": HOST},
    {"Host": "127.0.0.1:8101", "X-Forwarded-For": "100.64.0.9"},
    {"Host": "127.0.0.1:8101"},  # the proxy rewrote Host and added nothing
]


@pytest.mark.parametrize("shape", PROXY_SHAPES)
def test_the_tailnet_port_needs_an_allowed_tailscale_user_whatever_the_proxy_sends(rig, shape):
    """What Host and forwarding headers `tailscale serve` passes on isn't documented, so the
    rule doesn't use them: on this port every request needs the Tailscale user. A Funnel
    request (public internet) has none, in any of these shapes."""
    rig.session()
    funnel = TestClient(rig.tailnet_app, base_url=SERVE, follow_redirects=False)
    for path in [*PAGES, *FRAGMENTS]:
        res = funnel.get(path, headers=shape | HX)
        assert res.status_code == 403 and "PAPER" in res.text, path
        assert funnel.get(path, headers=shape | HX | ME).status_code == 200, path
    for path, form in POSTS.items():
        post = {"Origin": TAILNET} | shape
        assert funnel.post(path, data=form, headers=post).status_code == 403
        assert funnel.post(path, data=form, headers=post | ME).status_code == 303
    stranger = {"Tailscale-User-Login": "someone-else@example.test"}  # in the tailnet, not allowed
    assert funnel.get("/paper", headers=shape | stranger).status_code == 403
    assert (
        funnel.post("/paper/halt", headers={"Origin": TAILNET} | shape | stranger).status_code
        == 403
    )
    assert [a["who"] for a in rig.audit()] == [USER] * len(rig.audit())


def test_the_local_port_refuses_anything_that_came_through_a_proxy(rig):
    rig.session()
    assert rig.local.get("/paper").status_code == 200
    for extra in (
        {"X-Forwarded-For": "1.2.3.4"},
        {"X-Forwarded-Host": HOST},
        {"Forwarded": "for=1.2.3.4"},
        ME,  # a Tailscale user on the local port means serve was pointed at the wrong port
        {"Host": HOST},
        {"Host": "127.0.0.1:8101"},
    ):
        assert rig.local.get("/paper", headers=extra).status_code == 403, extra
        assert rig.post("/paper/halt", **extra).status_code == 403, extra
    assert rig.commands_sent() == []


def test_a_post_must_come_from_that_ports_own_pages(rig):
    rig.session()
    form = {}
    local_bad = [None, "null", TAILNET, "https://evil.example.test", "http://127.0.0.1:9999"]
    local_bad += ["http://127.0.0.1:8101", "http://sub.localhost:8100"]
    for origin in local_bad:
        headers = {} if origin is None else {"Origin": origin}
        assert rig.local.post("/paper/halt", data=form, headers=headers).status_code == 403, origin
    tailnet_bad = [None, "null", LOCAL, "http://localhost:8100", f"http://{HOST}", SERVE]
    tailnet_bad += [f"https://{HOST}.evil.test", f"https://evil.{HOST}"]
    for origin in tailnet_bad:
        headers = {} if origin is None else {"Origin": origin}
        assert rig.phone.post("/paper/halt", data=form, headers=headers).status_code == 403, origin
    assert rig.commands_sent() == []
    # A browser that leaves Origin out but sends a Referer from the monitor's own page is fine.
    ok = rig.local.post("/paper/halt", data=form, headers={"Referer": f"{LOCAL}/paper"})
    assert ok.status_code == 303 and len(rig.commands_sent()) == 1


@pytest.mark.parametrize(
    "host", ["evil.example.test", "127.0.0.1:9999", "localhost", HOST + ".evil"]
)
def test_other_host_headers_are_refused_on_both_ports(rig, host):
    assert rig.local.get("/paper", headers={"Host": host}).status_code == 403
    assert rig.phone.get("/paper", headers={"Host": host}).status_code == 403


def test_every_response_carries_the_safety_headers_refusals_included(rig):
    for res in (rig.local.get("/paper"), rig.local.get("/paper", headers={"Host": "evil.test"})):
        assert "script-src 'self'" in res.headers["content-security-policy"]
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["x-frame-options"] == "DENY"


def test_the_monitor_only_listens_on_loopback(tmp_path, monkeypatch):
    import uvicorn

    configs = []
    monkeypatch.setattr(uvicorn, "Config", lambda app, **kw: configs.append(kw) or kw)

    class Server:
        def __init__(self, config):
            pass

        async def serve(self):
            return None

    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings(tmp_path))
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(cli_app, ["monitor"])
    assert res.exit_code == 0, res.output
    assert [(c["host"], c["port"]) for c in configs] == [("127.0.0.1", 8100), ("127.0.0.1", 8101)]
    assert MONITOR_BIND == "127.0.0.1" and "tailscale serve --bg 8101" in res.output


def test_settings_only_take_a_tailnet_name_and_need_the_users_and_the_threshold(
    tmp_path, monkeypatch
):
    for bad in ("monitor.example.com", "0.0.0.0", "laptop", "evil.ts.net.example.com"):
        with pytest.raises(ValueError):
            settings(tmp_path, hostname=bad)
    with pytest.raises(ValueError):
        settings(tmp_path, serve_port=8100)  # the two ports must differ
    local_only = settings(tmp_path, hostname=None, allowed_users=[])
    assert local_only.monitor.missing() == []
    assert Rig(tmp_path / "local", hostname=None, allowed_users=[]).tailnet_app is None
    for unset, name in (
        ({"heartbeat_stale_seconds": None}, "monitor.heartbeat_stale_seconds"),
        ({"allowed_users": []}, "monitor.allowed_users"),  # the tailnet alone is not the key
    ):
        monkeypatch.setattr(
            "paper2prod.cli._settings_or_exit", lambda u=unset: settings(tmp_path, **u)
        )
        res = CliRunner().invoke(cli_app, ["monitor"])
        assert res.exit_code == 1 and name in res.output


# --- actions: what each one does, and that it is logged -------------------------------------------


def test_halt_and_pause_drop_commands_in_the_nodes_inbox(rig):
    rig.session()
    assert rig.post("/paper/halt", client=rig.phone).status_code == 303
    assert rig.post("/paper/pause", {"strategy": "big-buyer"}, client=rig.phone).status_code == 303
    sent = rig.commands_sent()
    assert sorted((c["action"], c["strategy"], c["user"]) for c in sent) == [
        ("halt_entries", None, USER),
        ("pause", "big-buyer", USER),
    ]
    assert sorted((a["who"], a["action"]) for a in rig.audit()) == [
        (USER, "halt_entries"),
        (USER, "pause"),
    ]
    assert all(commands.validate(c) is None for c in sent)
    assert rig.post("/paper/halt").status_code == 303 and rig.audit()[-1]["who"] == "localhost"


@pytest.mark.parametrize(
    "option, expected",
    [("cancel", ["halt_entries", "cancel_all"]), ("flatten", ["flatten_all"]), ("kill", [])],
)
def test_the_kill_sheets_three_options(rig, option, expected):
    rig.session()
    res = rig.post("/paper/kill", {"option": option})
    assert res.status_code == 303 and res.headers["location"].startswith("/paper/kill?")
    assert sorted(c["action"] for c in rig.commands_sent()) == sorted(expected)
    assert len(rig.kills) == (1 if option == "kill" else 0)
    if option == "kill":
        base, log = rig.kills[0]
        assert base == rig.tmp.resolve() and log.name == "kill.log"
        assert rig.audit()[-1] == {"at": NOW.isoformat(), "who": "localhost", "action": "kill"}
    if option == "cancel":  # read by the node in the order they were sent
        assert [c["action"] for c in rig.commands_sent()] == expected


def test_the_real_kill_start_runs_the_kill_command_detached_and_nothing_else(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    actions_module._start_kill(tmp_path, tmp_path / "monitor" / "kill.log")
    ((args, kw),) = started
    assert args == [sys.executable, "-m", "paper2prod.cli", "kill", "--yes"]  # no --all, no shell
    assert kw["start_new_session"] is True and kw["cwd"] == tmp_path and "shell" not in kw


def test_a_second_tap_does_not_start_a_second_kill_and_says_so(rig):
    rig.session()
    assert error_of(rig.post("/paper/kill", {"option": "kill"})) == ""
    again = rig.post("/paper/kill", {"option": "kill"}, client=rig.phone)  # from the other port too
    assert "already started" in error_of(again) and len(rig.kills) == 1
    rig.now += timedelta(seconds=actions_module.KILL_GUARD_SECONDS + 1)
    assert error_of(rig.post("/paper/kill", {"option": "kill"})) == "" and len(rig.kills) == 2


@pytest.mark.parametrize("failure", [OSError("no such file"), ValueError("boom")])
def test_a_kill_that_cannot_start_says_so_and_can_be_tried_again(rig, failure):
    rig.session()
    rig.kill_fails = failure
    res = rig.post("/paper/kill", {"option": "kill"})
    assert res.status_code == 303 and "could not be started" in error_of(res)
    assert "IBKR Mobile" in error_of(res)
    rig.kill_fails = None  # nothing was armed by the failure: the next press starts it
    assert error_of(rig.post("/paper/kill", {"option": "kill"})) == "" and len(rig.kills) == 1


def test_the_kill_works_when_the_node_is_dead_and_node_actions_say_they_cannot(rig):
    rig.session(beat_ago=3600)
    for path, form in (
        ("/paper/halt", {}),
        ("/paper/pause", {"strategy": "big-buyer"}),
        ("/paper/kill", {"option": "cancel"}),
        ("/paper/kill", {"option": "flatten"}),
    ):
        why = error_of(rig.post(path, form))
        assert "isn't answering" in why and "out-of-band kill" in why
    assert rig.commands_sent() == []  # nothing left for a node that comes back hours later
    assert error_of(rig.post("/paper/kill", {"option": "kill"})) == "" and len(rig.kills) == 1


@pytest.mark.parametrize("option", ["", "all", "buy", "resume", "live", "kill --all"])
def test_an_unknown_kill_option_does_nothing(rig, option):
    rig.session()
    res = rig.post("/paper/kill", {"option": option})
    assert res.status_code == 303 and error_of(res)
    assert rig.commands_sent() == [] and rig.kills == []


def test_resume_needs_an_auto_pause_the_typed_id_and_a_note(rig):
    rig.session(paused={"other": {"at": NOW.isoformat()}})
    form = {"strategy": "big-buyer", "confirm": "big-buyer", "note": "reviewed the fills"}
    assert error_of(rig.post("/paper/resume", form))  # not auto-paused
    assert error_of(rig.post("/paper/resume", form | {"strategy": "other", "confirm": "other"}))
    rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
    for bad in ({"confirm": "big"}, {"confirm": ""}, {"note": "  "}, {"strategy": ""}):
        assert error_of(rig.post("/paper/resume", form | bad)), bad
    assert error_of(rig.post("/paper/resume", form | {"note": "x" * 501}))
    assert rig.commands_sent() == []
    assert error_of(rig.post("/paper/resume", form)) == ""
    (cmd,) = rig.commands_sent()
    assert (cmd["action"], cmd["strategy"], cmd["confirm"]) == (
        "resume_autopaused",
        "big-buyer",
        "big-buyer",
    )
    assert cmd["note"] == "reviewed the fills"


def test_clearing_a_mismatch_needs_the_one_shown_and_a_note(rig):
    rig.session()
    form = {"session": SESSION, "note": "gateway was restarting"}
    assert error_of(rig.post("/ops/reconcile/clear", form))  # nothing is waiting
    older = reconcile.could_not_run(NOW.date() - timedelta(days=5), "shadow", NOW, "gateway down")
    today = reconcile.could_not_run(NOW.date(), "shadow", NOW, "gateway down")
    reconcile.save(rig.dirs, older)
    reconcile.save(rig.dirs, today)
    assert error_of(rig.post("/ops/reconcile/clear", form | {"note": " "}))
    # The page showed today's, but an older one is the one actually waiting: not cleared blind.
    assert "Reload Ops" in error_of(rig.post("/ops/reconcile/clear", form))
    assert reconcile.blocking(rig.dirs).session == older.session
    html = rig.local.get("/ops").text
    assert f'name="session" value="{older.session}"' in html
    ok = rig.post("/ops/reconcile/clear", form | {"session": older.session}, client=rig.phone)
    assert error_of(ok) == "" and reconcile.blocking(rig.dirs).session == SESSION
    cleared = reconcile._load(json.loads(rig.dirs.recon(older_date(older)).read_text())).cleared
    assert "gateway was restarting" in cleared["note"] and USER in cleared["note"]
    assert rig.audit()[-1]["action"] == "clear reconciliation mismatch"


def older_date(rec):
    return datetime.fromisoformat(rec.session).date()


def test_acknowledging_alerts_leaves_a_note_for_the_alerter(rig):
    rig.session()
    rig.post("/ops/alerts/ack")
    (note,) = (rig.dirs.root / "alerts" / "acks").glob("*.txt")
    assert note.read_text() == "all"


def test_a_command_shows_as_waiting_until_the_node_answers(rig):
    rig.session()
    location = rig.post("/paper/halt").headers["location"]
    cid = re.search(r"cmd=([^&]+)", location).group(1)
    assert 'data-state="waiting"' in rig.get(f"/paper/command/{cid}").text
    commands.write_ack(rig.dirs, cid, commands.Outcome(True, "new entries are off"), NOW)
    done = rig.get(f"/paper/command/{cid}").text
    assert 'data-state="ack"' in done and "new entries are off" in done and "hx-get" not in done
    assert 'data-state="unknown"' in rig.get("/paper/command/nope").text
    (rig.dirs.acks / f"{cid}.json").write_text("[1, 2")  # a damaged answer never breaks the page
    assert 'data-state="unknown"' in rig.get(f"/paper/command/{cid}").text
    assert rig.local.get(f"/paper?cmd={cid}").status_code == 200


def test_a_flood_of_presses_cannot_fill_the_nodes_inbox(rig):
    rig.session()
    for _ in range(60):
        rig.post("/paper/halt")
    assert len(rig.commands_sent()) == actions_module.MAX_UNANSWERED
    assert "hasn't answered" in error_of(rig.post("/paper/halt"))
    # Nor can one oversized field: a strategy is an ID, a note is short.
    assert error_of(rig.post("/paper/pause", {"strategy": "x" * 900_000}))
    assert error_of(rig.post("/paper/pause", {"strategy": "../../etc/passwd"}))
    assert max(len(json.dumps(c)) for c in rig.commands_sent()) < 400
    # The kill is never held back by any of this.
    assert error_of(rig.post("/paper/kill", {"option": "kill"})) == "" and len(rig.kills) == 1


def test_a_command_that_cannot_be_written_says_so_instead_of_an_error_page(rig):
    rig.session()
    rig.dirs.root.mkdir(parents=True, exist_ok=True)
    rig.dirs.commands.write_text("a file where the inbox should be")
    for path, form in (("/paper/halt", {}), ("/paper/kill", {"option": "cancel"})):
        res = rig.post(path, form)
        assert res.status_code == 303 and "out-of-band kill" in error_of(res)


# --- function level: nothing the monitor can send raises risk -------------------------------------


def test_whatever_is_posted_only_whitelisted_commands_are_ever_created(rig, monkeypatch):
    """Every POST route, with hostile values in the fields it really reads and extra fields
    besides: the only commands that come out are the node's five, each well-formed, and the
    one that lifts a block only ever for the auto-paused strategy with its ID typed."""
    rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
    monkeypatch.setattr(actions_module, "MAX_UNANSWERED", 10**6)
    made = []
    real = commands.new_command
    monkeypatch.setattr(
        commands, "new_command", lambda action, **kw: made.append(action) or real(action, **kw)
    )
    rng = random.Random(12)
    hostile = ["buy", "submit_order", "resume", "unpause", "set_limit", "orders", "live", "1e9"]
    hostile += ["big-buyer", "other", "", "../../etc", "<script>", "kill --all", "all", "flatten"]
    hostile += ["kill", "cancel", SESSION]
    fields = ["strategy", "confirm", "note", "option", "session", "action", "shares", "mode"]
    for _ in range(400):
        path = rng.choice(sorted(POSTS))
        form = dict(POSTS[path])
        for _ in range(rng.randint(0, 5)):
            form[rng.choice(fields)] = rng.choice(hostile)
        assert rig.post(path, form).status_code == 303
        rig.now += timedelta(seconds=40)  # past the kill guard, so kills are exercised too
        rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
    assert set(made) <= set(commands.ACTIONS) and len(set(made)) >= 4
    sent = rig.commands_sent()
    for cmd in sent:
        assert commands.validate(cmd) is None
        assert set(cmd) == {"id", "ts", "user", "action", "strategy", "note", "confirm"}
    resumed = [c for c in sent if c["action"] == "resume_autopaused"]
    assert resumed and all(
        c["strategy"] == c["confirm"] == "big-buyer" and c["note"] for c in resumed
    )
    assert all(base == rig.tmp.resolve() for base, _log in rig.kills) and rig.kills


def test_the_monitor_never_writes_the_nodes_files_or_config(rig):
    """GETs change nothing at all. POSTs only add commands, the audit log, ack notes and, for a
    clear, the note on that reconciliation's own file."""
    rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
    reconcile.save(rig.dirs, reconcile.could_not_run(NOW.date(), "shadow", NOW, "gateway down"))
    (rig.tmp / "config").mkdir()
    (rig.tmp / "config" / "risk.yaml").write_text("account: {sizing_capital: null}\n")
    before = rig.files()
    for path in [*PAGES, *FRAGMENTS, "/"]:
        rig.get(path, client=rig.phone)
        rig.get(path)
    assert rig.files() == before
    for path, form in POSTS.items():
        assert error_of(rig.post(path, form)) == "", path
    after = rig.files()
    changed = {k for k in after if after[k] != before.get(k)}
    allowed = ("data/node/paper/commands/", "data/monitor/", "data/node/paper/alerts/acks/")
    recon = f"data/node/paper/recon/{SESSION}.json"
    assert recon in changed and all(k.startswith(allowed) or k == recon for k in changed), changed
    assert set(before) <= set(after)  # and nothing was deleted
    untouched = ("state.json", "snapshot.json", "heartbeat.json")
    assert all(after[f"data/node/paper/{n}"] == before[f"data/node/paper/{n}"] for n in untouched)


def test_the_monitors_code_has_no_way_to_trade_or_loosen_anything():
    """A read of the source: none of the functions that place orders, approve them, change the
    node's state or promote a strategy is so much as named in the monitor package."""
    forbidden = [
        "place_market",
        "place_limit",
        "ib_session",
        "submit_order",
        "approve(",
        "save_state",
        "save_ledger",
        "write_marker",
        "promote(",
        "promotion",
        "RiskLayer",
        "OrderGate",
        "unpause",
        "manual_halt",
        "load_settings",
        "shell=True",
    ]
    source = "".join(p.read_text() for p in (SRC / "monitor").glob("*.py"))
    assert [name for name in forbidden if name in source] == []
    # Every node command the package can name is one the node accepts.
    named = set(re.findall(r'_command\(\s*who,\s*"([a-z_]+)"', source))
    assert named == set(commands.ACTIONS)


def test_the_pages_have_no_input_that_could_carry_a_size_a_price_or_a_limit():
    templates = SRC / "web" / "templates" / "monitor"
    names: set[str] = set()
    actions_used: set[str] = set()
    for path in templates.glob("*.html"):
        text = path.read_text()
        names |= set(re.findall(r'<(?:input|textarea|select)[^>]*\bname="([^"]+)"', text))
        actions_used |= set(re.findall(r'<form[^>]*\baction="([^"]+)"', text))
        assert "<script>" not in text and not re.search(r"\son[a-z]+=", text), path.name
        assert "env-live" not in text and "http://" not in text and "https://" not in text
        assert "|safe" not in text and "autoescape" not in text, path.name
    assert names == {"strategy", "confirm", "note", "option", "session"}
    assert actions_used == set(POSTS)


def test_text_from_files_and_the_query_string_is_always_escaped(rig):
    """A strategy ID, an event, a kill report or a notice could carry markup. None is rendered."""
    evil = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    snap = snapshot()
    snap["strategies"] = {evil: snap["strategies"]["big-buyer"] | {"symbol": evil}}
    snap["halted"] = evil
    snap["positions"][0] |= {"symbol": evil, "strategy": evil}
    rig.session()
    rig.write("snapshot.json", snap)
    events = rig.dirs.events(NOW.date())
    events.parent.mkdir(parents=True)
    events.write_text(
        json.dumps(
            {"seq": 1, "prev": None, "ts": NOW.isoformat(), "kind": "alert", "strategy": evil}
            | {"payload": {"level": "critical", "what": evil, "why": evil}}
        )
        + "\n"
    )
    rig.write(
        "kills/20240521-143000.json",
        {"at": NOW.isoformat(), "ok": False, "scope": evil}
        | {
            "steps": [{"step": evil, "ok": False, "detail": evil}],
            "left": [{"symbol": evil, "why": evil}],
        },
    )
    from urllib.parse import quote

    for path in (f"/paper?did={quote(evil)}&error={quote(evil)}", "/paper/kill", "/ops"):
        html = rig.local.get(path).text
        assert "<img src=x" not in html and "<script>alert" not in html, path
        assert "&lt;img src=x" in html or path == "/ops", path  # shown, as text
    for path in FRAGMENTS[:2]:
        assert "<img src=x" not in rig.get(path).text


def test_the_monitor_loads_nothing_that_trades(tmp_path):
    code = (
        "import sys\n"
        "from paper2prod.monitor import app, data, actions\n"
        "bad = [m for m in sys.modules if m.startswith(('nautilus_trader', 'ibapi',"
        " 'paper2prod.backtest', 'paper2prod.promotion', 'paper2prod.strategy', 'paper2prod.risk',"
        " 'paper2prod.node.gate', 'paper2prod.node.core', 'paper2prod.node.session'))]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout


# --- PAPER, never LIVE ----------------------------------------------------------------------------


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize("state", ["none", "live", "stale", "closed"])
def test_every_page_carries_the_paper_band_and_never_a_live_one(rig, path, state):
    if state != "none":
        rig.session(beat_ago=300 if state == "stale" else 1, closed=state == "closed")
    for client in (rig.phone, rig.local):
        html = client.get(path).text
        band = re.search(r'<div class="env-band env-paper"[^>]*>(.*?)</div>', html, re.S)
        assert band and "PAPER" in band.group(1) and ":4002" in band.group(1)
        assert "DU•••4567" in band.group(1) and ACCOUNT not in html  # masked, never in full
        assert "env-live" not in html and not re.search(r'href="/live', html)
        assert re.search(r"Live\s*·\s*off", html)  # named, but as plain text


@pytest.mark.parametrize("path", FRAGMENTS)
def test_a_fragment_opened_directly_goes_to_its_page_which_has_the_band(rig, path):
    rig.session()
    res = rig.local.get(path)  # typed into the address bar: no band, so it isn't shown
    assert res.status_code == 307 and res.headers["location"] in ("/paper", "/paper/kill")


def test_a_page_that_cannot_be_built_still_shows_paper_and_the_way_to_the_kill(rig, monkeypatch):
    rig.session()
    crash = TestClient(rig.app, base_url=LOCAL, raise_server_exceptions=False)

    def broken():
        raise RuntimeError("template data went wrong")

    monkeypatch.setattr(rig.reader, "ops", broken)
    res = crash.get("/ops")
    assert res.status_code == 500 and 'class="env-band env-paper"' in res.text
    assert 'action="/paper/kill"' in res.text and 'value="kill"' in res.text
    assert "script-src 'self'" in res.headers["content-security-policy"]


def test_a_shadow_session_says_nothing_is_sent_to_ibkr(rig):
    rig.session()
    assert "SHADOW: nothing is sent to IBKR" in rig.local.get("/paper").text


# --- stale numbers never look live ----------------------------------------------------------------


def live_root(html: str) -> str:
    return re.search(r'<div class="live-root[^>]*>', html).group(0)


def test_a_fresh_heartbeat_is_live_and_an_old_one_is_stale(rig):
    rig.session(beat_ago=STALE)  # exactly the threshold: still live
    html = rig.get("/paper/live").text
    assert 'data-status="live"' in live_root(html) and "is-stale" not in live_root(html)
    assert f'data-stale-after="{STALE}"' in live_root(html)
    assert "Numbers as of" in html  # when they were taken is on screen even when live
    rig.session(beat_ago=STALE + 1)
    html = rig.get("/paper/live").text
    assert 'data-status="stale"' in live_root(html) and "is-stale" in live_root(html)
    assert "11s" in html and "as of" in html.lower()
    assert rig.view()["kill"]["node"]["reachable"] is False


def test_figures_that_stopped_updating_are_stale_even_while_the_node_beats(rig):
    """The node is alive but its snapshot is old (its read-out is failing): the numbers on
    screen are old, so they are dimmed, and a halt recorded in its state is still shown."""
    halt = {"session": SESSION, "reason": "node error in snapshot", "by": "node"}
    rig.session(beat_ago=1, snap_ago=1200, halt=halt)
    view = rig.view()
    assert view["status"] == "stale" and "stopped updating" in view["stale"]["why"]
    assert view["halted"] == "node error in snapshot"
    html = rig.get("/paper/live").text
    assert "is-stale" in live_root(html) and "stopped updating" in html
    assert view["kill"]["node"]["reachable"] is False


@pytest.mark.parametrize("phase", ["starting", "closing"])
def test_a_node_starting_or_stopping_gets_a_few_minutes_not_for_ever(rig, phase):
    def beat(ago_seconds):
        rig.session(beat_ago=ago_seconds, snap=False)
        data = json.loads((rig.dirs.root / "heartbeat.json").read_text()) | {"phase": phase}
        rig.write("heartbeat.json", data)
        return rig.view()

    view = beat(60)
    assert view["status"] == "live"
    assert ("starting up" if phase == "starting" else "shutting down") in view["health"][
        "heartbeat"
    ]["label"]
    dead = beat(3 * 3600)  # it died while starting: as dead as any other
    assert dead["status"] == "stale" and dead["kill"]["node"]["reachable"] is False


@pytest.mark.parametrize(
    "ts", ["soon", "2024-05-21T14:30:00", 5, None, ["x"], "9999-12-31T23:59:59+00:00"]
)
def test_a_heartbeat_that_cannot_be_read_or_is_ahead_of_the_clock_is_stale(rig, ts):
    rig.session()
    rig.write("heartbeat.json", {"ts": ts, "session": SESSION})
    assert rig.view()["status"] == "stale"
    for path in PAGES:
        assert rig.local.get(path).status_code == 200


@pytest.mark.parametrize("missing", ["heartbeat.json", "snapshot.json"])
def test_missing_or_unreadable_files_never_show_as_zeros(rig, missing):
    rig.session()
    (rig.dirs.root / missing).unlink()
    view = rig.view()
    if missing == "heartbeat.json":
        assert view["status"] == "stale"
    else:
        assert view["has_data"] is False and view["tiles"] == [] and view["positions"] == []
        html = rig.get("/paper/live").text
        assert "No data" in html and "US$0.00" not in html
    (rig.dirs.root / "state.json").write_text("{corrupt")
    assert rig.local.get("/paper").status_code == 200


def test_files_holding_the_wrong_kind_of_thing_never_break_a_page(rig):
    """Every field of every file the monitor reads, replaced by values of the wrong type."""
    rng = random.Random(7)
    wrong = [None, 5, "x", [], {}, [1, 2], {"a": 1}, True, "2024-13-45T99:99:99", -1.5]
    crash = TestClient(rig.app, base_url=LOCAL, raise_server_exceptions=False)
    for _ in range(120):
        rig.session(autopaused={"big-buyer": {"at": NOW.isoformat()}})
        name = rng.choice(["snapshot.json", "state.json", "heartbeat.json", "kills/1.json"])
        base = {
            "snapshot.json": snapshot(),
            "state.json": {"session": SESSION, "closed": False, "paused": {}, "autopaused": {}}
            | {"sessions": {SESSION: {"mode": "shadow"}}, "halt": None},
            "heartbeat.json": {"ts": NOW.isoformat(), "session": SESSION, "phase": "running"},
            "kills/1.json": {
                "at": NOW.isoformat(),
                "ok": True,
                "steps": [],
                "closed": [],
                "left": [],
            },
        }[name]
        key = rng.choice(sorted(base))
        base[key] = rng.choice(wrong)
        rig.write(name, base if rng.random() < 0.9 else rng.choice(wrong))
        for path in PAGES:
            res = crash.get(path)
            assert res.status_code == 200, (
                name,
                key,
                base.get(key) if isinstance(base, dict) else base,
                path,
            )
        assert crash.get("/paper/live", headers=HX).status_code == 200


def test_a_damaged_event_log_marks_the_feed_untrusted_and_nothing_breaks(rig):
    rig.session()
    events = rig.dirs.events(NOW.date())
    events.parent.mkdir(parents=True)
    for junk in (b"\xff\xfe not text\n", ("[" * 50_000 + "\n").encode(), b'{"seq": 1}\n[1,2]\n'):
        events.write_bytes(junk)
        assert rig.local.get("/paper").status_code == 200
        assert rig.local.get("/ops").status_code == 200
    events.write_text('{"seq": 2, "prev": "sha256:wrong", "kind": "node", "payload": {}}\n')
    assert rig.reader.ops()["chain"]["ok"] is False


def test_yesterdays_snapshot_is_never_shown_as_todays(rig):
    rig.session()
    rig.write("snapshot.json", snapshot(session="2024-05-20", day_result="999.00"))
    view = rig.view()
    assert view["has_data"] is False and "999" not in rig.get("/paper/live").text


def test_after_the_close_it_shows_the_last_session_not_live_numbers(rig):
    done = {"mode": "shadow", "data": "real-time", "clean": True, "reconciled": True}
    done["strategies"] = {"big-buyer": {"result": "4.12", "fills": 2, "flat": True}}
    rig.session(closed=True, sessions={SESSION: done})
    view = rig.view()
    assert view["status"] == "closed" and not view["live"] and view["unclosed"] is None
    assert view["last_session"]["strategies"][0]["result"] == "+US$4.12"
    assert "is-stale" in live_root(rig.get("/paper/live").text)


def test_the_day_after_a_session_that_never_closed_says_so_loudly(rig):
    """The node died yesterday without closing: not a calm "closed", and yesterday's figures
    carry yesterday's date."""
    rig.session()
    rig.now = NOW + timedelta(days=1)
    view = rig.view()
    assert view["status"] == "closed" and view["unclosed"] == SESSION
    assert view["as_of"].startswith("May 21 ") and view["tiles"][0]["label"].startswith(
        f"Result on {SESSION}"
    )
    html = rig.get("/paper/live").text
    assert "never closed" in html and "Check positions and orders in IBKR" in html
    assert "never closed" in rig.local.get("/ops").text


def test_with_nothing_run_yet_it_says_so(rig):
    view = rig.view()
    assert view["status"] == "none" and view["tiles"] == []
    assert rig.local.get("/paper").status_code == 200 and rig.local.get("/ops").status_code == 200


def test_without_javascript_the_page_says_it_does_not_refresh(rig):
    assert "<noscript>" in rig.local.get("/paper").text


# --- the kill sheet -------------------------------------------------------------------------------


def radio(html: str, value: str) -> str:
    return re.search(rf'<input[^>]*name="option"[^>]*value="{value}"[^>]*>', html).group(0)


def test_the_kill_sheet_shows_which_path_can_be_reached(rig):
    rig.session()
    html = rig.local.get("/paper/kill").text
    assert "checked" in radio(html, "flatten") and "disabled" not in radio(html, "flatten")
    assert "second-user" in html and 'class="hold-button"' in html
    form = re.search(r'<form[^>]*action="/paper/kill".*?</form>', html, re.S).group(0)
    assert "hx-" not in form  # nothing swaps the kill form out from under a held button
    rig.session(beat_ago=300)  # the node has gone silent: only the kill script is left
    html = rig.local.get("/paper/kill").text
    assert "disabled" in radio(html, "cancel") and "disabled" in radio(html, "flatten")
    assert "checked" in radio(html, "kill") and "disabled" not in radio(html, "kill")
    rig.port_up = False  # and now the gateway too
    rig.reader._probe = None
    html = rig.local.get("/paper/kill").text
    # The kill script is never locked out by a failed probe: it can always be tried.
    assert "disabled" not in radio(html, "kill") and "checked" in radio(html, "kill")
    assert "probably fail" in html and "IBKR Mobile" in html


def kill_report(at, ok=True):
    return {
        "at": at.isoformat(),
        "ok": ok,
        "scope": "node symbols",
        "steps": [{"step": "global cancel", "ok": True, "detail": "sent: every open order"}],
        "closed": [
            {"symbol": "SPY", "action": "SELL", "shares": 7, "filled": "7"}
            | {"price": "258.70", "problem": ""}
        ],
        "left": [] if ok else [{"symbol": "QQQ", "shares": "3", "why": "an order is still open"}],
        "still_open": [],
    }


def test_a_kill_shows_as_waiting_then_its_own_report(rig):
    rig.session()
    rig.write("kills/20240419-071500.json", kill_report(NOW - timedelta(days=32)))  # an old one
    before = rig.get("/paper/kill/status").text
    assert "An earlier kill" in before and "not the result of anything you just pressed" in before
    rig.post("/paper/kill", {"option": "kill"})
    rig.now += timedelta(seconds=5)
    waiting = rig.get("/paper/kill/status").text
    assert "Waiting for its report" in waiting and "An earlier kill" in waiting
    rig.write("kills/20240521-143005.json", kill_report(rig.now, ok=False))
    rig.now += timedelta(seconds=3)
    done = rig.get("/paper/kill/status").text
    assert "This kill" in done and "INCOMPLETE" in done and "an order is still open" in done
    assert "Waiting for its report" not in done
    page = rig.local.get("/paper/kill").text
    assert 'hx-get="/paper/kill/status"' in page and "This kill" in page  # it updates by itself


def test_a_kill_that_leaves_no_report_is_called_out_beside_the_old_one(rig):
    """The kill script started but died (gateway down, broken settings): never a quiet "sent"
    sitting above last month's "Kill complete"."""
    rig.session()
    rig.write("kills/20240419-071500.json", kill_report(NOW - timedelta(days=32)))
    rig.post("/paper/kill", {"option": "kill"})
    log = rig.tmp / "data" / "monitor" / "kill.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("PAPER  ERROR  nothing answers on 127.0.0.1:4002\n")
    rig.now += timedelta(seconds=61)
    html = rig.get("/paper/kill/status").text
    assert "left no report" in html and "Assume it did not finish" in html
    assert "nothing answers on 127.0.0.1:4002" in html  # what the kill script itself said
    assert "An earlier kill" in html and "This kill" not in html


def test_a_kill_that_cannot_connect_still_leaves_a_report(tmp_path):
    from paper2prod import gateway as gw

    s = settings(tmp_path)

    def nothing_answers(client_id):
        raise gw.GatewayError("nothing answers on 127.0.0.1:4002")

    with pytest.raises(gw.GatewayError):
        kill.kill(s, tmp_path, open_session=nothing_answers, now=lambda: NOW)
    rig = Rig(tmp_path)
    last = rig.reader.last_kill()
    assert last["ok"] is False and last["steps"][0]["step"] == "connect"


# --- ops, and a real session's files --------------------------------------------------------------


def test_ops_shows_limits_read_only_and_checks(rig):
    rig.session()
    html = rig.local.get("/ops").text
    assert "US$10,000.00" in html and "max 10 per minute" in html  # from risk.yaml, read-only
    assert "No checks have run yet" in html and str(rig.dirs.root) in html


def test_the_log_check_does_not_cry_wolf_while_the_session_is_still_running(rig, tmp_path, catalog):  # noqa: F811
    s = h.start(
        tmp_path / "real", catalog, [h.runnable("big-buyer")], h.risk_config({"big-buyer": "0.2"})
    )
    h.run(s)
    real = Rig(tmp_path / "real")
    real.now = s.core.now()
    assert real.reader.ops()["chain"]["ok"] is True  # open session: the log is still growing
    s.core.close()
    s.core.record("reconcile", {"ok": True})  # written after the close, before the final mark
    assert real.reader.ops()["chain"]["ok"] is True
    s.core.mark_reconciled(True)
    assert real.reader.ops()["chain"]["ok"] is True
    path = real.dirs.events(s.core.session)
    path.write_text("\n".join(path.read_text().splitlines()[:-2]) + "\n")  # the end cut off
    assert real.reader.ops()["chain"]["ok"] is False


def test_the_pages_render_from_a_real_sessions_files(tmp_path, catalog):  # noqa: F811
    """Files written by the node itself, not by this test."""
    s = h.run(
        h.start(tmp_path, catalog, [h.runnable("big-buyer")], h.risk_config({"big-buyer": "0.2"}))
    )
    rig = Rig(tmp_path)
    rig.now = s.core.now()
    view = rig.view()
    assert view["has_data"] and [x["id"] for x in view["strategies"]] == ["big-buyer"]
    kinds = {e["kind"] for e in view["events"]}
    assert {"FILL", "SHRUNK"} <= kinds and "SIGNAL" not in kinds
    for path in PAGES:
        assert rig.local.get(path).status_code == 200
    assert ACCOUNT not in json.dumps(json.loads(rig.dirs.snapshot.read_text()))
    assert h.ACCOUNT not in rig.dirs.snapshot.read_text()  # the node's account never in it


# --- formatting -----------------------------------------------------------------------------------


def test_money_and_percentages_are_signed_with_a_real_minus_and_never_guessed():
    minus = chr(0x2212)
    assert usd("4.12", signed=True) == "+US$4.12" and usd("-4.12", signed=True) == f"{minus}US$4.12"
    assert usd("1234.5") == "US$1,234.50" and usd("0", signed=True) == "US$0.00"
    assert usd(None) == "—" and usd("not a number") == "—" and pct(None) == "—"
    assert pct("-0.0125") in (f"{minus}1.2%", f"{minus}1.3%")
    assert pct("0.2") == "20.0%" and pct("0.05", signed=True) == "+5.0%"

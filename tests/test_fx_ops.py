"""The forex node in the alerter and on the monitor: both read its own folder, beside the stock
node's, and nothing either does for forex can raise risk."""

import json
from datetime import timedelta

from paper2prod.alerts import rules
from paper2prod.alerts.runner import Alerter
from paper2prod.node import commands
from paper2prod.node.state import NodeDirs

from . import test_alerts_runner as ar
from . import test_monitor as mon

# --- alerts ---------------------------------------------------------------------------------------


class FxRig(ar.Rig):
    """The alerter's rig with a forex node's folder beside the stock node's."""

    def __init__(self, root):
        self.fx = root.parent / "paper-fx"
        self.fx.mkdir(parents=True, exist_ok=True)
        self._fx_seq = 0
        super().__init__(root)

    def alerter(self) -> Alerter:
        self.a = Alerter(
            self.root,
            self.settings,
            self.ntfy,
            now=self.clock,
            port_open=self.port,
            fx_root=self.fx,
        )
        return self.a

    def fx_log(self, kind, payload=None, *, session=ar.SESSION, **over) -> str:
        self._fx_seq += 1
        record = {
            "seq": self._fx_seq,
            "ts": self.clock.t.isoformat(),
            "session": session,
            "mode": "shadow",
            "data": "real-time",
            "kind": kind,
            "strategy": "fx-one",
            "payload": payload or {},
        } | over
        path = self.fx / "events" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return f"fx-{session}-{self._fx_seq}"

    def fx_session(self, *, beat_ago=0.0, closed=False, close_in=3600.0) -> None:
        now = self.clock.t
        (self.fx / "state.json").write_text(json.dumps({"session": ar.SESSION, "closed": closed}))
        beat = {"ts": (now - timedelta(seconds=beat_ago)).isoformat(), "session": ar.SESSION}
        (self.fx / "heartbeat.json").write_text(json.dumps(beat))
        snap = {"session": ar.SESSION, "close": (now + timedelta(seconds=close_in)).isoformat()}
        (self.fx / "snapshot.json").write_text(json.dumps(snap))


def titles(rig) -> list[str]:
    return [m.title for m in rig.ntfy.sent]


def test_forex_events_are_alerted_and_every_one_says_forex(tmp_path):
    rig = FxRig(tmp_path / "node" / "paper")
    rig.fx_log("alert", {"level": "critical", "what": "old news"})
    rig.step()  # the first pass never replays history, the forex node's included
    assert rig.ntfy.sent == []
    rig.fx_log(
        "alert", {"level": "critical", "what": "the order gate dropped an order", "why": "x"}
    )
    block = {"action": "block", "side": "sell", "requested": 50_000, "symbol": "EUR/USD"}
    rig.fx_log("risk", block | {"rule": "leverage", "reason": "no room left"})
    rig.fx_log("fill", {"side": "sell", "shares": 100_000, "symbol": "EUR/USD", "price": "1.1"})
    closed = {"event": "closed", "currency": "CAD", "clean": True, "flat": True}
    closed |= {"strategies": {"fx-one": {"result": "-30.58", "fills": 2, "flat": True}}}
    rig.fx_log("node", closed | {"residue": {"USD": "-22.44"}})
    rig.critical()  # and the stock node's own alerts still arrive, unchanged
    rig.step()
    sent = {m.title: m.text for m in rig.ntfy.sent}
    assert "PAPER FOREX (shadow) the order gate dropped an order" in sent
    assert "PAPER FOREX (shadow) risk block" in sent
    assert (
        "SELL 50000 units of EUR/USD blocked (leverage)" in sent["PAPER FOREX (shadow) risk block"]
    )
    result = sent["PAPER FOREX (shadow) daily result"]
    assert "CAD -30.58" in result and "left in USD: -22.44 (not converted)" in result
    assert "US$" not in result
    assert "PAPER (shadow) the node stopped" in sent and len(rig.ntfy.sent) == 5
    rig.step(3)
    assert len([t for t in titles(rig) if "risk block" in t]) == 1  # nothing is sent twice


def test_a_session_that_ends_not_flat_is_critical():
    event = {"session": "2024-05-21", "seq": 9, "mode": "orders", "kind": "node"}
    event["payload"] = {"event": "closed", "currency": "CAD", "flat": False, "strategies": {}}
    alert = rules.from_fx_event(event)
    assert alert.level == "critical" and alert.title == "PAPER FOREX (paper) daily result"
    assert alert.id == "fx-2024-05-21-9"


def test_the_forex_nodes_heartbeat_is_watched_while_its_session_is_open(tmp_path):
    rig = FxRig(tmp_path / "node" / "paper")
    rig.step()
    rig.fx_session(beat_ago=0)
    rig.step()
    assert rig.ntfy.sent == []
    rig.fx_session(beat_ago=600)
    rig.step(2)
    lost = [t for t in titles(rig) if t.startswith("FOREX node:")]
    assert len(lost) == 1
    # The stock node having no session open must not wipe the forex outage and re-raise it.
    rig.step(5)
    assert len([t for t in titles(rig) if t.startswith("FOREX node:")]) == 1
    rig.fx_session(beat_ago=0)
    rig.step()
    assert len([t for t in titles(rig) if t.startswith("FOREX node:")]) == 2  # it is back
    # Closed, or past the forex day's end: no longer watched.
    before = len(rig.ntfy.sent)
    rig.fx_session(beat_ago=600, closed=True)
    rig.step(2)
    rig.fx_session(beat_ago=600, close_in=-60)
    rig.step(2)
    assert len(rig.ntfy.sent) == before


# --- the monitor ----------------------------------------------------------------------------------


def fx_snapshot(now, **over) -> dict:
    base = {
        "asset_class": "fx",
        "as_of": now.isoformat(),
        "session": mon.SESSION,
        "mode": "shadow",
        "data": "real-time",
        "open": (now - timedelta(hours=8)).isoformat(),
        "flatten": (now + timedelta(hours=2)).isoformat(),
        "close": (now + timedelta(hours=12)).isoformat(),
        "halted": None,
        "currency": "CAD",
        "day_result": "-30.58",
        "equity": "99969.42",
        "balances": {"CAD": "100000", "EUR": "100000", "USD": "-110022.44"},
        "flat": False,
        "residue": {},
        "exposure": {"EUR": "149600.00", "USD": "-149630.52"},
        "leverage": "1.50",
        "max_leverage": "3",
        "strategies": {
            "fx-one": {"state": "running", "symbol": "EUR/USD", "today": "-30.58"}
            | {"position": 100000, "fills": 1, "blocked": 0}
        },
        "positions": [
            {"strategy": "fx-one", "symbol": "EUR/USD", "units": 100000}
            | {"last": "1.10000", "value": "149600.00"}
        ],
        "orders": [],
    }
    return base | over


def fx_node(rig, *, beat_ago=1.0, closed=False, **snap) -> NodeDirs:
    dirs = NodeDirs(rig.dirs.root.parent / "paper-fx")
    dirs.root.mkdir(parents=True, exist_ok=True)
    state = {"session": mon.SESSION, "mode": "shadow", "closed": closed, "sessions": {}}
    dirs.state.write_text(json.dumps(state))
    beat = (rig.now - timedelta(seconds=beat_ago)).isoformat()
    dirs.heartbeat.write_text(json.dumps({"ts": beat, "session": mon.SESSION}))
    taken = rig.now - timedelta(seconds=beat_ago)
    dirs.snapshot.write_text(json.dumps(fx_snapshot(taken, **snap)))
    return dirs


def test_the_monitor_shows_the_forex_node_under_the_same_paper_band(rig):
    assert rig.view()["forex"] is None  # no forex node on this machine: no panel
    assert "Forex node" not in rig.get("/paper").text
    rig.session()
    fx_node(rig)
    f = rig.view()["forex"]
    assert f["status"] == "live" and f["currency"] == "CAD" and not f["flat"]
    assert f["tiles"][0]["value"] == "\u2212CAD 30.58" and f["positions"][0]["units"] == 100000
    page = rig.get("/paper").text
    assert "Forex node · PAPER (shadow)" in page and "every amount in" in page
    assert (
        "Exposure to USD" in page
        and "EUR/USD" in page
        and "LIVE" not in page.upper().split("FOREX")[1][:400]
    )
    live = rig.get("/paper/live").text
    assert "Forex node" in live
    # Flat, with a balance left in dollars: said plainly, and never converted.
    fx_node(rig, flat=True, positions=[], residue={"USD": "-22.44"})
    page = rig.get("/paper").text
    assert "Flat: no pair position" in page and "Left in USD, not converted" in page


def test_a_forex_node_that_stops_reporting_is_marked_not_live(rig):
    rig.session()
    fx_node(rig, beat_ago=mon.STALE + 60)
    f = rig.view()["forex"]
    assert f["status"] == "stale"
    page = rig.get("/paper").text
    assert "The forex node is not live" in page and "kill covers forex too" in page
    assert rig.view()["status"] == "live"  # the stock node's own state is its own
    fx_node(rig, closed=True)
    assert rig.view()["forex"]["status"] == "closed"
    # Files that can't be made sense of never take the page down.
    NodeDirs(rig.dirs.root.parent / "paper-fx").snapshot.write_text("{not json")
    assert rig.get("/paper").status_code == 200


def test_halt_and_flatten_from_the_monitor_reach_both_nodes_and_only_reduce(rig):
    rig.session()
    fx = fx_node(rig)

    def fx_sent():
        files = sorted(fx.commands.glob("*.json")) if fx.commands.exists() else []
        return [json.loads(f.read_text()) for f in files]

    assert rig.post("/paper/halt", client=rig.phone).status_code == 303
    assert [c["action"] for c in rig.commands_sent()] == ["halt_entries"]
    assert [c["action"] for c in fx_sent()] == ["halt_entries"]
    assert {a.get("node") for a in rig.audit()} == {"stock", "forex"}
    # A pause goes to the node that runs the strategy, and only to it.
    assert rig.post("/paper/pause", {"strategy": "fx-one"}, client=rig.phone).status_code == 303
    assert sorted(c["action"] for c in fx_sent()) == ["halt_entries", "pause"]
    assert [c["action"] for c in rig.commands_sent()] == ["halt_entries"]
    rig.post("/paper/pause", {"strategy": "big-buyer"}, client=rig.phone)
    assert sorted(c["action"] for c in rig.commands_sent()) == ["halt_entries", "pause"]
    # Every command either node was sent is one of the risk-reducing actions.
    assert all(commands.validate(c) is None for c in [*fx_sent(), *rig.commands_sent()])
    assert {c["action"] for c in fx_sent()} <= {
        "halt_entries",
        "pause",
        "cancel_all",
        "flatten_all",
    }


def test_each_nodes_answer_is_followed_so_one_ack_cannot_hide_a_reject(rig):
    from urllib.parse import parse_qs, urlsplit

    rig.session()
    fx = fx_node(rig)
    response = rig.post("/paper/halt", client=rig.phone)
    ids = parse_qs(urlsplit(response.headers["location"]).query)["cmd"][0].split(",")
    assert len(ids) == 2  # one per node, both on the page
    stock_id = rig.commands_sent()[0]["id"]
    fx_id = next(i for i in ids if i != stock_id)
    now = rig.now
    commands.write_ack(rig.dirs, stock_id, commands.Outcome(True, "halted"), now)
    commands.write_ack(fx, fx_id, commands.Outcome(False, "not in this forex day"), now)
    assert rig.actions.command_status(stock_id)["state"] == "ack"
    status = rig.actions.command_status(fx_id)
    assert status["state"] == "reject" and "forex day" in status["reason"]


def test_the_forex_heartbeat_is_watched_even_before_its_first_snapshot(tmp_path):
    rig = FxRig(tmp_path / "node" / "paper")
    rig.step()
    rig.fx_session(beat_ago=600)
    (rig.fx / "snapshot.json").unlink()  # the node died before it ever wrote one
    rig.step(2)
    assert len([t for t in titles(rig) if t.startswith("FOREX node:")]) == 1
    # A session left unclosed long ago, with no snapshot, is not an outage now.
    old = FxRig(tmp_path / "old" / "paper")
    old.step()
    (old.fx / "state.json").write_text(json.dumps({"session": "2024-01-02", "closed": False}))
    old.step(2)
    assert old.ntfy.sent == []


def test_with_only_the_forex_node_up_a_halt_goes_to_it_alone(rig):
    fx = fx_node(rig)  # no stock session at all
    assert rig.post("/paper/halt", client=rig.phone).status_code == 303
    assert rig.commands_sent() == [] and len(list(fx.commands.glob("*.json"))) == 1
    # With neither up, the monitor says so and points at the kill.
    fx_node(rig, beat_ago=mon.STALE + 60)
    refused = rig.post("/paper/halt", client=rig.phone)
    assert "isn't answering" in mon.error_of(refused)


rig = mon.rig

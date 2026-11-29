"""Which node events become alerts, and what they say."""

from __future__ import annotations

import json
import urllib.request

import pytest

from paper2prod.alerts import rules
from paper2prod.alerts.ntfy import Ntfy
from paper2prod.alerts.rules import Alert, from_event

SESSION = "2026-11-27"


def event(kind, payload=None, *, seq=7, strategy=None, mode="shadow", data="real-time", **over):
    """One line of the node's event log, in the shape ``node.events.EventLog`` writes."""
    return {
        "seq": seq,
        "ts": f"{SESSION}T15:00:00+00:00",
        "session": SESSION,
        "env": "paper",
        "mode": mode,
        "data": data,
        "kind": kind,
        "strategy": strategy,
        "payload": payload or {},
        "prev": None,
    } | over


STARTED = {
    "event": "started",
    "account": "DU1234567",
    "strategies": {"orb-spy": {"code_hash": "sha256:abc", "promotion": "p-1"}},
    "settled": "1200.00",
    "unsettled": "0.00",
    "currency": "USD",
    "halted": None,
    "paused": [],
}
BLOCK = {
    "at": f"{SESSION}T15:00:00+00:00",
    "strategy": "orb-spy",
    "symbol": "SPY",
    "action": "block",
    "rule": "max_position",
    "requested": 40,
    "allowed": 0,
    "reason": "40 shares is over the position limit",
    "price": "587.25",
    "cost": None,
    "settled_available": "1200.00",
}
FILL = {
    "order": "O-1",
    "symbol": "SPY",
    "side": "buy",
    "shares": 12,
    "price": "587.25",
    "commission": "1.00",
    "currency": "USD",
    "simulated": False,
}
CLOSED = {
    "event": "closed",
    "clean": True,
    "strategies": {
        "orb-spy": {"result": "12.50", "fills": 4, "flat": True},
        "vwap-qqq": {"result": "-3.10", "fills": 1, "flat": False},
    },
    "settled": "1200.00",
    "unsettled": "0.00",
    "currency": "USD",
}


# --- alert events ---------------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["critical", "warning", "info"])
def test_an_alert_event_keeps_its_level(level):
    alert = from_event(event("alert", {"level": level, "what": "auto-pause", "why": "drawdown"}))
    assert alert is not None
    assert alert.level == level


@pytest.mark.parametrize("level", ["fatal", "", None, 5, "CRITICAL"])
def test_an_alert_event_with_an_unknown_level_is_critical(level):
    alert = from_event(event("alert", {"level": level, "what": "x"}))
    assert alert is not None
    assert alert.level == "critical"
    missing = from_event(event("alert", {"what": "x"}))
    assert missing is not None
    assert missing.level == "critical"


def test_an_alert_event_says_what_and_lists_the_other_fields():
    payload = {
        "level": "warning",
        "what": "auto-pause",
        "drawdown": "0.031",
        "limit": "0.025",
        "note": "",
        "extra": None,
    }
    alert = from_event(event("alert", payload, strategy="orb-spy"))
    assert alert is not None
    assert "auto-pause" in alert.title
    assert alert.text.startswith("orb-spy: ")
    assert "drawdown: 0.031" in alert.text
    assert "limit: 0.025" in alert.text
    for hidden in ("level", "warning", "what", "note", "extra", "None"):
        assert hidden not in alert.text


def test_an_alert_event_without_a_what_still_has_a_title():
    alert = from_event(event("alert", {"level": "critical", "why": "boom"}))
    assert alert is not None
    assert alert.title == "PAPER (shadow) alert"
    assert alert.text == "why: boom"


# --- risk, fills, the node's own events -----------------------------------------------------------


def test_a_risk_block_is_a_warning_naming_symbol_shares_rule_and_reason():
    alert = from_event(event("risk", BLOCK, strategy="orb-spy"))
    assert alert is not None
    assert alert.level == "warning"
    assert "risk block" in alert.title
    for part in ("orb-spy", "SPY", "40", "max_position", "40 shares is over the position limit"):
        assert part in alert.text
    assert "1200.00" not in alert.text  # built field by field: settled cash is not sent


@pytest.mark.parametrize("action", ["allow", "shrink", "halt", None])
def test_other_risk_decisions_are_not_alerts(action):
    assert from_event(event("risk", BLOCK | {"action": action}, strategy="orb-spy")) is None


def test_a_fill_is_an_info_with_side_shares_symbol_and_price():
    alert = from_event(event("fill", FILL, strategy="orb-spy", mode="orders"))
    assert alert is not None
    assert alert.level == "info"
    assert alert.title == "PAPER (paper) fill"
    assert alert.text == "orb-spy: BUY 12 SPY at 587.25"


def test_a_simulated_fill_says_so():
    alert = from_event(event("fill", FILL | {"simulated": True, "side": "sell"}))
    assert alert is not None
    assert alert.text == "SELL 12 SPY at 587.25 (simulated)"
    real = from_event(event("fill", FILL))
    assert real is not None
    assert "simulated" not in real.text


def test_the_close_is_an_info_listing_each_strategys_result():
    alert = from_event(event("node", CLOSED))
    assert alert is not None
    assert alert.level == "info"
    assert "daily result" in alert.title
    orb, vwap, clean = alert.text.splitlines()
    assert "orb-spy" in orb and "12.50" in orb and "4 fills" in orb
    assert orb.endswith("flat") and "NOT FLAT" not in orb
    assert "vwap-qqq" in vwap and "-3.10" in vwap and vwap.endswith("NOT FLAT")
    assert clean == "clean"
    unclean = from_event(event("node", CLOSED | {"clean": False, "strategies": {}}))
    assert unclean is not None
    assert unclean.text == "not clean"


@pytest.mark.parametrize("what", ["started", "restarted"])
def test_a_start_on_delayed_data_is_a_warning(what):
    alert = from_event(event("node", STARTED | {"event": what}, data="delayed"))
    assert alert is not None
    assert alert.level == "warning"
    assert "delayed data" in alert.title
    assert "DU1234567" not in alert.text and "1200.00" not in alert.text


@pytest.mark.parametrize("what", ["started", "restarted", "stopped", "mode"])
def test_a_start_on_real_time_data_is_not_an_alert(what):
    assert from_event(event("node", STARTED | {"event": what})) is None


@pytest.mark.parametrize(
    "kind",
    [
        "signal",
        "order",
        "check",
        "command",
        "ack",
        "gate_denied",
        "reconcile",
        "refused",
        "gateway",
        "data",
        "position",
        "flatten",
        "autopause",
        "something-new",
        None,
    ],
)
def test_other_kinds_are_not_alerts(kind):
    payload = {"account": "DU1234567", "level": "critical", "what": "x", "action": "allow"}
    assert from_event(event(kind, payload)) is None


def test_an_event_without_a_payload_is_handled():
    assert from_event(event("node", None)) is None
    assert from_event({"kind": "signal"}) is None
    bare = from_event({"kind": "fill"})
    assert bare is not None
    assert bare.level == "info"


# --- ids, titles, account IDs ---------------------------------------------------------------------

ALERTING = [
    event("alert", {"level": "critical", "what": "the node stopped", "why": "x"}),
    event("alert", {"level": "warning", "what": "auto-pause"}, strategy="orb-spy"),
    event("risk", BLOCK, strategy="orb-spy"),
    event("fill", FILL, strategy="orb-spy"),
    event("node", CLOSED),
    event("node", STARTED, data="delayed"),
    event("fill", FILL, mode="orders"),
]


@pytest.mark.parametrize("ev", ALERTING)
def test_ids_are_stable_and_follow_the_event(ev):
    first, again = from_event(ev), from_event(json.loads(json.dumps(ev)))
    assert first is not None
    assert first == again
    assert first.id == f"{SESSION}-{ev['seq']}"
    other_seq = from_event(ev | {"seq": ev["seq"] + 1})
    other_day = from_event(ev | {"session": "2026-11-30"})
    assert other_seq is not None and other_day is not None
    assert len({first.id, other_seq.id, other_day.id}) == 3


@pytest.mark.parametrize("ev", ALERTING)
def test_every_title_starts_with_paper(ev):
    alert = from_event(ev)
    assert alert is not None
    assert alert.title.startswith("PAPER")
    assert alert.level in rules.LEVELS


def test_the_outside_alerts_have_levels_and_paper_titles():
    built = [
        rules.heartbeat_lost(SESSION, f"{SESSION}T15:00:00+00:00", 42.4),
        rules.heartbeat_back(SESSION, "t"),
        rules.gateway_down(SESSION, "127.0.0.1:4002", "t"),
        rules.gateway_back(SESSION, "t"),
        rules.kill_fired(f"{SESSION}T15:01:00+00:00"),
        rules.heartbeat_lost(SESSION, "none", None),
    ]
    assert [a.level for a in built] == [
        "critical",
        "info",
        "critical",
        "info",
        "critical",
        "critical",
    ]
    assert all(isinstance(a, Alert) and a.title.startswith("PAPER") for a in built)
    assert "42s" in built[0].text and f"{SESSION}T15:00:00+00:00" in built[0].text
    assert "127.0.0.1:4002" in built[2].text
    assert f"{SESSION}T15:01:00+00:00" in built[4].text
    assert "no heartbeat" in built[5].text


def test_the_outside_alert_ids_name_one_outage_each():
    """Same outage, same ID (so it is sent once); a new outage, a new ID (so an old
    acknowledgement can't silence it)."""
    lost = rules.heartbeat_lost
    assert lost(SESSION, "a", 31).id == lost(SESSION, "a", 900).id
    assert lost(SESSION, "a", 31).id != lost(SESSION, "b", 31).id
    assert lost(SESSION, "a", 31).id != lost("2026-11-30", "a", 31).id
    down = rules.gateway_down
    assert down(SESSION, "a:1", "t1").id == down(SESSION, "b:2", "t1").id
    assert down(SESSION, "a:1", "t1").id != down(SESSION, "a:1", "t2").id
    assert rules.kill_fired("t1").id == rules.kill_fired("t1").id
    assert rules.kill_fired("t1").id != rules.kill_fired("t2").id
    ids = {
        rules.heartbeat_lost(SESSION, "a", 31).id,
        rules.heartbeat_back(SESSION, "a").id,
        rules.gateway_down(SESSION, "a:1", "t").id,
        rules.kill_fired(SESSION).id,
        from_event(ALERTING[0]).id,  # type: ignore[union-attr]
    }
    assert len(ids) == 5


@pytest.mark.parametrize("data", ["real-time", "delayed", "none"])
@pytest.mark.parametrize("what", ["started", "restarted"])
def test_the_start_events_account_is_never_put_in_an_alert(what, data):
    alert = from_event(event("node", STARTED | {"event": what}, data=data))
    if data != "delayed":
        assert alert is None
    else:
        assert alert is not None
        assert "DU1234567" not in alert.title + alert.text + alert.id


def test_no_kind_other_than_alert_carries_an_account_from_its_payload():
    kinds = ["node", "refused", "check", "gateway", "data", "signal", "risk", "order"]
    kinds += ["gate_denied", "fill", "position", "flatten", "command", "ack", "autopause"]
    kinds += ["reconcile"]
    for kind in kinds:
        for extra in ({}, {"event": "closed"}, {"event": "started"}, {"action": "block"}):
            for data in ("real-time", "delayed"):
                payload = STARTED | BLOCK | FILL | extra | {"account": "DU1234567"}
                alert = from_event(event(kind, payload, data=data))
                if alert is not None:
                    assert "DU1234567" not in alert.title + alert.text + alert.id, (kind, extra)


def test_an_account_id_in_an_alert_events_text_is_masked_when_published():
    why = "ibkr.paper.account_id is DU1234567, but the gateway reports DU7654321"
    alert = from_event(
        event("alert", {"level": "critical", "what": "pre-open checks failed", "why": [why]})
    )
    assert alert is not None
    # At this layer the text is the node's own; ntfy.scrub is what keeps it on the machine.
    assert "DU1234567" in alert.text
    sent: list[urllib.request.Request] = []

    def transport(request: urllib.request.Request, timeout: float) -> bytes:
        sent.append(request)
        return b""

    ntfy = Ntfy("https://ntfy.example.test", "p2p-test", transport=transport)
    ntfy.publish(alert.level, alert.title, alert.text, alert_id=alert.id)
    (request,) = sent
    raw = request.data.decode()  # type: ignore[union-attr]
    body = json.loads(raw)
    for leaked in ("1234567", "7654321"):
        assert leaked not in raw
        assert leaked not in json.dumps(body, ensure_ascii=False)
    assert "pre-open checks failed" in body["title"]
    assert "the gateway reports DU•••" in body["message"]

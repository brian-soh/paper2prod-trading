"""The alerter, driven pass by pass with a fake ntfy, a fake clock and a fake port check.

Nothing here touches the network, the gateway or a real node: every file lives under tmp_path.
"""

from __future__ import annotations

import json
import socket
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from paper2prod import kill
from paper2prod.alerts.ntfy import NtfyError
from paper2prod.alerts.runner import (
    ACK_POLL_SECONDS,
    RETRY_SECONDS,
    Alerter,
    AlertError,
    request_ack,
    status,
)
from paper2prod.cli import app
from paper2prod.config import Settings

SESSION = "2026-11-27"
NEXT_SESSION = "2026-11-30"
START = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
# Test values, not recommendations: silent for more than 30 s is critical, repeats every 60 s.
HEARTBEAT, REPEAT = 30, 60


def make_settings(**extra) -> Settings:
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "alerts": {"heartbeat_critical_seconds": HEARTBEAT, "critical_repeat_seconds": REPEAT},
        }
        | extra
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to open a real connection")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


# --- fakes ----------------------------------------------------------------------------------------


class FakeNtfy:
    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []
        self.attempts = 0
        self.down = False
        self.acks: set[str] = set()  # what the phone has acknowledged; returned at every poll
        self.next_since: str | None = None
        self.polls: list[str] = []

    def publish(self, level: str, title: str, text: str, *, alert_id: str | None = None) -> None:
        self.attempts += 1
        if self.down:
            raise NtfyError("ntfy couldn't be reached: test")
        self.sent.append(SimpleNamespace(level=level, title=title, text=text, id=alert_id))

    def acknowledged(self, since: str) -> tuple[set[str], str]:
        self.polls.append(since)
        if self.down:
            raise NtfyError("ntfy couldn't be reached: test")
        return set(self.acks), self.next_since or since

    def titled(self, part: str) -> list[SimpleNamespace]:
        return [s for s in self.sent if part in s.title]

    def ids(self) -> list[str | None]:
        return [s.id for s in self.sent]


class ServerNtfy(FakeNtfy):
    """Keeps the ack topic the way a server does: messages in order, returned after ``since``."""

    def __init__(self) -> None:
        super().__init__()
        self.topic: list[str] = []

    def phone_acknowledges(self, alert_id: str) -> None:
        self.topic.append(alert_id)

    def acknowledged(self, since: str) -> tuple[set[str], str]:
        self.polls.append(since)
        start = int(since[1:]) if since.startswith("m") else 0
        new = self.topic[start:]
        return set(new), f"m{len(self.topic)}" if new else since


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> datetime:
        return self.t

    def tick(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class Port:
    def __init__(self, up: bool = True) -> None:
        self.up = up
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> bool:
        self.calls.append((host, port))
        return self.up


class Rig:
    """One node folder, one fake phone, one clock; ``alerter()`` is a (re)start of the process."""

    def __init__(self, root: Path, ntfy: FakeNtfy | None = None) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.ntfy = ntfy or FakeNtfy()
        self.clock = Clock()
        self.port = Port()
        self.settings = make_settings()
        self.a = self.alerter()
        self._seq: dict[str, int] = {}

    def alerter(self) -> Alerter:
        self.a = Alerter(
            self.root,
            self.settings,
            self.ntfy,  # type: ignore[arg-type]
            now=self.clock,
            port_open=self.port,
        )
        return self.a

    def step(self, times: int = 1, *, tick: float = 0) -> None:
        for _ in range(times):
            self.clock.tick(tick)
            self.a.step()

    # the node's files, written the way the node writes them

    def log(self, kind: str, payload: dict | None = None, *, session=SESSION, **over) -> str:
        """Append one event line; returns the ID its alert would have."""
        seq = self._seq[session] = self._seq.get(session, 0) + 1
        record = {
            "seq": seq,
            "ts": self.clock.t.isoformat(),
            "session": session,
            "env": "paper",
            "mode": "shadow",
            "data": "real-time",
            "kind": kind,
            "strategy": None,
            "payload": payload or {},
            "prev": None,
        } | over
        self.raw(json.dumps(record, sort_keys=True) + "\n", session=session)
        return f"{session}-{seq}"

    def raw(self, text: str, *, session: str = SESSION) -> None:
        path = self.root / "events" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(text)

    def critical(self, what: str = "the node stopped", **kw) -> str:
        return self.log("alert", {"level": "critical", "what": what, "why": "test"}, **kw)

    def warning(self, what: str = "auto-pause", **kw) -> str:
        return self.log("alert", {"level": "warning", "what": what}, **kw)

    def fill(self, **kw) -> str:
        payload = {"side": "buy", "shares": 3, "symbol": "SPY", "price": "587.25"}
        return self.log("fill", payload | {"simulated": True}, **kw)

    def state(self, *, session: str = SESSION, closed: bool = False) -> None:
        text = json.dumps({"session": session, "closed": closed, "mode": "shadow"})
        (self.root / "state.json").write_text(text)

    def beat(self, *, ago: float = 0, session: str = SESSION) -> None:
        ts = (self.clock.t - timedelta(seconds=ago)).isoformat()
        text = json.dumps({"ts": ts, "session": session, "mode": "shadow", "seq": 1})
        (self.root / "heartbeat.json").write_text(text)

    def kill_marker(self, at: str) -> None:
        (self.root / "kill.json").write_text(json.dumps({"at": at}))


@pytest.fixture
def rig(tmp_path) -> Rig:
    return Rig(tmp_path / "node" / "paper")


@pytest.fixture
def running(rig) -> Rig:
    """An alerter that has already made its first pass, so new event lines are sent."""
    rig.step()
    assert rig.ntfy.sent == []
    return rig


# --- starting -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("alerts", "named"),
    [
        ({}, ["alerts.heartbeat_critical_seconds", "alerts.critical_repeat_seconds"]),
        ({"heartbeat_critical_seconds": HEARTBEAT}, ["alerts.critical_repeat_seconds"]),
        ({"critical_repeat_seconds": REPEAT}, ["alerts.heartbeat_critical_seconds"]),
    ],
)
def test_it_refuses_to_start_while_a_timing_is_unset(tmp_path, alerts, named):
    settings = make_settings(alerts=alerts)
    with pytest.raises(AlertError) as exc:
        Alerter(tmp_path, settings, FakeNtfy())  # type: ignore[arg-type]
    for name in named:
        assert name in str(exc.value)
    assert not (tmp_path / "alerts").exists()


def test_the_first_run_does_not_replay_history(rig):
    rig.critical()
    rig.warning()
    rig.fill()
    rig.critical(session="2026-11-26")
    rig.step(3, tick=REPEAT)
    assert rig.ntfy.attempts == 0
    fill, warning, critical = rig.fill(), rig.warning(), rig.critical()
    rig.step()
    assert rig.ntfy.ids() == [critical, fill, warning]  # the critical one goes out first


def test_after_the_first_run_a_new_session_file_is_read_from_its_start(rig):
    rig.fill()
    rig.step()
    assert rig.ntfy.sent == []
    first = [rig.warning(session=NEXT_SESSION), rig.fill(session=NEXT_SESSION)]
    rig.step()
    assert rig.ntfy.ids() == first


def test_the_first_run_with_no_event_folder_then_reads_the_first_file_whole(rig):
    rig.step()
    expected = [rig.fill(), rig.warning()]
    rig.step()
    assert rig.ntfy.ids() == expected


# --- once -----------------------------------------------------------------------------------------


def test_each_alert_is_sent_once(running):
    ids = [running.warning(), running.fill(), running.log("node", {"event": "closed"})]
    running.step(5)
    running.step(5, tick=REPEAT)
    assert running.ntfy.ids() == ids
    assert [s.level for s in running.ntfy.sent] == ["warning", "info", "info"]


def test_events_that_are_not_alerts_send_nothing(running):
    running.log("signal", {"x": 1})
    running.log("risk", {"action": "allow", "symbol": "SPY"})
    running.log("node", {"event": "started", "account": "DU1234567"})
    running.log("order", {"symbol": "SPY"})
    running.step(3)
    assert running.ntfy.attempts == 0


def test_a_restart_sends_nothing_twice_and_continues_from_the_cursor(running):
    before = [running.warning(), running.fill()]
    running.step()
    assert running.ntfy.ids() == before
    while_down = [running.fill(), running.warning("second pause")]
    running.alerter()
    running.step(3)
    assert running.ntfy.ids() == before + while_down
    running.alerter()
    running.step(3, tick=REPEAT)
    assert running.ntfy.ids() == before + while_down


def test_a_restart_keeps_repeating_an_open_critical_but_does_not_send_it_as_new(running):
    cid = running.critical()
    running.step()
    running.alerter()
    running.step(2)
    assert running.ntfy.ids() == [cid]
    running.step(tick=REPEAT)
    assert running.ntfy.ids() == [cid, cid]
    assert running.ntfy.sent[-1].title.endswith("(still unacknowledged)")


# --- critical alerts repeat until acknowledged ----------------------------------------------------


def test_a_critical_alert_repeats_each_interval_and_says_so(running):
    cid = running.critical("the node stopped")
    running.step()
    (first,) = running.ntfy.sent
    assert (first.level, first.id) == ("critical", cid)
    assert first.title == "PAPER (shadow) the node stopped"
    running.step(5)
    running.step(tick=REPEAT - 1)
    assert len(running.ntfy.sent) == 1  # not before the interval
    running.step(tick=1)
    assert len(running.ntfy.sent) == 2
    running.step(3)
    assert len(running.ntfy.sent) == 2
    running.step(tick=REPEAT - 1)
    assert len(running.ntfy.sent) == 2
    running.step(tick=1)
    running.step(tick=REPEAT)
    assert len(running.ntfy.sent) == 4
    for repeat in running.ntfy.sent[1:]:
        assert repeat.title == "PAPER (shadow) the node stopped (still unacknowledged)"
        assert (repeat.level, repeat.id, repeat.text) == ("critical", cid, first.text)
    assert status(running.root)["open"][cid]["count"] == 4


def _ack_from_phone(rig: Rig, cid: str) -> None:
    rig.ntfy.acks = {cid}


def _ack_by_id(rig: Rig, cid: str) -> None:
    request_ack(rig.root, cid)


def _ack_all(rig: Rig, cid: str) -> None:
    request_ack(rig.root)


@pytest.mark.parametrize("ack", [_ack_from_phone, _ack_by_id, _ack_all])
def test_an_acknowledged_critical_stops_repeating(running, ack):
    cid = running.critical()
    running.step()
    running.step(tick=REPEAT)
    assert len(running.ntfy.sent) == 2
    ack(running, cid)
    running.step(tick=REPEAT)
    running.step(5, tick=REPEAT)
    assert len(running.ntfy.sent) == 2
    assert status(running.root)["open"] == {}
    assert not list((running.root / "alerts" / "acks").glob("*.txt"))
    # and it stays stopped across a restart
    running.alerter()
    running.step(3, tick=REPEAT)
    assert len(running.ntfy.sent) == 2


def test_warnings_and_infos_never_repeat(running):
    ids = [running.warning(), running.fill()]
    running.step()
    running.step(10, tick=REPEAT)
    assert running.ntfy.ids() == ids
    assert running.ntfy.polls == []  # nothing open: the ack topic isn't even polled


@pytest.mark.parametrize("ack", [_ack_from_phone, _ack_by_id])
def test_acknowledging_one_critical_does_not_stop_another(running, ack):
    one, two = running.critical("first"), running.critical("second")
    running.step()
    assert running.ntfy.ids() == [one, two]
    ack(running, one)
    running.step(tick=REPEAT)
    running.step(tick=REPEAT)
    assert running.ntfy.ids() == [one, two, two, two]
    assert list(status(running.root)["open"]) == [two]


def test_an_acknowledgement_for_something_else_changes_nothing(running):
    cid = running.critical()
    running.step()
    request_ack(running.root, "2026-11-27-999")
    running.ntfy.acks = {"kill-never", ""}
    running.step(tick=REPEAT)
    assert running.ntfy.ids() == [cid, cid]


def test_the_ack_topic_is_polled_from_where_the_last_poll_ended(running):
    running.critical()
    running.step()
    running.ntfy.next_since = "m42"
    running.step()
    assert running.ntfy.polls == ["12h"]
    running.step(tick=ACK_POLL_SECONDS - 1)
    assert running.ntfy.polls == ["12h"]  # not more often than the poll interval
    running.step(tick=1)
    assert running.ntfy.polls == ["12h", "m42"]
    running.alerter()
    running.step()
    assert running.ntfy.polls[-1] == "m42"


def test_an_old_acknowledgement_does_not_silence_a_new_loss_of_heartbeat(tmp_path):
    rig = Rig(tmp_path / "node" / "paper", ServerNtfy())
    rig.state()
    rig.beat()
    rig.step()
    rig.step(tick=HEARTBEAT + 1)  # lost: sent once
    rig.step(tick=1)  # the ack topic is polled: nothing yet
    assert len(rig.ntfy.titled("heartbeat lost")) == 1
    rig.clock.tick(2)
    rig.beat()  # the node comes back by itself...
    rig.step()
    assert len(rig.ntfy.titled("heartbeat back")) == 1
    rig.ntfy.phone_acknowledges(f"{SESSION}-heartbeat")  # ...and the user taps the old alert
    for _ in range(20):
        rig.clock.tick(5)
        rig.beat()
        rig.step()
    rig.step(tick=HEARTBEAT + 1)  # an hour and a half later it goes silent for good
    assert len(rig.ntfy.titled("heartbeat lost")) == 2
    rig.step(tick=REPEAT)
    rig.step(tick=REPEAT)
    assert len(rig.ntfy.titled("heartbeat lost")) == 4  # the new one repeats: nobody acked it


# --- ntfy unreachable -----------------------------------------------------------------------------


def test_while_ntfy_is_down_alerts_wait_and_nothing_is_lost_or_doubled(running):
    running.ntfy.down = True
    warning, critical, fill = running.warning(), running.critical(), running.fill()
    running.step(4, tick=1)
    assert running.ntfy.sent == []
    assert running.ntfy.attempts == 1  # one try, then it waits rather than hammer every second
    assert {p["id"] for p in status(running.root)["pending"]} == {warning, critical, fill}
    assert status(running.root)["open"] == {}
    late = running.fill()  # arrives while still down
    running.step(tick=RETRY_SECONDS)
    assert running.ntfy.attempts == 2
    running.ntfy.down = False
    running.step(tick=RETRY_SECONDS)
    assert running.ntfy.ids() == [critical, warning, fill, late]  # critical first, none lost
    assert status(running.root)["pending"] == []
    running.step(5)
    assert len(running.ntfy.ids()) == 4
    running.step(tick=REPEAT)  # only the critical one repeats, counted from when it got through
    assert running.ntfy.ids() == [critical, warning, fill, late, critical]


def test_pending_alerts_survive_a_restart(running):
    running.ntfy.down = True
    ids = [running.critical(), running.warning()]
    running.step(2)
    running.alerter()
    running.step(2)
    assert running.ntfy.sent == []
    running.ntfy.down = False
    running.step(tick=RETRY_SECONDS)
    assert running.ntfy.ids() == ids


def test_a_repeat_that_fails_is_tried_again_and_not_doubled(running):
    cid = running.critical()
    running.step()
    running.ntfy.down = True
    running.step(tick=REPEAT)
    running.step(3, tick=1)
    assert running.ntfy.ids() == [cid]
    running.ntfy.down = False
    running.step(tick=RETRY_SECONDS)
    assert running.ntfy.ids() == [cid, cid]
    running.step(3, tick=1)
    assert running.ntfy.ids() == [cid, cid]


def test_someone_who_knows_the_topic_cannot_silence_everything_with_one_post(running):
    """From the phone's topic an acknowledgement must name its alert; "all" only works from
    this machine's `p2p alerts ack`."""
    first, second = running.critical(), running.critical()
    running.step()
    running.ntfy.acks = {"all"}
    running.step(tick=ACK_POLL_SECONDS)
    assert set(status(running.root)["open"]) == {first, second}
    request_ack(running.root)  # the local command
    running.step()
    assert status(running.root)["open"] == {}


def test_a_burst_of_one_kind_goes_out_as_one_message_and_critical_alerts_stay_separate(running):
    blocks = [running.warning() for _ in range(40)]
    criticals = [running.critical(), running.critical()]
    running.step()
    sent = running.ntfy.sent
    assert [s.id for s in sent[:2]] == criticals and len(sent) == 3
    assert sent[2].id == blocks[-1] and sent[2].text.startswith("40 of these in a row")
    running.step(5)
    assert len(running.ntfy.sent) == 3  # none of the 40 comes back later


def test_near_the_daily_limit_only_critical_alerts_are_sent(rig):
    data = rig.settings.model_dump()
    data["alerts"]["max_messages_per_day"] = 25  # a test value: 20 of it is kept for criticals
    rig.settings = type(rig.settings).model_validate(data)
    rig.alerter()
    rig.step()  # the first pass only notes where the logs end
    for _ in range(6):
        rig.fill()
        rig.step(tick=1)
    assert len(rig.ntfy.sent) == 5  # the sixth info would eat into the reserve
    critical = rig.critical()
    rig.step(tick=1)
    assert rig.ntfy.sent[-1].id == critical


# --- heartbeat ------------------------------------------------------------------------------------


def test_a_silent_heartbeat_in_an_open_session_is_one_critical(rig):
    rig.state()
    rig.beat()
    rig.step()
    rig.step(tick=HEARTBEAT)  # exactly the threshold: not yet
    assert rig.ntfy.sent == []
    rig.step(tick=1)
    (lost,) = rig.ntfy.sent
    assert (lost.level, lost.title) == ("critical", "PAPER heartbeat lost")
    assert lost.id.startswith(f"{SESSION}-heartbeat-")  # one ID per outage
    assert "31s" in lost.text and "p2p kill" in lost.text
    rig.step(10, tick=1)
    assert len(rig.ntfy.sent) == 1  # one, not one per pass
    rig.step(tick=REPEAT)
    assert [s.title for s in rig.ntfy.sent[1:]] == ["PAPER heartbeat lost (still unacknowledged)"]


def test_an_acknowledged_heartbeat_loss_is_not_raised_again_while_still_silent(rig):
    rig.state()
    rig.beat(ago=HEARTBEAT + 1)
    rig.step()
    request_ack(rig.root, rig.ntfy.sent[0].id)
    rig.step(5, tick=REPEAT)
    assert len(rig.ntfy.sent) == 1


@pytest.mark.parametrize("how", ["other session", "missing", "garbage", "no time"])
def test_an_open_session_with_no_usable_heartbeat_is_a_lost_heartbeat(rig, how):
    """The node writes its heartbeat as it starts, so none for today's session means it died."""
    rig.state()
    rig.beat(ago=1, session="2026-11-26" if how == "other session" else SESSION)
    if how == "missing":
        (rig.root / "heartbeat.json").unlink()
    if how == "garbage":
        (rig.root / "heartbeat.json").write_text("{nope")
    if how == "no time":
        (rig.root / "heartbeat.json").write_text(json.dumps({"session": SESSION}))
    rig.step(5, tick=1)
    (lost,) = rig.ntfy.sent
    assert lost.title == "PAPER heartbeat lost" and "no heartbeat" in lost.text


def test_a_session_left_open_on_an_earlier_day_is_not_an_outage_today(rig):
    (rig.root / "state.json").write_text(json.dumps({"session": "2026-11-25", "closed": False}))
    rig.beat(ago=600, session="2026-11-25")
    rig.port.up = False
    rig.step(5, tick=1)
    assert rig.ntfy.sent == [] and rig.port.calls == []


@pytest.mark.parametrize("case", ["closed", "no state", "young", "no session"])
def test_no_heartbeat_alert_outside_these_conditions(rig, case):
    rig.state(closed=case == "closed")
    rig.beat(ago=5 if case == "young" else 600)
    if case == "no state":
        (rig.root / "state.json").unlink()
    if case == "no session":
        (rig.root / "state.json").write_text(json.dumps({"session": None, "closed": False}))
    rig.step(5, tick=1)
    assert rig.ntfy.sent == []
    assert rig.port.calls == [] or case == "young"


def test_when_the_heartbeat_returns_the_alert_is_dropped_and_one_info_says_so(rig):
    rig.state()
    rig.beat(ago=HEARTBEAT + 1)
    rig.step()
    assert len(rig.ntfy.titled("heartbeat lost")) == 1
    rig.clock.tick(5)
    rig.beat()
    rig.step()
    (back,) = rig.ntfy.titled("heartbeat back")
    assert back.level == "info"
    assert status(rig.root)["open"] == {}
    for _ in range(30):  # ten more minutes of a healthy node
        rig.clock.tick(20)
        rig.beat()
        rig.step()
    assert [s.title for s in rig.ntfy.sent] == ["PAPER heartbeat lost", "PAPER heartbeat back"]


def test_a_second_silence_raises_a_new_critical(rig):
    rig.state()
    rig.beat(ago=HEARTBEAT + 1)
    rig.step()
    rig.clock.tick(5)
    rig.beat()
    rig.step()
    rig.step(tick=HEARTBEAT + 1)
    assert [s.title for s in rig.ntfy.sent] == [
        "PAPER heartbeat lost",
        "PAPER heartbeat back",
        "PAPER heartbeat lost",
    ]
    assert [s.level for s in rig.ntfy.sent] == ["critical", "info", "critical"]
    rig.step(tick=REPEAT)
    assert rig.ntfy.sent[-1].title == "PAPER heartbeat lost (still unacknowledged)"
    # and a second recovery is announced too
    rig.clock.tick(1)
    rig.beat()
    rig.step()
    assert len(rig.ntfy.titled("heartbeat back")) == 2


def test_a_heartbeat_loss_never_delivered_is_withdrawn_when_the_node_returns(rig):
    rig.state()
    rig.beat(ago=HEARTBEAT + 1)
    rig.ntfy.down = True
    rig.step(2)
    rig.clock.tick(1)
    rig.beat()
    rig.ntfy.down = False
    rig.step(3)
    # Nothing reached the phone about the loss, so there is nothing to take back either.
    assert rig.ntfy.titled("heartbeat lost") == [] and rig.ntfy.titled("heartbeat back") == []


# --- gateway --------------------------------------------------------------------------------------


def test_a_closed_gateway_port_in_an_open_session_is_one_critical(rig):
    rig.state()
    rig.beat()
    rig.port.up = False
    for _ in range(8):
        rig.clock.tick(2)
        rig.beat()
        rig.step()
    (down,) = rig.ntfy.sent
    assert (down.level, down.title) == ("critical", "PAPER gateway down")
    assert down.id.startswith(f"{SESSION}-gateway-")  # one ID per outage
    paper = rig.settings.ibkr.paper
    assert f"{paper.host}:{paper.port}" in down.text
    assert set(rig.port.calls) == {(paper.host, paper.port)}
    rig.clock.tick(REPEAT)
    rig.beat()
    rig.step()
    assert rig.ntfy.sent[-1].title == "PAPER gateway down (still unacknowledged)"


def test_an_open_gateway_port_raises_nothing(rig):
    rig.state()
    for _ in range(8):
        rig.clock.tick(2)
        rig.beat()
        rig.step()
    assert rig.ntfy.sent == []
    assert rig.port.calls


@pytest.mark.parametrize("case", ["closed", "no state"])
def test_no_gateway_alert_outside_an_open_session(rig, case):
    rig.state(closed=True)
    if case == "no state":
        (rig.root / "state.json").unlink()
    rig.beat()
    rig.port.up = False
    rig.step(5, tick=1)
    assert rig.ntfy.sent == []


def test_a_gateway_that_returns_stops_the_repeats_and_a_new_outage_is_a_new_alert(rig):
    rig.state()
    rig.port.up = False

    def healthy_pass(seconds: float) -> None:
        rig.clock.tick(seconds)
        rig.beat()
        rig.step()

    healthy_pass(1)
    assert len(rig.ntfy.sent) == 1
    rig.port.up = True
    healthy_pass(1)
    healthy_pass(REPEAT)
    healthy_pass(REPEAT)
    assert len(rig.ntfy.titled("gateway down")) == 1
    rig.port.up = False
    healthy_pass(1)
    assert [s.title for s in rig.ntfy.titled("gateway down")] == ["PAPER gateway down"] * 2


def test_no_port_check_is_fine(tmp_path):
    root = tmp_path / "node"
    root.mkdir()
    ntfy, clock = FakeNtfy(), Clock()
    alerter = Alerter(root, make_settings(), ntfy, now=clock)  # type: ignore[arg-type]
    (root / "state.json").write_text(json.dumps({"session": SESSION, "closed": False}))
    (root / "heartbeat.json").write_text(json.dumps({"ts": START.isoformat(), "session": SESSION}))
    alerter.step()
    assert ntfy.sent == []


# --- the kill marker ------------------------------------------------------------------------------


def test_the_kill_marker_raises_exactly_one_critical_that_repeats_until_acknowledged(running):
    at = "2026-11-27T15:00:05+00:00"
    kill.write_marker(running.root, datetime.fromisoformat(at))
    running.step(10, tick=1)
    (fired,) = running.ntfy.sent
    assert (fired.level, fired.title, fired.id) == ("critical", "PAPER kill fired", f"kill-{at}")
    assert at in fired.text
    running.step(tick=REPEAT)
    running.step(tick=REPEAT)
    assert [s.title for s in running.ntfy.sent[1:]] == [
        "PAPER kill fired (still unacknowledged)"
    ] * 2
    request_ack(running.root, fired.id)
    running.step(5, tick=REPEAT)
    assert len(running.ntfy.sent) == 3
    running.alerter()  # the marker is still there after a restart: no second alert
    running.step(5, tick=REPEAT)
    assert len(running.ntfy.sent) == 3


@pytest.mark.parametrize("content", ["not json {", "", "[1, 2]", '"at"', '{"at": null}', "{}"])
def test_an_unreadable_kill_marker_still_raises_exactly_one(running, content):
    (running.root / "kill.json").write_text(content)
    running.step(10, tick=1)
    (fired,) = running.ntfy.sent
    assert (fired.level, fired.title) == ("critical", "PAPER kill fired")
    running.alerter()
    running.step(3, tick=1)
    assert len(running.ntfy.titled("kill fired")) == 1


def test_a_rewritten_kill_marker_raises_a_new_alert(running):
    running.kill_marker("2026-11-27T15:00:05+00:00")
    running.step(3, tick=1)
    running.kill_marker("2026-11-27T15:20:00+00:00")
    running.step(3, tick=1)
    assert running.ntfy.ids() == [
        "kill-2026-11-27T15:00:05+00:00",
        "kill-2026-11-27T15:20:00+00:00",
    ]
    assert all(s.title == "PAPER kill fired" for s in running.ntfy.sent)


def test_no_kill_marker_no_alert(running):
    running.step(5, tick=REPEAT)
    assert running.ntfy.sent == []


# --- damaged files --------------------------------------------------------------------------------

GARBAGE = "{{{ not json"


def test_a_corrupt_alerts_state_file_does_not_stop_it(running):
    running.warning()
    running.step()
    (running.root / "alerts" / "state.json").write_text(GARBAGE)
    running.alerter()
    running.step(3)
    cid = running.critical()
    running.step()
    assert cid in running.ntfy.ids()
    assert status(running.root)["last_pass"] == running.clock.t.isoformat()


def test_garbage_lines_in_an_event_file_are_skipped(running):
    for line in (GARBAGE, "[1, 2]", "null", '"text"', "12", "", "   "):
        running.raw(line + "\n")
    running.raw(json.dumps({"kind": "fill", "payload": "not a dict", "session": SESSION}) + "\n")
    running.raw(json.dumps({"kind": "node", "payload": {"event": "closed", "strategies": 5}}))
    running.raw("\n")
    running.raw(json.dumps({"kind": "alert", "payload": ["a"], "session": SESSION}) + "\n")
    running._seq[SESSION] = 100
    good = running.fill()
    running.step(3)
    assert good in running.ntfy.ids()
    assert len(running.ntfy.titled("fill")) == 1


@pytest.mark.parametrize("name", ["state.json", "heartbeat.json"])
@pytest.mark.parametrize("content", [GARBAGE, "", '{"session": "2026-11-27", "closed": fal'])
def test_a_corrupt_node_file_does_not_stop_it(rig, name, content):
    rig.state()
    rig.beat(ago=600)
    (rig.root / name).write_text(content)
    rig.port.up = False
    rig.step(3, tick=1)
    assert status(rig.root)["last_pass"] == rig.clock.t.isoformat()


@pytest.mark.parametrize(
    "beat",
    [
        {"session": SESSION},
        {"session": SESSION, "ts": "yesterday"},
        {"session": SESSION, "ts": 12},
        {"session": SESSION, "ts": "2026-11-27T15:00:00"},  # no timezone
    ],
)
def test_a_heartbeat_with_an_unusable_time_does_not_stop_it(rig, beat):
    rig.state()
    (rig.root / "heartbeat.json").write_text(json.dumps(beat))
    rig.step(3, tick=60)
    assert status(rig.root)["last_pass"] == rig.clock.t.isoformat()


@pytest.mark.parametrize("name", ["state.json", "heartbeat.json"])
@pytest.mark.parametrize("content", ["null", "[]", "7"])
def test_a_node_file_holding_the_wrong_json_type_does_not_stop_it(rig, name, content):
    rig.state()
    rig.beat()
    (rig.root / name).write_text(content)
    rig.step()


@pytest.mark.parametrize("content", ["null", "[]"])
def test_an_alerts_state_file_holding_the_wrong_json_type_does_not_stop_it(running, content):
    (running.root / "alerts" / "state.json").write_text(content)
    running.alerter()
    running.step()


def test_an_event_file_with_bad_bytes_does_not_stop_it(running):
    path = running.root / "events" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"kind": "signal", "payload": {"note": "caf\xc3')
    running.step()


def test_a_line_seen_half_written_is_still_sent_once_it_is_complete(running):
    line = json.dumps(
        {
            "seq": 1,
            "session": SESSION,
            "mode": "shadow",
            "data": "real-time",
            "kind": "alert",
            "strategy": None,
            "payload": {"level": "critical", "what": "the node stopped", "why": "test"},
        }
    )
    running.raw(line[:60])
    running.step()
    assert running.ntfy.sent == []
    running.raw(line[60:] + "\n")
    running.step(3)
    assert running.ntfy.ids() == [f"{SESSION}-1"]


# --- it only reads the node's files ---------------------------------------------------------------


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).parts[0] != "alerts"
    }


def test_it_never_writes_outside_its_own_folder(rig):
    rig.step()
    rig.state()
    rig.beat()
    rig.kill_marker("2026-11-27T15:00:05+00:00")
    (rig.root / "kill-symbols.json").write_text('["SPY"]')
    (rig.root / "commands").mkdir()
    (rig.root / "commands" / "c1.json").write_text('{"action": "pause"}')
    for _ in range(3):
        rig.critical()
        rig.warning()
        rig.fill()
    rig.raw(GARBAGE + "\n")
    rig.fill(session=NEXT_SESSION)
    rig.port.up = False
    before = snapshot(rig.root)
    dirs_before = sorted(str(p.relative_to(rig.root)) for p in rig.root.rglob("*") if p.is_dir())
    for i in range(40):
        rig.ntfy.down = i % 7 == 3
        if i == 10:
            request_ack(rig.root, f"{SESSION}-1")
        if i == 20:
            rig.port.up = True
        if i == 30:
            request_ack(rig.root)
        rig.step(tick=17)
    rig.alerter()
    rig.step(5, tick=17)
    assert rig.ntfy.sent, "the scenario should have sent something"
    assert snapshot(rig.root) == before
    dirs_after = sorted(
        str(p.relative_to(rig.root))
        for p in rig.root.rglob("*")
        if p.is_dir() and p.relative_to(rig.root).parts[0] != "alerts"
    )
    assert dirs_after == [d for d in dirs_before if not d.startswith("alerts")]
    assert not list(rig.root.parent.rglob("*.tmp"))


# --- status ---------------------------------------------------------------------------------------


def test_status_is_empty_before_the_first_pass(rig):
    assert status(rig.root) == {}


def test_status_shows_the_last_pass_and_what_is_open_and_pending(running):
    cid = running.critical()
    running.step()
    running.ntfy.down = True
    wid = running.warning()
    running.step(tick=5)
    state = status(running.root)
    assert state["last_pass"] == running.clock.t.isoformat()
    assert list(state["open"]) == [cid]
    item = state["open"][cid]
    assert item["title"] == "PAPER (shadow) the node stopped"
    assert item["count"] == 1
    assert item["first"] == (running.clock.t - timedelta(seconds=5)).isoformat()
    assert [p["id"] for p in state["pending"]] == [wid]
    assert state["pending"][0]["title"] == "PAPER (shadow) auto-pause"


def test_what_was_sent_is_logged_in_the_alerts_folder(running):
    cid = running.critical()
    running.step()
    running.step(tick=REPEAT)
    request_ack(running.root, cid)
    running.step()
    records = [
        json.loads(line)
        for line in (running.root / "alerts" / "sent.jsonl").read_text().splitlines()
    ]
    assert [(r["event"], r["id"]) for r in records] == [
        ("sent", cid),
        ("repeated", cid),
        ("acknowledged", cid),
    ]


# --- the CLI --------------------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """`p2p alerts ...` in an empty folder, with settings whose node root is under tmp_path."""
    settings = make_settings(research={"db_path": "data/research.db"})
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings)
    monkeypatch.chdir(tmp_path)
    for name in ("NTFY_SERVER", "NTFY_TOPIC", "NTFY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    root = kill.node_root(settings, tmp_path)
    assert root == tmp_path.resolve() / "data" / "node" / "paper"
    return SimpleNamespace(root=root, settings=settings, run=lambda *a: CliRunner().invoke(app, a))


def test_cli_status_before_any_pass(cli):
    result = cli.run("alerts", "status")
    assert result.exit_code == 1
    assert "hasn't run yet" in result.output


def test_cli_status_after_a_pass(cli):
    ntfy, clock = FakeNtfy(), Clock()
    cli.root.mkdir(parents=True)
    alerter = Alerter(cli.root, cli.settings, ntfy, now=clock)  # type: ignore[arg-type]
    alerter.step()
    result = cli.run("alerts", "status")
    assert result.exit_code == 0
    assert f"last pass {START.isoformat()}" in result.output
    assert "Nothing unacknowledged." in result.output

    kill.write_marker(cli.root, START)
    alerter.step()
    ntfy.down = True
    (cli.root / "kill.json").write_text(json.dumps({"at": "later"}))
    alerter.step()
    result = cli.run("alerts", "status")
    assert result.exit_code == 0
    assert f"UNACKNOWLEDGED  kill-{START.isoformat()}  PAPER kill fired  (sent 1x" in result.output
    assert "NOT YET DELIVERED  kill-later  PAPER kill fired" in result.output
    assert "Nothing unacknowledged." not in result.output


@pytest.mark.parametrize(("args", "body"), [((), "all"), (("2026-11-27-heartbeat",), None)])
def test_cli_ack_leaves_a_note_the_alerter_picks_up(cli, args, body):
    result = cli.run("alerts", "ack", *args)
    assert result.exit_code == 0
    expected = body or args[0]
    assert f"Acknowledged: {expected}" in result.output
    (note,) = (cli.root / "alerts" / "acks").glob("*.txt")
    assert note.read_text() == expected
    written = [p for p in cli.root.rglob("*") if p.is_file()]
    assert written == [note]


def test_cli_ack_stops_a_running_alerters_repeats(cli):
    ntfy, clock = FakeNtfy(), Clock()
    kill.write_marker(cli.root, START)
    alerter = Alerter(cli.root, cli.settings, ntfy, now=clock)  # type: ignore[arg-type]
    alerter.step()
    assert len(ntfy.sent) == 1
    assert cli.run("alerts", "ack", ntfy.sent[0].id).exit_code == 0
    clock.tick(REPEAT)
    alerter.step()
    assert len(ntfy.sent) == 1


@pytest.mark.parametrize("command", ["run", "test"])
@pytest.mark.parametrize("env", [{}, {"NTFY_SERVER": "https://ntfy.example.test"}])
def test_cli_run_and_test_need_the_ntfy_settings(cli, monkeypatch, command, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)  # a reserved test name, and still no topic: never used
    result = cli.run("alerts", command)
    assert result.exit_code == 1
    assert "ERROR" in result.output
    assert "NTFY_SERVER and NTFY_TOPIC" in result.output
    assert "Alerts running" not in result.output and "sent:" not in result.output
    assert not (cli.root / "alerts").exists()


@pytest.mark.parametrize("command", ["run", "test"])
def test_cli_run_and_test_need_the_alert_timings(tmp_path, monkeypatch, command):
    settings = make_settings(alerts={}, research={"db_path": "data/research.db"})
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings)
    monkeypatch.chdir(tmp_path)
    # A reserved name that resolves nowhere, and urlopen is patched to refuse: the command must
    # stop on the missing timings before it would send anything.
    monkeypatch.setenv("NTFY_SERVER", "https://ntfy.example.test")
    monkeypatch.setenv("NTFY_TOPIC", "p2p-test")
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    result = CliRunner().invoke(app, ["alerts", command])
    assert result.exit_code == 1
    assert "sent:" not in result.output and "Alerts running" not in result.output
    assert "alerts.heartbeat_critical_seconds" in result.output
    assert "alerts.critical_repeat_seconds" in result.output

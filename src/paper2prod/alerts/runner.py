"""The alerter: a long-running process beside the node, so a dead node can still be reported.

Each pass (about once a second) it:

1. reads new lines from the node's event logs, from a saved position, and sends each alert once;
2. while a session is open (started today and not closed), checks the node's heartbeat and that
   the gateway's port answers;
3. raises "kill fired" when the kill script's marker appears;
4. repeats every unacknowledged critical alert at ``alerts.critical_repeat_seconds``, and stops
   when it is acknowledged, from the phone's Acknowledge button or with ``p2p alerts ack``.

It reads the node's files and never writes them. If ntfy can't be reached, the alert stays
queued and is tried again; nothing here can slow or stop the node or the kill script.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from paper2prod.alerts import rules
from paper2prod.alerts.ntfy import Ntfy, NtfyError
from paper2prod.alerts.rules import Alert
from paper2prod.calendar import TradingCalendar
from paper2prod.config import Settings

ACK_POLL_SECONDS = 10  # ntfy allows a request every 5s; only polled while something is open
RETRY_SECONDS = 30  # after ntfy couldn't be reached, before trying again
COALESCE_OVER = 3  # more info or warning alerts of one kind than this go out as one message
RESERVED_FOR_CRITICAL = 20  # of a daily limit, kept back for critical alerts and repeats
STARTING_ALLOWANCE_SECONDS = 300  # a node that is starting up or shutting down doesn't tick


class AlertError(Exception):
    """The alerter can't start; the message says why."""


def _read(path: Path) -> dict[str, Any] | None:
    """A JSON object from a file, or None if it is missing, unreadable or anything else."""
    try:
        data = json.loads(path.read_bytes().decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def request_ack(root: Path, alert_id: str = "all") -> None:
    """``p2p alerts ack``: leave a note the running alerter picks up on its next pass."""
    folder = root / "alerts" / "acks"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}.txt").write_text(alert_id)


@dataclass
class Alerter:
    root: Path  # the node's folder, data/node/paper
    settings: Settings
    ntfy: Ntfy
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    port_open: Callable[[str, int], bool] | None = None
    fx_root: Path | None = None  # the forex node's folder, data/node/paper-fx, when watched

    def __post_init__(self) -> None:
        missing = self.settings.alerts.missing()
        if missing:
            raise AlertError("set these before alerts can run: " + ", ".join(missing))
        self.folder = self.root / "alerts"
        self.calendar = TradingCalendar.from_settings(self.settings)
        saved = _read(self.folder / "state.json")
        # No saved state (never run, or the file is unreadable): don't replay old events.
        self._first_run = saved is None
        saved = saved or {}

        def kept(name: str, kind: type, default: Any) -> Any:
            value = saved.get(name)
            return value if isinstance(value, kind) else default

        # event log file name -> complete lines already handled
        self.cursor: dict[str, int] = kept("cursor", dict, {})
        # alert ID -> {level, title, text, first, last_sent, count}: critical, unacknowledged
        self.open: dict[str, dict[str, Any]] = kept("open", dict, {})
        self.pending: list[dict[str, Any]] = kept("pending", list, [])  # not yet delivered
        self.seen: list[str] = kept("seen", list, [])  # one-off alert IDs already raised
        # what is down right now -> the ID of the alert raised for this outage
        self.outage: dict[str, str] = kept("outage", dict, {})
        self.ack_since: str = kept("ack_since", str, "12h")
        self.sent_on: str = kept("sent_on", str, "")
        self.sent_today: int = kept("sent_today", int, 0)
        self._retry_at: datetime | None = None
        self._sizes: dict[str, int] = {}  # event files as last read: unchanged ones are skipped
        self._last_poll: datetime | None = None

    # --- one pass ---------------------------------------------------------------------------------

    def step(self) -> None:
        """One pass. A part that fails is skipped this time and never stops the others."""
        now = self.now()
        # The forex log first: the stock read is what ends the first run's "don't replay".
        for part in (self._read_fx_events, self._read_events, self._watch_kill):
            self._safely(part)
        self._safely(self._watch_session, now)
        self._safely(self._watch_fx_session, now)
        self._safely(self._take_acks, now)
        self._safely(self._deliver, now)
        self._safely(self._save, now)

    def _safely(self, part, *args) -> None:
        try:
            part(*args)
        except Exception as exc:
            self._log({"event": "error", "in": part.__name__, "why": repr(exc)})

    def _raise(self, alert: Alert) -> None:
        if alert.id in self.open or any(p["id"] == alert.id for p in self.pending):
            return
        self.pending.append(
            {"id": alert.id, "level": alert.level, "title": alert.title, "text": alert.text}
        )

    def _once(self, alert: Alert) -> None:
        if alert.id not in self.seen:
            self.seen = [*self.seen[-200:], alert.id]
            self._raise(alert)

    def _read_fx_events(self) -> None:
        """The forex node's event log, read the same way as the stock node's."""
        if self.fx_root is not None:
            self._read_log(self.fx_root / "events", "fx/", rules.from_fx_event)

    def _read_events(self) -> None:
        self._read_log(self.root / "events", "", rules.from_event)
        self._first_run = False

    def _read_log(self, folder: Path, prefix: str, to_alert) -> None:
        files = sorted(folder.glob("*.jsonl")) if folder.exists() else []
        for file in files:
            path, name = file, prefix + file.name
            try:
                size = path.stat().st_size
                if self._sizes.get(name) == size and name in self.cursor:
                    continue  # nothing was appended since the last pass
                text = path.read_bytes().decode("utf-8", "replace")
                self._sizes[name] = size
            except OSError:
                continue
            # Only lines the node has finished writing: one seen half-written would be
            # counted as handled and its alert never sent.
            lines = text.split("\n")[:-1]
            done = self.cursor.get(name)
            if done is None:
                # First sight of this file. On the alerter's very first run, history is not
                # replayed to the phone; after that, a new session's file is read from its start.
                done = len(lines) if self._first_run else 0
            if done > len(lines):
                done = 0  # the file is shorter than before: it was replaced, so read it again
            for line in lines[done:]:
                try:
                    alert = to_alert(json.loads(line))
                except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                    alert = None
                if alert is not None:
                    self._raise(alert)
            self.cursor[name] = len(lines)
        # Old sessions' files are never appended to again: forget cursors of files that are
        # gone (this log's only: the other node's cursors carry its own prefix).
        names = {prefix + f.name for f in files}
        mine = (lambda k: k.startswith(prefix)) if prefix else (lambda k: "/" not in k)
        self.cursor = {k: v for k, v in self.cursor.items() if not mine(k) or k in names}

    def _watch_session(self, now: datetime) -> None:
        """While today's session is open: the node's heartbeat, and the gateway's port."""
        state = _read(self.root / "state.json") or {}
        session = state.get("session")
        today = self.calendar.to_exchange(now).date().isoformat()
        if not isinstance(session, str) or state.get("closed") is not False or session != today:
            # No session open today (a session left unclosed on an earlier day is the node's
            # restart to deal with, not an outage now): whatever was down is no longer watched.
            # (The stock node's own outages only: the forex node's are watched separately.)
            for what in [w for w in self.outage if not w.startswith("fx-")]:
                self._recovered(what, None)
            return
        beat = _read(self.root / "heartbeat.json") or {}
        since, silent = "none", None
        if beat.get("session") == session:
            try:
                silent = (now - datetime.fromisoformat(beat["ts"])).total_seconds()
                since = str(beat["ts"])
            except (KeyError, ValueError, TypeError):
                silent = None
        limit = self.settings.alerts.heartbeat_critical_seconds
        if beat.get("phase") in ("starting", "closing"):
            # Nothing ticks while the engine connects or shuts down: that isn't a dead node.
            limit = max(limit, STARTING_ALLOWANCE_SECONDS)
        if silent is None or silent > limit:
            self._down("heartbeat", rules.heartbeat_lost(session, since, silent))
        else:
            self._recovered("heartbeat", rules.heartbeat_back(session, since))
        if self.port_open is not None:
            paper = self.settings.ibkr.paper
            if not self.port_open(paper.host, paper.port):
                where = f"{paper.host}:{paper.port}"
                self._down("gateway", rules.gateway_down(session, where, now.isoformat()))
            else:
                self._recovered("gateway", rules.gateway_back(session, now.isoformat()))

    def _watch_fx_session(self, now: datetime) -> None:
        """While the forex node's session is open: its heartbeat. A forex day is named by the
        date it closes on, so "open" is read from the node's own files: its state says the
        session hasn't closed, and its snapshot says when the forex day ends."""
        if self.fx_root is None:
            return
        state = _read(self.fx_root / "state.json") or {}
        session = state.get("session")
        snap = _read(self.fx_root / "snapshot.json") or {}
        try:
            if snap.get("session") != session:
                raise ValueError("no snapshot for this session")
            over = now > datetime.fromisoformat(str(snap.get("close")))
        except (TypeError, ValueError):
            # No snapshot to say when the forex day ends (it may never have been written): the
            # session is still watched, for the two days around the date it is named by.
            try:
                named = datetime.fromisoformat(str(session)).date()
                over = abs((now.date() - named).days) > 1
            except (TypeError, ValueError):
                over = True
        if not isinstance(session, str) or state.get("closed") is not False or over:
            self._recovered("fx-heartbeat", None)
            return
        beat = _read(self.fx_root / "heartbeat.json") or {}
        since, silent = "none", None
        if beat.get("session") == session:
            try:
                silent = (now - datetime.fromisoformat(beat["ts"])).total_seconds()
                since = str(beat["ts"])
            except (KeyError, ValueError, TypeError):
                silent = None
        limit = self.settings.alerts.heartbeat_critical_seconds
        if beat.get("phase") in ("starting", "closing"):
            limit = max(limit, STARTING_ALLOWANCE_SECONDS)
        if silent is None or silent > limit:
            self._down("fx-heartbeat", rules.fx_heartbeat_lost(session, since, silent))
        else:
            self._recovered("fx-heartbeat", rules.fx_heartbeat_back(session, since))

    def _down(self, what: str, alert: Alert) -> None:
        """Raise one alert for this outage; later passes of the same outage raise nothing."""
        if what not in self.outage:
            self.outage[what] = alert.id
            self._raise(alert)

    def _recovered(self, what: str, back: Alert | None) -> None:
        """It answers again: stop repeating that outage's alert, and say so if it was sent."""
        alert_id = self.outage.pop(what, None)
        if alert_id is None:
            return
        was_sent = self.open.pop(alert_id, None) is not None
        self.pending = [p for p in self.pending if p["id"] != alert_id]
        if was_sent and back is not None:
            self._raise(back)

    def _watch_kill(self) -> None:
        path = self.root / "kill.json"
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return  # no marker: the kill script hasn't run
        # Named by the marker's own time when it can be read, else by when the file changed:
        # either way one kill gives one alert, however many passes see it.
        at = (_read(path) or {}).get("at")
        self._once(rules.kill_fired(str(at or f"file changed {stamp}")))

    def _take_acks(self, now: datetime) -> None:
        local: set[str] = set()
        folder = self.folder / "acks"
        for note in sorted(folder.glob("*.txt")) if folder.exists() else []:
            try:
                local.add(note.read_text().strip())
                note.unlink()
            except OSError:
                continue
        # "all" is only honoured from this machine (`p2p alerts ack`). From the phone's topic
        # an acknowledgement must name the alert: anyone who knows the topic can post there.
        acked = set(self.open) if "all" in local else local
        due = self._last_poll is None or (now - self._last_poll).total_seconds() >= ACK_POLL_SECONDS
        if self.open and due:
            self._last_poll = now
            try:
                from_phone, self.ack_since = self.ntfy.acknowledged(self.ack_since)
                acked |= from_phone
            except NtfyError:
                pass  # tried again at the next poll
        for alert_id in acked & set(self.open):
            self._log({"event": "acknowledged", "id": alert_id, "at": now.isoformat()})
            self.open.pop(alert_id)

    def _budget_left(self, now: datetime) -> int | None:
        """Messages left today under ``alerts.max_messages_per_day`` (None: no limit set)."""
        cap = self.settings.alerts.max_messages_per_day
        if cap is None:
            return None
        day = now.date().isoformat()
        if self.sent_on != day:
            self.sent_on, self.sent_today = day, 0
        return cap - self.sent_today

    def _deliver(self, now: datetime) -> None:
        if self._retry_at is not None and now < self._retry_at:
            return  # ntfy was unreachable a moment ago: don't hammer it every second
        # Critical alerts first, whatever order they arrived in.
        self.pending.sort(key=lambda item: item["level"] != "critical")
        # Many of one kind at once (a strategy blocked in a loop, a burst of fills) go out as
        # one message, so a flood can't use up the day's allowance or bury a critical alert.
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in self.pending:
            if item["level"] != "critical":
                groups.setdefault((item["level"], item["title"]), []).append(item)
        merged: list[dict[str, Any]] = []
        for item in self.pending:
            group = groups.get((item["level"], item["title"]), [])
            if item["level"] == "critical" or len(group) <= COALESCE_OVER:
                merged.append(item)
            elif item is group[0]:
                merged.append(
                    {
                        **group[-1],
                        "text": f"{len(group)} of these in a row. The latest: {group[-1]['text']}",
                        "covers": [g["id"] for g in group],
                    }
                )
        still: list[dict[str, Any]] = []
        failed = False
        for item in merged:
            left = self._budget_left(now)
            saving = left is not None and left <= RESERVED_FOR_CRITICAL
            if item["level"] != "critical" and saving:
                self._log({"event": "dropped: daily message limit", "id": item["id"]})
                continue
            if failed or not self._send(item, now):
                failed = True
                covered = set(item.get("covers") or [item["id"]])
                still.extend(p for p in self.pending if p["id"] in covered)
                continue
            if item["level"] == "critical":
                self.open[item["id"]] = {**item, "first": now.isoformat(), "count": 1} | {
                    "last_sent": now.isoformat()
                }
        self.pending = still
        every = self.settings.alerts.critical_repeat_seconds
        for item in self.open.values():
            if failed:
                break
            last = datetime.fromisoformat(item["last_sent"])
            if (now - last).total_seconds() >= every:
                if self._send(item, now, repeat=True):
                    item["last_sent"] = now.isoformat()
                    item["count"] += 1
                else:
                    failed = True
        self._retry_at = now + timedelta(seconds=RETRY_SECONDS) if failed else None

    def _send(self, item: dict[str, Any], now: datetime, *, repeat: bool = False) -> bool:
        # Room is kept for the marker, so a long title can't push it past ntfy's limit.
        title = item["title"][:160] + (" (still unacknowledged)" if repeat else "")
        try:
            self.ntfy.publish(item["level"], title, item["text"], alert_id=item["id"])
        except NtfyError as exc:
            if self._retry_at is None:  # logged when it starts failing, not on every retry
                self._log({"event": "not sent", "id": item["id"], "why": str(exc)})
            return False
        self.sent_today += 1
        self._log(
            {"event": "repeated" if repeat else "sent", "id": item["id"], "level": item["level"]}
            | {"at": now.isoformat(), "title": item["title"]}
        )
        return True

    def _log(self, record: dict[str, Any]) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with (self.folder / "sent.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass  # a full disk must not stop the alerts themselves

    def _save(self, now: datetime) -> None:
        _write(
            self.folder / "state.json",
            {
                "cursor": self.cursor,
                "open": self.open,
                "pending": self.pending,
                "seen": self.seen,
                "outage": self.outage,
                "ack_since": self.ack_since,
                "sent_on": self.sent_on,
                "sent_today": self.sent_today,
                "last_pass": now.isoformat(),
            },
        )


def status(root: Path) -> dict[str, Any]:
    """What ``p2p alerts status`` shows: when the alerter last ran, and what is unacknowledged."""
    return _read(root / "alerts" / "state.json") or {}

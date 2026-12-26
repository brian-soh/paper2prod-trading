"""What the monitor's screens show, built from the files the node, the kill script and the
alerter leave behind. Nothing here writes anything, and nothing here talks to the node.

Two rules shape every value:

- **Stale numbers never look live.** The view says whether the node is reporting (``live``),
  silent (``stale``), finished for the day (``closed``) or has never run (``none``), and when
  its numbers were taken (``as_of``). The templates dim everything that isn't live.
- **Missing is not zero.** A file that is absent or unreadable gives ``None``, shown as "no
  data", never a 0 that could be taken for a real figure.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from paper2prod import kill
from paper2prod.alerts.runner import STARTING_ALLOWANCE_SECONDS
from paper2prod.calendar import TradingCalendar
from paper2prod.config import RiskConfig, Settings
from paper2prod.node import reconcile
from paper2prod.node.events import read_events, verify
from paper2prod.node.state import NodeDirs

EVENTS_SHOWN = 40
FX_EVENTS_SHOWN = 20
UNREADABLE = "unreadable"  # stands for a session in a reconciliation file that can't be read
SESSIONS_SHOWN = 12  # finished sessions in the results chart
PHASE_ALLOWANCE_SECONDS = 300  # a node that is starting up or shutting down doesn't tick
CLOCK_SLACK_SECONDS = 5  # a heartbeat this far ahead of our clock is still "now"
PROBE_SECONDS = 2  # the gateway port is probed at most this often
KILL_REPORT_SECONDS = 60  # a kill started from here should have left its report by now
KILL_RECENT_SECONDS = 600  # for this long, a kill's result comes before the form
ALERTER_SECONDS = 60  # it saves on every pass, about once a second; a slow send may delay one
MINUS = chr(0x2212)  # a real minus sign, not a hyphen

# What Ops takes over from the Paper view, for the band, the sidebar and the header.
OPS_FROM_PAPER = (
    *("env", "status", "live", "health", "kill", "now", "tz"),
    *("strategies", "forex", "needs"),
)

STATE_LABELS = {
    "running": ("Running", "good"),
    "waiting": ("Waiting", "info"),
    "paused": ("Paused", "muted"),
    "auto-paused": ("Auto-paused", "warning"),
    "halted": ("Halted", "serious"),
}


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_bytes().decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _format(when: datetime, fmt: str) -> str:
    # Windows' strftime has no %-d (the day without a leading zero), so fill it in first.
    return when.strftime(fmt.replace("%-d", str(when.day)))


def _dec(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except (InvalidOperation, ValueError):
        return None


def usd(value: Any, *, signed: bool = False) -> str:
    """US$1,234.50; with ``signed`` always a + or a real minus sign."""
    d = _dec(value)
    if d is None:
        return "—"
    body = f"US${abs(d):,.2f}"
    if d < 0:
        return MINUS + body
    return ("+" if signed and d > 0 else "") + body


def pct(value: Any, *, signed: bool = False) -> str:
    d = _dec(value)
    if d is None:
        return "—"
    body = f"{abs(d) * 100:.1f}%"
    if d < 0:
        return MINUS + body
    return ("+" if signed and d > 0 else "") + body


def tone_of(value: Any) -> str:
    d = _dec(value)
    return "muted" if d is None or d == 0 else ("gain" if d > 0 else "loss")


def ago(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, s = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {s:02d}s"
    hours, m = divmod(minutes, 60)
    return f"{hours}h {m:02d}m"


def _total(value: Any) -> int | str:
    """How many, from a count or a table of counts by reason."""
    try:
        return sum(int(v) for v in value.values()) if isinstance(value, dict) else int(value or 0)
    except (TypeError, ValueError):
        return "—"


def mask(account: str | None) -> str:
    if not account:
        return "account not set"
    return account[:2] + "•••" + account[-4:] if len(account) > 6 else account[:2] + "•••"


# IBKR account IDs: up to three letters and digits (DU1234567, DUM123456, U1234567, F1234567),
# and whatever else ``ibkr.paper.account_id`` accepts.
ACCOUNT_ID = re.compile(r"\b(?:[A-Z]{1,3}\d{4,}|DU(?=[A-Z]*\d)[A-Z0-9]+)\b")


def masked(text: Any) -> str:
    """A saved check's detail names the account in full; no page does."""
    return ACCOUNT_ID.sub(lambda m: mask(m.group()), str(text or ""))


class Reader:
    """Builds the views. One per app; every call reads the files afresh."""

    def __init__(
        self,
        settings: Settings,
        base: Path,
        *,
        risk: Callable[[], RiskConfig | None],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        port_open: Callable[[str, int], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.root = kill.node_root(settings, base)
        self.dirs = NodeDirs(self.root)
        # The forex node is a second process with its own folder beside the stock node's.
        self.fx_dirs = NodeDirs(self.root.parent / "paper-fx")
        self.calendar = TradingCalendar.from_settings(settings)
        self.risk = risk
        self.now = now
        self.port_open = port_open
        self._probe: tuple[float, bool] | None = None
        # One entry per file, so the two nodes don't push each other out.
        self._events_cache: dict[str, tuple[Any, list[dict[str, Any]], str | None]] = {}
        self._chain_cache: dict[str, tuple[Any, dict[str, Any]]] = {}
        self._recon_cache: dict[str, tuple[Any, str | None]] = {}
        self.folder = self.root.parents[1] / "monitor"

    # --- small pieces -------------------------------------------------------------------------

    def clock(self, when: datetime | str | None, fmt: str = "%H:%M") -> str:
        if when is None:
            return "—"
        try:
            when = datetime.fromisoformat(when) if isinstance(when, str) else when
            if not isinstance(when, datetime) or when.tzinfo is None:
                return "—"
            return _format(self.calendar.to_display(when), fmt)
        except (ValueError, TypeError, OverflowError):
            return "—"

    def env(self, snap: dict[str, Any] | None) -> dict[str, Any]:
        """The PAPER band at the top of every page."""
        paper = self.settings.ibkr.paper
        risk = self._risk()
        capital = risk.account.sizing_capital if risk is not None else None
        shadow = bool(snap) and snap.get("mode") == "shadow"
        return {
            "name": "PAPER",
            "account": mask(paper.account_id),
            "port": paper.port,
            "capital": usd(capital) if capital is not None else "not set",
            "shadow": shadow,
            "note": (
                "SHADOW: nothing is sent to IBKR; fills are simulated"
                if shadow
                else "Paper fills are simulated by IBKR"
            ),
        }

    def _band(self, status: str, snap: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Each node by name, with what its open session does with an order. Named on the band
        so that one node in shadow can't be read as both."""
        rows = [("Stocks", status, snap)]
        if self.fx_dirs.root.exists():
            try:
                fx = self._fx_status(self.now())
                rows.append(("Forex", fx["status"], fx["snap"]))
            except Exception:
                rows.append(("Forex", "stale", None))
        out = []
        for name, state, seen in rows:
            shadow = bool(seen) and seen.get("mode") == "shadow"
            if state not in ("live", "stale"):
                mode, short, shadow = "no session open", "no session open", False
            elif not seen:
                mode, short, shadow = "no figures yet", "no figures yet", False
            elif shadow:
                mode, short = "SHADOW: nothing is sent to IBKR; fills are simulated", "SHADOW"
            else:
                mode = "orders go to the paper account. Paper fills are simulated by IBKR"
                short = "paper orders"
            row = {"name": name, "mode": mode, "short": short, "shadow": shadow}
            out.append(row | {"silent": state == "stale"})
        return out

    def _risk(self) -> RiskConfig | None:
        try:
            return self.risk()
        except Exception:
            return None

    def _events(
        self, session: str | None, dirs: NodeDirs | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Today's events (oldest first) and why they can't be trusted, if they can't. The file
        is only parsed again when it has changed, however often the page polls."""
        if not session:
            return [], None
        dirs = dirs or self.dirs
        try:
            path = dirs.events(date.fromisoformat(session))
            stat = path.stat()
        except (ValueError, OSError):
            return [], None
        key, slot = (str(path), stat.st_mtime_ns, stat.st_size), str(dirs.root)
        cached = self._events_cache.get(slot)
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
        try:
            events, problem = [e for e in read_events(path) if isinstance(e, dict)], None
        except Exception as exc:  # edited, cut short, not text, absurdly nested: all "untrusted"
            events, problem = [], f"{type(exc).__name__}: {str(exc)[:200]}"
        self._events_cache[slot] = (key, events, problem)
        return events, problem

    def _feed(self, events: list[dict[str, Any]], limit: int) -> list[dict[str, str]]:
        """The newest events first, without the per-bar signal values: they would push
        everything else off the feed."""
        kept = [e for e in events if e.get("kind") != "signal"][-limit:]
        return [self.describe(e) for e in reversed(kept)]

    # --- the monitor page ---------------------------------------------------------------------

    def _age(self, stamp: Any, now: datetime) -> float | None:
        """Seconds since an ISO timestamp, or None if it can't be read. Never raises."""
        try:
            when = datetime.fromisoformat(stamp)
            if when.tzinfo is None:
                return None
            return (now - when).total_seconds()
        except (TypeError, ValueError):
            return None

    def _status(self, now: datetime) -> dict[str, Any]:
        """Whether the node is reporting, and the files that say so. One place decides."""
        snap = _read(self.dirs.snapshot)
        state = _read(self.dirs.state) or {}
        beat = _read(self.dirs.heartbeat) or {}
        session = state.get("session") if isinstance(state.get("session"), str) else None
        today = self.calendar.to_exchange(now).date()
        open_now = session == today.isoformat() and state.get("closed") is False
        limit = self.settings.monitor.heartbeat_stale_seconds
        beat_age = self._age(beat.get("ts"), now) if beat.get("session") == session else None
        phase = beat.get("phase") if beat.get("phase") in ("starting", "closing") else "running"
        # While the engine connects or shuts down nothing ticks: allow for that, but not for
        # ever. A node that died while starting is as dead as any other.
        allowed = max(limit, PHASE_ALLOWANCE_SECONDS) if phase != "running" else limit
        # A snapshot from another session is history, never today's numbers.
        if snap is not None and snap.get("session") != session:
            snap = None
        snap_age = self._age(snap.get("as_of"), now) if snap else None
        why = None
        if snap is None and not session:
            status = "none"
        elif not open_now:
            status = "closed"
        elif beat_age is None:
            status, why = "stale", "the node has written no heartbeat for this session"
        elif beat_age > allowed:
            status, why = "stale", "the node has stopped reporting"
        elif beat_age < -CLOCK_SLACK_SECONDS:
            status, why = "stale", "the node's heartbeat is ahead of this clock"
        elif snap is not None and (snap_age is None or snap_age > allowed):
            # The node is beating but its figures have stopped: they are old, so say so.
            status, why = "stale", "the node is running but its figures have stopped updating"
        else:
            status = "live"
        return {
            "status": status,
            "why": why,
            "snap": snap,
            "state": state,
            "beat": beat,
            "session": session,
            "today": today,
            "beat_age": beat_age,
            "snap_age": snap_age,
            "phase": phase,
            "limit": limit,
            # The last session never reached its close, and it wasn't today: the node died.
            "unclosed": session if state.get("closed") is False and not open_now else None,
        }

    def _open_nodes(self) -> dict[str, str]:
        """Each node's status by name, whatever its files hold."""
        try:
            stock = self._status(self.now())["status"]
        except Exception:
            stock = "stale"
        return {"stock": stock, "forex": self._forex_state()}

    def unreached(self) -> dict[str, str]:
        """The nodes a command can't reach now, and why: "silent" (its session is open but it
        doesn't answer) or "idle" (no session open). A node that never ran here isn't named."""
        why = {"stale": "silent", "closed": "idle"}
        return {n: why[s] for n, s in self._open_nodes().items() if s in why}

    def stamp(self, when: datetime | str | None) -> str:
        """A time to the second, with its date when that isn't today."""
        full = self.clock(when, "%b %-d %H:%M:%S")
        today = self.clock(self.now(), "%b %-d ")
        return full.removeprefix(today)

    def _alerter(self) -> dict[str, Any]:
        """Whether the alerter is running. It is a program of its own, and without it nothing
        reaches the phone, not even that a node died: while a session is open, that is a fault."""
        saved = _read(self.root / "alerts" / "state.json")
        age = self._age((saved or {}).get("last_pass"), self.now())
        running = age is not None and abs(age) <= ALERTER_SECONDS
        if running:
            label = "running"
        elif saved is None:
            label = "never started"
        else:
            label = f"stopped {ago(age)} ago" if age is not None and age > 0 else "not running"
        session = any(s in ("live", "stale") for s in self._open_nodes().values())
        tone = "good" if running else "critical" if session else "muted"
        return {"running": running, "label": label, "tone": tone}

    def node_is_live(self) -> bool:
        try:
            return self._status(self.now())["status"] == "live"
        except Exception:
            return False

    # --- the forex node ---------------------------------------------------------------------------

    def _fx_status(self, now: datetime) -> dict[str, Any]:
        """Whether the forex node is reporting: the same test as the stock node's, on its own
        files. A forex day is named by the date it closes on, so "open now" is read from the
        node's own state and the close time in its snapshot, not from today's date."""
        snap = _read(self.fx_dirs.snapshot)
        state = _read(self.fx_dirs.state) or {}
        beat = _read(self.fx_dirs.heartbeat) or {}
        session = state.get("session") if isinstance(state.get("session"), str) else None
        if snap is not None and snap.get("session") != session:
            snap = None
        limit = self.settings.monitor.heartbeat_stale_seconds
        beat_age = self._age(beat.get("ts"), now) if beat.get("session") == session else None
        phase = beat.get("phase") if beat.get("phase") in ("starting", "closing") else "running"
        allowed = max(limit, PHASE_ALLOWANCE_SECONDS) if phase != "running" else limit
        snap_age = self._age(snap.get("as_of"), now) if snap else None
        over = None
        if snap is not None:
            try:
                over = now > datetime.fromisoformat(str(snap.get("close")))
            except (TypeError, ValueError):
                over = None
        open_now = bool(session) and state.get("closed") is False and over is not True
        why = None
        if not session:
            status = "none"
        elif not open_now:
            status = "closed"
        elif beat_age is None or beat_age > allowed or beat_age < -CLOCK_SLACK_SECONDS:
            status, why = "stale", "the forex node has stopped reporting"
        elif snap is not None and (snap_age is None or snap_age > allowed):
            status, why = "stale", "the forex node's figures have stopped updating"
        else:
            status = "live"
        return {
            "status": status,
            "why": why,
            "snap": snap,
            "state": state,
            "session": session,
            "beat_age": beat_age,
            "unclosed": session if state.get("closed") is False and over is True else None,
        }

    def forex_is_live(self) -> bool:
        try:
            return self._fx_status(self.now())["status"] == "live"
        except Exception:
            return False

    def _forex_state(self) -> str:
        """The forex node's status, or "none" when it has never run here."""
        if not self.fx_dirs.root.exists():
            return "none"
        try:
            return self._fx_status(self.now())["status"]
        except Exception:
            return "stale"

    # --- what needs the user, and past results ------------------------------------------------

    def _waiting(self, dirs: NodeDirs) -> str | None:
        """The session whose mismatch blocks the next one, if any. The files are only read again
        when their folder has changed: this is asked every second."""
        try:
            stamp = (dirs.root / "recon").stat().st_mtime_ns
        except OSError:
            return None
        slot = str(dirs.root)
        cached = self._recon_cache.get(slot)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            rec = reconcile.blocking(dirs)
            session = str(rec.session) if rec is not None else None
        except Exception:
            session = UNREADABLE
        self._recon_cache[slot] = (stamp, session)
        return session

    def _needs(self, state: dict[str, Any]) -> list[dict[str, str]]:
        """What waits for the user, as sentences with the place to deal with each. Read-only."""
        out = []

        def paused(states: dict[str, Any], where: str) -> list[tuple[str, str]]:
            found = states.get("autopaused")
            rows = found.items() if isinstance(found, dict) else []
            at = {k: v.get("at") if isinstance(v, dict) else None for k, v in rows}
            return [(str(k), self.clock(v, "%b %-d %H:%M") if v else where) for k, v in at.items()]

        for sid, at in paused(state, "an earlier session"):
            text = f"{sid} passed its auto-pause line ({at}). It opens nothing until you resume it."
            out.append({"text": text, "href": f"/paper#s-{sid}", "link": "Go to it"})
        if day := self._waiting(self.dirs):
            text = (
                "A saved reconciliation can't be read, so the next session can't start."
                if day == UNREADABLE
                else f"The {day} session didn't match IBKR. The next one can't start until you "
                "clear it."
            )
            out.append({"text": text, "href": "/ops#rec", "link": "Look at it on Ops"})
        if self.fx_dirs.root.exists():
            fx = _read(self.fx_dirs.state) or {}
            for sid, at in paused(fx, "an earlier session"):
                text = f"{sid} (forex) passed its auto-pause line ({at}). It opens nothing until "
                text += "you resume it on the laptop."
                out.append({"text": text, "href": "/ops#fx", "link": "See the command"})
            if day := self._waiting(self.fx_dirs):
                text = (
                    "A saved forex reconciliation can't be read, so its next session can't start."
                    if day == UNREADABLE
                    else f"The {day} forex session didn't match IBKR. The next one can't start "
                    "until you clear it on the laptop."
                )
                out.append({"text": text, "href": "/ops#fx", "link": "See the command"})
        alerter = self._alerter()
        if alerter["tone"] == "critical":
            text = f"The phone alerter isn't running ({alerter['label']}), so no alert reaches "
            text += "your phone. Start it on the laptop."
            out.append({"text": text, "href": "/ops#alerts-cmds", "link": "See the command"})
        alerts = (_read(self.root / "alerts" / "state.json") or {}).get("open")
        if isinstance(alerts, dict) and alerts:
            n, one = len(alerts), len(alerts) == 1
            if alerter["running"]:
                many = "alert is" if one else "alerts are"
                text = f"{n} critical {many} repeating on your phone until you acknowledge."
            else:
                many = "alert was" if one else "alerts were"
                text = f"{n} critical {many} open when the alerter stopped, so your phone no "
                text += "longer repeats " + ("it." if one else "them.")
            out.append({"text": text, "href": "/ops#al", "link": "Acknowledge"})
        return out

    def _history(self, state: dict[str, Any], money: Callable[..., str]) -> dict[str, Any] | None:
        """The last finished sessions' results, as bars and as a table. Shadow sessions and
        sessions with paper orders are marked apart, and never added together."""
        sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
        rows = []
        for day in sorted(sessions)[-SESSIONS_SHOWN:]:
            s = sessions[day] if isinstance(sessions[day], dict) else {}
            ran = s.get("strategies") if isinstance(s.get("strategies"), dict) else {}
            found = [_dec(r.get("result")) for r in ran.values() if isinstance(r, dict)]
            known = [d for d in found if d is not None]
            total = sum(known, Decimal(0)) if known and len(known) == len(ran) else None
            rows.append(
                {
                    "date": str(day),
                    "mode": str(s.get("mode") or "—"),
                    "shadow": s.get("mode") == "shadow",
                    "clean": s.get("clean") is True,
                    "reconciled": s.get("reconciled") is True,
                    "strategies": len(ran),
                    "amount": total,
                    "result": money(total, signed=True),
                    "tone": tone_of(total),
                }
            )
        if not rows:
            return None
        amounts = [r["amount"] for r in rows if r["amount"] is not None]
        top, low = max([Decimal(0), *amounts]), min([Decimal(0), *amounts])
        span = float(top - low) or 1.0
        zero = float(top) / span * 100
        for r in rows:
            size = float(abs(r["amount"] or 0)) / span * 100
            up = (r["amount"] or 0) >= 0
            r["top"], r["height"] = round(zero - size if up else zero, 1), round(size, 1)
            del r["amount"]
        return {
            "rows": rows,
            "zero": round(zero, 1),
            "high": money(top, signed=True) if top else None,
            "low": money(low, signed=True) if low else None,
            "both": len({r["shadow"] for r in rows}) > 1,
        }

    def forex(self) -> dict[str, Any] | None:
        """The forex node's panel on /paper, or None when no forex node has ever run here.
        Read-only. Every amount is in the account's base currency, as the node wrote it."""
        if not self.fx_dirs.root.exists():
            return None
        try:
            return self._forex(self.now())
        except Exception as exc:
            return {
                "status": "stale",
                "why": f"its files can't be read ({type(exc).__name__})",
                "has_data": False,
            }

    def _forex(self, now: datetime) -> dict[str, Any]:
        st = self._fx_status(now)
        snap, state = st["snap"], st["state"]
        view: dict[str, Any] = {
            "status": st["status"],
            "why": st["why"],
            "session": st["session"],
            "unclosed": st["unclosed"],
            "heartbeat": ago(st["beat_age"]) if st["beat_age"] is not None else "none",
            "has_data": snap is not None,
        }
        last = None
        sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
        if sessions:
            day = sorted(sessions)[-1]
            s = sessions[day] if isinstance(sessions[day], dict) else {}
            last = {
                "date": day,
                "mode": s.get("mode"),
                "clean": s.get("clean") is True,
                "reconciled": s.get("reconciled") is True,
                "flat": s.get("flat") is True,
                "residue": s.get("residue") if isinstance(s.get("residue"), dict) else {},
            }
        view["last_session"] = last
        cur = str((snap or {}).get("currency") or self.settings.base_currency)

        def money(value: Any, *, signed: bool = False) -> str:
            d = _dec(value)
            if d is None:
                return "—"
            sign = "+" if signed and d > 0 else ("\u2212" if d < 0 else "")
            return f"{sign}{cur} {abs(d):,.2f}"

        events, untrusted = self._events(st["session"], self.fx_dirs)
        view |= {
            "history": self._history(state, money),
            "events": self._feed(events, FX_EVENTS_SHOWN),
            "events_untrusted": untrusted,
        }
        if snap is None:
            return view

        def table(name: str) -> list[dict[str, Any]]:
            rows = snap.get(name)
            return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

        def mapping(name: str) -> dict[str, Any]:
            return snap.get(name) if isinstance(snap.get(name), dict) else {}

        def strategy(sid: str, s: dict[str, Any]) -> dict[str, Any]:
            depth, band = _dec(s.get("drawdown")), _dec(s.get("band"))
            window = s.get("window") if isinstance(s.get("window"), list) else []
            label, tone = STATE_LABELS.get(str(s.get("state")), (str(s.get("state")), "muted"))
            return {
                "id": str(sid),
                "state": str(s.get("state")),
                "state_label": label,
                "state_tone": tone,
                "pair": str(s.get("symbol")),
                "today": money(s.get("today"), signed=True),
                "tone": tone_of(s.get("today")),
                "position": s.get("position"),
                "fills": s.get("fills"),
                "blocked": s.get("blocked"),
                "shrinks": s.get("shrinks", "—"),
                "limit": money(s.get("budget")),
                "drawdown": pct(depth),
                "band": pct(band) if band is not None else "no band",
                "over": band is not None and depth is not None and depth <= band,
                "window": " to ".join(self.clock(w, "%a %H:%M") for w in window[:2]) or "—",
            }

        view |= {
            "killed": bool(snap.get("killed")),
            "risk_blocks": snap.get("risk_blocks", "—"),
            "mode": snap.get("mode"),
            "data": snap.get("data"),
            "currency": cur,
            "as_of": self.clock(snap.get("as_of"), "%b %-d %H:%M:%S"),
            "flatten": self.clock(snap.get("flatten"), "%a %H:%M"),
            "close": self.clock(snap.get("close"), "%a %H:%M"),
            "halted": snap.get("halted"),
            "over": view["status"] == "closed" and self._session_over(st["session"], self.fx_dirs),
            "flat": snap.get("flat") is True,
            "tiles": [
                {
                    "label": "Forex today, after costs",
                    "value": money(snap.get("day_result"), signed=True),
                    "tone": tone_of(snap.get("day_result")),
                },
                {"label": "Forex equity", "value": money(snap.get("equity")), "tone": "muted"},
                {
                    "label": "Leverage",
                    "value": f"{snap.get('leverage') or '—'} of {snap.get('max_leverage') or '—'}",
                    "tone": "muted",
                },
            ],
            "balances": [{"currency": c, "amount": str(v)} for c, v in mapping("balances").items()],
            "residue": [{"currency": c, "amount": str(v)} for c, v in mapping("residue").items()],
            "exposure": [
                {"currency": c, "value": money(v, signed=True)}
                for c, v in mapping("exposure").items()
            ],
            "strategies": [
                strategy(sid, s) for sid, s in mapping("strategies").items() if isinstance(s, dict)
            ],
            "positions": [
                {
                    "pair": str(p.get("symbol")),
                    "strategy": str(p.get("strategy")),
                    "units": p.get("units"),
                    "last": p.get("last") or "—",
                    "value": money(p.get("value")),
                }
                for p in table("positions")
            ],
            "orders": [
                {
                    "pair": str(o.get("symbol")),
                    "side": str(o.get("side")),
                    "units": o.get("units"),
                    "filled": o.get("filled"),
                    "type": str(o.get("type")),
                    "limit": str(o.get("limit") or "—"),
                    "status": str(o.get("status")),
                    "strategy": str(o.get("strategy")),
                }
                for o in table("orders")
            ],
        }
        return view

    def paper(self) -> dict[str, Any]:
        """The monitor page's view. If anything in the node's files can't be made sense of,
        the page still comes up, marked as not live, with the kill switch in reach."""
        try:
            return self._paper()
        except Exception as exc:
            return self._unreadable(exc)

    def _unreadable(self, exc: Exception) -> dict[str, Any]:
        now = self.now()
        why = f"the node's files can't be read ({type(exc).__name__}: {str(exc)[:120]})"
        stale = {"for": "unknown", "since": "unknown", "why": why}
        return {
            "status": "stale",
            "live": False,
            "env": self.env(None) | {"nodes": self._band("stale", None)},
            "needs": [],
            "history": None,
            "controls": "",
            "now": self.clock(now, "%H:%M:%S"),
            "tz": self.settings.display_timezone,
            "today": _format(self.calendar.to_display(now), "%a %b %-d"),
            "as_of": None,
            "stale_after": self.settings.monitor.heartbeat_stale_seconds,
            "stale": stale,
            "health": {
                "heartbeat": {"label": "unreadable", "tone": "critical"},
                "gateway": {"label": "not checked", "tone": "muted"},
                "data": {"label": "unknown", "tone": "muted"},
                "alerts": self._alerter(),
            },
            "session": self._session(now, None, self.calendar.to_exchange(now).date()),
            "halted": None,
            "over": False,
            "killed": False,
            "unclosed": None,
            "tiles": [],
            "strategies": [],
            "positions": [],
            "orders": [],
            "events": [],
            "events_untrusted": why,
            "last_session": None,
            "kill": self.kill_layers("stale", None),
            "has_data": False,
            "forex": self.forex(),
        }

    def _paper(self) -> dict[str, Any]:
        now = self.now()
        st = self._status(now)
        status, snap, state, beat = st["status"], st["snap"], st["state"], st["beat"]
        session, today, beat_age, limit = st["session"], st["today"], st["beat_age"], st["limit"]
        events, untrusted = self._events(session)
        same_day = session == today.isoformat()
        halt = state.get("halt") if isinstance(state.get("halt"), dict) else None
        halted = (snap or {}).get("halted") or (
            halt.get("reason") if halt and halt.get("session") == session else None
        )
        view: dict[str, Any] = {
            "status": status,
            "live": status == "live",
            "env": self.env(snap) | {"nodes": self._band(status, snap)},
            "needs": self._needs(state),
            "history": self._history(state, usd),
            "now": self.clock(now, "%H:%M:%S"),
            "tz": self.settings.display_timezone,
            "today": _format(self.calendar.to_display(now), "%a %b %-d"),
            # With its date whenever it isn't today's: yesterday's time must not read as today's.
            "as_of": (
                self.clock(snap.get("as_of"), "%H:%M:%S" if same_day else "%b %-d %H:%M:%S")
                if snap
                else None
            ),
            "stale_after": limit,
            "stale": None,
            "health": self._health(status, beat_age, snap, st["phase"])
            | self._fx_health()
            | {"alerts": self._alerter()},
            "session": self._session(now, snap, today),
            "halted": halted,
            # The last session's halt stays on record after the close, when it blocks nothing.
            "over": status == "closed" and self._session_over(session, self.dirs),
            "killed": bool((snap or {}).get("killed")),
            "unclosed": st["unclosed"],
            "tiles": self._tiles(snap, None if same_day else session),
            "strategies": self._strategies(snap, state),
            "positions": self._positions(snap),
            "orders": self._orders(snap, events),
            "events": self._feed(events, EVENTS_SHOWN),
            "events_untrusted": untrusted,
            "last_session": self._last_session(state),
            "kill": self.kill_layers(status, beat_age),
            "has_data": snap is not None,
            "forex": self.forex(),
        }
        # Which buttons each strategy has. The page swaps them only when this changes, so a note
        # being typed isn't wiped every second.
        marks = [f"{s['id']}|{s['can_pause']}|{s['can_resume']}" for s in view["strategies"]]
        if marks:
            view["controls"] = hashlib.sha256("\n".join(marks).encode()).hexdigest()[:12]
        if status == "stale":
            silent = beat_age if beat_age is not None and beat_age > limit else st["snap_age"]
            view["stale"] = {
                "for": ago(silent) if silent is not None else "unknown",
                "since": self.clock(beat.get("ts"), "%H:%M:%S") if beat.get("ts") else "never",
                "why": st["why"],
            }
        return view

    def _fx_health(self) -> dict[str, Any]:
        """The forex node's heartbeat for the health line; nothing when none has run here."""
        if not self.fx_dirs.root.exists():
            return {}
        try:
            st = self._fx_status(self.now())
        except Exception:
            return {"forex": {"label": "unreadable", "tone": "critical"}}
        if st["status"] == "live":
            return {"forex": {"label": f"{ago(st['beat_age'])} ago", "tone": "good"}}
        if st["unclosed"]:
            return {"forex": {"label": "last session never closed", "tone": "critical"}}
        if st["status"] == "stale":
            return {"forex": {"label": f"silent {ago(st['beat_age'])}", "tone": "critical"}}
        return {"forex": {"label": "node not running", "tone": "muted"}}

    def _health(self, status, beat_age, snap, phase) -> dict[str, Any]:
        if status == "live":
            beat = {"label": f"{ago(beat_age)} ago", "tone": "good"}
            if phase != "running":
                doing = "starting up" if phase == "starting" else "shutting down"
                beat = {"label": f"{doing} ({ago(beat_age)})", "tone": "warning"}
        elif status == "stale":
            beat = {"label": f"silent {ago(beat_age)}", "tone": "critical"}
        else:
            beat = {"label": "node not running", "tone": "muted"}
        gateway = {"label": "not checked", "tone": "muted"}
        if self.port_open is not None:
            up = self._gateway_up()
            gateway = (
                {"label": "port answers", "tone": "good"}
                if up
                else {"label": "not answering", "tone": "critical"}
            )
        kind = (snap or {}).get("data")
        data = {
            "real-time": {"label": "live", "tone": "good"},
            "delayed": {"label": "delayed: shadow only", "tone": "warning"},
        }.get(kind, {"label": "none" if snap else "no session", "tone": "muted"})
        if status != "live":
            data = {**data, "tone": "muted"}
        return {"heartbeat": beat, "gateway": gateway, "data": data}

    def _session(self, now: datetime, snap, today: date) -> dict[str, Any]:
        """Today's (or the next) session's times, all from the exchange calendar."""
        day = today
        while not self.calendar.is_session(day) or (
            now >= self.calendar.open_close(day)[1] and not (snap and day == today)
        ):
            day += timedelta(days=1)
        open_, close = self.calendar.open_close(day)
        flatten = self.calendar.flatten_time(day)
        start = open_ - timedelta(minutes=45)
        end = close + timedelta(minutes=30)
        span = (end - start).total_seconds()

        def pos(t: datetime) -> float:
            return round(min(100.0, max(0.0, (t - start).total_seconds() / span * 100)), 1)

        ticks = [
            {"pos": pos(open_), "label": f"{self.clock(open_)} open", "tone": "muted"},
            {"pos": pos(flatten), "label": f"{self.clock(flatten)} flatten", "tone": "warning"},
            {"pos": pos(close), "label": f"{self.clock(close)} close", "tone": "muted"},
        ]
        left = (flatten - now).total_seconds()
        return {
            "date": day.isoformat(),
            "is_today": day == today,
            "label": _format(self.calendar.to_display(open_), "%a %b %-d"),
            "open": self.clock(open_),
            "flatten": self.clock(flatten),
            "close": self.clock(close),
            "early": self.calendar.is_early_close(day),
            "to_flatten": ago(left) if day == today and left > 0 and now >= open_ else None,
            "in_session": day == today and open_ <= now < close,
            "ticks": ticks,
            "now_pos": pos(now) if day == today else None,
        }

    def _gateway_up(self) -> bool:
        """Whether the gateway's port answers. Probed at most every couple of seconds, however
        many pages are open."""
        if self.port_open is None:
            return True
        stamp = time.monotonic()
        if self._probe is not None and stamp - self._probe[0] < PROBE_SECONDS:
            return self._probe[1]
        paper = self.settings.ibkr.paper
        try:
            up = bool(self.port_open(paper.host, paper.port))
        except Exception:
            up = False
        self._probe = (stamp, up)
        return up

    def _tiles(self, snap, past: str | None = None) -> list[dict[str, str]]:
        if snap is None:
            return []
        cash = snap.get("cash") or {}
        capital = _dec(snap.get("sizing_capital"))
        result = _dec(snap.get("day_result"))
        of_capital = pct(result / capital, signed=True) if result is not None and capital else "—"
        pending = cash.get("pending") or []
        settles = (
            "settles " + ", ".join(f"{usd(a)} on {d}" for d, a in pending)
            if pending
            else "nothing waiting to settle"
        )
        held = len(snap.get("positions") or [])
        return [
            {
                "label": f"Result on {past}, after costs" if past else "Today, after costs",
                "value": usd(result, signed=True),
                "sub": f"{of_capital} of sizing capital",
                "tone": tone_of(result),
            },
            {
                "label": "Settled USD",
                "value": usd(cash.get("settled")),
                "sub": f"unsettled {usd(cash.get('unsettled'))} · {settles}",
                "tone": "text",
            },
            {
                "label": "Open positions",
                "value": f"{held} of {snap.get('max_open_positions', '—')}",
                "sub": f"all flat by {self.clock(snap.get('flatten'))}",
                "tone": "text",
            },
            {
                "label": "Risk blocks today",
                "value": str(snap.get("risk_blocks", "—")),
                "sub": snap.get("halted") or "entries are on",
                "tone": "text",
            },
        ]

    def _strategies(self, snap, state) -> list[dict[str, Any]]:
        out = []
        for sid, s in ((snap or {}).get("strategies") or {}).items():
            label, tone = STATE_LABELS.get(s.get("state"), (str(s.get("state")), "muted"))
            depth, band = _dec(s.get("drawdown")), _dec(s.get("band"))
            used = 0.0
            if depth is not None and band:
                used = float(min(Decimal(100), max(Decimal(0), depth / band * 100)))
            out.append(
                {
                    "id": sid,
                    "symbol": s.get("symbol"),
                    "state": s.get("state"),
                    "state_label": label,
                    "tone": tone,
                    "today": usd(s.get("today"), signed=True),
                    "today_tone": tone_of(s.get("today")),
                    "cash_share": pct(s.get("cash_share")),
                    "budget": usd(s.get("budget")),
                    "drawdown": pct(depth),
                    "band": pct(band) if band is not None else "no band",
                    "dd_used": round(used, 1),
                    "position": s.get("position") or 0,
                    "fills": s.get("fills", 0),
                    "blocked": s.get("blocked", 0),
                    "shrinks": s.get("shrinks", 0),
                    "over": band is not None and depth is not None and depth <= band,
                    # Built with Gate 2 (M14): shown as not available rather than as a number.
                    "match": "from Gate 2",
                    "slippage": "from Gate 2",
                    "next": f"flatten at {self.clock(snap.get('flatten'))}",
                    "can_pause": sid not in (state.get("paused") or {}),
                    "can_resume": sid in (state.get("autopaused") or {}),
                    "paused_by_hand": sid in (state.get("paused") or {}),
                    "autopause": self._autopause((state.get("autopaused") or {}).get(sid)),
                }
            )
        return out

    def _autopause(self, why: Any) -> str:
        """When a strategy was auto-paused, and by how much, as the node wrote it."""
        if not isinstance(why, dict):
            return ""
        when = self.clock(why.get("at"), "%b %-d %H:%M")
        return f"{when}, drawdown {pct(why.get('depth'))} against {pct(why.get('band'))}"

    def _positions(self, snap) -> list[dict[str, Any]]:
        return [
            {
                "symbol": p.get("symbol"),
                "shares": p.get("shares"),
                "avg": p.get("avg") or "—",
                "last": p.get("last") or "—",
                "unrealized": usd(p.get("unrealized"), signed=True),
                "tone": tone_of(p.get("unrealized")),
                "strategy": p.get("strategy"),
                "exit_by": self.clock(snap.get("flatten")),
            }
            for p in (snap or {}).get("positions") or []
        ]

    def _orders(self, snap, events) -> list[dict[str, Any]]:
        rows = [
            {
                "time": "working",
                "side": o.get("side"),
                "symbol": o.get("symbol"),
                "shares": o.get("shares"),
                "type": "LMT " + str(o["limit"]) if o.get("limit") else "MKT",
                "status": f"Working ({o.get('filled', 0)} filled)",
                "tone": "accent",
                "strategy": o.get("strategy"),
            }
            for o in (snap or {}).get("orders") or []
        ]
        for e in reversed(events):
            if e.get("kind") != "fill":
                continue
            p = e.get("payload") or {}
            rows.append(
                {
                    "time": self.clock(e.get("ts"), "%H:%M:%S"),
                    "side": str(p.get("side", "")).upper(),
                    "symbol": p.get("symbol"),
                    "shares": p.get("shares"),
                    "type": "simulated" if p.get("simulated") else "fill",
                    "status": f"Filled {p.get('price')}",
                    "tone": "muted",
                    "strategy": e.get("strategy"),
                }
            )
        return rows[:30]

    def _last_session(self, state) -> dict[str, Any] | None:
        sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
        if not sessions:
            return None
        day = sorted(sessions)[-1]
        s = sessions[day]
        return {
            "date": day,
            "mode": s.get("mode"),
            "data": s.get("data"),
            "clean": s.get("clean") is True,
            "reconciled": s.get("reconciled") is True,
            "strategies": [
                {
                    "id": sid,
                    "result": usd(r.get("result"), signed=True),
                    "tone": tone_of(r.get("result")),
                    "fills": r.get("fills", 0),
                    "blocked": _total(r.get("blocked")),
                    "shrinks": r.get("shrinks", 0),
                    "flattens": r.get("forced_flattens", 0),
                    "flat": r.get("flat") is True,
                }
                for sid, r in (s.get("strategies") or {}).items()
            ],
        }

    def describe(self, event: dict[str, Any]) -> dict[str, str]:
        """One event in plain words for the feed."""
        kind, p = str(event.get("kind")), event.get("payload") or {}
        who = f"{event['strategy']}: " if event.get("strategy") else ""
        label, tone, text = kind.upper(), "muted", ""

        def size(row: dict[str, Any]) -> Any:
            return row.get("units") if row.get("shares") is None else row.get("shares")

        if kind == "fill":
            sim = " (simulated)" if p.get("simulated") else ""
            text = f"{str(p.get('side', '')).upper()} {size(p)} {p.get('symbol')} at "
            text += f"{p.get('price')}{sim}."
        elif kind == "risk":
            action = p.get("action")
            side = str(p.get("side") or "BUY").upper()
            if action == "block":
                label, tone = "BLOCKED", "warning"
                text = f"{side} {p.get('requested')} {p.get('symbol')} blocked: {p.get('reason')}."
            elif action == "shrink":
                label, tone = "SHRUNK", "warning"
                text = f"{side} {p.get('requested')} {p.get('symbol')} cut to {p.get('allowed')}: "
                text += f"{p.get('reason')}."
            elif action == "halt":
                label, tone = "HALT", "critical"
                text = str(p.get("reason"))
            else:
                text = f"{side} {p.get('allowed')} {p.get('symbol')} allowed."
        elif kind == "gate_denied":
            label, tone = "DROPPED", "critical"
            text = f"{p.get('side')} {size(p)} {p.get('symbol')} dropped by the order "
            text += f"gate: {p.get('reason')}."
        elif kind == "order":
            if p.get("ended"):
                text = f"Order {p.get('ended')}" + (f": {p['reason']}" if p.get("reason") else ".")
            elif p.get("event"):
                text = str(p["event"]).capitalize() + "."
            else:
                text = f"{p.get('side')} {size(p)} {p.get('symbol')} sent."
        elif kind == "check":
            tone = "good" if p.get("ok") else "critical"
            text = masked(f"{p.get('name')}: {p.get('detail')}")
        elif kind == "alert":
            label = "ALERT"
            tone = {"critical": "critical", "warning": "warning"}.get(p.get("level"), "muted")
            extra = "; ".join(f"{k}: {v}" for k, v in p.items() if k not in ("level", "what") and v)
            text = str(p.get("what")) + (f" ({extra})" if extra else "")
        elif kind == "signal":
            text = f"{p.get('name')} = {p.get('value')}"
        elif kind == "node":
            text = str(p.get("event", "")).capitalize() + "."
        elif kind == "command":
            text = (
                f"{p.get('action')} from {p.get('user')}"
                if p.get("action")
                else f"Rejected: {p.get('rejected')}"
            )
        elif kind == "ack":
            tone = "good" if p.get("result") == "ack" else "warning"
            text = f"{p.get('result')}: {p.get('reason')}"
        elif kind == "autopause":
            label, tone = "AUTO-PAUSE", "warning"
            text = f"{p.get('event')}: drawdown {pct(p.get('depth'))} against {pct(p.get('band'))}"
        elif kind == "reconcile":
            tone = "good" if p.get("ok") else "critical"
            text = "Matched IBKR." if p.get("ok") else "Did not match IBKR."
        elif kind == "flatten":
            label, tone = "FLATTEN", "warning"
            text = str(p.get("why"))
        elif kind == "refused":
            label, tone = "REFUSED", "warning"
            text = "; ".join(p.get("reasons") or [])
        else:
            text = json.dumps(p)[:200]
        return {
            "time": self.clock(event.get("ts"), "%H:%M:%S"),
            "kind": label,
            "tone": tone,
            "text": who + text,
        }

    # --- the kill layers ----------------------------------------------------------------------

    def kill_layers(self, status: str, beat_age: float | None) -> dict[str, Any]:
        """Whether each kill path can be reached right now."""
        stock_ok = status == "live"
        fx_state = self._forex_state()
        node_ok = stock_ok or fx_state == "live"
        gateway_ok = self._gateway_up()
        answers = [n for n, ok in (("stock", stock_ok), ("forex", fx_state == "live")) if ok]
        silent = [n for n, s in (("stock", status), ("forex", fx_state)) if s == "stale"]
        # No session open: a halt can't reach it, so it would trade if it started later today.
        idle = [n for n, s in (("stock", status), ("forex", fx_state)) if s == "closed"]
        if status == "none":
            idle.insert(0, "stock")
        stock_says = "no session open" if "stock" in idle else "not answering"
        test = self._kill_test()
        last = self.last_kill()
        return {
            "started": self._kill_started(last),
            "node": {
                "reachable": node_ok,
                "label": (
                    f"Trading node · heartbeat {ago(beat_age)} ago"
                    if stock_ok
                    else f"Stock node · {stock_says}. Forex node · answering"
                    if node_ok
                    else "Trading node · not answering"
                ),
                # A command goes to every node that answers, so say which ones those are.
                "answers": answers,
                "silent": silent,
                "idle": idle,
            },
            "script": {
                "reachable": gateway_ok,
                "label": (
                    f"Kill script · {test}"
                    if gateway_ok
                    else "Kill script · the gateway isn't answering, so it can't reach IBKR"
                ),
            },
            "manual_username": self.settings.ibkr.manual_username,
            "last": last,
        }

    def _kill_test(self) -> str:
        folder = self.root / "checks"
        files = sorted(folder.glob("*.json")) if folder.exists() else []
        for path in reversed(files):
            for check in (_read(path) or {}).get("checks") or []:
                if check.get("name") == "Kill-script self-test":
                    result = "passed" if check.get("ok") else "FAILED"
                    return f"self-test {result} {self.clock(check.get('at'))} on {path.stem}"
        return "self-test not run yet"

    def _kill_started(self, last: dict[str, Any] | None) -> dict[str, Any] | None:
        """A kill started from the monitor, and whether its report has turned up. A kill that
        left no report did not finish: that must never sit beside an older "Kill complete"."""
        started = _read(self.folder / "kill-started.json") or {}
        age = self._age(started.get("at"), self.now())
        if age is None or age > 24 * 3600:
            return None
        report_age = self._age((last or {}).get("at_iso"), self.now())
        reported = report_age is not None and report_age <= age + CLOCK_SLACK_SECONDS
        tail: list[str] = []
        if not reported:
            try:
                text = (self.folder / "kill.log").read_bytes()[-4000:].decode("utf-8", "replace")
                tail = [line for line in text.splitlines() if line.strip()][-8:]
            except OSError:
                tail = []
        return {
            "at": self.stamp(started.get("at")),
            "ago": ago(age),
            "reported": reported,
            "waiting": not reported and age <= KILL_REPORT_SECONDS,
            "failed": not reported and age > KILL_REPORT_SECONDS,
            # The result comes before the form while it is what you are waiting for.
            "first": not reported or age <= KILL_RECENT_SECONDS,
            "log": tail,
        }

    def last_kill(self) -> dict[str, Any] | None:
        folder = self.root / "kills"
        files = sorted(folder.glob("*.json")) if folder.exists() else []
        if not files:
            return None
        rep = _read(files[-1])
        if rep is None:
            return None

        def rows(name: str) -> list[dict[str, Any]]:
            value = rep.get(name)
            return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []

        return {
            "at": self.clock(rep.get("at"), "%b %-d %H:%M:%S"),
            "at_iso": rep.get("at") if isinstance(rep.get("at"), str) else None,
            "ok": rep.get("ok") is True,
            "scope": str(rep.get("scope")),
            "steps": rows("steps"),
            "closed": rows("closed"),
            "left": rows("left"),
            "still_open": rows("still_open"),
        }

    # --- ops ----------------------------------------------------------------------------------

    def ops(self) -> dict[str, Any]:
        """The Ops page's view; like ``paper``, it comes up whatever state the files are in."""
        try:
            return self._ops()
        except Exception as exc:
            paper = self._unreadable(exc)
            return {
                **{k: paper[k] for k in OPS_FROM_PAPER},
                "unclosed": None,
                "fx": self._ops_forex(),
                "fx_limits": self._fx_limits(self._risk()),
                "alert_settings": self._alert_settings(),
                "alert_allowance": STARTING_ALLOWANCE_SECONDS,
                "root": str(self.root),
                "checks": None,
                "recon": None,
                "recon_problem": None,
                "limits": self._limits(self._risk()),
                "alerts": None,
                "chain": {"ok": False, "detail": paper["events_untrusted"]},
                "paused": [],
                "autopaused": [],
                "halt": None,
                "last_halt": None,
            }

    def _ops(self) -> dict[str, Any]:
        paper = self.paper()
        state = _read(self.dirs.state) or {}
        for name in ("paused", "autopaused", "sessions"):
            if not isinstance(state.get(name), dict):
                state[name] = {}
        risk = self._risk()
        alerts = _read(self.root / "alerts" / "state.json")
        return {
            **{k: paper[k] for k in OPS_FROM_PAPER},
            "unclosed": paper.get("unclosed"),
            "root": str(self.root),
            **self._ops_node(self.dirs, state),
            "fx": self._ops_forex(),
            "limits": self._limits(risk),
            "fx_limits": self._fx_limits(risk),
            "alert_settings": self._alert_settings(),
            "alert_allowance": STARTING_ALLOWANCE_SECONDS,
            "alerts": (
                {
                    "last_pass": self.clock(alerts.get("last_pass"), "%b %-d %H:%M:%S"),
                    "open": [
                        {"id": k, "title": v.get("title"), "count": v.get("count")}
                        for k, v in (alerts.get("open") or {}).items()
                    ],
                    "pending": len(alerts.get("pending") or []),
                }
                if alerts
                else None
            ),
        }

    def _ops_forex(self) -> dict[str, Any] | None:
        """The forex node's checks, reconciliation, blocks and log, or None if it never ran."""
        if not self.fx_dirs.root.exists():
            return None
        try:
            state = _read(self.fx_dirs.state) or {}
            for name in ("paused", "autopaused", "sessions"):
                if not isinstance(state.get(name), dict):
                    state[name] = {}
            return self._ops_node(self.fx_dirs, state) | {
                "unclosed": self._fx_status(self.now())["unclosed"],
                "root": str(self.fx_dirs.root),
                "problem": None,
            }
        except Exception as exc:
            return {"root": str(self.fx_dirs.root), "problem": f"{type(exc).__name__}: {exc}"[:200]}

    def _ops_node(self, dirs: NodeDirs, state: dict[str, Any]) -> dict[str, Any]:
        """One node's last checks, last (or waiting) reconciliation, blocks and log check."""
        session = state.get("session") if isinstance(state.get("session"), str) else None
        folder = dirs.root / "checks"
        files = sorted(folder.glob("*.json")) if folder.exists() else []
        checks = _read(files[-1]) if files else None
        try:
            recon = reconcile.blocking(dirs) or reconcile.latest(dirs)
            recon_problem = None
        except Exception as exc:
            recon, recon_problem = None, f"{type(exc).__name__}: {exc}"[:200]
        chain = self._chain(session, state, dirs)
        return {
            "recon_problem": recon_problem,
            "checks": (
                {
                    "session": checks.get("session"),
                    "ok": all(c.get("ok") for c in checks.get("checks", []) if c.get("blocking")),
                    "items": [
                        {
                            "name": c.get("name"),
                            "ok": c.get("ok") is True,
                            "note": c.get("blocking") is False,
                            "detail": masked(c.get("detail")),
                            "time": self.clock(c.get("at"), "%H:%M:%S"),
                        }
                        for c in checks.get("checks", [])
                    ],
                }
                if checks
                else None
            ),
            "recon": (
                {
                    "session": recon.session,
                    "mode": recon.mode,
                    "at": self.clock(recon.at, "%b %-d %H:%M"),
                    "ok": recon.ok,
                    "ran": recon.ran,
                    "blocking": recon.blocking,
                    "cleared": self._cleared(recon.cleared),
                    "rows": [
                        {k: masked(x) if isinstance(x, str) else x for k, x in vars(r).items()}
                        for r in recon.rows
                    ],
                    "info": [masked(line) for line in recon.info],
                }
                if recon is not None
                else None
            ),
            "chain": chain,
            "paused": [
                (sid, self._why(why)) for sid, why in sorted((state.get("paused") or {}).items())
            ],
            "autopaused": [
                (sid, self._why(why))
                for sid, why in sorted((state.get("autopaused") or {}).items())
            ],
            **self._halts(dirs, state),
        }

    def _halts(self, dirs: NodeDirs, state: dict[str, Any]) -> dict[str, Any]:
        """The halt in force, if any, and otherwise the last one. A halt covers one session, but
        the node keeps its record: once that session is over it blocks nothing. One recorded while
        the node was stopped is for the next start, so it counts before its session has begun."""
        now = self.now()
        st = self._fx_status(now) if dirs is self.fx_dirs else self._status(now)
        halt = state.get("halt")
        mine = isinstance(halt, dict) and halt.get("session") == st["session"]
        reason = (st["snap"] or {}).get("halted")
        if st["status"] in ("live", "stale") and (mine or reason):
            return {"halt": self._why(halt if mine else {"reason": reason}), "last_halt": None}
        if isinstance(halt, dict) and not self._session_over(halt.get("session"), dirs):
            return {"halt": self._why(halt), "last_halt": None}
        return {"halt": None, "last_halt": self._why(halt) if halt else None}

    def _session_over(self, session: Any, dirs: NodeDirs) -> bool:
        """Whether a node's session has reached its close. When that can't be told, no: a block
        is never called over on a guess."""
        try:
            cal = self.calendar
            if dirs is self.fx_dirs:
                from paper2prod.fx.calendar import FxCalendar

                cal = FxCalendar.from_settings(self.settings)
            return self.now() >= cal.open_close(date.fromisoformat(str(session)))[1]
        except Exception:
            return False

    def _why(self, record: Any) -> list[dict[str, str]]:
        """A halt's or a pause's record as the node wrote it, in words and your own time."""
        if not isinstance(record, dict):
            return [{"k": "", "v": str(record)}]
        words = {"at": "since", "depth": "drawdown", "band": "auto-pause line"}
        out = []
        for key, value in record.items():
            if value in (None, ""):
                continue
            text = masked(value)
            if key == "at":
                text = self.clock(value, "%b %-d %H:%M")
            elif key in ("depth", "band"):
                text = pct(value)
            out.append({"k": words.get(key, str(key)), "v": str(text)})
        return out

    def _cleared(self, record: Any) -> dict[str, str] | None:
        if not isinstance(record, dict):
            return None
        at = self.clock(record.get("at"), "%b %-d %H:%M")
        return {"at": "" if at == "—" else at, "note": str(record.get("note") or "")}

    def _chain(
        self, session: str | None, state: dict[str, Any], dirs: NodeDirs | None = None
    ) -> dict[str, Any] | None:
        """Whether the session's event log passes its integrity check. Checked again only when
        the file has changed. The end the node recorded is compared only once the session has
        closed and reconciled: before that the log is still growing."""
        if not session:
            return None
        dirs = dirs or self.dirs
        try:
            path = dirs.events(date.fromisoformat(session))
            stat = path.stat()
        except (ValueError, OSError):
            return None
        recorded = (state.get("sessions") or {}).get(session) or {}
        final = state.get("closed") is True and recorded.get("reconciled") is not None
        key, slot = (str(path), stat.st_mtime_ns, stat.st_size, final), str(dirs.root)
        cached = self._chain_cache.get(slot)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            n = verify(
                path,
                head=recorded.get("head") if final else None,
                count=recorded.get("events") if final else None,
            )
            result = {"ok": True, "detail": f"{session}: {n} events, chain verified"}
        except Exception as exc:
            result = {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
        self._chain_cache[slot] = (key, result)
        return result

    def _alert_settings(self) -> list[dict[str, str]]:
        a = self.settings.alerts
        return [
            {"k": k, "v": "not set" if v is None else f"{v:,}{unit}"}
            for k, v, unit in (
                ("Heartbeat silent before a critical alert", a.heartbeat_critical_seconds, "s"),
                ("Critical alerts repeat every", a.critical_repeat_seconds, "s"),
                ("Messages a day at most", a.max_messages_per_day, ""),
            )
        ]

    def _fx_limits(self, risk: RiskConfig | None) -> list[dict[str, str]] | None:
        """The forex limits, in the base currency; None when no forex node has run here."""
        if risk is None or not self.fx_dirs.root.exists():
            return None
        fx, cur = risk.forex, self.settings.base_currency

        def show(v: Any, before: str = "", after: str = "") -> str:
            return "not set" if v is None else f"{before}{v:,}{after}"

        rows = [
            ("Sizing capital", show(fx.sizing_capital, f"{cur} ")),
            ("Daily loss halt", show(fx.max_daily_loss, f"{cur} ")),
            ("Leverage", show(fx.max_leverage, "max ")),
            ("One pair", show(fx.max_pair_notional, f"max {cur} ")),
            ("One currency", show(fx.max_currency_exposure, f"max {cur} ")),
            ("Order rate", show(fx.max_orders_per_minute, "max ", " per minute")),
            (
                "Price band",
                "not set" if fx.price_band_pct is None else "±" + pct(fx.price_band_pct),
            ),
            ("Stale quote", show(fx.max_quote_age_seconds, "", "s")),
        ]
        rows += [
            (f"{sid} largest position", show(s.max_notional, f"{cur} "))
            for sid, s in sorted(fx.strategies.items())
        ]
        return [{"k": k, "v": v} for k, v in rows]

    def _limits(self, risk: RiskConfig | None) -> list[dict[str, str]] | None:
        if risk is None:
            return None
        lim = risk.limits
        rows = [
            ("Buys", "settled cash only, per currency"),
            ("Short sales", "blocked"),
            ("Sizing capital", usd(risk.account.sizing_capital)),
            ("Max position", pct(lim.max_position_share) + " of sizing capital"),
            ("Open positions", f"max {lim.max_open_positions}"),
            ("Order rate", f"max {lim.max_orders_per_minute} per minute"),
            ("Daily loss halt", usd(lim.max_daily_loss)),
            ("Price band", "±" + pct(lim.price_band_pct) + " from last trade"),
            ("Stale quote", f"{lim.max_quote_age_seconds}s"),
            ("Flatten", f"close {MINUS} {self.settings.flatten_minutes_before_close} min"),
        ]
        rows += [
            (f"{sid} cash share", pct(s.cash_share)) for sid, s in sorted(risk.strategies.items())
        ]
        return [{"k": k, "v": v} for k, v in rows]

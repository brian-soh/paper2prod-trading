"""Which events become alerts, at which level, and what they say.

Levels, as on the Ops screen:

- **critical** (repeats until acknowledged): heartbeat lost, gateway down, kill fired,
  reconciliation mismatch, daily loss halt, and the node's own critical alerts (failed pre-open
  checks, an order the gate dropped, not flat after flatten time, a node error).
- **warning**: a risk block, an auto-pause, delayed data.
- **info** (silent): fills and the daily result.

Messages are built field by field from the event, never by dumping its payload: the node's
start event, for one, carries the account ID.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

LEVELS = ("critical", "warning", "info")


@dataclass(frozen=True)
class Alert:
    id: str  # stable: the same event always gives the same ID, so nothing is sent twice
    level: str
    title: str
    text: str


def _who(event: dict[str, Any]) -> str:
    return f"{event['strategy']}: " if event.get("strategy") else ""


def from_event(event: dict[str, Any]) -> Alert | None:
    """The alert for one line of the node's event log, or None if it isn't worth one."""
    kind, p = event.get("kind"), event.get("payload") or {}
    alert_id = f"{event.get('session')}-{event.get('seq')}"
    mode = "shadow" if event.get("mode") == "shadow" else "paper"
    tag = f"PAPER ({mode})"

    if kind == "alert":
        level = p.get("level") if p.get("level") in LEVELS else "critical"
        what = str(p.get("what") or "alert")
        details = [
            f"{k}: {v}"
            for k, v in p.items()
            if k not in ("level", "what") and v not in (None, "", [], {})
        ]
        return Alert(alert_id, level, f"{tag} {what}", _who(event) + "; ".join(details))
    if kind == "risk" and p.get("action") == "block":
        text = f"{_who(event)}BUY {p.get('requested')} {p.get('symbol')} blocked ({p.get('rule')})"
        return Alert(alert_id, "warning", f"{tag} risk block", f"{text}: {p.get('reason')}")
    if (
        kind == "node"
        and p.get("event") in ("started", "restarted")
        and event.get("data") == ("delayed")
    ):
        return Alert(
            alert_id,
            "warning",
            f"{tag} delayed data",
            "The session is running on delayed market data: it is a shadow session and "
            "doesn't count toward Gate 2.",
        )
    if kind == "fill":
        sim = " (simulated)" if p.get("simulated") else ""
        text = (
            f"{_who(event)}{str(p.get('side', '')).upper()} {p.get('shares')} {p.get('symbol')} "
            f"at {p.get('price')}{sim}"
        )
        return Alert(alert_id, "info", f"{tag} fill", text)
    if kind == "node" and p.get("event") == "closed":
        lines = [
            f"{sid}: US${s.get('result')} · {s.get('fills')} fills · "
            f"{'flat' if s.get('flat') else 'NOT FLAT'}"
            for sid, s in (p.get("strategies") or {}).items()
        ]
        clean = "clean" if p.get("clean") else "not clean"
        return Alert(alert_id, "info", f"{tag} daily result", "\n".join([*lines, clean]))
    return None


def from_fx_event(event: dict[str, Any]) -> Alert | None:
    """The alert for one line of the FOREX node's event log. Every one says "FOREX", and
    amounts carry the currency the node wrote (the account's base currency)."""
    kind, p = event.get("kind"), event.get("payload") or {}
    alert_id = f"fx-{event.get('session')}-{event.get('seq')}"
    mode = "shadow" if event.get("mode") == "shadow" else "paper"
    tag = f"PAPER FOREX ({mode})"
    if kind == "risk" and p.get("action") == "block":
        text = (
            f"{_who(event)}{str(p.get('side', '')).upper()} {p.get('requested')} units of "
            f"{p.get('symbol')} blocked ({p.get('rule')})"
        )
        return Alert(alert_id, "warning", f"{tag} risk block", f"{text}: {p.get('reason')}")
    if kind == "fill":
        sim = " (simulated)" if p.get("simulated") else ""
        text = (
            f"{_who(event)}{str(p.get('side', '')).upper()} {p.get('shares')} units of "
            f"{p.get('symbol')} at {p.get('price')}{sim}"
        )
        return Alert(alert_id, "info", f"{tag} fill", text)
    if kind == "node" and p.get("event") == "closed":
        cur = p.get("currency") or ""
        lines = [
            f"{sid}: {cur} {s.get('result')} · {s.get('fills')} fills · "
            f"{'flat' if s.get('flat') else 'NOT FLAT'}"
            for sid, s in (p.get("strategies") or {}).items()
        ]
        for currency, amount in (p.get("residue") or {}).items():
            lines.append(f"left in {currency}: {amount} (not converted)")
        lines.append("clean" if p.get("clean") else "not clean")
        level = "info" if p.get("flat", True) else "critical"
        return Alert(alert_id, level, f"{tag} daily result", "\n".join(lines))
    plain = from_event(event)  # node alerts and delayed data read the same for both nodes
    if plain is None:
        return None
    title = plain.title.replace("PAPER (", "PAPER FOREX (", 1)
    return Alert(alert_id, plain.level, title, plain.text)


def fx_heartbeat_lost(session: str, since: str, seconds: float | None) -> Alert:
    lost = heartbeat_lost(session, since, seconds)
    return Alert(f"fx-{lost.id}", lost.level, f"FOREX node: {lost.title}", lost.text)


def fx_heartbeat_back(session: str, at: str) -> Alert:
    back = heartbeat_back(session, at)
    return Alert(f"fx-{back.id}", back.level, f"FOREX node: {back.title}", back.text)


def heartbeat_lost(session: str, since: str, seconds: float | None) -> Alert:
    """One alert per outage: the ID carries the last heartbeat, so an acknowledgement of an
    earlier outage can never silence a later one."""
    silent = (
        f"has been silent for {seconds:.0f}s (last heartbeat {since})"
        if seconds is not None
        else "has written no heartbeat for this session"
    )
    return Alert(
        f"{session}-heartbeat-{since}",
        "critical",
        "PAPER heartbeat lost",
        f"The trading node {silent}. If it doesn't come back, run the kill script: uv run p2p kill",
    )


def heartbeat_back(session: str, at: str) -> Alert:
    return Alert(
        f"{session}-heartbeat-back-{at}",
        "info",
        "PAPER heartbeat back",
        "The node is reporting again.",
    )


def gateway_down(session: str, where: str, since: str) -> Alert:
    return Alert(
        f"{session}-gateway-{since}",
        "critical",
        "PAPER gateway down",
        f"Nothing answers on {where} during an open session. The kill script can't reach IBKR "
        "either: use IBKR Mobile with your second username if you need to act.",
    )


def gateway_back(session: str, at: str) -> Alert:
    return Alert(
        f"{session}-gateway-back-{at}", "info", "PAPER gateway back", "The gateway answers again."
    )


def kill_fired(at: str) -> Alert:
    return Alert(
        f"kill-{at}",
        "critical",
        "PAPER kill fired",
        f"The kill script ran at {at}. See its report: uv run p2p kill --last",
    )

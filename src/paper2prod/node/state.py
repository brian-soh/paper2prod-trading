"""What the node remembers between runs: halts, pauses, positions, and each session's summary.

Everything lives under ``data/node/paper/`` (beside the runs log, gitignored). Files are written
to a temporary name and renamed, so a crash never leaves half a file.

A restart never loosens anything: a halt for today, a pause and an auto-pause all survive it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

HEARTBEAT_FRESH_SECONDS = 5  # only decides whether a CLI command talks to a running node


@dataclass(frozen=True)
class NodeDirs:
    root: Path

    @classmethod
    def under(cls, data_dir: Path) -> NodeDirs:
        return cls(Path(data_dir) / "node" / "paper")

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def heartbeat(self) -> Path:
        return self.root / "heartbeat.json"

    @property
    def snapshot(self) -> Path:
        return self.root / "snapshot.json"

    def ledger(self, mode: str) -> Path:
        return self.root / ("ledger.json" if mode == "orders" else "ledger-shadow.json")

    def drawdown(self, mode: str) -> Path:
        return self.root / ("drawdown.json" if mode == "orders" else "drawdown-shadow.json")

    def events(self, session: date) -> Path:
        return self.root / "events" / f"{session.isoformat()}.jsonl"

    def checks(self, session: date) -> Path:
        return self.root / "checks" / f"{session.isoformat()}.json"

    def recon(self, session: date) -> Path:
        return self.root / "recon" / f"{session.isoformat()}.json"

    @property
    def commands(self) -> Path:
        return self.root / "commands"

    @property
    def acks(self) -> Path:
        return self.root / "acks"

    @property
    def bars(self) -> Path:
        return self.root / "bars"

    @property
    def logs(self) -> Path:
        return self.root / "logs"


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True, default=str), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path) -> Any | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class NodeState:
    # The session the node last started, and whether it reached its close.
    session: str | None = None
    mode: str | None = None
    closed: bool = True
    # {"session": "YYYY-MM-DD", "reason": ..., "by": ...}: new entries are off for that session.
    halt: dict[str, Any] | None = None
    # strategy -> {"at", "by", "note"}: paused by hand, until unpaused on the laptop.
    paused: dict[str, dict[str, Any]] = field(default_factory=dict)
    # strategy -> {"at", "depth", "band"}: paused by its drawdown band, until resumed.
    autopaused: dict[str, dict[str, Any]] = field(default_factory=dict)
    # symbol -> shares the paper account held when we last looked (orders mode only).
    positions: dict[str, int] = field(default_factory=dict)
    # session -> summary written at the close (mode, data, clean, events, head, strategies).
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)

    def halted_for(self, session: date) -> str | None:
        if self.halt and self.halt.get("session") == session.isoformat():
            return str(self.halt.get("reason") or "halted")
        return None

    def blocked_entries(self) -> set[str]:
        return set(self.paused) | set(self.autopaused)


def load_state(path: Path) -> NodeState:
    data = read_json(path)
    if data is None:
        return NodeState()
    known = {k: v for k, v in data.items() if k in NodeState.__dataclass_fields__}
    return NodeState(**known)


def save_state(path: Path, state: NodeState) -> None:
    write_json(path, asdict(state))


def clean_shadow_sessions(state: NodeState, strategy: str, code_hash: str) -> int:
    """Finished, clean, reconciled shadow sessions on real-time data for this strategy at
    this code."""
    n = 0
    for summary in state.sessions.values():
        ran = summary.get("strategies", {}).get(strategy)
        if (
            summary.get("mode") == "shadow"
            and summary.get("data") == "real-time"
            and summary.get("clean") is True
            and summary.get("reconciled") is True
            and ran is not None
            and ran.get("mode") == "shadow"
            and ran.get("code_hash") == code_hash
        ):
            n += 1
    return n


# --- heartbeat --------------------------------------------------------------------------------


def write_heartbeat(
    path: Path, *, session: date, mode: str, seq: int, now: datetime, phase: str = "running"
) -> None:
    """``phase`` is starting, running or closing: while the node builds or shuts down nothing
    ticks, and a watcher should not take those pauses for a dead node."""
    write_json(
        path,
        {
            "ts": now.isoformat(),
            "session": session.isoformat(),
            "mode": mode,
            "seq": seq,
            "phase": phase,
        },
    )


def heartbeat_age(path: Path, now: datetime | None = None) -> float | None:
    """Seconds since the node last wrote its heartbeat; None if it never did."""
    try:
        data = read_json(path)
    except (OSError, json.JSONDecodeError):
        return None
    if not data:
        return None
    now = now or datetime.now(UTC)
    return (now - datetime.fromisoformat(data["ts"])).total_seconds()


def node_running(dirs: NodeDirs, now: datetime | None = None) -> bool:
    age = heartbeat_age(dirs.heartbeat, now)
    return age is not None and age <= HEARTBEAT_FRESH_SECONDS


def money(v: Decimal) -> str:
    return f"{v:.2f}"

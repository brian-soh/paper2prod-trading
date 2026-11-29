"""The node's event log: one append-only, hash-chained JSONL file per session.

``data/node/paper/events/<session>.jsonl``. Each line is::

    {"seq", "ts", "session", "env": "paper", "mode", "data", "kind", "strategy", "payload", "prev"}

``prev`` is the hash of the line before it, so an edited, removed or reordered line is found by
``verify``. The node also records each session's last hash in its state file at the close, which
catches a log cut short at the end. Gate 2 reads this log: every entry decision is in it
(kind ``risk``), with the settled cash at that moment.

Money is written as a decimal string. Nothing here reads the clock of an exchange: ``ts`` is
this machine's UTC time.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

ENV = "paper"
KINDS = frozenset(
    {
        "node",  # started, stopped, mode, restart
        "refused",  # a strategy the node would not run, and why
        "check",  # a pre-open check
        "gateway",
        "data",
        "signal",  # a strategy's record()
        "risk",  # an entry decision by the risk layer: allow, shrink, block, halt
        "order",  # an order the gate let through
        "gate_denied",  # an order the gate dropped
        "fill",
        "position",
        "flatten",
        "command",
        "ack",
        "autopause",
        "reconcile",
        "alert",
    }
)


class EventLogError(Exception):
    """The event log can't be written, or it was edited."""


def sha(line: str) -> str:
    return "sha256:" + hashlib.sha256(line.encode()).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EventLog:
    def __init__(
        self,
        path: Path,
        *,
        session: date,
        mode: str,
        data: str = "unknown",
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.path = Path(path)
        self.session = session
        self.mode = mode
        self.data = data
        self.now = now
        self.failed: str | None = None
        lines = _lines(self.path)
        if lines:
            verify(self.path)  # never continue a log that was edited
        self.seq = len(lines)
        self.head: str | None = sha(lines[-1]) if lines else None

    def append(
        self, kind: str, payload: dict[str, Any] | None = None, *, strategy: str | None = None
    ) -> dict[str, Any]:
        """Write one event and flush it to disk. Raises ``EventLogError`` if it can't."""
        if kind not in KINDS:
            raise EventLogError(f"unknown event kind {kind!r}")
        record = {
            "seq": self.seq + 1,
            "ts": self.now().isoformat(),
            "session": self.session.isoformat(),
            "env": ENV,
            "mode": self.mode,
            "data": self.data,
            "kind": kind,
            "strategy": strategy,
            "payload": payload or {},
            "prev": self.head,
        }
        line = json.dumps(record, sort_keys=True, default=str)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            self.failed = f"the event log can't be written ({exc})"
            raise EventLogError(self.failed) from exc
        self.seq += 1
        self.head = sha(line)
        return record


def _lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def read_events(path: Path) -> list[dict[str, Any]]:
    """Every event in the file, in order. Raises ``EventLogError`` on a line that isn't JSON."""
    out = []
    for i, line in enumerate(_lines(Path(path)), 1):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rec = None
        if not isinstance(rec, dict):
            raise EventLogError(f"{path} line {i} isn't valid JSON: the event log was edited")
        out.append(rec)
    return out


def verify(path: Path, *, head: str | None = None, count: int | None = None) -> int:
    """Check the chain; return the number of events.

    ``head`` and ``count`` are the last hash and the length the node recorded at the close; pass
    them to catch a log that lost lines from its end.
    """
    path = Path(path)
    lines = _lines(path)
    records = read_events(path)
    prev = None
    for i, (line, rec) in enumerate(zip(lines, records, strict=True), 1):
        if rec.get("prev") != prev or rec.get("seq") != i:
            raise EventLogError(
                f"{path} line {i} doesn't follow the line before it: the event log was edited"
            )
        prev = sha(line)
    if count is not None and len(lines) != count:
        raise EventLogError(
            f"{path} has {len(lines)} events but {count} were recorded at the close"
        )
    if head is not None and prev != head:
        raise EventLogError(f"{path} doesn't end where the node recorded: the event log was edited")
    return len(lines)

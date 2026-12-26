"""Everything the monitor can do. This list is the whole of it.

| Action | How | Lifts a block? |
|---|---|---|
| halt entries | ``halt_entries`` in the node's command inbox | no |
| pause a strategy | ``pause`` | no |
| halt and cancel | ``halt_entries`` + ``cancel_all`` | no |
| halt, cancel and close all | ``flatten_all`` | no |
| out-of-band kill | starts ``p2p kill --yes`` as its own process | no |
| acknowledge alerts | a note for the alerter | no |
| resume an auto-paused strategy | ``resume_autopaused``: typed ID and a note | yes |
| clear a reconciliation mismatch | a note | yes |

There is no function here that enters an order, changes a limit or a size, switches mode,
promotes a strategy, lifts a halt or lifts a manual pause; and the node would refuse such a
command anyway (``node.commands.ACTIONS``). Every call is written to the audit log first.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from paper2prod import kill
from paper2prod.alerts.runner import request_ack
from paper2prod.config import Settings
from paper2prod.node import commands, reconcile
from paper2prod.node.state import NodeDirs, read_json

KILL_GUARD_SECONDS = 30  # a second tap within this long doesn't start a second kill
MAX_UNANSWERED = 20  # commands the node hasn't answered yet; past this, no more are queued
MAX_NOTE = 500
STRATEGY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


ACTION_WORDS = {
    "halt_entries": "halt entries",
    "pause": "pause",
    "cancel_all": "cancel orders",
    "flatten_all": "halt, cancel and close all",
    "resume_autopaused": "resume",
}


class ActionError(Exception):
    """The action can't be taken as asked; the message says why."""


@dataclass(frozen=True)
class Sent:
    what: str
    command_ids: tuple[str, ...] = ()
    detail: str = ""
    missed: tuple[tuple[str, str], ...] = ()  # (node, "silent" or "idle"): it did not get this


def _start_kill(base: Path, log: Path) -> None:
    """Start the kill script as its own process, detached: it finishes whatever happens to
    the monitor. It uses its own IBKR client ID and asks nothing of the node."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as out:
        subprocess.Popen(
            [sys.executable, "-m", "paper2prod.cli", "kill", "--yes"],
            cwd=base,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=os.environ.copy(),
        )


class Actions:
    def __init__(
        self,
        settings: Settings,
        base: Path,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        start_kill: Callable[[Path, Path], None] = _start_kill,
        reader: Any = None,
    ) -> None:
        self.base = Path(base).resolve()
        self.root = kill.node_root(settings, self.base)
        self.dirs = NodeDirs(self.root)
        self.fx_dirs = NodeDirs(self.root.parent / "paper-fx")  # the forex node's own folder
        self.folder = self.root.parents[1] / "monitor"
        self.now = now
        self.reader = reader
        self._start_kill = start_kill

    # --- the audit log --------------------------------------------------------------------------

    def _audit(self, who: str, action: str, **detail: Any) -> None:
        """Written before the action is taken. If it can't be written, the action still goes:
        a full disk must never stop a halt or a kill."""
        record = {"at": self.now().isoformat(), "who": who, "action": action, **detail}
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with (self.folder / "actions.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def _node_answers(self) -> None:
        """A command only means something to a node that is there to read it. If it isn't,
        say so now and point at the kill script, instead of leaving a command in the inbox
        for a node that might come back hours later and carry it out."""
        if self.reader is not None and not self._targets():
            raise ActionError(
                "The trading node isn't answering, so it can't do this. Use the out-of-band "
                "kill; it doesn't need the node."
            )
        waiting = max(len(commands.pending(d)) for d in (self._targets() or [self.dirs]))
        if waiting >= MAX_UNANSWERED:
            raise ActionError(
                f"The node hasn't answered {waiting} commands yet, so no more are queued. "
                "If it is stuck, use the out-of-band kill."
            )

    def _targets(self) -> list[NodeDirs]:
        """The nodes a command goes to: each one that is answering now. The stock node and the
        forex node are separate processes; a halt, a cancel or a flatten is meant for the whole
        paper account, so it goes to both when both are up. Each only ever reduces risk."""
        if self.reader is None:
            return [self.dirs]
        out = [self.dirs] if self.reader.node_is_live() else []
        if getattr(self.reader, "forex_is_live", lambda: False)():
            out.append(self.fx_dirs)
        return out

    def _missed(self) -> tuple[tuple[str, str], ...]:
        """The nodes that did not get a command meant for the whole account, and why."""
        return tuple(getattr(self.reader, "unreached", dict)().items())

    def _dirs_for(self, strategy: str | None) -> list[NodeDirs]:
        """A command about one strategy goes to the node that runs it."""
        targets = self._targets()
        if strategy is None or len(targets) < 2:
            return targets
        snap = read_json(self.fx_dirs.snapshot) or {}
        runs_it = strategy in (snap.get("strategies") or {}) if isinstance(snap, dict) else False
        return [self.fx_dirs] if runs_it else [self.dirs]

    def _command(self, who: str, action: str, *, after: int = 0, **kw: Any) -> tuple[str, ...]:
        """Queue one command for each node it is meant for, and return every one's ID, so each
        node's answer is followed: one node accepting must not hide another refusing.
        ``after`` orders commands sent together: a node reads them by ID, and the ID starts
        with the time to the microsecond."""
        return tuple(
            self._command_to(dirs, who, action, after=after + n * 10, **kw)
            for n, dirs in enumerate(self._dirs_for(kw.get("strategy")) or [self.dirs])
        )

    def _command_to(
        self, dirs: NodeDirs, who: str, action: str, *, after: int = 0, **kw: Any
    ) -> str:
        if kw.get("strategy") is not None and not STRATEGY_ID.fullmatch(kw["strategy"]):
            raise ActionError("that isn't a strategy ID")
        if len(kw.get("note") or "") > MAX_NOTE:
            raise ActionError(f"keep the note under {MAX_NOTE} characters")
        try:
            when = self.now() + timedelta(microseconds=after)
            cmd = commands.new_command(action, user=who, now=when, **kw)
        except commands.CommandError as exc:
            raise ActionError(str(exc)) from exc
        node = "forex" if dirs is self.fx_dirs else "stock"
        self._audit(who, action, command=cmd["id"], node=node, **{k: v for k, v in kw.items() if v})
        try:
            commands.send(dirs, cmd)
        except OSError as exc:
            raise ActionError(
                f"The command could not be written ({exc}). Use the out-of-band kill if you "
                "need to stop trading."
            ) from exc
        return cmd["id"]

    # --- actions that only reduce risk ----------------------------------------------------------

    def halt(self, who: str, note: str = "") -> Sent:
        self._node_answers()
        ids = self._command(who, "halt_entries", note=note)
        return Sent("halt entries", ids, missed=self._missed())

    def pause(self, who: str, strategy: str, note: str = "") -> Sent:
        if not strategy:
            raise ActionError("name the strategy to pause")
        self._node_answers()
        ids = self._command(who, "pause", strategy=strategy, note=note)
        return Sent(f"pause {strategy}", ids)

    def halt_and_cancel(self, who: str) -> Sent:
        self._node_answers()
        ids = (
            *self._command(who, "halt_entries", note="kill switch: halt and cancel"),
            *self._command(who, "cancel_all", after=1),
        )
        return Sent("halt and cancel orders", ids, missed=self._missed())

    def flatten_all(self, who: str) -> Sent:
        self._node_answers()
        ids = self._command(who, "flatten_all", note="kill switch: halt, cancel and close all")
        return Sent("halt, cancel and close all", ids, missed=self._missed())

    def kill_started(self) -> datetime | None:
        """When the monitor last started the kill script (kept on disk, for both ports)."""
        try:
            data = read_json(self.folder / "kill-started.json") or {}
            return datetime.fromisoformat(data["at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def kill(self, who: str) -> Sent:
        """Start the kill script. It needs nothing from the node, so nothing is checked first."""
        now = self.now()
        started = self.kill_started()
        if started is not None and 0 <= (now - started).total_seconds() < KILL_GUARD_SECONDS:
            ago = int((now - started).total_seconds())
            raise ActionError(
                f"The kill script was already started {ago}s ago; a second one was not "
                "started. Its result is below. If it shows nothing soon, try again or use "
                "IBKR Mobile."
            )
        self._audit(who, "kill")
        try:
            self._start_kill(self.base, self.folder / "kill.log")
        except Exception as exc:
            raise ActionError(
                f"The kill script could not be started ({type(exc).__name__}: {exc}). "
                "Use IBKR Mobile with your second username."
            ) from exc
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / "kill-started.json").write_text(json.dumps({"at": now.isoformat()}))
        except OSError:
            pass  # the kill is running; only the "started at" note is missing
        return Sent("out-of-band kill", detail="started")

    def ack_alerts(self, who: str) -> Sent:
        self._audit(who, "acknowledge alerts")
        request_ack(self.root, "all")
        return Sent("acknowledge alerts")

    # --- the two actions that lift a block ------------------------------------------------------

    def resume(self, who: str, strategy: str, confirm: str, note: str) -> Sent:
        """Lift an auto-pause. The node checks all of this again before it acts."""
        state = read_json(self.dirs.state) or {}
        if strategy not in (state.get("autopaused") or {}):
            raise ActionError(f"{strategy[:64] or 'that strategy'} isn't auto-paused")
        if confirm != strategy:
            raise ActionError("type the strategy's ID exactly to confirm the resume")
        if not note.strip():
            raise ActionError("a resume needs a note")
        self._node_answers()
        cid = self._command(
            who, "resume_autopaused", strategy=strategy, confirm=confirm, note=note.strip()
        )
        return Sent(f"resume {strategy}", cid)

    def clear_reconciliation(self, who: str, session: str, note: str) -> Sent:
        """Clear the mismatch the page showed, and only that one."""
        note = note.strip()
        if not note:
            raise ActionError("clearing a mismatch needs a note saying what you found")
        if len(note) > MAX_NOTE:
            raise ActionError(f"keep the note under {MAX_NOTE} characters")
        waiting = reconcile.blocking(self.dirs)
        if waiting is None:
            raise ActionError("no reconciliation mismatch is waiting to be cleared")
        if waiting.session != session:
            raise ActionError(
                f"The mismatch now waiting is from {waiting.session}, not the one this page "
                "showed. Reload Ops and look at it before clearing."
            )
        self._audit(who, "clear reconciliation mismatch", session=session, note=note)
        try:
            rec = reconcile.clear(self.dirs, f"{note} (by {who}, from the monitor)", self.now())
        except (ValueError, OSError) as exc:
            raise ActionError(str(exc)) from exc
        return Sent("clear reconciliation mismatch", detail=f"{rec.session} cleared")

    # --- reading back what happened -------------------------------------------------------------

    def command_status(self, command_id: str) -> dict[str, Any]:
        """Whether the node has answered a command yet, which node it went to and when."""
        if not commands._ID.fullmatch(command_id or ""):
            return {"id": "", "state": "unknown", "reason": "not a command ID"}
        about = {"id": command_id} | self._about(command_id)
        try:
            ack = commands.read_ack(self.dirs, command_id) or commands.read_ack(
                self.fx_dirs, command_id
            )
        except (OSError, ValueError):
            return about | {"state": "unknown", "reason": "its answer can't be read"}
        if not isinstance(ack, dict):
            return about | {"state": "waiting" if about["node"] else "unknown", "reason": ""}
        state = ack.get("result") if ack.get("result") in ("ack", "reject") else "unknown"
        return about | {"state": state, "reason": str(ack.get("reason", ""))[:300]}

    def _about(self, command_id: str) -> dict[str, Any]:
        """The node whose inbox holds the command, what it asks, and when it was sent."""
        node, what, at = "", "", None
        for name, dirs in (("stock", self.dirs), ("forex", self.fx_dirs)):
            path = dirs.commands / f"{command_id}.json"
            if path.exists():
                node = name
                try:
                    what = ACTION_WORDS.get((read_json(path) or {}).get("action"), "")
                except (OSError, ValueError, AttributeError, TypeError):
                    what = ""
        try:  # an ID starts with its time, in UTC
            at = datetime.strptime(command_id[:15], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            at = None
        return {"node": node, "what": what, "at": at}

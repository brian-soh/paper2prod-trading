"""Commands to the node: a fixed list, every one of which can only reduce risk.

A command is a JSON file dropped in ``data/node/paper/commands/`` (the monitor will send the
same records over Redis in M12)::

    {"id", "ts", "user", "action", "strategy"?, "note"?, "confirm"?}

The running node reads each one, acts, and writes ``acks/<id>.json`` with ``ack`` or ``reject``
and the reason. There is no action that raises a limit, resizes a strategy, starts one, switches
mode or sends an order to open a position. The single action that lifts a block is
``resume_autopaused``, which the plan allows with a typed confirmation and a note; it applies
only to a strategy its drawdown band paused, never to a manual pause or a halt.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from paper2prod.node.state import NodeDirs, NodeState, read_json, write_json

ACTIONS = ("halt_entries", "pause", "cancel_all", "flatten_all", "resume_autopaused")
NEEDS_STRATEGY = ("pause", "resume_autopaused")
# Actions that only make sense while a node is running (they act on working orders).
NEEDS_NODE = ("cancel_all", "flatten_all")
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
PER_TICK = 20  # commands the node reads in one tick
# Actions that touch orders or lift a block: carried out only if read within this long.
PROMPT_ONLY = ("cancel_all", "flatten_all", "resume_autopaused")
PROMPT_SECONDS = 60


class CommandError(Exception):
    """The command is malformed or not one the node accepts."""


@dataclass(frozen=True)
class Outcome:
    ok: bool
    reason: str = ""


def new_command(
    action: str,
    *,
    user: str,
    strategy: str | None = None,
    note: str = "",
    confirm: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    cmd = {
        # Microseconds first, so commands sent together are read in the order they were sent.
        "id": now.strftime("%Y%m%d-%H%M%S-%f-") + secrets.token_hex(3),
        "ts": now.isoformat(),
        "user": user,
        "action": action,
        "strategy": strategy,
        "note": note,
        "confirm": confirm,
    }
    problem = validate(cmd)
    if problem:
        raise CommandError(problem)
    return cmd


def validate(cmd: Any) -> str | None:
    """Why this isn't an acceptable command, or None."""
    if not isinstance(cmd, dict):
        return "a command is a JSON object"
    if not isinstance(cmd.get("id"), str) or not _ID.fullmatch(cmd["id"]):
        return "a command needs an id of letters, digits and dashes"
    action = cmd.get("action")
    if action not in ACTIONS:
        return f"unknown action {action!r}: the node accepts only {', '.join(ACTIONS)}"
    extra = set(cmd) - {"id", "ts", "user", "action", "strategy", "note", "confirm"}
    if extra:
        return f"unexpected fields: {', '.join(sorted(extra))}"
    for name in ("ts", "user", "strategy", "note", "confirm"):
        if cmd.get(name) is not None and not isinstance(cmd[name], str):
            return f"{name} must be text"
    if action in NEEDS_STRATEGY and not cmd.get("strategy"):
        return f"{action} needs a strategy"
    return None


def send(dirs: NodeDirs, cmd: dict[str, Any]) -> None:
    write_json(dirs.commands / f"{cmd['id']}.json", cmd)


def pending(dirs: NodeDirs) -> list[tuple[str, Any]]:
    """(file stem, parsed content or None) for every command without an ack, oldest first."""
    if not dirs.commands.exists():
        return []
    out = []
    for path in sorted(dirs.commands.glob("*.json")):
        if (dirs.acks / path.name).exists():
            continue
        try:
            out.append((path.stem, json.loads(path.read_text(encoding="utf-8"))))
        except Exception:  # unreadable in any way: the node rejects it and moves on
            out.append((path.stem, None))
    return out


def prune(dirs: NodeDirs, *, keep: date) -> None:
    """At a start: drop answered commands (and their answers) from before this session, so the
    inbox doesn't grow for ever. Unanswered ones are left for the node to refuse as stale."""
    today = keep.strftime("%Y%m%d")

    def old(folder) -> list:
        files = sorted(folder.glob("*.json")) if folder.exists() else []
        return [f for f in files if not f.stem.startswith(today)]

    for command in old(dirs.commands):
        ack = dirs.acks / command.name
        if ack.exists():
            with contextlib.suppress(OSError):
                command.unlink()
                ack.unlink()
    for ack in old(dirs.acks):
        if not (dirs.commands / ack.name).exists():
            with contextlib.suppress(OSError):
                ack.unlink()


def write_ack(dirs: NodeDirs, command_id: str, outcome: Outcome, now: datetime) -> dict[str, Any]:
    ack = {
        "id": command_id,
        "result": "ack" if outcome.ok else "reject",
        "reason": outcome.reason,
        "ts": now.isoformat(),
    }
    write_json(dirs.acks / f"{command_id}.json", ack)
    return ack


def read_ack(dirs: NodeDirs, command_id: str) -> dict[str, Any] | None:
    return read_json(dirs.acks / f"{command_id}.json")


def apply_to_state(
    state: NodeState, cmd: dict[str, Any], *, session: date, now: datetime
) -> Outcome:
    """Record a halt, pause or resume in the node's state. Returns why not, if it can't.

    ``cancel_all`` and ``flatten_all`` change no state here: the running node carries them out
    (and flatten-all also halts entries, which is recorded through ``halt_entries``).
    """
    problem = validate(cmd)
    if problem:
        return Outcome(False, problem)
    action, sid = cmd["action"], cmd.get("strategy")
    stamp = {"at": now.isoformat(), "by": cmd.get("user") or "unknown", "note": cmd.get("note", "")}
    if action in ("halt_entries", "flatten_all"):
        if not state.halted_for(session):
            reason = cmd.get("note") or (
                "flatten all" if action == "flatten_all" else "manual halt"
            )
            state.halt = {"session": session.isoformat(), "reason": reason, **stamp}
        return Outcome(True, f"new entries are off for {session}")
    if action == "pause":
        state.paused.setdefault(sid, stamp)
        return Outcome(True, f"{sid} is paused")
    if action == "resume_autopaused":
        if sid not in state.autopaused:
            return Outcome(False, f"{sid} isn't auto-paused, so there is nothing to resume")
        if cmd.get("confirm") != sid:
            return Outcome(False, "type the strategy's ID to confirm the resume")
        if not (cmd.get("note") or "").strip():
            return Outcome(False, "a resume needs a note")
        state.autopaused.pop(sid)
        still = " (it stays paused by hand)" if sid in state.paused else ""
        return Outcome(True, f"{sid}'s auto-pause is lifted{still}")
    return Outcome(True, "")  # cancel_all: nothing to record

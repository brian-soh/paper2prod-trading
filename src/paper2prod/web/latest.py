"""Which run and which validation speak for a strategy now, and how a cost level is written.

The Pipeline card, the strategy path and the sidebar all show a strategy's latest result, so they
all ask here: two parts of one page can't then show two different Sharpes for it. Lists come in
newest first, as the runs log returns them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

COST_WORDS = {"none": "before costs", "1x": "1x costs", "2x": "2x costs"}


def cost_words(level: str) -> str:
    """A cost level the way a heading says it. ``none`` is never "after costs"."""
    return COST_WORDS.get(level, f"{level} costs")


def finished_validation(vals: list):
    return next((v for v in vals if v.status == "ok" and v.result), None)


def running_validation(vals: list):
    """The validation still running, if one is.

    One that was stopped (Ctrl+C, a closed terminal, a restart) stays marked running for good, so
    a finished one started after it settles the question.
    """
    for v in vals:
        if v.status == "running":
            return v
        if v.status == "ok" and v.result:
            return None
    return None


def unfinished_validations(vals: list) -> list:
    """The others marked running: nearly always stopped, and overtaken since."""
    now = running_validation(vals)
    return [v for v in vals if v.status == "running" and v is not now]


def ago(at: datetime, now: datetime | None = None) -> str:
    seconds = max(0, int(((now or datetime.now(UTC)) - at).total_seconds()))
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {word}{'' if n == 1 else 's'} ago"
    return "less than a minute ago"


def shuffles(v, folder: Path, tz) -> str:
    """How far an unfinished validation has got, and when it last saved a shuffle.

    It saves each one as it ends but updates its own count only every ten, so this reads the file.
    Whether it is still going is left to the reader: a slow shuffle and a closed terminal look the
    same from here.
    """
    try:
        path = folder / v.id / "perms.jsonl"
        saved = path.read_bytes().count(b"\n")
        at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        saved, at = 0, None
    if not saved and v.permutations_done:  # its file is gone or can't be read: its own count
        return f"{v.permutations_done:,} of {v.n_permutations:,} shuffles saved"
    if not saved:
        return "No shuffle saved yet: the backtests on the real prices come first"
    return (
        f"{saved:,} of {v.n_permutations:,} shuffles saved, the last one {ago(at)} "
        f"({clock(at, tz)})"
    )


def headline_run(runs: list, vals: list):
    """The finished run that stands for the strategy, or None: the newest at normal costs.

    A validation logs every variant it fits, then its stress runs, so its newest run is only the
    last one it happened to make. In its place comes the run it judged. A validation that hasn't
    finished has judged nothing yet, so its runs count only when there are no others.
    """
    ok = [r for r in runs if r.status == "ok"]
    made_by: dict[str, object] = {}
    for v in vals:
        for run_id in v.run_ids or []:
            made_by.setdefault(run_id, v)

    def settled(r) -> bool:
        v = made_by.get(r.id)
        return v is None or (v.status == "ok" and bool(v.result))

    pool = [r for r in ok if settled(r)] or ok
    if not pool:
        return None
    own = [r for r in pool if not r.replication_mode]
    newest = next((r for r in own if r.cost_level == "1x"), None) or (own or pool)[0]
    v = made_by.get(newest.id)
    if v is None:
        return newest
    chosen = (v.result or {}).get("chosen_run_id")
    judged = next((r for r in ok if r.id == chosen), None)
    if judged is None and v.chosen_params:  # not finished: the settings it chose
        mine = [r for r in ok if r.id in v.run_ids and r.cost_level == "1x"]
        judged = next((r for r in reversed(mine) if r.params == v.chosen_params), None)
    return judged or newest


def clock(at: datetime, tz, now: datetime | None = None) -> str:
    """'14:05' today, 'Dec 24' on another day."""
    local, today = at.astimezone(tz), (now or datetime.now(UTC)).astimezone(tz)
    # Not strftime("%-d"): Windows has no %-d (the day without a leading zero).
    same = local.date() == today.date()
    return f"{local:%H:%M}" if same else f"{local:%b} {local.day}"

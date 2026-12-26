"""One strategy's whole path, from its paper to live trading: what passed, what didn't, what's next.

Everything here is read. Each state comes from the record the platform itself acts on (the library,
the runs log, the validation's scorecard, the promotions log, the node's session records), and the
two questions only git can answer are put to the code that asks them for real: ``can_run`` calls
the node's own eligibility and mode rules, ``can_promote`` calls the Gate 1 review. They are slow,
so the page loads them after itself.

Nothing on the path moves a strategy. Steps that aren't built are named, with the rules the plan
sets for them, and never judged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from paper2prod.web.latest import (
    clock,
    cost_words,
    finished_validation,
    headline_run,
    running_validation,
    shuffles,
    unfinished_validations,
)
from paper2prod.web.pipeline import TEST_NAMES, _num, _plural, paper_label
from paper2prod.web.workspace import FX, NodeFiles, Workspace

ORDERS = "orders"  # a session's mode when the node may send paper orders


@dataclass
class Step:
    name: str
    state: str  # the word on its badge
    kind: str  # ok | half | bad | you | pap | now | todo | lock | nb
    short: str  # a few words, under the step's mark
    evidence: str
    when: str = ""
    env: str = ""  # PAPER | LIVE
    link: tuple[str, str] | None = None  # (href, text)
    detail: str = ""  # the block the page draws under the row

    @property
    def gate(self) -> bool:
        return self.name.startswith("Gate")


@dataclass
class Need:
    """What has to happen next, and who does it."""

    who: str  # Only you | Run a command | Your config | Wait | Rejected | Not built
    icon: str
    title: str
    why: str
    tone: str = "need"  # need | bad | warn | ""
    commands: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # the first is the main one


def short_hash(value: str | None) -> str:
    """A code hash in few characters: its last eight, which is what tells two apart."""
    return "…" + value.removeprefix("sha256:")[-8:] if value else "not recorded"


def _node_cmd(node: NodeFiles, action: str) -> str:
    return f"uv run p2p node{' --asset fx' if node.kind == FX else ''} {action}"


def spec_state(ws: Workspace, paper) -> tuple[int, Any]:
    """How much of the paper's spec is filled, and the spec check's result (None: unreadable)."""
    from paper2prod.research.store import LibraryError
    from paper2prod.research.validate import check_spec

    try:
        spec = ws.app.store.get_spec(paper.id)
    except LibraryError:
        return 0, None
    return spec.filled_count, check_spec(spec, paper, ws.app.store.pdf_path(paper.id))


def failed_tests(result: dict[str, Any] | None, *states: str) -> list[str]:
    cards = (result or {}).get("tests", {})
    return [TEST_NAMES.get(k, k) for k, c in cards.items() if c.get("state") in states]


def failed_rules(ws: Workspace, paper_id: str) -> str:
    """The rules this paper's strategies failed, as a first draft of why it is rejected."""
    out = []
    for sid, found in sorted(ws.found.items()):
        done = _standing(ws, sid) if found.definition.paper_id == paper_id else None
        cards = done.result.get("tests", {}) if done and done.gate_eligible else {}
        bad = [
            f"{TEST_NAMES.get(k, k)}: {c.get('result')}"
            for k, c in cards.items()
            if c.get("state") == "fail"
        ]
        if bad:
            out.append(f"{sid} failed {_plural(len(bad), 'rule')}. {'. '.join(bad)}")
    return "\n".join(out)


def validate_again(ws: Workspace, sid: str, rv) -> str | None:
    """The command that answers a refusal, when what refuses is that the code has changed since
    the validation. None when a rule failed: running the same tests again is not the answer. None
    for an older validation too: the newest one may already have run on today's code."""
    from paper2prod.backtest.strategies import code_hash, platform_changed_since

    if sid not in ws.found or not rv.pin or failed_tests(rv.validation.result, "fail"):
        return None
    if rv.validation.id != ws.items[sid].report:
        return None
    commit = rv.pin.get("git_commit")
    changed = (
        code_hash(ws.found[sid].folder) != rv.pin.get("code_hash")
        or rv.validation.result.get("platform_dirty")
        or (commit and platform_changed_since(ws.paths.base, commit))
    )
    return f"uv run p2p validate run {sid}" if changed else None


def _day(value: datetime | str | None, tz) -> str:
    if not value:
        return ""
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return at.astimezone(tz).strftime("%Y-%m-%d")


def _became(paper, *statuses: str) -> datetime | None:
    """When the paper last took one of these statuses."""
    return next((h.at for h in reversed(paper.history) if h.to in statuses), None)


def _standing(ws: Workspace, sid: str):
    """The finished validation that counts: a promotion stands on its own, not on a newer one."""
    vals = ws.vals_by.get(sid, [])
    finished = finished_validation(vals)
    if sid in ws.active:
        wanted = ws.active[sid].get("validation_id")
        finished = next((v for v in vals if v.id == wanted), finished)
    return finished


def need(ws: Workspace, sid: str) -> Need:
    """The one next thing for one strategy, and who does it."""
    d = ws.found[sid].definition
    return _need(
        ws,
        sid,
        ws.items[sid],
        d,
        ws.paper_by_id.get(d.paper_id),
        ws.active.get(sid),
        ws.node_of(sid),
        ws.runs_by.get(sid, []),
        ws.vals_by.get(sid, []),
        _standing(ws, sid),
    )


def path(ws: Workspace, sid: str) -> dict[str, Any]:
    """The path page's whole content for one strategy."""
    item = ws.items[sid]
    d = ws.found[sid].definition
    paper = ws.paper_by_id.get(d.paper_id)
    prom = ws.active.get(sid)
    node = ws.node_of(sid)
    runs = ws.runs_by.get(sid, [])
    vals = ws.vals_by.get(sid, [])
    finished = _standing(ws, sid)
    # Nothing more happens to a rejected paper's strategy, unless its promotion still stands.
    closed = prom is None and paper is not None and paper.status == "rejected"
    sessions = ws.sessions(sid)
    # Gate 2's rule counts sessions that sent paper orders. How many there are, never a verdict.
    order_sessions = [s for s in sessions if s.mode == ORDERS]

    steps: list[Step] = [_paper_step(ws, d, paper), _spec_step(ws, paper)]
    steps.append(_code_step(ws, sid, prom, finished))
    steps.append(_backtest_step(ws, d, runs, vals, closed))
    steps.append(_validation_step(ws, vals, finished, closed))
    steps.append(_gate1_step(ws, prom, finished, d, closed))
    steps += _node_steps(ws, item, prom, node, sessions, order_sessions)
    steps += _later_steps(node)
    return {
        "item": item,
        "d": d,
        "paper": paper,
        "paper_label": paper_label(paper),
        "prom": prom,
        "node": node,
        "steps": steps,
        "need": need(ws, sid),
        "tests": scorecard(finished),
        "validation": finished,
        "sessions": sessions,
        "order_sessions": len(order_sessions),
        "warnings": _warnings(ws, sid, paper, prom, vals),
        "unfinished": [
            (v.id, shuffles(v, ws.validations_dir, ws.tz)) for v in unfinished_validations(vals)
        ],
        "closed": closed,
        "reject": _reject(paper) if paper is not None and prom is None and not closed else None,
        "pinned": _pinned(prom),
        "today": config_today(ws, sid, prom),
        "decisions": ws.decisions(sid),
        "n_records": len(ws.records),
        "log_problem": ws.log_problem,
        "gates": later_gates(),
        "short_hash": short_hash,
    }


# --- the steps ------------------------------------------------------------------------------------


def _paper_step(ws, d, paper) -> Step:
    if paper is None:
        what = f"No paper {d.paper_id} in your library" if d.paper_id else "It names no paper"
        return Step("Paper", "Missing", "half", "Missing", what)
    pdf = "PDF attached" if ws.app.store.pdf_path(paper.id) else "no PDF"
    label = paper_label(paper)
    text = f"{label + '. ' if label else ''}{pdf[0].upper()}{pdf[1:]}, status {paper.status_label}"
    link = (f"/papers/{paper.id}", "Open the paper")
    when = _day(paper.created_at, ws.tz)
    if paper.status == "rejected":
        last = paper.latest_rejection
        text += f". {last.reason}" if last and last.reason else ""
        return Step("Paper", "Rejected", "bad", "Rejected", text, _day(last and last.at, ws.tz))
    return Step("Paper", "Done", "ok", "Done", text, when, link=link)


def _spec_step(ws, paper) -> Step:
    if paper is None:
        return Step("Spec", "Missing", "half", "No paper", "A spec belongs to a paper")
    filled, check = spec_state(ws, paper)
    link = (f"/papers/{paper.id}?tab=spec", "Open the spec")
    if check is None:
        return Step("Spec", "Can't be read", "bad", "Unreadable", "Its spec.yaml can't be read")
    text = f"{filled} of 5 fields. {check.summary()}"
    if paper.status == "rejected":  # finished with, so it is judged as it was left
        if check.ok:
            return Step("Spec", "Passed", "ok", "Passed", text, link=link)
        return Step("Spec", "Not finished", "todo", f"{filled} of 5", text, link=link)
    written = paper.status in ("spec_written", "backtested", "paper_trading", "live")
    if written and check.ok:
        when = _day(_became(paper, "spec_written"), ws.tz)
        return Step("Spec", "Passed", "ok", "Passed", text, when, link=link)
    if written:
        # The check runs again on every visit: a spec edited since can stop passing.
        return Step("Spec", "Check fails now", "half", "Check fails", text, link=link)
    return Step("Spec", "In progress", "now", f"{filled} of 5", text, link=link)


def _code_step(ws, sid, prom, finished) -> Step:
    from paper2prod.backtest.strategies import code_hash

    now = code_hash(ws.found[sid].folder)
    text = f"Strategy code {short_hash(now)}"
    then, what = None, ""
    if prom is not None:
        then, what = prom.get("code_hash"), "promotion"
    elif finished is not None:
        run = next(
            (r for r in ws.runs if r.id == finished.result.get("chosen_run_id")),
            None,
        )
        then, what = (run.code_hash if run else None), "validation"
    if then is None:
        return Step("Code", "Written", "ok", "Written", text)
    if then == now:
        commit = f", commit {prom['git_commit'][:7]}" if prom and prom.get("git_commit") else ""
        return Step("Code", "Unchanged", "ok", "Unchanged", f"{text}{commit}, as at {what}")
    return Step(
        "Code", "Changed", "half", "Changed", f"{text}, but it was {short_hash(then)} at {what}"
    )


def _backtest_step(ws, d, runs, vals, closed) -> Step:
    from paper2prod.web.result import variants_tried

    if not runs:
        if closed:
            return _stopped("Backtest", "Never run")
        return Step("Backtest", "To do", "todo", "No runs", "No runs yet")
    failed = sum(1 for r in runs if r.status == "failed")
    text = f"{_plural(len(runs), 'run')}, {failed or 'none'} failed"
    link = (f"/runs?strategy={runs[0].strategy}", "All runs")
    when = _day(runs[0].created_at, ws.tz)
    latest = headline_run(runs, vals)
    if latest is None and runs[0].status == "running":
        text += f". The newest started {clock(runs[0].created_at, ws.tz)} and hasn't finished"
        return Step("Backtest", "Not finished", "now", "Started", text, when, link=link)
    if latest is None:
        return Step("Backtest", "Failed", "bad", "Failed", text, when, link=link)
    tried = variants_tried(latest, runs, len(d.variants()))
    if tried:
        text += f". {_plural(tried, 'variant')} tried"
    sharpe = _num((latest.metrics or {}).get("sharpe"))
    text += f". Latest Sharpe {sharpe}, {cost_words(latest.cost_level)}"
    if latest.replication_mode:
        text += ", for the paper's own version, the only one run"
    if latest.synthetic:
        text += " on synthetic data"
    return Step(
        "Backtest",
        "Done",
        "ok",
        _plural(len(runs), "run"),
        text,
        when,
        link=(f"/runs/{latest.id}", "Latest result"),
    )


def _stopped(name: str, text: str) -> Step:
    return Step(name, "Stopped", "lock", "Stopped", f"{text}. Its paper is rejected")


def _validation_step(ws, vals, finished, closed) -> Step:
    running = running_validation(vals)
    if running is not None:
        done = shuffles(running, ws.validations_dir, ws.tz)
        text = f"{done}. An interrupted validation stays here until you carry on with it"
        link = (f"/validations/{running.id}", "Progress")
        return Step("Validation", "Running", "now", "Running", text, link=link)
    if finished is None:
        if vals and vals[0].status == "failed":
            link = (f"/validations/{vals[0].id}", "What went wrong")
            when = _day(vals[0].created_at, ws.tz)
            return Step(
                "Validation", "Stopped", "bad", "Stopped", "It didn't finish", when, link=link
            )
        if closed:
            return _stopped("Validation", "Never run")
        return Step("Validation", "To do", "todo", "To do", "Not run yet")
    r = finished.result
    bad, part = failed_tests(r, "fail"), failed_tests(r, "partial")
    text = f"{r.get('passed')} of {r.get('of')} rules met"
    if bad:
        text += f". {len(bad)} failed: {', '.join(bad)}"
    if part:
        text += f". {len(part)} partial: {', '.join(part)}"
    if not finished.gate_eligible:
        why = "synthetic data" if finished.synthetic else "a demo" if finished.demo else "--quick"
        text += f". It never counts at a gate: {why}"
    state, kind = ("Failed", "bad") if bad else ("Partial", "half") if part else ("Passed", "ok")
    if not finished.gate_eligible:
        state, kind = "Doesn't count", "half"
    word = f"{len(bad)} failed" if bad else f"{r.get('passed')} of {r.get('of')}"
    return Step(
        "Validation",
        state,
        kind,
        word,
        text,
        _day(finished.finished_at or finished.created_at, ws.tz),
        link=(f"/reports/{finished.id}", "Read the report"),
        detail="tests",
    )


def _gate1_step(ws, prom, finished, d, closed) -> Step:
    if prom is not None:
        report = prom.get("validation_id")
        return Step(
            "Gate 1",
            "Passed by you",
            "ok",
            "By you",
            f"“{prom.get('note', '')}”",
            _day(prom.get("at"), ws.tz),
            link=(f"/reports/{report}", "Report, and Revoke") if report else None,
        )
    if ws.log_problem:
        return Step("Gate 1", "Unknown", "bad", "Unknown", "The promotions log can't be trusted")
    if d.demo:
        return Step("Gate 1", "Never", "lock", "Demo", "A demo strategy can never be promoted")
    if closed:
        text = "Its paper is rejected, so a promotion would be refused"
        return Step("Gate 1", "Closed", "lock", "Closed", text)
    if finished is None or not finished.gate_eligible:
        return Step(
            "Gate 1", "Locked", "lock", "Locked", "Needs a finished validation on real data"
        )
    if failed_tests(finished.result, "fail"):
        text = "The plan sends a failed strategy back to its spec, or to Rejected"
    else:
        text = "Meeting the rules never passes the gate. It needs your note and the ID typed"
    return Step(
        "Gate 1",
        "Only you",
        "you",
        "Only you",
        text,
        link=(f"/reports/{finished.id}/promote", "Open the review"),
    )


def _node_steps(ws, item, prom, node, sessions, order_sessions) -> list[Step]:
    have, need = item.shadow_have, ws.need
    link = (f"/strategies/{item.id}/sessions", "Every session")
    if prom is None:
        text = "Needs a Gate 1 promotion"
        if sessions:
            text += f". {_plural(len(sessions), 'earlier session')} on record"
        shadow = Step("Shadow", "Locked", "lock", "Locked", text, env="PAPER")
        if sessions:
            shadow.link = link
        return [
            shadow,
            Step(
                "Paper orders",
                "Locked",
                "lock",
                "Locked",
                "Needs its shadow sessions first",
                env="PAPER",
            ),
        ]
    detail = "sessions" if sessions else ""
    when = sessions[0].date if sessions else ""
    if node.problem:
        shadow = Step(
            "Shadow", "Unknown", "bad", "Unknown", node.problem, env="PAPER", detail=detail
        )
    elif need is None:
        shadow = Step(
            "Shadow",
            "Not set",
            "half",
            "Not set",
            f"{_plural(have, 'clean session')}, but node.shadow_sessions_required isn't set",
            when,
            "PAPER",
            link,
            detail,
        )
    else:
        done = have >= need
        state = "Done" if done else "Running" if sessions else "Not started"
        shadow = Step(
            "Shadow",
            state,
            "ok" if done else "pap" if sessions else "todo",
            f"{have} of {need}",
            f"{have} of {need} clean sessions at the promoted code",
            when,
            "PAPER",
            link,
            detail,
        )
    ready = need is not None and have >= need and not node.problem
    missing = []
    if not ready:
        missing.append(
            "its shadow sessions" if need is None else _plural(max(need - have, 0), "session")
        )
    if not node.orders_on:
        missing.append(f"{node.orders_key} is false")
    if order_sessions:
        orders = Step(
            "Paper orders",
            "Running" if node.orders_on else "Switched off",
            "pap" if node.orders_on else "half",
            _plural(len(order_sessions), "session"),
            f"{_plural(len(order_sessions), 'session')} with paper orders on record",
            order_sessions[0].date,
            "PAPER",
            link,
        )
    elif ready and node.orders_on:
        orders = Step(
            "Paper orders", "Allowed", "pap", "Allowed", "No session has sent an order yet"
        )
        orders.env = "PAPER"
    else:
        need_text = "Needs " + missing[0] if not ready else ""
        rest = "; ".join(filter(None, [need_text, *(missing if ready else missing[1:])]))
        text = rest if rest[:1] == "N" else f"Shadow is done, and {rest}"
        orders = Step("Paper orders", "Locked", "lock", "Locked", text, env="PAPER")
    return [shadow, orders]


def _later_steps(node: NodeFiles) -> list[Step]:
    nb = {"state": "Not built", "kind": "nb", "short": "Not built"}
    if node.kind == FX:
        never = "Forex stays on the paper account: no live path is built for it"
        return [
            Step("Gate 2", evidence=never, **nb),
            Step("Small live", evidence="Not planned for forex yet", env="LIVE", **nb),
            Step("Gate 3", evidence="Not planned for forex yet", **nb),
            Step("Scale up", evidence="Not planned for forex yet", env="LIVE", **nb),
        ]
    return [
        Step(
            "Gate 2",
            evidence="Paper orders matched against the backtest, then your decision",
            detail="gate2",
            **nb,
        ),
        Step(
            "Small live",
            evidence="Needs all three live keys. No strategy can trade live today",
            env="LIVE",
            **nb,
        ),
        Step(
            "Gate 3",
            evidence="Live costs and fills compared with the backtest's",
            detail="gate3",
            **nb,
        ),
        Step(
            "Scale up",
            evidence="Size grows only while live costs match the backtest",
            env="LIVE",
            **nb,
        ),
    ]


def later_gates() -> dict[str, Any]:
    """Gate 2's and Gate 3's rules as written in config/gates.yaml. Nothing evaluates them yet."""
    from paper2prod.config import ConfigError, load_gates

    try:
        g = load_gates()
    except ConfigError:
        return {}
    g2, g3 = g.gate2 or {}, g.gate3 or {}

    def share(v) -> str:
        return f"{float(v):.0%}" if v is not None else "not set"

    def match(rule: dict[str, Any]) -> str:
        m = rule.get("signal_match") or {}
        bars = m.get("tolerance_bars")
        return (
            f"{share(m.get('precision'))} precision and {share(m.get('recall'))} recall, "
            f"within {bars} bar{'' if bars == 1 else 's'}"
        )

    def least(v) -> str:
        return "not set" if v is None else f"{v} or more"

    slip, scale = g3.get("slippage") or {}, g3.get("scale_up") or {}
    return {
        "version": g.version,
        "gate2": [
            ("Sessions with paper orders", least(g2.get("min_sessions")), "order_sessions"),
            ("Signals", least(g2.get("min_signals")), "Not counted yet"),
            ("Signal match with the backtest", match(g2), "Not built"),
            (
                "Sessions lost to failed checks",
                f"{g2.get('max_sessions_lost_to_checks', 'not set')} at most",
                "Not counted yet",
            ),
        ]
        if g2
        else [],
        "gate3": [
            ("Live sessions", least(g3.get("min_sessions"))),
            ("Round trips", least(g3.get("min_round_trips"))),
            (
                "Slippage against the cost model",
                f"mean at most {slip.get('mean_max_x_cost', '?')}x, 95% upper bound at most "
                f"{slip.get('ci95_upper_max_x_cost', '?')}x",
            ),
            (
                "Commissions over the model",
                f"at most {share(g3.get('commissions_max_over_model'))}",
            ),
            ("Missed fills", f"at most {share(g3.get('missed_fills_max'))}"),
            ("Signal match with the backtest", match(g3)),
            (
                "Then, scaling up",
                f"at most {scale.get('max_size_multiple', '?')}x the size every "
                f"{scale.get('every_sessions', '?')} sessions",
            ),
        ]
        if g3
        else [],
    }


# --- what is needed next --------------------------------------------------------------------------


def _need(ws, sid, item, d, paper, prom, node, runs, vals, finished) -> Need:
    """The one next thing. Checked in the order that decides it: a broken log first, then the
    furthest step the strategy has reached."""
    if ws.log_problem:
        return Need(
            "Only you",
            "user",
            "The promotions log failed its check",
            f"{ws.log_problem} Until it is put right, nothing counts as promoted and no strategy "
            "can run.",
            "bad",
            ["uv run p2p promotions"],
        )
    if prom is not None:
        return need_on_paper(ws, sid, item, paper, node)
    if paper is not None and paper.status == "rejected":
        last = paper.latest_rejection
        on = f"You rejected it on {_day(last.at, ws.tz)}" if last else "You rejected it"
        why = f"{on}: “{last.reason}”." if last and last.reason else f"{on}, with no reason given."
        return Need(
            "Rejected",
            "x",
            "Its paper is rejected",
            f"{why} Nothing more happens to it, unless you reopen the paper on its page.",
            "",
            links=[(f"/papers/{paper.id}", "Open the paper")],
        )
    if paper is None and not d.demo:  # a demo never reaches Gate 1, so it needs none
        named = f"It names “{d.paper_id}”, and" if d.paper_id else "It names none, and"
        return Need(
            "Only you",
            "user",
            "Its paper isn't in your library",
            f"{named} Gate 1 needs one. Add the paper, then set paper_id in its strategy.yaml.",
            "warn",
            links=[("/papers/new", "Add a paper")],
        )
    spec = (f"/papers/{paper.id}?tab=spec", "Open the spec") if paper else ("", "")
    running = running_validation(vals)
    if running is not None:
        return Need(
            "Wait",
            "clock",
            "A validation is running",
            f"{shuffles(running, ws.validations_dir, ws.tz)}. If it was interrupted, carry on "
            "with this command. Don't run it while the validation is still going.",
            "",
            [f"uv run p2p validate run --resume {running.id}"],
            [(f"/validations/{running.id}", "Progress")],
        )
    if finished is not None and finished.gate_eligible and not d.demo:
        return _need_gate1(paper, finished, spec)
    if paper is not None and paper.status in ("to_read", "reading"):
        return Need(
            "Only you",
            "user",
            "Finish the spec",
            "Every field filled and cited, every quote on its page of the PDF. Backtests run "
            "before that, but the paper can't move on.",
            links=[spec],
        )
    first = [f"uv run p2p backtest run {sid}"]
    if not any(r.status == "ok" and not r.replication_mode for r in runs):
        if runs and runs[0].status == "running":
            return Need(
                "Wait",
                "clock",
                f"A backtest started {clock(runs[0].created_at, ws.tz)} hasn't finished",
                "If it was stopped, run it again with this command. Don't run it while the first "
                "one is still going.",
                "",
                first,
                [(f"/runs/{runs[0].id}", "Open the run")],
            )
        return Need(
            "Run a command",
            "term",
            "Run its first backtest",
            "A run on real data that finishes moves it to Backtest.",
            commands=first,
        )
    if d.demo:
        return Need(
            "Wait",
            "info",
            "It's a demo: its path ends here",
            "Demo strategies can be backtested and validated, but never promoted.",
            "",
        )
    if vals and vals[0].status == "failed":
        return Need(
            "Run a command",
            "term",
            "Its last validation didn't finish",
            vals[0].error or "No reason was recorded.",
            "bad",
            [f"uv run p2p validate run --resume {vals[0].id}"],
            [(f"/validations/{vals[0].id}", "What went wrong")],
        )
    why = "The eight Gate 1 tests, on real data. It takes a while and can be interrupted."
    if finished is not None:
        kind = "synthetic data" if finished.synthetic else "a quick validation"
        why = f"The last one was on {kind}, which never counts at a gate. {why}"
    return Need(
        "Run a command", "term", "Validate it", why, commands=[f"uv run p2p validate run {sid}"]
    )


def _reject(paper) -> str:
    """The paper's page with the reject form open. Nothing is rejected until it is sent."""
    return f"/papers/{paper.id}?reject=1#reject"


def _need_gate1(paper, finished, spec) -> Need:
    r = finished.result
    bad, part = failed_tests(r, "fail"), failed_tests(r, "partial")
    review = (f"/reports/{finished.id}/promote", "Open the Gate 1 review")
    reject = (_reject(paper), "Reject the paper…")
    met = f"{r.get('passed')} of {r.get('of')} rules are met"
    if bad:
        what = "rule" if len(bad) == 1 else "rules"
        return Need(
            "Only you",
            "user",
            f"{len(bad)} {what} failed: choose what happens to it",
            f"{', '.join(bad)}. The plan's two answers are going back to the spec, or rejecting "
            "the paper. The review still opens, and there you would have to accept each failure "
            "in writing.",
            "bad",
            links=[spec, reject, review],
        )
    tail = f", and {', '.join(part)} {'is' if len(part) == 1 else 'are'} partial" if part else ""
    return Need(
        "Only you",
        "user",
        "Decide Gate 1",
        f"{met}{tail}. You can promote it, send it back to its spec, or reject the paper. Meeting "
        "the rules never passes the gate by itself.",
        links=[review, spec, reject],
    )


def need_on_paper(ws, sid, item, paper, node: NodeFiles) -> Need:
    from paper2prod.node.reconcile import blocking

    check, run = _node_cmd(node, "check"), _node_cmd(node, "run")
    state = node.state
    if paper is not None and paper.status == "rejected":
        return Need(
            "Only you",
            "user",
            "Its paper is rejected, but its promotion still stands",
            "Rejecting a paper doesn't stop its strategy: the node may still run it. To stop it, "
            "revoke the promotion on its report.",
            "bad",
            links=[(f"/reports/{ws.active[sid].get('validation_id')}", "Go to Revoke")],
        )
    try:
        mismatch = blocking(node.dirs)
    except Exception:  # an unreadable file: the node will say so itself when it starts
        mismatch = None
    if mismatch is not None:
        how = "look into it, then clear it with a note"
        links = [(ws.sidebar()["monitor_url"].replace("/paper", "/ops"), "Open the monitor's Ops")]
        return Need(
            "Only you",
            "user",
            f"{mismatch.session} didn't match IBKR",
            f"The next session can't start until you {how}.",
            "bad",
            [_node_cmd(node, 'reconcile --clear --note "…"')],
            [] if node.kind == FX else links,
        )
    if state is not None and sid in (state.autopaused or {}):
        return Need(
            "Only you",
            "user",
            "It paused itself",
            "Its drawdown passed the auto-pause line. It opens nothing until you resume it with a "
            "note and its ID typed.",
            "warn",
            [_node_cmd(node, f'resume {sid} --confirm {sid} --note "…"')],
        )
    if state is not None and sid in (state.paused or {}):
        return Need(
            "Only you",
            "user",
            "You paused it",
            "It opens nothing until you unpause it. That works only while the node is stopped, and "
            "applies from the next start.",
            "warn",
            [_node_cmd(node, f'unpause {sid} --confirm {sid} --note "…"')],
        )
    if ws.need is None:
        return Need(
            "Your config",
            "term",
            "Choose how many shadow sessions it needs",
            "The node won't start until node.shadow_sessions_required is set in "
            "config/settings.yaml.",
            "warn",
        )
    left = ws.need - item.shadow_have
    if left > 0:
        return Need(
            "Run a command",
            "term",
            f"{left} more clean shadow {'session' if left == 1 else 'sessions'}",
            "A session counts when it runs on real-time data, ends clean and matches IBKR after "
            "the close. Editing the strategy's code starts the count again at 0.",
            commands=[check, run],
        )
    if not node.orders_on:
        return Need(
            "Your config",
            "term",
            "Shadow is done. Paper orders are your switch",
            f"The node stays in shadow while {node.orders_key} is false in config/settings.yaml. "
            "Nothing here changes it.",
            commands=[check],
        )
    return Need(
        "Run a command",
        "term",
        "Collect sessions with paper orders",
        "Gate 2 needs them, and Gate 2 isn't built yet, so this is as far as the path goes today.",
        commands=[check, run],
    )


# --- the side column ------------------------------------------------------------------------------


def scorecard(finished) -> list[dict[str, Any]]:
    if finished is None or not finished.result:
        return []
    order = {"fail": 0, "partial": 1, "pass": 2, "info": 3}
    cards = finished.result.get("tests", {})
    rows = [{"name": TEST_NAMES.get(k, k), **c} for k, c in cards.items()]
    return sorted(rows, key=lambda c: order.get(c.get("state"), 4))


def _warnings(ws, sid, paper, prom, vals) -> list[str]:
    out = []
    if prom is None:
        others = any(p.get("paper_id") == paper.id for p in ws.active.values()) if paper else True
        if paper is not None and paper.status == "paper_trading" and not others:
            out.append(
                "Its paper is still marked Paper trading in the library, but no strategy from it "
                "is promoted. The promotions log is what counts."
            )
        return out
    if running_validation(vals) is not None:
        out.append(
            "It is being validated again. Its promotion still stands, on the earlier validation."
        )
    newer = next((v for v in vals if v.status == "ok" and v.gate_eligible), None)
    if newer is not None and newer.id != prom.get("validation_id"):
        out.append(
            f"A newer validation exists ({newer.id}). The promotion stands on "
            f"{prom.get('validation_id')}; to use the new one, revoke and promote again."
        )
    if paper is None:
        out.append("Its paper isn't in the library any more.")
    elif paper.status not in ("paper_trading", "live", "rejected"):
        out.append(
            f"Its paper is still marked {paper.status_label} in the library. The promotion stands: "
            "the library's status only follows it, and wasn't updated."
        )
    return out


def _pinned(prom) -> list[tuple[str, str]]:
    """What the promotion fixed. The node checks these every time it starts."""
    if prom is None:
        return []
    setup = prom.get("setup") or {}
    params = setup.get("chosen_params") or {}
    line = setup.get("auto_pause_drawdown")
    rows = [
        ("Commit", (prom.get("git_commit") or "none")[:7]),
        ("Strategy code", short_hash(prom.get("code_hash"))),
        ("Settings", ", ".join(f"{k}={v}" for k, v in params.items()) or "defaults"),
        ("Auto-pause line", "none" if line is None else f"{float(line) * 100:.1f}%"),
    ]
    if setup.get("asset_class") == FX:
        rows += [("Pair", str(setup.get("pair"))), ("Window", str(setup.get("window")))]
    return rows


def config_today(ws, sid, prom) -> dict[str, Any] | None:
    """The sizes the node reads fresh from config, beside what they were at promotion. The node
    doesn't compare them, so the page does."""
    if prom is None:
        return None
    from decimal import Decimal, InvalidOperation

    from paper2prod.config import ConfigError, load_risk

    try:
        risk = load_risk()
    except ConfigError as exc:
        return {"problem": str(exc), "rows": []}
    if risk is None:
        return {"problem": "config/risk.yaml doesn't exist", "rows": []}
    setup = prom.get("setup") or {}
    if setup.get("asset_class") == FX:
        own = risk.forex.strategies.get(sid)
        pairs = [
            ("Sizing capital", "sizing_capital", risk.forex.sizing_capital),
            ("Largest position", "max_notional", own.max_notional if own else None),
        ]
        unit = f"{setup.get('currency') or ws.settings.base_currency} "
    else:
        own = risk.strategies.get(sid)
        pairs = [
            ("Sizing capital", "sizing_capital", risk.account.sizing_capital),
            ("Cash share", "cash_share", own.cash_share if own else None),
        ]
        unit = "US$"

    def show(key: str, v) -> str:
        if v is None:
            return "not set"
        try:
            n = Decimal(str(v))
        except InvalidOperation:
            return str(v)
        return f"{n * 100:.4g}%" if key == "cash_share" else f"{unit}{n:,.2f}"

    rows = []
    for label, key, now in pairs:
        then = setup.get(key)
        rows.append((label, show(key, now), show(key, then), show(key, now) == show(key, then)))
    return {"problem": None, "rows": rows, "same": all(r[3] for r in rows)}


# --- the slow questions ---------------------------------------------------------------------------


def next_session(ws: Workspace, node: NodeFiles) -> dict[str, Any]:
    """Which strategies this node would run now, which it would refuse and why, and whether it
    would send orders: the node's own rules, asked without starting anything."""
    from paper2prod.config import ConfigError, load_risk
    from paper2prod.node.state import NodeState

    try:
        risk = load_risk()
    except ConfigError as exc:
        return {"problem": str(exc), "runs": [], "refused": {}, "mode": "none", "why": []}
    state = node.state or NodeState()
    if node.kind == FX:
        from paper2prod.fx.calendar import FxCalendar
        from paper2prod.fx.session import decide_fx_mode, fx_eligible
        from paper2prod.node.eligibility import eligible

        try:
            cal = FxCalendar.from_settings(ws.settings)
            ok, refused = fx_eligible(
                ws.settings, ws.paths.base, risk, cal, cal.next_session(datetime.now(UTC))
            )
        except Exception:  # its own settings are incomplete: only the shared rules can be asked
            ok, refused = eligible(ws.settings, ws.paths.base, risk, asset_class=FX)
        orders, why = decide_fx_mode(ws.settings, state, ok)
    else:
        from paper2prod.node.eligibility import eligible
        from paper2prod.node.session import decide_mode

        ok, refused = eligible(ws.settings, ws.paths.base, risk)
        orders, why = decide_mode(ws.settings, state, ok)
    needs = config_needs(ws, node, risk)
    return {
        "problem": needs,
        "runs": [r.id for r in ok],
        "refused": {r.strategy: list(r.reasons) for r in refused},
        "mode": "none" if not ok else ORDERS if orders else "shadow",
        "why": why if ok else [],
    }


def config_needs(ws: Workspace, node: NodeFiles, risk) -> str | None:
    """What the node says is missing from config before it can start, or None."""
    try:
        if node.kind == FX:
            from paper2prod.fx.session import require_fx_config

            require_fx_config(ws.settings, risk)
        else:
            from paper2prod.node.session import require_config

            require_config(ws.settings, risk)
    except Exception as exc:  # NodeError, in the node's own words
        return str(exc)
    return None

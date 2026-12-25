"""The Pipeline: every strategy by stage, with the three gates between the stages.

Read-only. Cards only ever move because something happened elsewhere (a strategy folder was
created, a run finished, a promotion you typed); nothing here moves them.

- **Spec:** papers you're Reading or have Spec written, with no strategy folder yet.
- **Code:** strategy folders with no completed run.
- **Backtest:** strategies with at least one completed run.
- **Paper trading:** promoted strategies, with how far their shadow sessions have come.
- **Small live, Scale up:** empty until Gate 2 and Gate 3 are built.

Strategies of rejected papers leave the columns and are listed with the paper under Rejected.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from paper2prod.validation.run import TESTS

TEST_NAMES = {
    "replication": "Replication",
    "in_sample_permutation": "In-sample permutation",
    "walk_forward": "Walk-forward",
    "walk_forward_permutation": "Walk-forward permutation",
    "post_publication": "Post-publication",
    "cost_stress": "Cost stress",
    "deflated_sharpe": "Deflated Sharpe",
    "trade_reshuffle": "Trade reshuffle",
}
assert set(TEST_NAMES) == set(TESTS)


@dataclass
class Card:
    """One strategy (or paper, in Spec) on the board.

    Every card shows a status (``flag``, with an icon picked by ``tone``), and at most one figure:
    the number that matters for its stage (``fig``, with ``fig_label`` saying what it is).
    """

    key: str
    name: str
    paper: str
    variants: str
    when: str
    sort_at: datetime
    flag: str = ""
    tone: str = "idle"  # ready | running | paper | idle | muted | warn
    fig: str = ""
    fig_label: str = ""
    detail: str = ""
    detail_warn: bool = False
    href: str = ""
    strategy_id: str = ""


@dataclass
class Column:
    title: str
    empty: str
    cards: list[Card] = field(default_factory=list)
    gate_before: str = ""
    env: str = ""  # PAPER | LIVE: which IBKR account the stage trades in


@dataclass
class Waiting:
    name: str
    passed: int
    of: int
    reasons: list[str]
    href: str
    strategy_id: str


@dataclass
class Rejected:
    name: str
    paper: str
    reason: str
    when: str
    strategies: list[str]


def _surname(author: str) -> str:
    """'Gao, Lei' -> 'Gao'; 'Lei Gao' -> 'Gao'; 'Gao' -> 'Gao'."""
    author = author.strip()
    if "," in author:
        return author.split(",")[0].strip()
    return author.split()[-1] if author else author


def paper_label(paper) -> str:
    """'Gao, Han, Li & Zhou (2018)': surnames as written, and the year."""
    if paper is None:
        return ""
    names = [_surname(a) for a in paper.authors]
    if not names:
        who = ""
    elif len(names) == 1:
        who = names[0]
    else:
        who = ", ".join(names[:-1]) + " & " + names[-1]
    year = (paper.published or "")[:4]
    return f"{who} ({year})" if who and year else who or year


def when_label(at: datetime | None, now: datetime, tz: ZoneInfo) -> str:
    if at is None:
        return ""
    secs = (now - at).total_seconds()
    if secs < 90:
        return "Just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 12 * 3600:
        return f"{int(secs // 3600)}h ago"
    local, today = at.astimezone(tz), now.astimezone(tz)
    if local.date() == today.date():
        return "Today"
    # Not strftime("%-d"): Windows has no %-d (the day without a leading zero).
    day = f"{local:%b} {local.day}"
    return day if local.year == today.year else f"{day}, {local.year}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _num(value: float | None) -> str:
    """Two decimals, with a real minus sign; a dash when there's no value."""
    return "—" if value is None else f"{value:.2f}".replace("-", "\u2212")


def build(
    *,
    papers: list,
    strategies: dict,
    runs: list,
    validations: list,
    promotions: dict | None = None,  # strategy ID -> its standing Gate 1 promotion
    on_paper=None,  # strategy ID -> (flag, tone, figure, its label), for a promoted one
    spec_status,  # paper_id -> (filled_count, check or None)
    folder_mtime,  # strategy Found -> datetime
    tz: ZoneInfo,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    by_id = {p.id: p for p in papers}
    rejected_ids = {p.id for p in papers if p.status == "rejected"}

    runs_by: dict[str, list] = {}
    for r in runs:
        runs_by.setdefault(r.strategy, []).append(r)
    vals_by: dict[str, list] = {}
    for v in validations:  # newest first
        vals_by.setdefault(v.strategy, []).append(v)
    run_index = {r.id: r for r in runs}

    spec, code, backtest, paper_trading = [], [], [], []
    promotions = promotions or {}
    waiting: list[Waiting] = []
    with_strategy = set()
    rejected_strategies: dict[str, list[str]] = {}

    for sid, found in sorted(strategies.items()):
        d = found.definition
        if d.paper_id:
            with_strategy.add(d.paper_id)
        if d.paper_id in rejected_ids:
            rejected_strategies.setdefault(d.paper_id, []).append(sid)
            continue
        paper = by_id.get(d.paper_id)
        rs = runs_by.get(sid, [])
        ok = [r for r in rs if r.status == "ok" and not r.replication_mode]
        vs = vals_by.get(sid, [])
        stamps = [r.created_at for r in rs] + [v.created_at for v in vs]
        last = max(stamps) if stamps else folder_mtime(found)
        card = Card(
            key=sid,
            name=d.description.removesuffix(".") if d.description else sid,
            paper=paper_label(paper) or (d.paper_id or "No paper"),
            variants="",
            when=when_label(last, now, tz),
            sort_at=last,
            href=f"/runs?strategy={sid}",
            strategy_id=sid,
        )
        distinct = {json.dumps(r.params, sort_keys=True) for r in ok}
        card.variants = _plural(len(distinct), "variant")

        running = next((v for v in vs if v.status == "running"), None)
        finished = next((v for v in vs if v.status == "ok"), None)
        if running is not None:
            card.flag = (
                f"Validating · {running.permutations_done}/{running.n_permutations} shuffles"
            )
            card.tone = "running"
            card.href = f"/validations/{running.id}"
        elif sid in promotions:
            prom = promotions[sid]
            card.flag, card.tone, card.fig, card.fig_label = (
                on_paper(sid) if on_paper else ("Promoted", "paper", "", "")
            )
            card.href = f"/reports/{prom.get('validation_id')}"
            card.detail = (
                f"Promoted {prom['at'][:10]} · Gate 1 · commit {(prom.get('git_commit') or '')[:7]}"
            )
            card.when = when_label(datetime.fromisoformat(prom["at"]), now, tz)
            paper_trading.append(card)
            continue
        elif finished is not None and finished.gate_eligible:
            card.flag, card.tone = "Ready for Gate 1", "ready"
            card.href = f"/reports/{finished.id}"
            r = finished.result or {}
            reasons = [
                f"{TEST_NAMES[k]}: {c['result']}"
                for k, c in r.get("tests", {}).items()
                if c["state"] in ("fail", "partial")
            ]
            waiting.append(
                Waiting(card.name, r.get("passed", 0), r.get("of", 7), reasons, card.href, sid)
            )
        elif d.demo:
            card.flag, card.tone = "Demo · can't be promoted", "muted"
        elif vs and all(v.synthetic for v in vs):
            card.flag, card.tone = "Synthetic only", "warn"
        if finished is not None and card.tone != "ready" and running is None:
            card.href = f"/reports/{finished.id}"

        if not ok:
            failed = sum(1 for r in rs if r.status == "failed")
            if not card.flag:
                card.flag, card.tone = (
                    ("Not run yet", "idle") if not failed else ("Runs failed", "warn")
                )
            card.fig, card.fig_label = "0", "completed runs"
            card.detail = "No runs yet" if not failed else _plural(failed, "failed run")
            card.variants = "0 variants"
            code.append(card)
            continue

        basis = run_index.get((finished.result or {}).get("chosen_run_id")) if finished else None
        if basis is None:
            ones = [r for r in ok if r.cost_level == "1x"] or ok
            basis = max(ones, key=lambda r: r.created_at)
        if not card.flag:
            card.flag = "Backtested"
        card.fig = _num((basis.metrics or {}).get("sharpe"))
        card.fig_label = "Sharpe, long-only, after costs" + (
            " (synthetic)" if basis.synthetic else ""
        )
        backtest.append(card)

    for p in papers:
        if p.status not in ("reading", "spec_written") or p.id in with_strategy:
            continue
        filled, check = spec_status(p.id)
        spec.append(
            Card(
                key=p.id,
                name=p.title,
                paper=paper_label(p),
                fig=f"{filled}/5",
                fig_label="spec fields",
                detail=(
                    ""
                    if check is None
                    else "Spec check passes"
                    if check.ok
                    else f"Spec check: {_plural(len(check.errors), 'error')}"
                ),
                detail_warn=check is not None and not check.ok,
                variants="No runs yet",
                when=when_label(p.updated_at, now, tz),
                sort_at=p.updated_at,
                href=f"/papers/{p.id}",
                flag="Spec written" if p.status == "spec_written" else "Reading",
            )
        )

    for col in (spec, code, backtest):
        col.sort(key=lambda c: c.sort_at, reverse=True)

    columns = [
        Column(
            "Spec",
            "Papers you're reading or have specced appear here until they have a strategy folder.",
            spec,
        ),
        Column(
            "Code",
            "Strategy folders with no completed backtest. Create one from a paper's spec.",
            code,
        ),
        Column("Backtest", "Strategies with at least one completed backtest.", backtest),
        Column(
            "Paper trading",
            "Opens after you pass a strategy through Gate 1. Real-time data, IBKR paper account.",
            paper_trading,
            gate_before="GATE 1",
            env="PAPER",
        ),
        Column(
            "Small live",
            "Opens after a strategy passes Gate 2. Smallest size; fills compared with paper.",
            gate_before="GATE 2",
            env="LIVE",
        ),
        Column(
            "Scale up",
            "Size grows only while live costs match the backtest.",
            gate_before="GATE 3",
            env="LIVE",
        ),
    ]

    rejected = []
    for p in papers:
        if p.status != "rejected":
            continue
        last = p.latest_rejection
        rejected.append(
            Rejected(
                name=p.title,
                paper=paper_label(p),
                reason=last.reason if last and last.reason else "",
                when=when_label(last.at if last else p.updated_at, now, tz),
                strategies=rejected_strategies.get(p.id, []),
            )
        )

    in_columns = [c for col in (code, backtest, paper_trading) for c in col]
    return {
        "columns": columns,
        "waiting": waiting,
        "rejected": rejected,
        "n_strategies": len(in_columns),
        "n_papers": len(
            {strategies[c.strategy_id].definition.paper_id for c in in_columns} - {None}
        ),
        "n_runs": len(runs),
    }

"""What the research app knows about every strategy: one read, shared by the whole page.

The sidebar, the strategy path, the sessions list and the deployment page all show the same
strategies from the same places: the library, the strategy folders, the runs log, the promotions
log and the files the paper nodes leave behind. ``Workspace`` reads them once per request, so two
parts of one page can never disagree.

Read-only. Nothing here runs a command, moves a strategy or writes a file, and every rule it
reports (what counts as a clean shadow session, whether a promotion stands) is asked of the code
that enforces it. The checks that call git are slow, so they are not made here: see
``paper2prod.web.path``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from paper2prod.node.state import NodeDirs, NodeState, clean_shadow_sessions, load_state
from paper2prod.web import pipeline
from paper2prod.web.latest import clock, finished_validation, headline_run, running_validation

# The whole path, in the order docs/plan.md sets. The last four aren't built.
STEPS = (
    "Paper",
    "Spec",
    "Code",
    "Backtest",
    "Validation",
    "Gate 1",
    "Shadow",
    "Paper orders",
    "Gate 2",
    "Small live",
    "Gate 3",
    "Scale up",
)
NOT_BUILT = ("Gate 2", "Small live", "Gate 3", "Scale up")
# One mark per step, and how it reads. "": still to do, or stopped. nb: not built.
MARKS = {
    "ok": "done",
    "now": "not done yet",  # the next step, whether or not anyone has started it
    "bad": "failed",
    "wait": "waiting for you",
    "half": "partly done",
    "pap": "in the paper account",
}
FX, EQUITY = "fx", "equity"


@dataclass
class NodeFiles:
    """One paper node's own record: which strategies are paused, and every finished session."""

    kind: str  # equity | fx
    title: str
    dirs: NodeDirs
    orders_on: bool  # the config switch that allows paper orders at all
    orders_key: str
    state: NodeState | None = None
    problem: str | None = None

    @property
    def exists(self) -> bool:
        return self.state is not None or self.problem is not None

    @property
    def sessions(self) -> dict[str, dict[str, Any]]:
        """Finished sessions by date, newest first."""
        if self.state is None or not isinstance(self.state.sessions, dict):
            return {}
        good = {k: v for k, v in self.state.sessions.items() if isinstance(v, dict)}
        return dict(sorted(good.items(), reverse=True))


@dataclass
class Item:
    """One strategy, as the sidebar and the path page start from it."""

    id: str
    name: str
    stage: str  # Code | Backtest | Paper trading | Rejected
    symbol: str
    asset_class: str
    demo: bool
    paper_id: str | None
    marks: list[str]
    word: str
    tone: str = ""  # "" | good | warn | bad | wait | paper
    n_runs: int = 0
    n_reports: int = 0
    n_sessions: int = 0
    n_decisions: int = 0
    paper_title: str = ""
    latest_run: str | None = None  # the completed run that stands for it: see latest.headline_run
    report: str | None = None  # the newest finished validation
    running: str | None = None  # a validation still running
    promoted: bool = False
    shadow_have: int = 0

    @property
    def label(self) -> str:
        """The progress track in words: its tooltip, and what a screen reader says."""
        done = sum(1 for m in self.marks if m == "ok")
        marks = zip(STEPS, self.marks, strict=True)
        words = [f"{step} {MARKS[m]}" for step, m in marks if m in MARKS]
        if self.stage == "Rejected" and self.marks[0] == "bad":
            words[0] = "Paper rejected"
        if self.marks[0] == "half":  # no paper in the library, so no spec either
            words[:2] = ["Paper missing", "Spec missing"]
        return f"{done} of {len(STEPS)} steps done: {', '.join(words)}"


@dataclass
class Session:
    """One strategy's part in one finished session of its node."""

    date: str
    mode: str
    data: str
    clean: bool | None
    reconciled: bool | None
    counts: bool
    why: str
    result: str | None
    currency: str
    fills: int | None
    blocked: dict[str, int] = field(default_factory=dict)
    shrinks: int | None = None
    forced_flattens: int | None = None
    flat: bool | None = None
    runs: int | None = None


def _node(kind: str, title: str, dirs: NodeDirs, orders_on: bool, key: str) -> NodeFiles:
    node = NodeFiles(kind, title, dirs, orders_on, key)
    if dirs.state.exists():
        try:
            node.state = load_state(dirs.state)
        except Exception as exc:  # cut short, edited, not JSON: say so, never guess
            node.problem = f"{dirs.state} can't be read ({type(exc).__name__})"
    return node


class Workspace:
    def __init__(self, state) -> None:
        from paper2prod.backtest.runner import Paths
        from paper2prod.backtest.strategies import discover
        from paper2prod.promotion import PromotionError, log_for
        from paper2prod.validation.store import ValidationStore

        self.app = state
        self.settings = state.settings
        self.paths = Paths(state.base_dir, state.settings)
        self.validations_dir = self.paths.db.parent / "validations"
        self.tz = ZoneInfo(state.settings.display_timezone)
        self.papers, self.paper_errors = state.store.all()
        self.paper_by_id = {p.id: p for p in self.papers}
        self.found, self.problems = discover(state.strategy_roots)
        self.runs = state.runs.list()
        self.validations = ValidationStore(state.runs).list()
        self.runs_by: dict[str, list] = {}
        for r in self.runs:
            self.runs_by.setdefault(r.strategy, []).append(r)
        self.vals_by: dict[str, list] = {}
        for v in self.validations:  # newest first
            self.vals_by.setdefault(v.strategy, []).append(v)

        # The promotions log. When its history check fails nothing counts as promoted, and the
        # pages must say why instead of quietly showing no promotions.
        self.log = log_for(self.paths)
        self.log_problem: str | None = None
        self.records: list[dict[str, Any]] = []
        self.active: dict[str, dict[str, Any]] = {}
        try:
            self.records = self.log.records()
            self.active = self.log.active()
        except PromotionError as exc:
            self.log_problem = str(exc)

        node_root = self.paths.db.parent / "node"
        s = self.settings
        self.nodes = {
            EQUITY: _node(
                EQUITY,
                "Stock node",
                NodeDirs(node_root / "paper"),
                s.node.paper.orders,
                "node.paper.orders",
            ),
            FX: _node(
                FX,
                "Forex node",
                NodeDirs(node_root / "paper-fx"),
                s.forex.paper_orders,
                "forex.paper_orders",
            ),
        }
        self.need: int | None = s.node.shadow_sessions_required
        self._items: dict[str, Item] | None = None
        self._board: dict[str, Any] | None = None

    # --- the board --------------------------------------------------------------------------------

    def board(self, spec_status=None) -> dict[str, Any]:
        """The Pipeline's columns. Without ``spec_status`` the spec check (which opens the PDF)
        is left out, which is all the sidebar needs."""
        if spec_status is None and self._board is not None:
            return self._board
        data = pipeline.build(
            papers=self.papers,
            strategies=self.found,
            runs=self.runs,
            validations=self.validations,
            promotions=self.active,
            on_paper=self._on_paper,
            spec_status=spec_status or (lambda _pid: (0, None)),
            folder_mtime=lambda f: datetime.fromtimestamp(f.folder.stat().st_mtime, tz=UTC),
            tz=self.tz,
        )
        if spec_status is None:
            self._board = data
        return data

    def _on_paper(self, sid: str) -> tuple[str, str, str, str]:
        """A promoted strategy's card: what it is doing, and its count of shadow sessions."""
        item, node = self.items[sid], self.node_of(sid)
        done = self.need is not None and item.shadow_have >= self.need
        flag = "In shadow"
        if done:
            flag = "Paper orders allowed" if node.orders_on else "Shadow done"
        if item.tone == "warn":  # paused, by itself or by hand
            flag = item.word
        if self.need is None:
            fig, label = str(item.shadow_have), "clean shadow sessions; how many it needs isn't set"
        else:
            fig, label = f"{item.shadow_have} of {self.need}", "clean shadow sessions"
        return flag, item.tone or "paper", fig, label

    # --- one strategy -----------------------------------------------------------------------------

    @property
    def items(self) -> dict[str, Item]:
        if self._items is None:
            self._items = {sid: self._item(sid) for sid in sorted(self.found)}
        return self._items

    def node_of(self, sid: str) -> NodeFiles:
        """The node that runs this strategy: decided by its promotion, else by its folder."""
        kind = (self.active.get(sid) or {}).get("asset_class")
        if kind is None and sid in self.found:
            kind = self.found[sid].definition.asset_class
        return self.nodes[FX if kind == FX else EQUITY]

    def shadow_have(self, sid: str) -> int:
        """Clean shadow sessions at the promoted code, as the node itself counts them."""
        prom, node = self.active.get(sid), self.node_of(sid)
        if prom is None or node.state is None:
            return 0
        try:
            return clean_shadow_sessions(node.state, sid, prom.get("code_hash") or "")
        except (AttributeError, TypeError):
            return 0

    def _item(self, sid: str) -> Item:
        d = self.found[sid].definition
        paper = self.paper_by_id.get(d.paper_id)
        runs, vals = self.runs_by.get(sid, []), self.vals_by.get(sid, [])
        ok = [r for r in runs if r.status == "ok"]
        # The board's own test for "has a completed run": the paper's version doesn't count.
        backtested = any(not r.replication_mode for r in ok)
        running, finished = running_validation(vals), finished_validation(vals)
        rejected = paper is not None and paper.status == "rejected"
        promoted = sid in self.active
        node = self.node_of(sid)

        marks = [""] * 8 + ["nb"] * 4
        marks[0] = "half" if paper is None else "bad" if rejected else "ok"
        # A rejected paper's spec still counts as done if it was ever marked written.
        written = ("spec_written", "backtested", "paper_trading", "live")
        specced = paper is not None and (
            paper.status in written or (rejected and any(h.to in written for h in paper.history))
        )
        marks[1] = "ok" if specced else "half" if paper is None else "now"
        marks[2] = "ok"
        marks[3], word, tone, stage = "now", "Not run yet", "", "Code"
        if backtested:
            stage, word, marks[3], marks[4] = "Backtest", "Backtested", "ok", "now"
        elif runs and runs[0].status == "running":
            word = f"Started {clock(runs[0].created_at, self.tz)}, not finished"
        elif ok:
            word = "Only the paper's version ran"
        elif runs:
            marks[3], word, tone = "bad", "Runs failed", "bad"
        if finished is not None:
            cards = finished.result.get("tests", {}).values()
            failed = sum(1 for c in cards if c["state"] == "fail")
            whole = finished.result.get("passed") == finished.result.get("of")
            marks[4] = "bad" if failed else "ok" if whole else "half"
            if finished.gate_eligible:
                marks[5] = "wait"
                word = f"{pipeline._plural(failed, 'rule')} failed" if failed else "Report ready"
                tone = "bad" if failed else "wait"
            else:
                marks[4] = "half"
                word, tone = ("Synthetic only", "warn") if finished.synthetic else (word, tone)
        elif vals and vals[0].status == "failed":
            marks[4], word, tone = "bad", "Validation failed", "bad"
        if d.demo and backtested:
            word, tone = "Demo", ""
        if running is not None:
            marks[4] = "now"
            done = running.permutations_done * 100 // max(1, running.n_permutations)
            word = f"Validating, {done}%"
            tone = "good"

        have = 0
        if promoted:
            stage, marks[5] = "Paper trading", "ok"
            have = self.shadow_have(sid)
            ready = self.need is not None and have >= self.need
            marks[6] = "ok" if ready else "pap"
            tone = "paper"
            if ready and node.orders_on:
                marks[7], word = "pap", "Shadow done, orders allowed"
            elif ready:
                word = f"Shadow {have} of {self.need} done"
            else:
                word = f"Shadow {have} of {self.need if self.need is not None else 'not set'}"
            if node.state is not None and sid in (node.state.autopaused or {}):
                word, tone = "Auto-paused", "warn"
            elif node.state is not None and sid in (node.state.paused or {}):
                word, tone = "Paused by hand", "warn"
        if rejected:
            stage, word, tone = "Rejected", "Paper rejected", ""
            # Nothing is under way or waits for you any more; what was done stays done.
            marks = ["" if m in ("now", "wait") else m for m in marks]
        latest = headline_run(runs, vals)

        return Item(
            id=sid,
            name=d.description.removesuffix(".") if d.description else sid,
            stage=stage,
            symbol=d.symbol,
            asset_class=d.asset_class,
            demo=d.demo,
            paper_id=d.paper_id,
            marks=marks,
            word=word,
            tone=tone,
            n_runs=len(runs),
            n_reports=len(vals),
            n_sessions=len(self.sessions(sid)),
            n_decisions=len(self.decisions(sid)),
            paper_title=paper.title if paper is not None else "",
            latest_run=latest.id if latest else None,
            report=finished.id if finished else None,
            running=running.id if running else None,
            promoted=promoted,
            shadow_have=have,
        )

    def decisions(self, sid: str | None = None) -> list[dict[str, Any]]:
        """Every promotion and revoke on record, newest first."""
        return [r for r in reversed(self.records) if sid is None or r.get("strategy") == sid]

    def sessions(self, sid: str) -> list[Session]:
        """Every finished session this strategy ran in, and whether each one counts towards its
        shadow sessions. Whether it counts is asked of the node's own rule, one session at a
        time; ``why`` puts the same record into words."""
        out = []
        prom = self.active.get(sid)
        pinned = (prom or {}).get("code_hash")
        node = self.node_of(sid)
        for day, s in node.sessions.items():
            ran = (s.get("strategies") or {}).get(sid)
            if not isinstance(ran, dict):
                continue
            only = NodeState(sessions={day: s})
            counts = bool(pinned) and clean_shadow_sessions(only, sid, pinned) == 1
            out.append(
                Session(
                    date=day,
                    mode=str(s.get("mode") or "unknown"),
                    data=str(s.get("data") or "unknown"),
                    clean=s.get("clean"),
                    reconciled=s.get("reconciled"),
                    counts=counts,
                    why=_why(s, ran, pinned, counts, node.kind),
                    result=ran.get("result"),
                    currency=str(s.get("currency") or "USD"),
                    fills=ran.get("fills"),
                    blocked=ran.get("blocked") if isinstance(ran.get("blocked"), dict) else {},
                    shrinks=ran.get("shrinks"),
                    forced_flattens=ran.get("forced_flattens"),
                    flat=ran.get("flat"),
                    runs=s.get("runs"),
                )
            )
        return out

    # --- the sidebar ------------------------------------------------------------------------------

    def sidebar(self, open_id: str | None = None, page: str = "") -> dict[str, Any]:
        """The strategies grouped by stage, in the board's order, and the open one's pages."""
        board = self.board()
        by_title = {c.title: [k.strategy_id for k in c.cards] for c in board["columns"]}
        groups = {
            title: [self.items[sid] for sid in by_title.get(title, []) if sid in self.items]
            for title in ("Backtest", "Paper trading", "Code")
        }
        rejected = [i for i in self.items.values() if i.stage == "Rejected"]
        spec = next((c.cards for c in board["columns"] if c.title == "Spec"), [])
        return {
            "groups": groups,
            "rejected": rejected,
            "rejected_papers": board["rejected"],
            "spec": spec,
            "open": self.items.get(open_id or ""),
            "page": page,
            "n_papers": len(self.papers),
            "paper_ids": set(self.paper_by_id),
            "n_runs": len(self.runs),
            "n_reports": len(self.validations),
            "log_problem": self.log_problem,
            "monitor_url": f"http://127.0.0.1:{self.settings.monitor.port}/paper",
        }


def _why(
    s: dict[str, Any], ran: dict[str, Any], pinned: str | None, counts: bool, kind: str
) -> str:
    """Why a session counts towards the shadow sessions, or the first reason it doesn't."""
    if counts:
        # A forex shadow session sends nothing, so only the node's own book is checked.
        ended = "forex book flat" if kind == FX else "matched IBKR"
        return f"Real-time data, clean, {ended}"
    if s.get("mode") != "shadow" or ran.get("mode") != "shadow":
        return "Paper orders were on: only shadow sessions count here"
    if pinned is None:
        return "The strategy isn't promoted now"
    if ran.get("code_hash") != pinned:
        return "The strategy's code was different from the promoted code"
    if s.get("data") != "real-time":
        return f"Data was {s.get('data') or 'unknown'}, not real-time"
    if s.get("reconciled") is False:
        return "Didn't match IBKR after the close"
    if s.get("reconciled") is None:
        return "Not compared with IBKR after the close"
    return "The session wasn't clean: see the monitor's events for that day"


def workspace(request) -> Workspace:
    """This request's workspace: read once, whoever asks first."""
    ws = getattr(request.state, "workspace", None)
    if ws is None:
        ws = request.state.workspace = Workspace(request.app.state)
    return ws

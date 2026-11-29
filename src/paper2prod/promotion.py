"""Gate 1 promotion: your decision to move a strategy from Backtest to (IBKR) paper trading.

Only you pass a gate. A promotion needs a finished validation that can count toward Gate 1,
an explicit acknowledgement of every test that didn't pass, your note, and the strategy's ID
typed out. It is refused outright, with the reason, for:

- a demo strategy, or a validation on synthetic data or with ``--quick``;
- a validation that isn't the strategy's latest finished one;
- a rejected paper, or a strategy that's already promoted;
- stale code: the strategy folder, or the platform code a run uses (``src/``,
  ``pyproject.toml``, ``uv.lock``), changed since the validation, or the validation itself ran
  with uncommitted platform changes. Paper trading must run exactly what was validated;
- unset risk values: ``account.sizing_capital`` and the strategy's ``cash_share`` in
  ``config/risk.yaml``, or cash shares over 100% across promoted strategies.

A promotion appends one line to ``data/promotions.jsonl`` (append-only; each line carries the
previous line's sha256, so an edited history is detected) and mirrors it in the runs log. It
records the validation, the report's sha256, the pinned commit and code hash, the gate rules
version, what you acknowledged, your note and the setup. Revoking only lowers risk, so it needs
just a note. Nothing here connects to IBKR: the paper node arrives in phase 2.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.backtest.runner import Paths
from paper2prod.backtest.runs import RunStore
from paper2prod.backtest.strategies import (
    code_hash,
    discover,
    git_state,
    platform_changed_since,
    platform_uncommitted,
)
from paper2prod.validation.store import Validation, ValidationStore
from paper2prod.web.pipeline import TEST_NAMES

# What each acknowledgement is about: the eight tests, plus the overlap with running strategies.
ACK_NAMES = TEST_NAMES | {"overlap": "Overlap with running strategies"}
GATE1 = {"gate": 1, "from_stage": "backtest", "to_stage": "paper_trading"}


class PromotionError(Exception):
    """The promotion can't go ahead; the message says why."""


@dataclass
class Ack:
    key: str  # the test's key
    state: str  # partial | fail
    text: str


@dataclass
class Review:
    """Everything the Gate 1 review shows, and whether a promotion can go ahead."""

    validation: Validation | None
    strategy_id: str
    refusals: list[str] = field(default_factory=list)
    acks: list[Ack] = field(default_factory=list)
    evidence: list[dict[str, str]] = field(default_factory=list)
    setup: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    pin: dict[str, Any] = field(default_factory=dict)
    strategy_def: Any = None  # the strategy's definition, when it was found

    @property
    def ok(self) -> bool:
        return not self.refusals


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# --- the log ----------------------------------------------------------------------------------


class PromotionLog:
    """``data/promotions.jsonl``, hash-chained, mirrored in the runs log's ``promotions``."""

    def __init__(self, path: Path, runs: RunStore) -> None:
        self.path = Path(path)
        self.runs = runs

    def lines(self) -> list[str]:
        if not self.path.exists():
            return []
        return [ln for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def _parse(self, number: int, line: str) -> dict[str, Any]:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rec = None
        if not isinstance(rec, dict):
            raise PromotionError(
                f"{self.path} line {number} isn't valid JSON: the promotion history was "
                "edited. Restore it from backup before promoting anything."
            )
        return rec

    def records(self) -> list[dict[str, Any]]:
        return [self._parse(i, ln) for i, ln in enumerate(self.lines(), 1)]

    def verify(self) -> None:
        """Raise if any line was edited, removed, reordered or added by hand.

        Two checks. The chain: each line names the hash of the line before it, which catches a
        change to any line that has a successor. The mirror: every line was also written to the
        runs log when it was appended, so the file must match it line for line. That catches
        what the chain alone can't: a changed, removed or hand-written last line, and a
        deleted file.
        """
        lines = self.lines()
        prev = None
        for i, line in enumerate(lines, 1):
            rec = self._parse(i, line)
            if rec.get("prev") != prev:
                raise PromotionError(
                    f"{self.path} line {i} doesn't follow the line before it: the promotion "
                    "history was edited. Restore it from backup before promoting anything."
                )
            prev = _sha(line)
        mirrored = self._mirrored()
        hashes = [_sha(line) for line in lines]
        if hashes != mirrored:
            pairs = enumerate(zip(hashes, mirrored, strict=False), 1)
            at = next((i for i, (a, b) in pairs if a != b), min(len(hashes), len(mirrored)) + 1)
            raise PromotionError(
                f"{self.path} doesn't match the runs log's copy from line {at} "
                f"({len(hashes)} lines in the file, {len(mirrored)} recorded): the promotion "
                "history was edited. Restore both from the same backup before promoting anything."
            )

    def _mirrored(self) -> list[str]:
        """The hash of every line ever appended, in order, from the runs log."""
        if not self.runs.path.exists():
            return []
        with self.runs._db() as con:
            return [r[0] for r in con.execute("SELECT hash FROM promotions ORDER BY seq")]

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        self.verify()
        lines = self.lines()
        record = {**record, "prev": _sha(lines[-1]) if lines else None}
        line = json.dumps(record, sort_keys=True, default=str)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        self._mirror(record, line)
        return record

    def _mirror(self, rec: dict[str, Any], line: str) -> None:
        with self.runs._db() as con:
            con.execute(
                "INSERT OR IGNORE INTO promotions (id, at, kind, strategy, paper_id, gate, "
                "from_stage, to_stage, validation_id, record, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec["id"],
                    rec["at"],
                    rec["kind"],
                    rec["strategy"],
                    rec.get("paper_id"),
                    rec["gate"],
                    rec["from_stage"],
                    rec["to_stage"],
                    rec.get("validation_id"),
                    line,
                    _sha(line),
                ),
            )

    def active(self) -> dict[str, dict[str, Any]]:
        """Strategy ID -> its standing promotion (promoted and not revoked since).

        Verifies the log first and raises ``PromotionError`` if it can't be vouched for: a
        promotion is a key, so an edited log must never answer "yes, promoted".
        """
        self.verify()
        out: dict[str, dict[str, Any]] = {}
        for rec in self.records():
            if rec["kind"] == "promote":
                out[rec["strategy"]] = rec
            elif rec["kind"] == "revoke":
                out.pop(rec["strategy"], None)
        return out

    def shown(self) -> dict[str, dict[str, Any]]:
        """``active()`` for pages that only display: nothing counts as promoted if the log
        can't be verified (the Gate 1 review and ``p2p promotions`` say why)."""
        try:
            return self.active()
        except PromotionError:
            return {}


def log_for(paths: Paths) -> PromotionLog:
    return PromotionLog(paths.db.parent / "promotions.jsonl", RunStore(paths.db))


# --- stale code ----------------------------------------------------------------------------------


def stale_reasons(run, strategy_folder: Path, base: Path, platform_dirty: bool | None) -> list[str]:
    """Why the code now differs from what the validated run used (empty if it doesn't).

    ``platform_dirty`` is whether the platform code had uncommitted changes when the validation
    ran (recorded from M7 on); for older validations, any uncommitted change in the repo counts.
    """
    out = []
    now_hash = code_hash(strategy_folder)
    if now_hash != run.code_hash:
        out.append(
            f"the strategy's code changed since the validation ({run.code_hash} then, "
            f"{now_hash} now): validate it again"
        )
    if run.git_commit is None or git_state(base).commit is None:
        out.append("no git commit to pin: paper trading must run a committed version")
        return out
    if platform_dirty if platform_dirty is not None else run.git_dirty:
        out.append(
            "the validation ran with uncommitted platform changes, so no commit reproduces it: "
            "commit them and validate again"
        )
    changed = platform_changed_since(base, run.git_commit)
    if changed is None:
        out.append(f"commit {run.git_commit[:7]} isn't in this repo")
    elif changed:
        more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
        out.append(
            f"platform code changed since commit {run.git_commit[:7]} "
            f"({', '.join(changed[:3])}{more}): validate again"
        )
    if platform_uncommitted(base):
        out.append("uncommitted changes in src/, pyproject.toml or uv.lock: commit or undo them")
    return out


# --- the review -----------------------------------------------------------------------------------


def _money(v: Decimal) -> str:
    return f"US${v:,.2f}"


def _result_mismatch(paths: Paths, v: Validation) -> str | None:
    """Why the validation's scorecard can't be trusted, or None.

    The scorecard lives twice: in the runs log's row, which the review reads, and in the
    ``result.json`` the validation wrote beside its shuffles. They must say the same thing, so
    a row edited after the fact can't turn a failed test into a pass.
    """
    path = paths.db.parent / "validations" / v.id / "result.json"
    if not path.is_file():
        return f"{path} is missing: the validation's result.json can't be checked against the row"
    try:
        on_disk = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"{path} can't be read ({exc}): result.json can't be checked against the row"
    if json.loads(json.dumps(v.result, default=str)) != on_disk:
        return (
            f"validation {v.id}'s scorecard in the runs log doesn't match its result.json "
            f"({path}): one of them was changed after the validation finished. Run it again."
        )
    return None


def review(
    strategy_id: str,
    settings,
    *,
    validation_id: str | None = None,
    base_dir: Path | None = None,
    library=None,
    risk=None,
    gates=None,
) -> Review:
    """What the Gate 1 review shows, including every reason a promotion would be refused."""
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    runs = RunStore(paths.db)
    vstore = ValidationStore(runs)
    finished = [v for v in vstore.list(strategy=strategy_id) if v.status == "ok" and v.result]
    v = vstore.get(validation_id) if validation_id else (finished[0] if finished else None)
    rv = Review(validation=v, strategy_id=strategy_id)
    if v is None or v.strategy != strategy_id:
        rv.refusals.append(
            f"no finished validation for {strategy_id}"
            if validation_id is None
            else f"validation {validation_id} isn't one of {strategy_id}'s"
        )
        return rv
    if v.status != "ok" or not v.result:
        rv.refusals.append(f"validation {v.id} hasn't finished ({v.status})")
        return rv

    found, _ = discover(paths.strategy_roots)
    strat = found.get(strategy_id)
    d = strat.definition if strat else None
    rv.strategy_def = d
    if strat is None:
        rv.refusals.append(f"strategy {strategy_id} isn't in research.strategies_path or examples/")
    if v.demo or (d is not None and d.demo):
        rv.refusals.append("a demo strategy can never be promoted")
    if v.synthetic:
        rv.refusals.append("the validation ran on synthetic data, which is never evidence")
    if v.quick:
        rv.refusals.append("a --quick validation never counts toward a gate: run the full one")
    if finished and finished[0].id != v.id:
        rv.refusals.append(f"a newer validation exists ({finished[0].id}): review that one")
    if not v.gate_eligible and not (v.demo or v.synthetic or v.quick):
        rv.refusals.append(f"validation {v.id} was recorded as not eligible for a gate")
    mismatch = _result_mismatch(paths, v)
    if mismatch:
        rv.refusals.append(mismatch)

    log = log_for(paths)
    try:
        active = log.active()
    except PromotionError as exc:
        rv.refusals.append(str(exc))
        active = {}
    if strategy_id in active:
        rv.refusals.append(
            f"{strategy_id} is already promoted (on {active[strategy_id]['at'][:10]})"
        )

    paper = None
    if library is not None and v.paper_id:
        try:
            paper = library.get(v.paper_id)
        except Exception as exc:
            # Not knowing whether the paper is rejected is a reason to stop, not to go on.
            first = (str(exc).splitlines() or [type(exc).__name__])[0]
            rv.refusals.append(
                f"paper {v.paper_id} can't be read, so its status can't be checked: {first}"
            )
    if paper is not None and paper.status == "rejected":
        rv.refusals.append(f"paper {paper.id} is rejected: reopen it first")

    run = runs.get(v.result.get("chosen_run_id")) if v.result else None
    if run is None:
        rv.refusals.append("the validation's chosen run is missing from the runs log")
    elif run.synthetic or run.demo:
        rv.refusals.append(
            f"the validation's chosen run {run.id} is marked "
            f"{'synthetic' if run.synthetic else 'demo'}: it can never count toward a gate"
        )
    elif strat is not None:
        rv.refusals.extend(
            stale_reasons(run, strat.folder, paths.base, v.result.get("platform_dirty"))
        )
        rv.pin = {
            "git_commit": run.git_commit,
            "strategy_commit": run.strategy_commit,
            "code_hash": run.code_hash,
            "run_id": run.id,
        }

    # Acknowledgements: every test that didn't pass.
    for key, card in v.result["tests"].items():
        name = TEST_NAMES[key]
        if card["state"] == "partial":
            rv.acks.append(Ack(key, "partial", f"I accept {name} as partial: {card['result']}"))
        elif card["state"] == "fail":
            rv.acks.append(
                Ack(key, "fail", f"I'm promoting despite a failed {name}: {card['result']}")
            )

    # The plan's rule is to promote only below a set correlation with running strategies.
    # Nothing computes that yet, so with another strategy promoted it is yours to accept.
    others_running = sorted(sid for sid in active if sid != strategy_id)
    if others_running:
        rv.acks.append(
            Ack(
                "overlap",
                "partial",
                "I'm promoting without a correlation check against the running "
                f"strategies ({', '.join(others_running)}): it isn't built yet",
            )
        )

    t = v.result["tests"]
    r = v.result
    rv.evidence = [
        {
            "state": "pass" if r["passed"] == r["of"] else "partial",
            "title": f"{r['passed']} of {r['of']} pass rules met",
            "detail": f"Rules v{v.gates_version}. "
            + (
                f"{len(rv.acks)} result(s) need your acknowledgement below."
                if rv.acks
                else "Every test passed."
            ),
        },
        {
            "state": t["post_publication"]["state"],
            "title": "After publication",
            "detail": t["post_publication"]["result"],
        },
        {
            "state": t["cost_stress"]["state"],
            "title": "At 2x costs",
            "detail": t["cost_stress"]["result"],
        },
        {
            "state": "partial" if others_running else "pass",
            "title": "Different enough from running strategies",
            "detail": "No strategy is paper trading or live yet: nothing to overlap with."
            if not others_running
            else f"{len(others_running)} promoted; not checked: correlation arrives with the "
            "paper node (phase 2). Acknowledge it below.",
        },
    ]

    if d is not None and d.asset_class == "fx":
        # Forex has its own limits and its own setup; the stock checks below don't apply to it.
        _fx_setup(rv, strategy_id, d, run, risk, settings, r)
        if gates is not None and not gates.gate2:
            rv.warnings.append(
                "Gate 2 rules aren't set in config/gates.yaml: set them before this strategy "
                "can be judged at Gate 2."
            )
        return rv

    # Setup: risk values are required, and only ever yours.
    srisk = risk.strategies.get(strategy_id) if risk is not None else None
    capital = risk.account.sizing_capital if risk is not None else None
    share = srisk.cash_share if srisk is not None else None
    if risk is None:
        rv.refusals.append(
            "config/risk.yaml doesn't exist: copy config/risk.example.yaml and set your own "
            "values (sizing capital, this strategy's cash share)"
        )
    else:
        if capital is None:
            rv.refusals.append("account.sizing_capital isn't set in config/risk.yaml")
        if share is None:
            rv.refusals.append(f"strategies.{strategy_id}.cash_share isn't set in config/risk.yaml")
        if share is not None:
            others = [
                (sid, risk.strategies[sid].cash_share)
                for sid in active
                if sid != strategy_id and sid in risk.strategies
            ]
            total = share + sum((s or Decimal(0) for _, s in others), Decimal(0))
            if total > 1:
                rv.refusals.append(
                    f"cash shares would total {total:.0%} across promoted strategies "
                    f"({', '.join(sid for sid, _ in others)} and {strategy_id}): at most 100%"
                )
    band = r["tests"]["trade_reshuffle"]["detail"]
    pause = band.get("auto_pause")
    rv.setup = [
        {
            "k": "Account",
            "v": "IBKR paper account (the paper node connects in phase 2)",
            "ok": True,
        },
        {
            "k": "Sizing capital (fixed setting)",
            "v": f"{_money(capital)}, not paper net liquidation value" if capital else "Not set",
            "ok": capital is not None,
        },
        {
            "k": "Share of settled cash",
            "v": (f"{share:.0%} · {_money(capital * share)}" if capital else f"{share:.0%}")
            if share is not None
            else "Not set",
            "ok": share is not None,
        },
        {
            "k": "Auto-pause drawdown",
            "v": f"{pause * 100:.1f}% (the reshuffle band's 95th percentile)".replace("-", "\u2212")
            if pause is not None
            else "Not available: too few trades",
            "ok": pause is not None,
        },
        {
            "k": "Symbol",
            "v": (run.symbol if run is not None and run.symbol else (d.symbol if d else "?")),
            "ok": True,
        },
        {"k": "Orders", "v": "As the strategy places them (see its strategy.py)", "ok": True},
    ]

    if gates is not None and not gates.gate2:
        rv.warnings.append(
            "Gate 2 rules aren't set in config/gates.yaml: set them before this strategy can be "
            "judged at Gate 2."
        )
    return rv


def _fx_setup(rv: Review, strategy_id: str, d, run, risk, settings, r) -> None:
    """The setup a forex promotion needs: the forex limits in config/risk.yaml, every one set,
    in the account's base currency. A forex promotion is to the paper account only."""
    base = settings.base_currency
    fx = risk.forex if risk is not None else None
    if risk is None:
        rv.refusals.append(
            "config/risk.yaml doesn't exist: copy config/risk.example.yaml and set your own "
            "forex values"
        )
    else:
        for name in fx.missing([strategy_id]):
            rv.refusals.append(f"{name} isn't set in config/risk.yaml")
    missing = [m for m in settings.forex.missing() if m != "forex.pairs"]
    if missing:
        rv.refusals.append("not set in config/settings.yaml: " + ", ".join(missing))
    if d.symbol not in settings.forex.pairs:
        rv.refusals.append(f"{d.symbol} isn't in forex.pairs in config/settings.yaml")
    capital = fx.sizing_capital if fx is not None else None
    srisk = fx.strategies.get(strategy_id) if fx is not None else None
    notional = srisk.max_notional if srisk is not None else None
    pause = r["tests"]["trade_reshuffle"]["detail"].get("auto_pause")

    def amount(v) -> str:
        return f"{base} {v:,.2f}"

    rv.setup = [
        {
            "k": "Account",
            "v": "IBKR paper account only. Forex is not built for a live account.",
            "ok": True,
        },
        {
            "k": "Forex sizing capital (fixed setting)",
            "v": amount(capital) if capital is not None else "Not set",
            "ok": capital is not None,
        },
        {
            "k": "Largest position value",
            "v": amount(notional) if notional is not None else "Not set",
            "ok": notional is not None,
        },
        {
            "k": "Auto-pause drawdown",
            "v": f"{pause * 100:.1f}% (the reshuffle band's 95th percentile)".replace("-", "\u2212")
            if pause is not None
            else "Not available: too few trades",
            "ok": pause is not None,
        },
        {"k": "Pair", "v": d.symbol, "ok": True},
        {
            "k": "Trading window",
            "v": f"{d.window.start} to {d.window.end}, {settings.forex.timezone}",
            "ok": True,
        },
        {"k": "Orders", "v": "As the strategy places them (see its strategy.py)", "ok": True},
    ]


# --- promote and revoke --------------------------------------------------------------------------


def _report_sha(paths: Paths, settings, validation_id: str, library) -> tuple[str, str]:
    from paper2prod.report.data import report_path
    from paper2prod.report.render import write_report

    path = report_path(paths, validation_id)
    if not path.exists():
        write_report(validation_id, settings, base_dir=paths.base, library=library)
    return str(path.relative_to(paths.base)) if path.is_relative_to(paths.base) else str(
        path
    ), "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def promote(
    strategy_id: str,
    settings,
    *,
    note: str,
    typed_id: str,
    acknowledged: set[str],
    validation_id: str | None = None,
    base_dir: Path | None = None,
    library=None,
    risk=None,
    gates=None,
) -> dict[str, Any]:
    """Promote through Gate 1. Raises PromotionError with every reason it can't."""
    rv = review(
        strategy_id,
        settings,
        validation_id=validation_id,
        base_dir=base_dir,
        library=library,
        risk=risk,
        gates=gates,
    )
    problems = list(rv.refusals)
    missing = [a for a in rv.acks if a.key not in acknowledged]
    if missing:
        problems.append(
            "acknowledge each result that didn't pass: "
            + ", ".join(ACK_NAMES.get(a.key, a.key) for a in missing)
        )
    note = (note or "").strip()
    if not note:
        problems.append("write a note: why you're promoting it")
    if (typed_id or "").strip() != strategy_id:
        problems.append(f"type the strategy ID exactly ({strategy_id}) to confirm")
    if problems:
        raise PromotionError("; ".join(problems))

    v = rv.validation
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    report_file, report_sha = _report_sha(paths, settings, v.id, library)
    auto_pause = v.result["tests"]["trade_reshuffle"]["detail"].get("auto_pause")
    if rv.strategy_def is not None and rv.strategy_def.asset_class == "fx":
        setup = {
            "asset_class": "fx",
            "pair": rv.strategy_def.symbol,
            "window": [rv.strategy_def.window.start, rv.strategy_def.window.end],
            "currency": settings.base_currency,
            "sizing_capital": str(risk.forex.sizing_capital),
            "max_notional": str(risk.forex.strategies[strategy_id].max_notional),
            "auto_pause_drawdown": auto_pause,
            "chosen_params": v.chosen_params,
        }
    else:
        setup = {
            "sizing_capital": str(risk.account.sizing_capital),
            "cash_share": str(risk.strategies[strategy_id].cash_share),
            "auto_pause_drawdown": auto_pause,
            "chosen_params": v.chosen_params,
        }
    record = {
        "id": "prom-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2),
        "at": _now(),
        "kind": "promote",
        **GATE1,
        "strategy": strategy_id,
        "paper_id": v.paper_id,
        "validation_id": v.id,
        "report": report_file,
        "report_sha256": report_sha,
        **rv.pin,
        "gates_version": v.gates_version,
        "passed": v.result["passed"],
        "of": v.result["of"],
        "acknowledged": [{"test": a.key, "state": a.state, "text": a.text} for a in rv.acks],
        "note": note,
        "setup": setup,
    }
    if setup.get("asset_class") == "fx":
        record["asset_class"] = "fx"  # stock records are written as they always were
    record = log_for(paths).append(record)
    if library is not None and v.paper_id:
        # The promotion stands either way; the library's status is a view of it.
        with contextlib.suppress(Exception):
            library.mark_status(v.paper_id, "paper_trading", f"Gate 1 promotion {record['id']}")
    return record


def revoke(
    strategy_id: str,
    settings,
    *,
    note: str,
    base_dir: Path | None = None,
    library=None,
) -> dict[str, Any]:
    """Withdraw a Gate 1 promotion. It only lowers risk, so a note is all it needs."""
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    log = log_for(paths)
    active = log.active()
    if strategy_id not in active:
        raise PromotionError(f"{strategy_id} isn't promoted")
    note = (note or "").strip()
    if not note:
        raise PromotionError("write a note: why you're revoking it")
    prior = active[strategy_id]
    record = log.append(
        {
            "id": "prom-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2),
            "at": _now(),
            "kind": "revoke",
            "gate": prior["gate"],
            "from_stage": prior["to_stage"],
            "to_stage": prior["from_stage"],
            "strategy": strategy_id,
            "paper_id": prior.get("paper_id"),
            "validation_id": prior.get("validation_id"),
            "revokes": prior["id"],
            "note": note,
        }
    )
    if library is not None and prior.get("paper_id"):
        with contextlib.suppress(Exception):
            library.mark_status(prior["paper_id"], "backtested", f"promotion revoked: {note}")
    return record

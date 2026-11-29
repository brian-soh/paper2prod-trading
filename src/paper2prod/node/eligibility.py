"""Which strategies the node may run: promoted, at the pinned code, never a demo.

A strategy runs only if every one of these holds, checked again at every start:

1. The promotions log verifies and lists it as promoted to paper trading (a revoked strategy
   isn't listed; a log that fails verification lists nothing).
2. It is found on disk, and neither it nor the run it was validated on is a demo or synthetic.
3. Its folder hashes to the promotion's ``code_hash``, and the platform code (``src/``,
   ``pyproject.toml``, ``uv.lock``) is committed and unchanged since the pinned commit:
   M7's ``stale_reasons``, unchanged.
4. ``config/risk.yaml`` holds its cash share.
5. No other runnable strategy trades the same symbol (the base class reads the account's net
   position in a symbol, so two strategies would see each other's shares).

Nothing here can be overridden by a flag. The parameters come from the promotion record.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from paper2prod.backtest.runner import Paths
from paper2prod.backtest.runs import RunStore
from paper2prod.backtest.strategies import Found, code_hash, discover, load_classes
from paper2prod.config import RiskConfig, Settings
from paper2prod.promotion import PromotionError, log_for, stale_reasons
from paper2prod.validation.store import ValidationStore

PAPER_STAGE = "paper_trading"


@dataclass(frozen=True)
class Runnable:
    id: str
    found: Found
    promotion: dict[str, Any]
    params: dict[str, Any]
    code_hash: str

    @property
    def symbol(self) -> str:
        return self.found.definition.symbol


@dataclass(frozen=True)
class Refusal:
    strategy: str  # "*" when nothing can run
    reasons: tuple[str, ...]


def asset_class_of(record: dict[str, Any]) -> str:
    """A promotion's asset class. Stock records carry none (they predate forex)."""
    return str(record.get("asset_class") or "equity")


def eligible(
    settings: Settings, base: Path, risk: RiskConfig | None, *, asset_class: str = "equity"
) -> tuple[list[Runnable], list[Refusal]]:
    """The strategies of one asset class that may run now, and every refusal with its
    reasons. Each node runs one asset class: the stock node never loads a forex strategy and
    the forex node never loads a stock one."""
    paths = Paths(Path(base).resolve(), settings)
    try:
        active = log_for(paths).active()
    except PromotionError as exc:
        return [], [Refusal("*", (f"the promotions log can't be trusted: {exc}",))]
    runs = RunStore(paths.db)
    validations = ValidationStore(runs)
    found, _problems = discover(paths.strategy_roots)

    ok: list[Runnable] = []
    refused: list[Refusal] = []
    for sid in sorted(active):
        rec = active[sid]
        if asset_class_of(rec) != asset_class:
            continue  # the other node's
        why = _reasons(sid, rec, found.get(sid), runs, validations, paths.base, risk)
        if why:
            refused.append(Refusal(sid, tuple(why)))
            continue
        params = dict((rec.get("setup") or {}).get("chosen_params") or {})
        ok.append(Runnable(sid, found[sid], rec, params, rec["code_hash"]))

    # One strategy per symbol: refuse every strategy of a shared symbol rather than pick one.
    by_symbol: dict[str, list[Runnable]] = {}
    for r in ok:
        by_symbol.setdefault(r.symbol, []).append(r)
    for symbol, group in by_symbol.items():
        if len(group) > 1:
            names = ", ".join(r.id for r in group)
            for r in group:
                ok.remove(r)
                refused.append(
                    Refusal(
                        r.id,
                        (
                            f"{names} all trade {symbol}: the node runs one strategy per symbol; "
                            "revoke the others",
                        ),
                    )
                )
    return ok, refused


def _reasons(sid, rec, strat, runs, validations, base, risk) -> list[str]:
    why: list[str] = []
    if rec.get("kind") != "promote" or rec.get("to_stage") != PAPER_STAGE:
        why.append(f"its promotion is to {rec.get('to_stage')!r}, not paper trading")
    if strat is None:
        return [*why, "its folder isn't in research.strategies_path or examples/"]
    links = sorted(p.name for p in strat.folder.rglob("*") if p.is_symlink())
    if links or strat.folder.is_symlink():
        # The code hash doesn't follow links, so what they point at could change unseen.
        why.append(f"its folder contains symbolic links ({', '.join(links) or 'itself'})")
    if strat.definition.demo:
        why.append("it is a demo strategy (demo: true): demos never trade")
    fx = asset_class_of(rec) == "fx"
    if strat.definition.asset_class != asset_class_of(rec):
        why.append(
            f"it was promoted as {asset_class_of(rec)} but its strategy.yaml now says "
            f"{strat.definition.asset_class}"
        )
    run = runs.get(rec["run_id"]) if rec.get("run_id") else None
    if run is None:
        return [*why, "the run it was promoted on is missing from the runs log"]
    if run.demo or run.synthetic:
        why.append(f"the run it was promoted on is {'demo' if run.demo else 'synthetic'}")
    if run.code_hash != rec.get("code_hash") or run.git_commit != rec.get("git_commit"):
        why.append("the promotion's pin doesn't match the runs log's record of that run")
    v = validations.get(rec["validation_id"]) if rec.get("validation_id") else None
    platform_dirty = v.result.get("platform_dirty") if v is not None and v.result else None
    why.extend(stale_reasons(run, strat.folder, base, platform_dirty))
    if risk is None:
        why.append("config/risk.yaml is missing")
    else:
        # Each asset class needs its own limits, and only its own.
        missing = risk.forex.missing([sid]) if fx else risk.missing([sid])
        if missing:
            why.append("not set in config/risk.yaml: " + ", ".join(missing))
    return why


def load(runnable: Runnable):
    """Import the strategy's classes, then confirm the folder still hashes to the pin.

    The hash is taken again after the import so that an edit made between the eligibility check
    and the import is refused instead of run.
    """
    classes = load_classes(runnable.found)
    now = code_hash(runnable.found.folder)
    if now != runnable.code_hash:
        raise PromotionError(
            f"{runnable.id}'s code changed while the node was starting "
            f"({runnable.code_hash} promoted, {now} on disk)"
        )
    return classes

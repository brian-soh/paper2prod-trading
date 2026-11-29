"""``run_validation``: the eight Gate 1 tests for one strategy.

What it does, in order:

1. **Fit.** Runs every variant in the strategy's ``search`` grid (just the defaults if there is
   none) over the whole period at 1x costs. Each is a normal, logged backtest. The fit picks
   the variant with the best Sharpe after costs.
2. **Walk-forward.** Rolling windows (``gates.yaml``): in each, the variant with the best Sharpe
   over the training window is traded over the next test window. Because strategies flatten
   every night and can't see ahead, this reads each variant's own run instead of re-running.
3. **Post-publication, cost stress, replication.** The chosen variant after the paper's
   publication date; the chosen variant again at no costs and at 2x costs (logged runs); and
   the paper's own version (research-only replication mode) over the paper's sample period.
4. **Deflated Sharpe** of the chosen variant, counting every distinct param set ever run for the
   strategy. **Trade reshuffle** of the sessions it traded, for the drawdown band.
5. **Permutations.** Shuffles the prices (``validation.shuffle``) N times and repeats the fit and
   the walk-forward on each, in parallel. p = share of shuffles that did at least as well.
   Shuffled runs aren't logged as runs: they're not variants, so they don't count as trials.

Everything is saved under ``data/validations/<id>/`` as it happens, so ``--resume`` carries on
after an interruption. A validation on synthetic data, of a demo strategy, or with ``--quick``
is scored like any other but can never count toward a gate.
"""

from __future__ import annotations

import json
import math
import os
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from paper2prod.backtest.runner import (
    BacktestError,
    Paths,
    RunRequest,
    new_run_id,
    run_backtest,
)
from paper2prod.backtest.runs import RunStore
from paper2prod.backtest.strategies import discover
from paper2prod.config import GatesConfig, Settings
from paper2prod.validation import stats
from paper2prod.validation.store import Validation, ValidationStore

TESTS = (
    "replication",
    "in_sample_permutation",
    "walk_forward",
    "walk_forward_permutation",
    "post_publication",
    "cost_stress",
    "deflated_sharpe",
    "trade_reshuffle",
)
PASS_RULE_TESTS = TESTS[:-1]  # trade reshuffle is Info: it has no pass rule


class ValidationError(Exception):
    """The validation can't start or can't go on."""


@dataclass
class ValidationRequest:
    strategy_id: str
    data: str = "real"
    quick: bool = False
    start: date | None = None
    end: date | None = None
    workers: int | None = None
    n_permutations: int | None = None  # overrides gates.yaml (tests use a handful)
    resume: str | None = None


# --- dates ------------------------------------------------------------------------------------


def _period_bounds(text: str | None) -> tuple[date, date] | None:
    """'2018' -> (2018-01-01, 2018-12-31); '2018-05' -> that month; '2018-05-09' -> that day."""
    if not text:
        return None
    parts = [int(x) for x in text.split("-")]
    if len(parts) == 1:
        return date(parts[0], 1, 1), date(parts[0], 12, 31)
    if len(parts) == 2:
        first = date(parts[0], parts[1], 1)
        nxt = date(parts[0] + parts[1] // 12, parts[1] % 12 + 1, 1)
        return first, nxt - timedelta(days=1)
    d = date(*parts)
    return d, d


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    return date(d.year + y, m + 1, 1) if d.day == 1 else _clamp(d.year + y, m + 1, d.day)


def _clamp(year: int, month: int, day: int) -> date:
    for dd in (day, 30, 29, 28):
        try:
            return date(year, month, dd)
        except ValueError:
            continue
    raise ValueError("bad date")


def walk_forward_windows(
    sessions: list[date], *, train_months: int, test_months: int, step_months: int
) -> list[tuple[slice, slice]]:
    """(train, test) index slices into ``sessions``: full training windows, non-empty tests."""
    if not sessions:
        return []
    out = []
    arr = np.array(sessions, dtype="datetime64[D]")
    # Windows run on calendar months. Data that starts in a month's first few days (its first
    # session) starts that month; otherwise the first full month.
    first = sessions[0]
    anchor = date(first.year, first.month, 1)
    if first.day > 4:
        anchor = _add_months(anchor, 1)
    t = _add_months(anchor, train_months)
    while t <= sessions[-1]:
        train_lo = max(_add_months(t, -train_months), anchor)
        test_hi = _add_months(t, test_months)
        a = int(np.searchsorted(arr, np.datetime64(train_lo)))
        b = int(np.searchsorted(arr, np.datetime64(t)))
        c = int(np.searchsorted(arr, np.datetime64(test_hi)))
        if b - a >= 2 and c - b >= 1:
            out.append((slice(a, b), slice(b, c)))
        t = _add_months(t, step_months)
    return out


# --- the fit and the walk-forward, shared by the real data and every shuffle ---------------------


def _rank(values: list[float | None]) -> int:
    best, best_v = 0, -math.inf
    for i, v in enumerate(values):
        if v is not None and v > best_v:
            best, best_v = i, v
    return best


def evaluate(returns: list[np.ndarray], windows: list[tuple[slice, slice]]) -> dict[str, Any]:
    """The fit (best variant by Sharpe) and the walk-forward, from each variant's daily returns."""
    sharpes = [stats.sharpe(r) for r in returns]
    best = _rank(sharpes)
    per_window, oos = [], []
    for train, test in windows:
        b = _rank([stats.sharpe(r[train]) for r in returns])
        seg = returns[b][test]
        oos.append(seg)
        per_window.append(
            {
                "variant": b,
                "test_sessions": int(seg.size),
                "sharpe": stats.sharpe(seg),
                "total_return": stats.total_return(seg),
            }
        )
    oos_r = np.concatenate(oos) if oos else np.empty(0)
    return {
        "best": best,
        "is_sharpe": sharpes[best],
        "variant_sharpes": sharpes,
        "wf_sharpe": stats.sharpe(oos_r) if oos else None,
        "wf_total_return": stats.total_return(oos_r) if oos else None,
        "wf_windows": per_window,
    }


def post_publication(
    sessions: list[date],
    returns: list[np.ndarray],
    variants: list[dict],
    fit_best: int,
    published: str,
) -> dict[str, Any] | None:
    """The post-publication test's numbers, for a variant chosen without post-publication data.

    The fit picks its variant over the whole period, which includes the sessions this test
    scores. So with more than one variant the choice is made again here, on the sessions up to
    the publication date only. With no session before publication there is nothing to choose
    on: the fit's variant is used and ``selected_on`` says so.
    """
    pub = _period_bounds(published)
    if pub is None:
        return None
    after = np.array([s > pub[1] for s in sessions], dtype=bool)
    variant, selected_on = fit_best, "single variant"
    if len(variants) > 1:
        before = [stats.sharpe(r[~after]) for r in returns]
        if any(s is not None for s in before):
            variant, selected_on = _rank(before), "pre-publication"
        else:
            selected_on = "full sample"
    r = returns[variant]
    return {
        "published": published,
        "from": next((s.isoformat() for s, a in zip(sessions, after, strict=True) if a), None),
        "sessions": int(after.sum()),
        "total_return": stats.total_return(r[after]) if after.any() else None,
        "sharpe": stats.sharpe(r[after]),
        "sharpe_before": stats.sharpe(r[~after]),
        "variant": variant,
        "params": variants[variant],
        "selected_on": selected_on,
    }


def trials(runs: list, *, data_kind: str, n_variants: int) -> dict[str, Any]:
    """The deflated Sharpe's trials, from the runs log.

    A trial is one version of the strategy's code with one set of params, run on the same kind
    of data as this validation: editing ``strategy.py`` and running again is a new trial, and
    runs on synthetic data never count toward a validation on real data (or the reverse).
    Each trial's Sharpe comes from its longest 1x run (another cost level only if it has none).
    A trial that never produced a Sharpe (it never traded) still counts toward N.

    ``enough`` is False when more than one trial was tried but fewer than two have a Sharpe:
    there is then no spread of Sharpes to deflate by, and a deflated Sharpe would be the plain
    one under another name.

    N is a floor: it only knows the runs in this log.
    """
    best: dict[tuple[str | None, str], tuple[tuple[int, int], float | None]] = {}
    for r in runs:
        if r.status != "ok" or r.replication_mode or r.data_kind != data_kind or not r.metrics:
            continue
        key = (r.code_hash, json.dumps(r.params, sort_keys=True, default=str))
        rank = (1 if r.cost_level == "1x" else 0, int(r.metrics.get("sessions") or 0))
        if key not in best or rank > best[key][0]:
            best[key] = (rank, r.metrics.get("sharpe"))
    sharpes = [s / math.sqrt(stats.TRADING_DAYS) for _rank_, s in best.values() if s is not None]
    n = max(len(best), n_variants)
    return {
        "n_trials": n,
        "sharpes": sharpes,
        "var_sharpe": float(np.var(sharpes, ddof=1)) if len(sharpes) >= 2 else 0.0,
        "enough": n <= 1 or len(sharpes) >= 2,
    }


def daily_returns(daily: list[dict] | pd.DataFrame, starting_cash) -> np.ndarray:
    eq = [float(starting_cash)] + [
        float(e)
        for e in (
            daily["equity"] if isinstance(daily, pd.DataFrame) else (d["equity"] for d in daily)
        )
    ]
    eq = np.asarray(eq)
    return eq[1:] / eq[:-1] - 1.0


# --- worker processes ----------------------------------------------------------------------------

_W: dict[str, Any] = {}


def _worker_init(job: dict) -> None:
    """Load the data once per worker process, ready to shuffle."""
    if job.get("asset_class") == "fx":  # forex shuffles quotes: paper2prod.fx.validation
        from paper2prod.fx import validation as fx_validation

        fx_validation.worker_init(job)
        _W.clear()
        _W["fx"] = fx_validation.worker_task
        return
    from paper2prod.backtest.runner import _session_windows, load_market_data
    from paper2prod.backtest.strategies import Found, StrategyDef, load_classes
    from paper2prod.calendar import TradingCalendar
    from paper2prod.config import load_costs
    from paper2prod.costs import CommissionModel
    from paper2prod.validation.shuffle import prepare

    cal = TradingCalendar(
        job["exchange"],
        flatten_minutes_before_close=job["flatten_minutes"],
        display_timezone=job["display_timezone"],
    )
    sessions = [date.fromisoformat(s) for s in job["sessions"]]
    found = Found(StrategyDef.model_validate(job["definition"]), Path(job["folder"]))
    strategy_cls, config_cls = load_classes(found)
    data = load_market_data(Path(job["catalog"]), found.definition.symbol, cal, sessions)
    opens, _ = _session_windows(cal, sessions)
    model = CommissionModel(load_costs(Path(job["costs_path"]))) if job["costs_path"] else None
    _W.update(
        cal=cal,
        sessions=sessions,
        found=found,
        classes=(strategy_cls, config_cls),
        prepared=prepare(data, opens),
        model=model,
        variants=job["variants"],
        windows=[(slice(*a), slice(*b)) for a, b in job["windows"]],
        starting_cash=job["starting_cash"],
    )


def _worker_task(seed: int) -> dict[str, Any]:
    from decimal import Decimal

    from paper2prod.backtest.runner import simulate
    from paper2prod.validation.shuffle import permute

    w = _W
    if "fx" in w:
        return w["fx"](seed)
    data = permute(w["prepared"], seed)
    strategy_cls, config_cls = w["classes"]
    cash = Decimal(w["starting_cash"])
    returns = []
    for params in w["variants"]:
        try:
            res = simulate(
                data,
                cal=w["cal"],
                sessions=w["sessions"],
                strategy_cls=strategy_cls,
                config_cls=config_cls,
                definition=w["found"].definition,
                params=params,
                model=w["model"],
                cost_level="1x",
                starting_cash=cash,
            )
            returns.append(daily_returns(res.daily, cash))
        except BacktestError as exc:
            return {"seed": seed, "error": str(exc)}
    ev = evaluate(returns, w["windows"])
    return {"seed": seed, "is_sharpe": ev["is_sharpe"], "wf_sharpe": ev["wf_sharpe"]}


# --- the validation -----------------------------------------------------------------------------


def _load_perms(path: Path) -> dict[int, dict]:
    done = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                done[row["seed"]] = row
    return done


def run_validation(
    req: ValidationRequest,
    settings: Settings,
    gates: GatesConfig,
    *,
    base_dir: Path | None = None,
    costs_path: Path | None = None,
    library=None,
    progress=None,
) -> Validation:
    """Run (or resume) a validation. Raises ValidationError if it can't start."""
    from paper2prod.config import config_dir

    say = progress or (lambda _m: None)
    paths = Paths((base_dir or Path.cwd()).resolve(), settings)
    costs_path = costs_path or config_dir() / "costs.yaml"
    runs = RunStore(paths.db)
    vstore = ValidationStore(runs)
    rules = gates.gate1

    if req.resume:
        prior = vstore.get(req.resume)
        if prior is None:
            raise ValidationError(f"no validation {req.resume!r}")
        if prior.status == "ok":
            raise ValidationError(f"validation {req.resume} already finished")
        req = ValidationRequest(
            strategy_id=prior.strategy,
            data=prior.data_kind,
            quick=prior.quick,
            start=date.fromisoformat(prior.start) if prior.start else None,
            end=date.fromisoformat(prior.end) if prior.end else None,
            workers=req.workers,
            n_permutations=prior.n_permutations,
            resume=prior.id,
        )

    found, problems = discover(paths.strategy_roots)
    if req.strategy_id not in found:
        hint = f" Problems found: {'; '.join(problems)}" if problems else ""
        raise ValidationError(f"no strategy {req.strategy_id!r}.{hint}")
    strat = found[req.strategy_id]
    d = strat.definition
    variants = d.variants()
    n_perm = req.n_permutations or (
        rules.permutation.quick_permutations if req.quick else rules.permutation.n_permutations
    )

    paper = spec = None
    if library is not None and d.paper_id:
        try:
            paper = library.get(d.paper_id)
            spec = library.get_spec(d.paper_id)
        except Exception:  # a strategy can be validated without its paper in the library
            paper = spec = None

    vid = req.resume or new_run_id()
    folder = paths.db.parent / "validations" / vid
    folder.mkdir(parents=True, exist_ok=True)
    synthetic = req.data == "synthetic"
    if not req.resume:
        vstore.start(
            Validation(
                id=vid,
                strategy=d.id,
                paper_id=d.paper_id,
                demo=d.demo,
                synthetic=synthetic,
                quick=req.quick,
                gate_eligible=not (synthetic or d.demo or req.quick),
                status="running",
                created_at=datetime.now(UTC).replace(microsecond=0),
                data_kind=req.data,
                start=req.start.isoformat() if req.start else None,
                end=req.end.isoformat() if req.end else None,
                gates_version=gates.version,
                n_permutations=n_perm,
            )
        )
    else:
        vstore.update(vid, status="running", error=None)

    try:
        real = _real_phase(
            req,
            settings,
            rules,
            d,
            variants,
            paper,
            spec,
            paths,
            costs_path,
            library,
            folder,
            runs,
            say,
        )
        vstore.update(
            vid,
            chosen_params=real["chosen_params"],
            run_ids=real["run_ids"],
            start=real["sessions"][0],
            end=real["sessions"][-1],
        )
        perms = _permutation_phase(
            req, settings, strat, variants, real, costs_path, folder, n_perm, vstore, vid, say
        )
        result = _score(rules, real, perms, n_perm, gates.version)
        (folder / "result.json").write_text(json.dumps(result, indent=1, default=str))
        vstore.finish(vid, status="ok", result=result, permutations_done=len(perms))
    except Exception as exc:
        vstore.finish(vid, status="failed", error=f"{type(exc).__name__}: {exc}")
        say(traceback.format_exc())
        return vstore.get(vid)
    try:  # the report is a view of the result: a failure here never fails the validation
        from paper2prod.report.render import write_report

        path = write_report(vid, settings, base_dir=paths.base, library=library)
        say(f"Report: {path}")
    except Exception as exc:
        say(
            f"Couldn't write the report ({type(exc).__name__}: {exc}); retry with: p2p report {vid}"
        )
    return vstore.get(vid)


def _logged_run(req: ValidationRequest, settings, paths, costs_path, library, say, **kw):
    run_req = RunRequest(req.strategy_id, data=req.data, start=req.start, end=req.end, **kw)
    result = run_backtest(
        run_req,
        settings,
        base_dir=paths.base,
        costs_path=costs_path,
        library=library,
        progress=None,
    )
    if result.run.status != "ok":
        raise ValidationError(f"run {result.run.id} failed: {result.run.error}")
    return result


def _real_phase(
    req, settings, rules, d, variants, paper, spec, paths, costs_path, library, folder, runs, say
) -> dict[str, Any]:
    cache = folder / "real.json"
    if cache.exists():
        say("Resuming: the real-data runs are already done.")
        real = json.loads(cache.read_text())
        real["returns"] = [np.asarray(r) for r in real["returns"]]
        return real

    run_ids: list[str] = []
    returns: list[np.ndarray] = []
    sessions: list[str] | None = None
    for i, params in enumerate(variants, 1):
        say(f"Fit: variant {i} of {len(variants)} {params}")
        res = _logged_run(req, settings, paths, costs_path, library, say, params=params)
        run_ids.append(res.run.id)
        daily = pd.read_parquet(res.folder / "daily.parquet")
        sessions = sessions or [pd.Timestamp(s).date().isoformat() for s in daily["session"]]
        returns.append(daily_returns(daily, res.run.starting_cash))

    sess_dates = [date.fromisoformat(s) for s in sessions]
    wf = rules.walk_forward
    windows = walk_forward_windows(
        sess_dates,
        train_months=wf.train_months,
        test_months=wf.test_months,
        step_months=wf.step_months,
    )
    ev = evaluate(returns, windows)
    chosen = variants[ev["best"]]
    chosen_r = returns[ev["best"]]
    chosen_run = runs.get(run_ids[ev["best"]])

    # Cost levels: none and 2x (1x is the fit's own run).
    say("Cost stress: the chosen variant at no costs and at 2x ...")
    cost_runs = {"1x": chosen_run}
    for level in ("none", "2x"):
        res = _logged_run(
            req, settings, paths, costs_path, library, say, params=chosen, costs=level
        )
        run_ids.append(res.run.id)
        cost_runs[level] = res.run
    cost_table = {
        k: {
            "run_id": r.id,
            "total_return": r.metrics["total_return"],
            "sharpe": r.metrics["sharpe"],
            "total_costs": r.metrics["total_costs"],
        }
        for k, r in cost_runs.items()
    }

    # Post-publication: the sessions after the publication date, for the variant that was
    # best before it.
    post = None
    if paper is not None and paper.published:
        post = post_publication(sess_dates, returns, variants, ev["best"], paper.published)

    # Replication: the paper's own version over the paper's sample, where the data covers it.
    replication = _replication(
        req, settings, d, chosen, paper, spec, paths, costs_path, library, say, sess_dates
    )
    if replication.get("run_id"):
        run_ids.append(replication["run_id"])

    # Deflated Sharpe: every version of the code and params ever run on this kind of data.
    tried = trials(runs.list(strategy=d.id), data_kind=req.data, n_variants=len(variants))
    dsr = stats.deflated_sharpe(
        chosen_r, n_trials=tried["n_trials"], var_sharpe=tried["var_sharpe"]
    )
    dsr["enough"] = tried["enough"]

    # Trade reshuffle: the sessions it traded (strategies are flat every night).
    fills = pd.read_parquet(paths.runs_dir / chosen_run.id / "fills.parquet")
    traded = set()
    if not fills.empty:
        traded = {pd.Timestamp(s).date() for s in fills["session"]}
    trade_r = np.array([r for s, r in zip(sess_dates, chosen_r, strict=True) if s in traded])
    tr = rules.trade_reshuffle
    band = stats.drawdown_band(
        trade_r, n=tr.n_reshuffles, band=tr.band, pause_pct=tr.auto_pause_percentile
    )

    from paper2prod.backtest.strategies import platform_uncommitted

    real = {
        "platform_dirty": bool(platform_uncommitted(paths.base)),
        "run_ids": run_ids,
        "sessions": sessions,
        "variants": variants,
        "returns": [r.tolist() for r in returns],
        "windows": [((w[0].start, w[0].stop), (w[1].start, w[1].stop)) for w in windows],
        "evaluation": ev,
        "chosen_params": chosen,
        "chosen_run_id": chosen_run.id,
        "chosen_metrics": chosen_run.metrics,
        "catalog": chosen_run.catalog,
        "snapshot_id": chosen_run.snapshot_id,
        "starting_cash": chosen_run.starting_cash,
        "cost_table": cost_table,
        "post_publication": post,
        "paper_in_library": paper is not None,
        "replication": replication,
        "deflated_sharpe": dsr,
        "trade_reshuffle": band,
        "synthetic": chosen_run.synthetic,
    }
    cache.write_text(json.dumps(real, default=str))
    pd.DataFrame({"session": sessions, "chosen": chosen_r}).to_parquet(
        folder / "returns.parquet", index=False
    )
    real["returns"] = returns
    return real


def replication_params(d, chosen: dict[str, Any]) -> dict[str, Any]:
    """The params the Replication test runs.

    The paper's own version is the strategy's default params with ``paper_version`` on top. It
    never starts from the fitted variant: that was chosen on our data, and the point of the test
    is to reproduce the paper's rules. With no ``paper_version`` there is no paper's version to
    run, so the chosen long-only variant is compared instead (and the test is scored Partial).
    """
    if d.paper_version is None:
        return dict(chosen)
    return {**d.params, **d.paper_version.params}


def _replication(
    req, settings, d, chosen, paper, spec, paths, costs_path, library, say, sess_dates
):
    out: dict[str, Any] = {
        "paper_sharpe": None,
        "explanation": "",
        "paper_version": d.paper_version is not None,
    }
    costs = "none"
    if spec is not None:
        costs = spec.replication.costs
    if spec is not None and spec.replication.set:
        out["paper_sharpe"] = spec.replication.sharpe
        out["explanation"] = spec.replication.explanation
    out["costs"] = costs
    if paper is None:
        out["note"] = f"paper {d.paper_id or '(none)'} isn't in the library"
        return out
    sample = None
    if paper.sample.start and paper.sample.end:
        sample = (_period_bounds(paper.sample.start)[0], _period_bounds(paper.sample.end)[1])
    out["sample"] = [s.isoformat() for s in sample] if sample else None
    if sample is None:
        out["note"] = "no sample period in paper.yaml"
        return out
    lo, hi = max(sample[0], sess_dates[0]), min(sample[1], sess_dates[-1])
    if lo > hi:
        out["note"] = (
            f"the data ({sess_dates[0]} -> {sess_dates[-1]}) doesn't cover the paper's sample "
            f"({sample[0]} -> {sample[1]})"
        )
        return out
    out["covered"] = [lo.isoformat(), hi.isoformat()]
    params = replication_params(d, chosen)
    say("Replication: the paper's own version over the paper's sample ...")
    sub = ValidationRequest(req.strategy_id, data=req.data, start=lo, end=hi)
    res = _logged_run(
        sub,
        settings,
        paths,
        costs_path,
        library,
        say,
        params=params,
        costs=costs,
        replication_mode=d.paper_version is not None,
    )
    out.update(
        run_id=res.run.id,
        sharpe=res.run.metrics["sharpe"],
        total_return=res.run.metrics["total_return"],
    )
    return out


def _permutation_phase(
    req, settings, strat, variants, real, costs_path, folder, n_perm, vstore, vid, say
):
    from paper2prod.calendar import TradingCalendar

    path = folder / "perms.jsonl"
    done = _load_perms(path)
    todo = [s for s in range(1, n_perm + 1) if s not in done]
    if not todo:
        return [done[s] for s in sorted(done)][:n_perm]
    cal = TradingCalendar.from_settings(settings)
    fx = strat.definition.asset_class == "fx"
    job = {
        "exchange": cal.exchange,
        "flatten_minutes": cal.flatten_minutes,
        "display_timezone": settings.display_timezone,
        "sessions": real["sessions"],
        "definition": strat.definition.model_dump(),
        "folder": str(strat.folder),
        "catalog": real["catalog"],
        "costs_path": str(costs_path) if Path(costs_path).exists() else None,
        "variants": variants,
        "windows": real["windows"],
        "starting_cash": real["starting_cash"],
    }
    if fx:
        from paper2prod.fx.validation import fx_job

        job = fx_job(settings, strat, real, costs_path, variants)
    workers = req.workers if req.workers is not None else max(1, (os.cpu_count() or 2) - 1)
    say(
        f"Permutations: {len(todo)} of {n_perm} to go, {len(variants)} variant(s) each, "
        f"{max(workers, 1)} worker(s) ..."
    )
    with path.open("a") as out:

        def record(row: dict) -> None:
            if "error" in row:
                raise ValidationError(f"shuffle {row['seed']} failed: {row['error']}")
            done[row["seed"]] = row
            out.write(json.dumps(row) + "\n")
            out.flush()
            n = len(done)
            if n % 10 == 0 or n == n_perm:
                vstore.update(vid, permutations_done=n)
                say(f"  {n} of {n_perm} shuffles done")

        if workers == 0:
            _worker_init(job)
            for seed in todo:
                record(_worker_task(seed))
        else:
            import multiprocessing as mp

            ctx = mp.get_context("spawn")
            with ProcessPoolExecutor(
                workers, mp_context=ctx, initializer=_worker_init, initargs=(job,)
            ) as pool:
                futures = [pool.submit(_worker_task, s) for s in todo]
                for f in as_completed(futures):
                    record(f.result())
    return [done[s] for s in sorted(done)][:n_perm]


# --- scoring ------------------------------------------------------------------------------------


def _card(state: str, result: str, rule: str, **detail) -> dict[str, Any]:
    return {"state": state, "result": result, "rule": rule, "detail": detail}


def _fmt(x: float | None, kind: str = "num") -> str:
    if x is None:
        return "—"
    if kind == "pct":
        return f"{x * 100:+.2f}%"
    if kind == "p":
        return f"{x:.3f}"
    return f"{x:.2f}"


def deflated_sharpe_card(dsr: dict[str, Any], floor: float) -> dict[str, Any]:
    ok = dsr["dsr"] is not None and dsr["dsr"] > floor
    text = f"{_fmt(dsr['dsr'], 'p')} after {dsr['n_trials']} variant(s) tried"
    state = "pass" if ok else "fail"
    if not dsr.get("enough", True):
        text += "; fewer than two of them have a Sharpe, so it can't be deflated"
        state = "partial" if ok else "fail"
    return _card(state, text, f"Deflated Sharpe above {floor}", **dsr)


def replication_card(rep: dict[str, Any], band: float) -> dict[str, Any]:
    """The Replication test's card. It can only pass on the paper's whole sample period."""
    rule = f"Sharpe within {band:.0%} of the paper's, or the gap explained"
    if rep.get("sharpe") is None or rep.get("paper_sharpe") is None:
        why = rep.get("note") or (
            "no replication target in the spec" if rep.get("paper_sharpe") is None else "no result"
        )
        return _card("partial", f"Not compared: {why}", rule, **rep)
    ours, theirs = rep["sharpe"], rep["paper_sharpe"]
    gap = abs(ours - theirs) / abs(theirs) if theirs else math.inf
    basis = "before costs" if rep.get("costs", "none") == "none" else "after 1x costs"
    text = f"Sharpe {_fmt(ours)} vs the paper's {_fmt(theirs)}, {basis} ({gap:.0%} apart)"
    sample, covered = rep.get("sample"), rep.get("covered")
    part = bool(sample and covered and list(covered) != list(sample))
    if not rep["paper_version"]:
        state, text = "partial", text + "; no paper_version, so this is the long-only version"
    elif gap > band and not rep.get("explanation"):
        state = "fail"
    elif gap > band:
        state, text = "partial", text + "; gap explained in the spec"
    else:
        state = "pass"
    if part:
        # The data covers only part of the paper's sample: a match there isn't a replication.
        text += f"; on {covered[0]} to {covered[1]} of the paper's {sample[0]} to {sample[1]} only"
        if state == "pass":
            state = "partial"
    return _card(state, text, rule, gap=gap, **rep)


def _score(rules, real, perms, n_perm, version) -> dict[str, Any]:
    ev = real["evaluation"]
    p_max = rules.permutation.p_max
    cards: dict[str, dict] = {}

    # Replication
    cards["replication"] = replication_card(real["replication"], rules.replication.sharpe_band)

    # In-sample permutation
    is_perm = [p.get("is_sharpe") for p in perms]
    p_is = stats.p_value(ev["is_sharpe"], is_perm)
    cards["in_sample_permutation"] = _card(
        "pass" if p_is is not None and p_is < p_max else "fail",
        f"p = {_fmt(p_is, 'p')} (Sharpe {_fmt(ev['is_sharpe'])}, {len(perms)} shuffles)",
        f"p < {p_max}",
        p=p_is,
        real=ev["is_sharpe"],
        permuted=is_perm,
    )

    # Walk-forward
    wins = ev["wf_windows"]
    wf = rules.walk_forward
    rule = f"Positive after costs overall and in more than {wf.min_positive_share:.0%} of windows"
    if not wins:
        cards["walk_forward"] = _card(
            "partial",
            f"Not run: needs more than {wf.train_months + wf.test_months} months of data",
            rule,
        )
    else:
        positive = sum(1 for w in wins if w["total_return"] > 0)
        share = positive / len(wins)
        ok = ev["wf_total_return"] > 0 and share > wf.min_positive_share
        cards["walk_forward"] = _card(
            "pass" if ok else "fail",
            f"{_fmt(ev['wf_total_return'], 'pct')} out of sample; "
            f"{positive} of {len(wins)} windows positive",
            rule,
            windows=wins,
            sharpe=ev["wf_sharpe"],
        )

    # Walk-forward permutation
    if not wins:
        cards["walk_forward_permutation"] = _card(
            "partial", "Not run: no walk-forward windows", f"p < {p_max}"
        )
    else:
        wf_perm = [p.get("wf_sharpe") for p in perms]
        p_wf = stats.p_value(ev["wf_sharpe"], wf_perm)
        cards["walk_forward_permutation"] = _card(
            "pass" if p_wf is not None and p_wf < p_max else "fail",
            f"p = {_fmt(p_wf, 'p')} (out-of-sample Sharpe {_fmt(ev['wf_sharpe'])})",
            f"p < {p_max}",
            p=p_wf,
            real=ev["wf_sharpe"],
            permuted=wf_perm,
        )

    # Post-publication
    post = real["post_publication"]
    floor = rules.post_publication.min_total_return
    rule = "Still positive after costs after the publication date"
    if post is None:
        why = (
            "no publication date"
            if real.get("paper_in_library")
            else "the paper isn't in the library"
        )
        cards["post_publication"] = _card("partial", f"Not run: {why}", rule)
    elif not post["sessions"]:
        cards["post_publication"] = _card(
            "partial", f"Not run: no data after {post['published']}", rule, **post
        )
    else:
        ok = post["total_return"] > floor
        text = (
            f"{_fmt(post['total_return'], 'pct')} over {post['sessions']} sessions; Sharpe "
            f"{_fmt(post['sharpe'])} after vs {_fmt(post['sharpe_before'])} before"
        )
        state = "pass" if ok else "fail"
        selected_on = post.get("selected_on")
        if selected_on == "pre-publication" and post.get("params") != real["chosen_params"]:
            text += f"; variant best before publication: {post['params']}"
        elif selected_on == "full sample":
            # The variant was chosen with these sessions in view: not an out-of-sample result.
            text += "; no data before publication to choose the variant on, so not out of sample"
            state = "partial" if ok else "fail"
        cards["post_publication"] = _card(state, text, rule, **post)

    # Cost stress
    ct = real["cost_table"]
    floor = rules.cost_stress.min_total_return
    two = ct["2x"]["total_return"]
    cards["cost_stress"] = _card(
        "pass" if two is not None and two > floor else "fail",
        f"{_fmt(two, 'pct')} at 2x costs (1x: {_fmt(ct['1x']['total_return'], 'pct')}, none: "
        f"{_fmt(ct['none']['total_return'], 'pct')})",
        "Still positive at 2x spread and commission, plus slippage",
        table=ct,
    )

    # Deflated Sharpe
    cards["deflated_sharpe"] = deflated_sharpe_card(
        real["deflated_sharpe"], rules.deflated_sharpe.min
    )

    # Trade reshuffle (Info)
    band_r = real["trade_reshuffle"]
    cards["trade_reshuffle"] = _card(
        "info",
        f"Max drawdown {_fmt(band_r['actual'], 'pct')}; 5-95% band {_fmt(band_r['low'], 'pct')} to "
        f"{_fmt(band_r['high'], 'pct')}; auto-pause at {_fmt(band_r['auto_pause'], 'pct')}",
        "No pass rule: sets the drawdown band for sizing and auto-pause",
        **band_r,
    )

    passed = sum(1 for t in PASS_RULE_TESTS if cards[t]["state"] == "pass")
    return {
        "gates_version": version,
        "passed": passed,
        "of": len(PASS_RULE_TESTS),
        "chosen_params": real["chosen_params"],
        "chosen_run_id": real["chosen_run_id"],
        "variants": len(real["variants"]),
        "permutations": len(perms),
        "n_permutations": n_perm,
        "synthetic": real["synthetic"],
        "snapshot_id": real["snapshot_id"],
        "platform_dirty": real.get("platform_dirty"),
        "tests": cards,
    }

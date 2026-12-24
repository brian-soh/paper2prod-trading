"""One forex paper session, start to finish: checks, trade, flatten, close.

``p2p node --asset fx run`` handles one forex day and exits. It is a separate process from the
stock node, with its own IBKR client ID and its own folder (``data/node/paper-fx/``). The steps
mirror the stock node's (``paper2prod.node.session``):

1. Config: refuse on any unset forex setting, forex limit or node value, and on anything that
   isn't the paper gateway.
2. Eligibility: promoted **forex** strategies at their pinned code; every refusal is logged.
3. The gateway's daily restart: a strategy whose window contains it is refused, and a session
   whose run would contain it does not start. Reconnecting mid-session is not handled.
4. Pre-open checks over a plain IBKR session, read-only. One failure and nothing starts.
5. Mode: shadow unless ``forex.paper_orders`` is true and every strategy has finished its
   shadow sessions.
6. Run the NautilusTrader node until every strategy is flat after its flatten time (and never
   past the forex day's close), with the heartbeat, the command inbox and the flatten backstop.
7. Close the books and reconcile.

The parts that need a gateway are injected, so the rest is tested without one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from paper2prod import gateway as gw
from paper2prod import kill
from paper2prod.backtest.runner import Paths
from paper2prod.config import ConfigError, ForexRisk, RiskConfig, Settings, load_costs, load_risk
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.node import FxNodeCore, book_path, fx_dirs, load_book
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import NoRate, conversion_pairs
from paper2prod.fx.strategy import session_windows
from paper2prod.node import checks, reconcile
from paper2prod.node.eligibility import Refusal, Runnable, eligible, load
from paper2prod.node.events import EventLog
from paper2prod.node.session import NodeError, Outcome
from paper2prod.node.state import NodeDirs, NodeState, clean_shadow_sessions, load_state
from paper2prod.promotion import PromotionError
from paper2prod.strategy import StrategyError

SETTLE_SECONDS = 5  # flat and quiet for this long after the backstop's time: the session ends


def fx_node_dirs(settings: Settings, base: Path) -> NodeDirs:
    return fx_dirs(Paths(Path(base).resolve(), settings).db.parent)


def require_fx_config(settings: Settings, risk: RiskConfig | None) -> ForexRisk:
    """Everything the forex node needs set before it will do anything."""
    paper = settings.ibkr.paper
    try:
        gw.require_paper(paper.host, paper.port)
    except gw.GatewayError as exc:
        raise NodeError(str(exc)) from exc
    if risk is None:
        raise NodeError(
            "config/risk.yaml doesn't exist: copy config/risk.example.yaml and set your own values"
        )
    in_settings = settings.forex.missing() + settings.node.missing()
    if settings.forex.margin_rate is None:
        in_settings.append("forex.margin_rate")
    if not paper.account_id:
        in_settings.append("ibkr.paper.account_id")
    if paper.restart_time is None:
        # Without it the node can't tell whether a session would run through the restart.
        in_settings.append("ibkr.paper.restart_time")
    unset = []  # both files have a forex section, so say which file each value belongs in
    if risk.forex.missing():
        unset.append("in config/risk.yaml: " + ", ".join(risk.forex.missing()))
    if in_settings:
        unset.append("in config/settings.yaml: " + ", ".join(in_settings))
    if unset:
        raise NodeError("set these before the forex node can start: " + "; ".join(unset))
    if settings.node.flatten_grace_seconds >= settings.forex.flatten_lead_minutes * 60:
        raise NodeError(
            "node.flatten_grace_seconds must be shorter than forex.flatten_lead_minutes, or the "
            "backstop would act after the forex day's close"
        )
    return risk.forex


# --- the gateway's daily restart ------------------------------------------------------------------


def restart_inside(settings: Settings, start: datetime, end: datetime) -> datetime | None:
    """The first moment between ``start`` and ``end`` at which IB Gateway restarts, or None.
    ``ibkr.paper.restart_time`` is a wall-clock time in ``display_timezone``, every day."""
    hours, minutes = settings.ibkr.paper.restart_time.split(":")
    tz = ZoneInfo(settings.display_timezone)
    day = start.astimezone(tz).date() - timedelta(days=1)
    while True:
        at = datetime.combine(day, time(int(hours), int(minutes)), tzinfo=tz).astimezone(UTC)
        if at > end:
            return None
        if at >= start:
            return at
        day += timedelta(days=1)


def fx_eligible(
    settings: Settings, base: Path, risk: RiskConfig | None, cal: FxCalendar, session: date
) -> tuple[list[Runnable], list[Refusal]]:
    """Promoted forex strategies that may run this forex day. On top of the shared checks
    (promotion, pinned code, never a demo, its forex limits set): the pair is one you listed,
    its window fits the day and does not contain the gateway's restart, and no two strategies
    share a pair."""
    ok, refused = eligible(settings, base, risk, asset_class="fx")
    keep: list[Runnable] = []
    for r in ok:
        d = r.found.definition
        why = []
        if d.symbol not in settings.forex.pairs:
            why.append(f"{d.symbol} isn't in forex.pairs in config/settings.yaml")
        try:
            _open, start, flat, _close = session_windows(
                cal, [session], (d.window.start, d.window.end)
            )[session]
        except StrategyError as exc:
            why.append(str(exc))
        else:
            hit = restart_inside(settings, start, flat)
            if hit is not None:
                why.append(
                    f"its window {d.window.start}-{d.window.end} contains the gateway's daily "
                    f"restart ({settings.ibkr.paper.restart_time} {settings.display_timezone}): "
                    "the node doesn't trade through a restart"
                )
        if why:
            refused.append(Refusal(r.id, tuple(why)))
        else:
            keep.append(r)
    return keep, refused


def decide_fx_mode(
    settings: Settings, state: NodeState, runnables: list[Runnable]
) -> tuple[bool, list[str]]:
    """Whether this session may send paper orders, and if not, why it is a shadow session."""
    if not settings.forex.paper_orders:
        return False, ["forex.paper_orders is false"]
    need = settings.node.shadow_sessions_required
    short = []
    for r in runnables:
        have = clean_shadow_sessions(state, r.id, r.code_hash)
        if have < need:
            short.append(f"{r.id} has {have} of {need} clean shadow sessions at its promoted code")
    return not short, short


def rate_pairs_for(settings: Settings, pairs: list[Pair], fee_currency: str | None) -> list[Pair]:
    """The traded pairs plus those needed to measure them in the base currency."""
    base = settings.base_currency
    needs = [(c, base) for p in pairs for c in p.currencies]
    if fee_currency:
        needs += [(p.quote, fee_currency) for p in pairs] + [(fee_currency, base)]
    available = [Pair.parse(s) for s in settings.forex.pairs]
    try:
        extra = conversion_pairs(needs, available)
    except NoRate as exc:
        raise NodeError(f"results are measured in {base}, and {exc}") from exc
    return list(dict.fromkeys([*pairs, *extra]))


def fx_fee_estimator(settings: Settings, rates_of: Callable[[], Any], costs_path=None):
    """The entry guard's cost estimate, from the same costs.yaml the forex backtests use."""
    from paper2prod.fx.costs import FxCommissionModel
    from paper2prod.fx.fees import estimate_cost

    model = FxCommissionModel(load_costs(costs_path).forex)
    base = settings.base_currency

    def for_pair(pair: Pair):
        def estimate(units: int, price: Decimal, half_spread: Decimal) -> Decimal:
            return estimate_cost(model, "1x", rates_of(), pair, base, units, price, half_spread)

        return estimate

    return for_pair, model.currency


# --- pre-open checks ------------------------------------------------------------------------------


def run_fx_checks(
    session_obj,
    *,
    settings: Settings,
    calendar: FxCalendar,
    dirs: NodeDirs,
    state: NodeState,
    today: date,
    runnables: list[Runnable],
    rate_pairs: list[Pair],
    risk: ForexRisk,
    want_orders: bool,
    kill_test: tuple[bool, str] | None = None,
    now=lambda: datetime.now(UTC),
) -> checks.CheckResult:
    """The forex node's pre-open checks. Read-only: no order is placed or cancelled here."""
    out = checks.CheckResult(today.isoformat())
    paper = settings.ibkr.paper
    base = settings.base_currency
    traded = {r.symbol for r in runnables}

    def add(name: str, ok: bool, detail: str, *, blocking: bool = True) -> None:
        out.checks.append(checks.Check(name, ok, detail, blocking, now().isoformat()))

    def attempt(name: str, fn, *, blocking: bool = True) -> None:
        try:
            ok, detail = fn()
        except gw.GatewayError as exc:
            ok, detail = False, str(exc)
        except Exception as exc:  # anything unexpected is a failed check, not a crash
            ok, detail = False, f"the check itself failed ({exc!r})"
        add(name, ok, detail, blocking=blocking)

    # 1. Gateway and account.
    def gateway():
        out.account = gw.require_paper_account(session_obj.accounts(), paper.account_id)
        return True, f"paper account {checks.mask(out.account)} on port {paper.port}"

    attempt("IB Gateway up and logged in", gateway)

    # 2. The forex day, each strategy's window, and the gateway's restart.
    fmt = lambda t: calendar.to_display(t).strftime("%a %H:%M")  # noqa: E731
    plan = session_plan(settings, calendar, today, runnables, now())
    if plan is None:
        # session_plan finds no window both when the day has none left and when no strategy
        # can run at all; say which, so an empty strategy list doesn't read as a calendar fault.
        detail = (
            f"{today} has no window left to trade"
            if runnables
            else "no forex strategy can run, so there is no trading window"
        )
        add("Forex day found", False, detail)
    else:
        first, last_flat, stop = plan
        open_, close = calendar.open_close(today)
        add(
            "Forex day found",
            now() < last_flat,
            f"open {fmt(open_)} · first window {fmt(first)} · last flatten {fmt(last_flat)} "
            f"· close {fmt(close)} ({settings.display_timezone})"
            + ("" if now() < last_flat else " · the last window is already over"),
        )
        hit = restart_inside(settings, now(), stop)
        add(
            "No gateway restart during the session",
            hit is None,
            f"the session would end by {fmt(stop)}"
            if hit is None
            else f"the gateway restarts at {fmt(hit)}, before the session would end at "
            f"{fmt(stop)}: start the forex node after the restart",
        )

    # 3. Quotes, for the traded pairs and the pairs that convert them.
    def market_data():
        kinds = {}
        for pair in rate_pairs:
            contract = session_obj.fx_contract(pair.base, pair.quote)
            out.contracts[pair.symbol] = contract
            if contract.get("sec_type") != "CASH":
                return False, f"{pair} resolved as {contract.get('sec_type')}, not spot forex"
            quote = session_obj.fx_quote(pair.base, pair.quote)
            kind = checks.data_kind(str(quote.get("kind") or "none"))
            if not quote.get("bid") or not quote.get("ask"):
                kind = "none"
            kinds[pair.symbol] = kind
        if not kinds:
            return False, "no pair to quote: no forex strategy can run"
        worst = min(kinds.values(), key=["none", "delayed", checks.REAL_TIME].index)
        out.data = worst
        shown = ", ".join(f"{s} {k}" for s, k in kinds.items())
        if worst == checks.REAL_TIME:
            return True, shown
        if worst == "delayed" and not want_orders:
            return True, f"{shown}: shadow mode only, and the session won't count for Gate 2"
        if worst == "delayed":
            return False, f"{shown}: paper orders need real-time data"
        return False, f"{shown}: no quotes"

    attempt("Forex quotes", market_data)

    # 4. Flat. Our own book is the record: every pair's tally must be zero. IBKR's pair-style
    # forex position is a bookmark that depends on an account setting and can be edited by
    # hand, so it is shown as a cross-check and never decides anything.
    mode = "orders" if want_orders else "shadow"
    book = None
    try:
        book, since = load_book(book_path(dirs, mode), base, risk.sizing_capital)
    except (OSError, ValueError, KeyError) as exc:
        add("Forex book loaded", False, f"the saved book can't be read ({exc})")
    else:
        shown = ", ".join(f"{c} {v:,.2f}" for c, v in sorted(book.balances.items()))
        add(
            "Forex book loaded",
            True,
            f"{shown} ({'from ' + since if since else 'new, seeded from forex sizing capital'})",
        )
        open_pairs = ", ".join(f"{p} {u:+,}" for p, u in sorted(book.positions.items()))
        add(
            "Forex book is flat",
            book.flat,
            "every pair's position is zero"
            if book.flat
            else f"our records show {open_pairs}. Check the account in IBKR; once it holds no "
            "forex position of the node's, set the book flat with "
            '`p2p node --asset fx reconcile --clear --note "..."`',
        )
        residue = book.residue()
        if residue:
            add(
                "Balances left in other currencies",
                True,
                ", ".join(f"{c} {v:,.2f}" for c, v in residue.items())
                + ": reported, not converted, and counted in currency exposure",
                blocking=False,
            )

    ids = {c.get("con_id"): s for s, c in out.contracts.items() if s in traded}

    def virtual_positions():
        if out.account is None:
            return False, "not checked: no paper account"
        theirs = {
            ids[p.get("con_id")]: p["shares"]
            for p in session_obj.positions_detail()
            if p["account"] == out.account
            and p.get("sec_type") == "CASH"
            and p.get("con_id") in ids
            and p["shares"] != 0
        }
        ours = dict(book.positions) if book is not None else {}
        if all(Decimal(str(theirs.get(p, 0))) == ours.get(p, 0) for p in set(theirs) | set(ours)):
            return True, "IBKR's pair positions agree with our book" + (
                "" if theirs else " (none in a traded contract)"
            )
        shown = ", ".join(f"{p} {u}" for p, u in sorted(theirs.items())) or "none"
        mine = ", ".join(f"{p} {u:+}" for p, u in sorted(ours.items())) or "flat"
        return False, (
            f"IBKR's pair position shows {shown}; our book shows {mine}. "
            + (
                "With paper orders on, the node would take IBKR's figure for its own at "
                "start-up, so it does not start: make them agree in IBKR first"
                if want_orders
                else "A cross-check only in shadow mode: nothing is sent"
            )
        )

    # IBKR's pair position never decides what is held: the book does. But with paper orders on,
    # the engine adopts IBKR's figure when it connects, so a session doesn't start on a
    # disagreement. In shadow mode nothing is adopted and it is only a note.
    attempt("IBKR's forex position against our book", virtual_positions, blocking=want_orders)

    def no_stray_orders():
        working = [
            o
            for o in session_obj.open_orders()
            if o.get("sec_type") == "CASH"
            and o.get("con_id") in ids
            and o.get("status") not in ("Filled", "Cancelled", "ApiCancelled")
        ]
        if not working:
            return True, "IBKR shows no open order in a traded pair"
        shown = ", ".join(f"{o.get('action')} {o.get('qty')} {ids[o['con_id']]}" for o in working)
        return False, (
            f"IBKR already has open orders in a traded pair ({shown}), left by an earlier "
            "run: cancel them first (`uv run p2p kill --cancel-only`)"
        )

    attempt("No forex order left open at IBKR", no_stray_orders)

    def balances():
        cash = {
            cur: val
            for _a, tag, val, cur in session_obj.account_summary()
            if tag == "TotalCashValue" and cur not in ("", "BASE")
        }
        shown = ", ".join(f"{c} {v}" for c, v in sorted(cash.items())) or "none reported"
        return True, f"{shown} (the whole account, shared with the stock node: not compared)"

    attempt("IBKR cash balances (information)", balances, blocking=False)

    # 5. Clock.
    def clock():
        limit = settings.node.max_clock_drift_seconds
        before = now()
        drift = abs((before - session_obj.server_time()).total_seconds())
        return drift <= float(limit), f"drift about {drift:.1f}s (limit {limit}s)"

    attempt("Clock in sync", clock)

    # 6. Kill script, 7. reconciliation.
    if kill_test is None:
        add("Kill-script self-test", False, "the self-test wasn't run")
    else:
        add("Kill-script self-test", *kill_test)
    waiting = reconcile.blocking(dirs)
    if waiting is None:
        add("No uncleared reconciliation mismatch", True, "the last reconciliation is clean")
    else:
        add(
            "No uncleared reconciliation mismatch",
            False,
            f"{waiting.session} didn't reconcile: review it, then "
            '`p2p node --asset fx reconcile --clear --note "..."`',
        )
    return out


def session_plan(
    settings: Settings,
    calendar: FxCalendar,
    session: date,
    runnables: list[Runnable],
    now: datetime,
) -> tuple[datetime, datetime, datetime] | None:
    """(first window start, last flatten time, when the session would end) for this forex day,
    or None if no strategy has a window."""
    windows = []
    for r in runnables:
        d = r.found.definition
        try:
            windows.append(
                session_windows(calendar, [session], (d.window.start, d.window.end))[session]
            )
        except StrategyError:
            continue
    if not windows:
        return None
    last_flat = max(w[2] for w in windows)
    stop = last_flat + timedelta(seconds=settings.node.flatten_grace_seconds + SETTLE_SECONDS)
    return min(w[1] for w in windows), last_flat, stop


# --- the session ----------------------------------------------------------------------------------


@dataclass
class FxOutcome(Outcome):
    session: str | None = None
    restart: str | None = None
    plan: tuple | None = field(default=None, repr=False)


def run_fx_session(
    settings: Settings,
    base: Path,
    *,
    open_session: Callable[[int], Any] | None = None,
    run_node: Callable[..., None] | None = None,
    reconcile_session: Callable[..., reconcile.Recon] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    say: Callable[[str], None] = lambda _msg: None,
    check_only: bool = False,
) -> FxOutcome:
    """Run the current (or next) forex day's session, or only its checks. Raises ``NodeError``
    on unusable config."""
    try:
        whole_risk = load_risk()
        risk = require_fx_config(settings, whole_risk)
        calendar = FxCalendar.from_settings(settings)
    except ConfigError as exc:
        raise NodeError(str(exc)) from exc
    paper = settings.ibkr.paper
    open_session = open_session or (lambda cid: gw.ib_session(paper.host, paper.port, cid))
    run_node = run_node or run_live_fx_node
    base = Path(base).resolve()
    dirs = fx_node_dirs(settings, base)
    today = calendar.next_session(now())
    state = load_state(dirs.state)

    runnables, refusals = fx_eligible(settings, base, whole_risk, calendar, today)
    want_orders, shadow_because = decide_fx_mode(settings, state, runnables)
    out = FxOutcome(
        started=False, refusals=refusals, shadow_because=shadow_because, session=today.isoformat()
    )
    if not runnables and not check_only:
        log = EventLog(dirs.events(today), session=today, mode="shadow", now=now)
        for refusal in refusals:
            log.append("refused", {"reasons": list(refusal.reasons)}, strategy=refusal.strategy)
        log.append("node", {"event": "nothing to run", "asset_class": "fx"})
        out.problem = "no promoted forex strategy can run"
        return out

    core_box: list[FxNodeCore] = []
    try:
        estimate, fee_currency = fx_fee_estimator(settings, lambda: core_box[0].rates)
    except Exception as exc:  # costs.yaml missing or its forex section incomplete
        raise NodeError(f"config/costs.yaml: {exc}") from exc
    pairs = [Pair.parse(r.symbol) for r in runnables]
    rate_pairs = rate_pairs_for(settings, pairs, fee_currency) if pairs else []

    try:
        kill_session = open_session(paper.client_ids.kill)
    except gw.GatewayError as exc:
        kill_test = (False, str(exc))
    else:
        try:
            kill_test = kill.self_test(kill_session, paper.account_id)
        finally:
            kill_session.close()

    try:
        session_obj = open_session(paper.client_ids.check)
    except gw.GatewayError as exc:
        result = checks.unreachable(today, str(exc), now())
    else:
        try:
            result = run_fx_checks(
                session_obj,
                settings=settings,
                calendar=calendar,
                dirs=dirs,
                state=state,
                today=today,
                runnables=runnables,
                rate_pairs=rate_pairs,
                risk=risk,
                want_orders=want_orders,
                kill_test=kill_test,
                now=now,
            )
        finally:
            session_obj.close()
    out.checks, out.data = result, result.data
    mode = "orders" if want_orders else "shadow"
    out.mode = mode
    if check_only:
        return out

    checks.save(dirs, result)
    log = EventLog(dirs.events(today), session=today, mode=mode, data=result.data, now=now)
    for refusal in refusals:
        log.append("refused", {"reasons": list(refusal.reasons)}, strategy=refusal.strategy)
    for c in result.checks:
        log.append("check", {"name": c.name, "ok": c.ok, "detail": c.detail, "blocks": c.blocking})
    if not result.ok:
        failed = "; ".join(f"{c.name}: {c.detail}" for c in result.failed())
        log.append("alert", {"level": "critical", "what": "pre-open checks failed", "why": failed})
        out.problem = f"pre-open checks failed ({failed})"
        return out
    if shadow_because:
        log.append("node", {"event": "shadow session", "why": shadow_because})

    try:
        classes = {r.id: load(r) for r in runnables}
    except PromotionError as exc:
        log.append("refused", {"reasons": [str(exc)]}, strategy="*")
        out.problem = str(exc)
        return out
    contracts = {s: (c or {}).get("con_id") for s, c in result.contracts.items()}
    core = FxNodeCore(
        dirs=dirs,
        risk_config=risk,
        calendar=calendar,
        session=today,
        mode=mode,
        data=result.data,
        account=result.account,
        runnables=runnables,
        classes=classes,
        base_currency=settings.base_currency,
        margin_rate=settings.forex.margin_rate,
        rate_pairs=rate_pairs,
        estimate_fees=estimate,
        contracts=contracts,
        now=now,
    )
    core_box.append(core)
    out.started = True
    say(f"forex {mode} session {today}: {', '.join(r.id for r in runnables)}")
    try:
        run_node(core, settings=settings, risk=risk, pairs=pairs, rate_pairs=rate_pairs, now=now)
    except Exception as exc:
        core.clean = False
        core.record("alert", {"level": "critical", "what": "the node stopped", "why": repr(exc)})
        out.problem = f"the node stopped: {exc!r}"
    finally:
        out.summary = core.close()

    if reconcile_session is None:
        from paper2prod.fx.reconcile import reconcile_fx_session

        reconcile_session = reconcile_fx_session
    out.recon = reconcile_session(core, open_session, paper, result, now)
    return out


# --- the live node --------------------------------------------------------------------------------


def run_live_fx_node(core: FxNodeCore, *, settings, risk, pairs, rate_pairs, now) -> None:
    """Build the NautilusTrader node, put the forex gate on its IBKR connection, and run until
    every strategy is flat after its flatten time."""
    from nautilus_trader.adapters.interactive_brokers.factories import (
        InteractiveBrokersLiveDataClientFactory,
        InteractiveBrokersLiveExecClientFactory,
        get_cached_ib_client,
    )
    from nautilus_trader.adapters.sandbox.factory import SandboxLiveExecClientFactory
    from nautilus_trader.live.node import TradingNode

    from paper2prod.fx.build import IB, fx_node_config
    from paper2prod.fx.pairs import VENUE
    from paper2prod.node.build import has_ibkr_execution

    config = fx_node_config(
        settings,
        risk,
        mode=core.mode,
        data=core.data,
        account=core.account,
        pairs=pairs,
        rate_pairs=rate_pairs,
        dirs=core.dirs,
    )
    if core.mode == "shadow" and has_ibkr_execution(config):
        raise NodeError("a shadow session was configured with an IBKR execution client")
    node = TradingNode(config=config)
    node.add_data_client_factory(IB, InteractiveBrokersLiveDataClientFactory)
    if core.mode == "orders":
        node.add_exec_client_factory(IB, InteractiveBrokersLiveExecClientFactory)
    else:
        node.add_exec_client_factory(VENUE, SandboxLiveExecClientFactory)
    node.build()
    kernel = node.kernel
    paper = settings.ibkr.paper
    # The very connection the node's clients use (cached by host, port and client ID): the gate
    # goes on before any strategy is added, so no order can leave without passing it.
    client = get_cached_ib_client(
        loop=kernel.loop,
        msgbus=kernel.msgbus,
        cache=kernel.cache,
        clock=kernel.clock,
        host=paper.host,
        port=paper.port,
        client_id=paper.client_ids.fx_node,
    )
    core.gate.install(client._eclient)
    core.wire(kernel.msgbus, kernel.exec_engine, kernel.cache, node.portfolio, kernel.clock)
    for strategy in core.strategies.values():
        node.trader.add_strategy(strategy)

    _open, close = core.calendar.open_close(core.session)
    flats = [w[2] for s in core.strategies.values() for w in [s_window(core, s)] if w]
    last_flat = max(flats) if flats else close
    backstop_at = last_flat + timedelta(seconds=settings.node.flatten_grace_seconds)

    # The session never runs into the gateway's restart: if the backstop is still working a
    # position by then, the node stops a minute before it and says so.
    hard_stop = hard_stop_for(settings, now(), close)

    def alarm(what: str, exc: BaseException) -> None:
        core.clean = False
        if not core.risk.halted:
            core.risk.halt_entries(f"node error: {exc!r}")
        core.record("alert", {"level": "critical", "what": what, "why": repr(exc)})

    async def lifecycle() -> None:
        try:
            await watch()
        except Exception as exc:  # whatever happens, the node is stopped and it is recorded
            alarm("the forex session loop failed", exc)
        finally:
            core.closing()
            await node.stop_async()

    async def watch() -> None:
        quiet_since: datetime | None = None
        while now() < hard_stop:
            await asyncio.sleep(1)
            try:
                core.tick()
            except Exception as exc:
                alarm("node error in the tick", exc)
            if now() < backstop_at:
                continue
            # From here until the forex day's close: whatever is still held or working is
            # cancelled and closed by the node, every second, until everything is flat.
            try:
                core.flatten_backstop()
            except Exception as exc:
                alarm("node error in the flatten backstop", exc)
            try:
                flat = core.all_flat()
            except Exception as exc:
                alarm("node error reading positions", exc)
                flat = False
            quiet_since = (quiet_since or now()) if flat else None
            if quiet_since and (now() - quiet_since).total_seconds() >= SETTLE_SECONDS:
                return
        if core.all_flat():
            return
        core.clean = False
        core.record(
            "alert",
            {
                "level": "critical",
                "what": "the forex session ended without being flat",
                "why": "stopped ahead of the gateway's restart"
                if hard_stop < close
                else "the forex day closed",
            },
        )

    task = kernel.loop.create_task(lifecycle())  # keep a reference: the loop holds tasks weakly
    run_then_close(node, core, task)


def run_then_close(node, core: FxNodeCore, task) -> None:
    """Run the node to its end, then close the session's books, then take the node down.

    The order matters: ``dispose`` wipes the engine's quotes, and the books are closed from
    them. If the run fails, the caller records why and closes the books itself."""
    try:
        node.run()
        core.close()
    finally:
        task.cancel()
        node.dispose()


def hard_stop_for(settings: Settings, start: datetime, close: datetime) -> datetime:
    """The latest the session's loop may run: the forex day's close, or a minute before the
    gateway's next restart if that comes first."""
    restart = restart_inside(settings, start, close)
    return min(close, restart - timedelta(seconds=60)) if restart is not None else close


def s_window(core: FxNodeCore, strategy):
    d = core.runnables[core._strategy_id_of(strategy)].found.definition
    try:
        return session_windows(core.calendar, [core.session], (d.window.start, d.window.end))[
            core.session
        ]
    except StrategyError:
        return None

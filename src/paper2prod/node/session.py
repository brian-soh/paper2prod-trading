"""One paper session, start to finish: checks, trade, flatten, close, reconcile, exit.

``p2p node run`` handles one exchange session and exits. The steps:

1. Config: refuse on any unset risk or node value, and on anything that isn't the paper gateway.
2. Eligibility: promoted strategies at their pinned code; every refusal is logged.
3. Pre-open checks over a plain IBKR session. One failure and nothing starts.
4. Mode: shadow unless ``node.paper.orders`` is true and every strategy has finished its shadow
   sessions. Paper orders on delayed data fail the checks; they are never quietly downgraded.
5. Run the NautilusTrader node until the close, with the heartbeat, the command inbox and the
   flatten backstop on its event loop.
6. Close the books and reconcile against IBKR. A mismatch blocks the next session.

The parts that need a gateway (step 5's node and the two IBKR sessions) are injected, so the
rest is tested without one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod import gateway as gw
from paper2prod import kill
from paper2prod.backtest.runner import Paths
from paper2prod.calendar import TradingCalendar
from paper2prod.config import ConfigError, RiskConfig, Settings, load_costs, load_risk
from paper2prod.node import checks, reconcile
from paper2prod.node.core import NodeCore
from paper2prod.node.eligibility import Refusal, Runnable, eligible, load
from paper2prod.node.events import EventLog
from paper2prod.node.state import NodeDirs, NodeState, clean_shadow_sessions, load_state
from paper2prod.promotion import PromotionError

CLOSE_SETTLE_SECONDS = 5  # after the close, let the strategies' own close handlers run


class NodeError(Exception):
    """The node can't start; the message says why."""


@dataclass
class Outcome:
    started: bool
    mode: str | None = None
    data: str | None = None
    refusals: list[Refusal] = field(default_factory=list)
    checks: checks.CheckResult | None = None
    shadow_because: list[str] = field(default_factory=list)
    summary: dict[str, Any] | None = None
    recon: reconcile.Recon | None = None
    problem: str | None = None

    @property
    def ok(self) -> bool:
        return self.started and self.problem is None and (self.recon is None or self.recon.ok)


def node_dirs(settings: Settings, base: Path) -> NodeDirs:
    return NodeDirs.under(Paths(Path(base).resolve(), settings).db.parent)


def require_config(settings: Settings, risk: RiskConfig | None) -> RiskConfig:
    """Everything the node needs set before it will do anything."""
    paper = settings.ibkr.paper
    try:
        gw.require_paper(paper.host, paper.port)
    except gw.GatewayError as exc:
        raise NodeError(str(exc)) from exc
    if risk is None:
        raise NodeError(
            "config/risk.yaml doesn't exist: copy config/risk.example.yaml and set your own values"
        )
    unset = risk.missing() + settings.node.missing()
    if not paper.account_id:
        unset.append("ibkr.paper.account_id")
    if unset:
        raise NodeError("set these before the node can start: " + ", ".join(unset))
    grace = settings.node.flatten_grace_seconds
    if grace >= settings.flatten_minutes_before_close * 60:
        raise NodeError(
            "node.flatten_grace_seconds must be shorter than flatten_minutes_before_close, or "
            "the backstop would act after the close"
        )
    return risk


def decide_mode(
    settings: Settings, state: NodeState, runnables: list[Runnable]
) -> tuple[bool, list[str]]:
    """Whether this session may send paper orders, and if not, why it is a shadow session."""
    if not settings.node.paper.orders:
        return False, ["node.paper.orders is false"]
    need = settings.node.shadow_sessions_required
    short = []
    for r in runnables:
        have = clean_shadow_sessions(state, r.id, r.code_hash)
        if have < need:
            short.append(f"{r.id} has {have} of {need} clean shadow sessions at its promoted code")
    return not short, short


def venues_for(settings: Settings, base: Path, symbols: list[str]) -> dict[str, str]:
    """Each symbol's venue as the backtests saw it (so instrument IDs match), from the real
    catalog when it holds the symbol, else from the configured dataset's name."""
    from paper2prod.data.databento import venue_for

    paths = Paths(Path(base).resolve(), settings)
    known: dict[str, str] = {}
    catalog = paths.catalog("real")
    if catalog.exists():
        from paper2prod.data.catalog import open_catalog

        for instrument in open_catalog(catalog).instruments():
            known[instrument.id.symbol.value] = instrument.id.venue.value
    default = venue_for(settings.data.dataset)
    return {s: known.get(s, default) for s in symbols}


def fee_estimator(costs_path: Path | None = None):
    """The buy guard's fee estimate, from the same costs.yaml the backtests use."""
    from paper2prod.costs import CommissionModel

    model = CommissionModel(load_costs(costs_path))

    def estimate(shares: int, price: Decimal, is_sell: bool, half_spread: Decimal) -> Decimal:
        return model.order_cost(
            shares=shares, price=price, is_sell=is_sell, level="1x", half_spread=half_spread
        ).total

    return estimate


def run_session(
    settings: Settings,
    base: Path,
    *,
    open_session: Callable[[int], Any] | None = None,
    run_node: Callable[..., None] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    say: Callable[[str], None] = lambda _msg: None,
    check_only: bool = False,
) -> Outcome:
    """Run today's session (or only its checks). Raises ``NodeError`` on unusable config."""
    try:
        risk = require_config(settings, load_risk())
    except ConfigError as exc:
        raise NodeError(str(exc)) from exc
    paper = settings.ibkr.paper
    open_session = open_session or (lambda cid: gw.ib_session(paper.host, paper.port, cid))
    run_node = run_node or run_live_node
    base = Path(base).resolve()
    dirs = node_dirs(settings, base)
    calendar = TradingCalendar.from_settings(settings)
    today: date = calendar.to_exchange(now()).date()
    state = load_state(dirs.state)

    runnables, refusals = eligible(settings, base, risk)
    want_orders, shadow_because = decide_mode(settings, state, runnables)
    symbols = sorted({r.symbol for r in runnables})
    out = Outcome(started=False, refusals=refusals, shadow_because=shadow_because)
    if not runnables and not check_only:
        # Nothing may run: say why, and don't connect to anything.
        log = EventLog(dirs.events(today), session=today, mode="shadow", now=now)
        for refusal in refusals:
            log.append("refused", {"reasons": list(refusal.reasons)}, strategy=refusal.strategy)
        log.append("node", {"event": "nothing to run"})
        out.problem = "no promoted strategy can run"
        return out

    # The kill script's self-test first, on its own client ID: it must work before a node may.
    try:
        kill_session = open_session(paper.client_ids.kill)
    except gw.GatewayError as exc:
        kill_test = (False, str(exc))
    else:
        try:
            kill_test = kill.self_test(kill_session, paper.account_id)
        finally:
            kill_session.close()

    # Pre-open checks, read-only, on the check client ID.
    try:
        session_obj = open_session(paper.client_ids.check)
    except gw.GatewayError as exc:
        result = checks.unreachable(today, str(exc), now())
    else:
        try:
            result = checks.run_checks(
                session_obj,
                settings=settings,
                calendar=calendar,
                dirs=dirs,
                state=state,
                today=today,
                symbols=symbols,
                sizing_capital=risk.account.sizing_capital,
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
    # Tell the kill script exactly which contracts are the node's to close.
    kill.remember_symbols(
        dirs.root, {s: (result.contracts.get(s) or {}).get("con_id") for s in symbols}
    )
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
    venues = venues_for(settings, base, symbols)
    try:
        estimate = fee_estimator()
    except Exception as exc:  # costs.yaml missing or incomplete: say so plainly
        raise NodeError(f"config/costs.yaml: {exc}") from exc
    core = NodeCore(
        dirs=dirs,
        risk_config=risk,
        calendar=calendar,
        session=today,
        mode=mode,
        data=result.data,
        account=result.account,
        runnables=runnables,
        classes=classes,
        venues=venues,
        estimate_fees=estimate,
        now=now,
    )
    out.started = True
    say(f"{mode} session {today}: {', '.join(r.id for r in runnables)}")
    try:
        run_node(
            core, settings=settings, risk=risk, venues=venues, contracts=result.contracts, now=now
        )
    except Exception as exc:
        core.clean = False
        core.record("alert", {"level": "critical", "what": "the node stopped", "why": repr(exc)})
        out.problem = f"the node stopped: {exc!r}"
    finally:
        out.summary = core.close()

    out.recon = _reconcile(core, open_session, paper, result, now)
    return out


def _reconcile(core: NodeCore, open_session, paper, result, now) -> reconcile.Recon:
    """Compare with IBKR after the node has disconnected, and record the result."""
    orders = core.mode == "orders"
    expected = core.state.positions if orders else result.ib_positions
    fills = [
        {**f, "symbol": core.strategies[sid].config.symbol}
        for sid, ctx in core.contexts.items()
        for f in ctx.fills
    ]
    try:
        # Executions are only visible to the client ID that placed them: the node's, now free.
        s = open_session(paper.client_ids.node if orders else paper.client_ids.check)
    except gw.GatewayError as exc:
        rec = reconcile.could_not_run(core.session, core.mode, now(), str(exc))
    else:
        try:
            cash = {
                cur: val
                for _acct, tag, val, cur in s.account_summary()
                if tag == "TotalCashValue" and cur not in ("", "BASE")
            }
            rec = reconcile.compare(
                session=core.session,
                mode=core.mode,
                at=now(),
                account=core.account,
                expected_positions=expected,
                ib_positions=s.positions(),
                our_fills=fills if orders else None,
                ib_executions=s.executions() if orders else None,
                ib_cash=cash,
            )
        except gw.GatewayError as exc:
            rec = reconcile.could_not_run(core.session, core.mode, now(), str(exc))
        finally:
            s.close()
    reconcile.save(core.dirs, rec)
    core.record(
        "reconcile",
        {
            "ok": rec.ok,
            "ran": rec.ran,
            "rows": [vars(r) for r in rec.rows],
            "info": rec.info,
        },
    )
    if not rec.ok:
        core.record(
            "alert",
            {"level": "critical", "what": "reconciliation mismatch", "session": rec.session},
        )
    core.mark_reconciled(rec.ok)
    return rec


# --- the live node ------------------------------------------------------------------------------


def run_live_node(core: NodeCore, *, settings, risk, venues, contracts, now) -> None:
    """Build the NautilusTrader node, put the gate on its IBKR connection, run to the close."""
    from nautilus_trader.adapters.interactive_brokers.factories import (
        InteractiveBrokersLiveDataClientFactory,
        InteractiveBrokersLiveExecClientFactory,
        get_cached_ib_client,
    )
    from nautilus_trader.adapters.sandbox.factory import SandboxLiveExecClientFactory
    from nautilus_trader.live.node import TradingNode

    from paper2prod.node.build import IB, has_ibkr_execution, node_config

    config = node_config(
        settings,
        risk,
        mode=core.mode,
        data=core.data,
        account=core.account,
        venues=venues,
        contracts=contracts,
        dirs=core.dirs,
    )
    if core.mode == "shadow" and has_ibkr_execution(config):
        raise NodeError("a shadow session was configured with an IBKR execution client")
    node = TradingNode(config=config)
    node.add_data_client_factory(IB, InteractiveBrokersLiveDataClientFactory)
    if core.mode == "orders":
        node.add_exec_client_factory(IB, InteractiveBrokersLiveExecClientFactory)
    else:
        for venue in sorted(set(venues.values())):
            node.add_exec_client_factory(venue, SandboxLiveExecClientFactory)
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
        client_id=paper.client_ids.node,
    )
    core.gate.install(client._eclient)
    core.wire(kernel.msgbus, kernel.exec_engine, kernel.cache, node.portfolio, kernel.clock)
    for strategy in core.strategies.values():
        node.trader.add_strategy(strategy)

    _open, close = core.calendar.open_close(core.session)
    flatten = core.calendar.flatten_time(core.session)
    backstop_at = flatten + timedelta(seconds=settings.node.flatten_grace_seconds)
    stop_at = close + timedelta(seconds=CLOSE_SETTLE_SECONDS)

    async def lifecycle() -> None:
        def alarm(what: str, exc: Exception) -> None:
            core.clean = False
            if not core.risk.halted:
                core.risk.halt_entries(f"node error: {exc!r}")
            core.record("alert", {"level": "critical", "what": what, "why": repr(exc)})

        while now() < stop_at:
            await asyncio.sleep(1)
            # Two separate attempts: whatever goes wrong in the tick, the backstop still runs,
            # every second from its time until the close, until every strategy is flat.
            try:
                core.tick()
            except Exception as exc:
                alarm("node error in the tick", exc)
            if now() >= backstop_at:
                try:
                    core.flatten_backstop()
                except Exception as exc:
                    alarm("node error in the flatten backstop", exc)
        core.closing()
        await node.stop_async()

    task = kernel.loop.create_task(lifecycle())  # keep a reference: the loop holds tasks weakly
    try:
        node.run()
    finally:
        task.cancel()
        node.dispose()

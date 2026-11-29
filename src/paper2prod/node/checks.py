"""Pre-open checks. Trading turns on only when every blocking check passes.

They run over a plain IBKR session on the ``check`` client ID (the kill script's self-test on
its own) and read only: no order is placed or cancelled here. ``p2p node check`` runs them on
their own; ``p2p node run`` runs them before it builds anything.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from paper2prod.calendar import TradingCalendar
from paper2prod.gateway import GatewayError, require_paper_account
from paper2prod.node import reconcile
from paper2prod.node.state import NodeDirs, NodeState, write_json
from paper2prod.risk import load_ledger

REAL_TIME = "real-time"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    blocking: bool = True
    at: str = ""


@dataclass
class CheckResult:
    session: str
    checks: list[Check] = field(default_factory=list)
    data: str = "none"  # real-time | delayed | none
    account: str | None = None
    contracts: dict[str, dict[str, Any]] = field(default_factory=dict)
    ib_positions: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks if c.blocking)

    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.blocking and not c.ok]


def data_kind(reported: str) -> str:
    """IBKR's market data type as one of real-time, delayed, none."""
    if reported == REAL_TIME:
        return REAL_TIME
    if reported.startswith("delayed"):
        return "delayed"
    return "none"


def run_checks(
    session_obj,
    *,
    settings,
    calendar: TradingCalendar,
    dirs: NodeDirs,
    state: NodeState,
    today: date,
    symbols: list[str],
    sizing_capital: Decimal,
    want_orders: bool,
    kill_test: tuple[bool, str] | None = None,
    now=lambda: datetime.now(UTC),
) -> CheckResult:
    """Run every check. A failing check never stops the later ones from being reported.

    ``session_obj`` is a ``gateway.NodeSession``. When the gateway can't be reached at all,
    the caller reports that with ``unreachable`` instead of calling this.
    """
    out = CheckResult(today.isoformat())
    paper = settings.ibkr.paper

    def add(name: str, ok: bool, detail: str, *, blocking: bool = True) -> None:
        out.checks.append(Check(name, ok, detail, blocking, now().isoformat()))

    def attempt(name: str, fn) -> None:
        try:
            ok, detail = fn()
        except GatewayError as exc:
            ok, detail = False, str(exc)
        add(name, ok, detail)

    # 1. Gateway and account.
    def gateway():
        accounts = session_obj.accounts()
        out.account = require_paper_account(accounts, paper.account_id)
        return True, f"paper account {mask(out.account)} on port {paper.port}"

    attempt("IB Gateway up and logged in", gateway)

    # 2. Session.
    if calendar.is_session(today):
        open_, close = calendar.open_close(today)
        flat = calendar.flatten_time(today)
        early = " (early close)" if calendar.is_early_close(today) else ""
        fmt = lambda t: calendar.to_display(t).strftime("%H:%M")  # noqa: E731
        add(
            "Session found in exchange calendar",
            now() < close,
            f"open {fmt(open_)} · flatten {fmt(flat)} · close {fmt(close)}{early}"
            + ("" if now() < close else " · already over"),
        )
    else:
        add("Session found in exchange calendar", False, f"{today} isn't a trading day")

    # 3. Market data.
    def market_data():
        kinds = {}
        for symbol in symbols:
            out.contracts[symbol] = session_obj.contract(symbol)
            kinds[symbol] = data_kind(session_obj.market_data(symbol)[0])
        worst = min(kinds.values(), key=["none", "delayed", REAL_TIME].index) if kinds else "none"
        out.data = worst
        shown = ", ".join(f"{s} {k}" for s, k in kinds.items()) or "no symbols"
        if worst == REAL_TIME:
            return True, shown
        if worst == "delayed" and not want_orders:
            return True, f"{shown}: shadow mode only, and the session won't count for Gate 2"
        if worst == "delayed":
            return False, f"{shown}: paper orders need real-time data"
        return False, f"{shown}: no market data"

    attempt("Market data", market_data)

    # 4. Positions.
    def positions():
        if out.account is None:
            return False, "not checked: no paper account"
        held = reconcile._positions(session_obj.positions(), out.account)
        out.ib_positions = held
        traded = {s: n for s, n in held.items() if s in symbols}
        if traded:
            shown = ", ".join(f"{s} {n}" for s, n in traded.items())
            return False, f"the paper account already holds {shown}: close it in IBKR first"
        ours = {s: n for s, n in state.positions.items() if n}
        if held != ours:
            return False, f"IBKR holds {held or 'nothing'}, our records say {ours or 'nothing'}"
        return True, "flat" if not held else f"{held}, as recorded; none in a traded symbol"

    attempt("Positions match IBKR", positions)

    # 5. Settled cash.
    def cash():
        mode = "orders" if want_orders else "shadow"
        ledger, last = load_ledger(dirs.ledger(mode), calendar, seed=sizing_capital)
        ledger.roll(today)
        if ledger.settled < 0:
            return False, f"settled cash is negative ({ledger.settled:.2f})"
        since = f"from {last}" if last else "new, seeded from sizing capital"
        return True, (
            f"USD settled {ledger.settled:.2f} · unsettled {ledger.unsettled:.2f} ({since})"
        )

    try:
        ok, detail = cash()
    except (OSError, ValueError, KeyError) as exc:
        ok, detail = False, f"the saved ledger can't be read ({exc})"
    add("Settled cash loaded", ok, detail)

    # 6. Clock.
    def clock():
        limit = settings.node.max_clock_drift_seconds
        if limit is None:
            return False, "node.max_clock_drift_seconds isn't set"
        before = now()
        server = session_obj.server_time()
        drift = abs((before - server).total_seconds())
        # IBKR reports whole seconds, so the gap can read up to a second larger than it is.
        return drift <= float(limit), f"drift about {drift:.1f}s (limit {limit}s)"

    attempt("Clock in sync", clock)

    # 7. Kill script: its own connection, on its own client ID, run by the caller before this
    # (it needs a second session). A node that can't be killed doesn't start.
    if kill_test is None:
        add("Kill-script self-test", False, "the self-test wasn't run")
    else:
        add("Kill-script self-test", *kill_test)

    # 8. Reconciliation.
    waiting = reconcile.blocking(dirs)
    if waiting is None:
        add("No uncleared reconciliation mismatch", True, "the last reconciliation is clean")
    else:
        add(
            "No uncleared reconciliation mismatch",
            False,
            f"{waiting.session} didn't reconcile: review it, then "
            '`p2p node reconcile --clear --note "..."`',
        )
    return out


def unreachable(today: date, why: str, now: datetime) -> CheckResult:
    out = CheckResult(today.isoformat())
    out.checks.append(Check("IB Gateway up and logged in", False, why, True, now.isoformat()))
    return out


def save(dirs: NodeDirs, result: CheckResult) -> None:
    write_json(dirs.checks(date.fromisoformat(result.session)), asdict(result))


def mask(account: str) -> str:
    """DU1234821 -> DU•••4821: enough to recognise, not enough to copy."""
    return account[:2] + "•••" + account[-4:] if len(account) > 6 else account[:2] + "•••"

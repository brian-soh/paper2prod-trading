"""The kill script: cancel every order, then close the node's positions. Paper account only.

It is the second kill layer, for when the trading node is frozen, crashed or looping, so it
shares nothing with it: its own process, its own IBKR client ID (``client_ids.kill``), a plain
IBKR session. It imports neither the node nor NautilusTrader, and it reads one small file the
node leaves behind (the symbols it trades). It never waits for the node and never asks it.

What it does, in this order:

1. Leave a marker, so the node sends nothing more today (see below). If the marker can't be
   written the kill goes on and says so.
2. Connect. If every account the gateway reports is a paper account, send the **global
   cancel** at once: every open order, whichever client placed it. Only then check that the
   configured account is among them; if it isn't, stop there.
3. Wait for the open orders to clear.
   Forex positions are closed by the forex rule set afterwards (``paper2prod.fx.kill``): a
   pair is closed only where the forex node's book and IBKR's own figure agree.
4. Close each stock position the account holds **in a contract the node trades**, in whatever
   currency: a market order opposite to the position, for exactly its size, in the very
   contract IBKR reported it in. The same symbol in another listing is not the node's and is
   left alone. ``--all`` closes every stock position; ``--cancel-only`` closes none.
   Positions and open orders are read again just before each order. A symbol that still has
   an open order is left alone and reported: a second sell beside a working one could take
   the account short.
5. Wait for the fills, cancel any closing order that didn't fill, read the positions once
   more, and report every step. A position that is still there, or has changed sign, is
   reported as left.

The marker: once the kill closes positions, the node must not sell them a second time, so
the node sends **no orders at all** for the rest of that day. After ``--cancel-only`` the
node only stops buying, and still flattens what it holds.

It can only cancel orders and reduce positions. It never opens or enlarges one. One race
remains that it cannot rule out: an order from a still-running node that reaches IBKR in the
instant between the last check and the closing order. The final position read reports it.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod import gateway as gw
from paper2prod.config import Settings

REF = "paper2prod-kill"
_ACCOUNT_ID = re.compile(r"\b(?:DU|U)\d{4,}\b")
# An order in the book is gone only when IBKR says filled or cancelled. Anything else, an
# Inactive order or one with no status included, may still trade.
GONE = {"Filled", "Cancelled", "ApiCancelled"}
# Our own closing order has stopped being worked on (Inactive: IBKR won't work it now).
DONE = GONE | {"Inactive"}


@dataclass
class Step:
    step: str
    ok: bool
    detail: str


@dataclass
class Closed:
    symbol: str
    action: str  # SELL closes a long, BUY closes a short
    shares: int
    order_id: int | None = None
    status: str | None = None
    filled: str = "0"
    price: str | None = None
    problem: str = ""


@dataclass
class KillReport:
    at: str
    scope: str  # cancel-only | node symbols | all
    account: str = ""  # masked
    steps: list[Step] = field(default_factory=list)
    still_open: list[dict[str, Any]] = field(default_factory=list)  # orders the cancel left
    closed: list[Closed] = field(default_factory=list)
    left: list[dict[str, Any]] = field(default_factory=list)  # positions still held, and why
    cancel_sent: bool = False

    @property
    def ok(self) -> bool:
        """Everything it set out to do was done: orders gone, positions in scope closed."""
        return (
            self.cancel_sent
            and all(s.ok for s in self.steps)
            and not self.still_open
            and not self.left
        )


def node_root(settings: Settings, base: Path) -> Path:
    """Where the node keeps its files (the same folder ``node.state.NodeDirs`` uses), worked out
    here so the kill script needs nothing from the node package."""
    db = settings.research.db_path
    db = db if db.is_absolute() else Path(base).resolve() / db
    return db.parent / "node" / "paper"


def mask(account: str) -> str:
    return account[:2] + "•••" + account[-4:] if len(account) > 6 else account[:2] + "•••"


# --- the symbols the node trades ----------------------------------------------------------------


def symbols_path(root: Path) -> Path:
    return root / "kill-symbols.json"


def remember_symbols(root: Path, symbols: list[str] | dict[str, int | None]) -> None:
    """Called by the node at every start: add what it trades today to what the kill script
    closes. Each symbol comes with the IBKR contract ID of the listing the node trades, when
    the node knows it, so the kill closes that listing and no other of the same name. The
    record only grows: a position left from an earlier session is still in scope."""
    known = read_symbols(root) or {}
    items = symbols.items() if isinstance(symbols, dict) else [(s, None) for s in symbols]
    for symbol, con_id in items:
        ids = known.setdefault(symbol, [])
        if con_id and int(con_id) not in ids:
            ids.append(int(con_id))
    path = symbols_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({k: sorted(v) for k, v in sorted(known.items())}), encoding="utf-8")
    tmp.replace(path)


def read_symbols(root: Path) -> dict[str, list[int]] | None:
    """The node's symbols, each with the contract IDs it traded them as (empty when unknown),
    or None if the record is missing or unreadable."""
    try:
        data = json.loads(symbols_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _scope(data)


def _scope(data: Any) -> dict[str, list[int]] | None:
    if isinstance(data, list):  # names only
        data = {name: [] for name in data} if all(isinstance(n, str) for n in data) else None
    if not isinstance(data, dict):
        return None
    out: dict[str, list[int]] = {}
    for symbol, ids in data.items():
        if not isinstance(symbol, str) or not symbol or not isinstance(ids, list):
            return None
        if not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids):
            return None
        out[symbol] = list(ids)
    return out


# --- the marker the node obeys --------------------------------------------------------------------


def marker_path(root: Path) -> Path:
    return root / "kill.json"


def write_marker(root: Path, at: datetime, *, closes: bool = True) -> None:
    """``closes``: the kill is closing positions, so the node must send nothing more today."""
    path = marker_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"at": at.isoformat(), "closes": closes}), encoding="utf-8")
    tmp.replace(path)


def read_marker(root: Path) -> tuple[datetime, bool] | None:
    """(when the kill last ran, whether it closes positions), or None if it never ran.

    An unreadable marker counts as a kill just now that only stops buys: if something wrote
    it, a kill happened, but without knowing it closed positions the node keeps its flatten.
    """
    path = marker_path(root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(data["at"])
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        return at, data.get("closes") is not False
    except (OSError, ValueError, KeyError, TypeError):
        return datetime.now(UTC), False


def fired_at(root: Path) -> datetime | None:
    marker = read_marker(root)
    return marker[0] if marker else None


# --- the kill -------------------------------------------------------------------------------------


def run_kill(
    session: gw.KillSession,
    *,
    account: str | None,
    symbols: list[str] | dict[str, list[int]] | None,
    close_all: bool = False,
    cancel_only: bool = False,
    cancel_wait: float = 10.0,
    fill_wait: float = 20.0,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> KillReport:
    """Cancel everything, then close the positions in scope. Never raises for a failed step:
    each is recorded and the next still runs. ``symbols`` None means the node's list couldn't
    be read; without ``close_all`` nothing is closed then."""
    scope = "cancel-only" if cancel_only else ("all" if close_all else "node symbols")
    rep = KillReport(at=now().isoformat(), scope=scope)

    def cancel_everything() -> None:
        try:
            session.global_cancel()
            rep.cancel_sent = True
            rep.steps.append(Step("global cancel", True, "sent: every open order, every client"))
        except Exception as exc:
            rep.steps.append(Step("global cancel", False, f"could not be sent: {exc}"))

    # 1. Paper only, then the global cancel, before anything else that could fail. A wrong or
    # missing account ID in settings must not hold the cancel back when the login is paper.
    try:
        reported = session.accounts()
    except Exception as exc:
        rep.steps.append(Step("account", False, f"accounts could not be read: {exc}"))
        return rep
    if not reported or not all(gw.is_paper_account(a) for a in reported):
        shown = ", ".join(mask(a) for a in reported) or "no account"
        rep.steps.append(
            Step("account", False, f"not a paper-only login ({shown}): nothing was sent")
        )
        return rep
    cancel_everything()
    try:
        account = gw.require_paper_account(reported, account)
    except gw.GatewayError as exc:
        why = _ACCOUNT_ID.sub(lambda m: mask(m.group(0)), str(exc))  # no full ID in a report
        rep.steps.append(Step("account", False, f"{why}: orders were cancelled, nothing closed"))
        return rep
    rep.account = mask(account)
    rep.steps.append(Step("account", True, f"paper account {rep.account}"))

    def working() -> list[dict[str, Any]]:
        return [o for o in session.open_orders() if o.get("status") not in GONE]

    def holdings() -> list[dict[str, Any]]:
        return [
            p
            for p in session.positions_detail()
            if p["account"] == account and Decimal(str(p["shares"])) != 0
        ]

    # 2. Wait for the book to empty.
    orders: list[dict[str, Any]] | None = None
    deadline = time.monotonic() + cancel_wait
    while True:
        try:
            orders = working()
        except Exception as exc:
            rep.steps.append(Step("open orders", False, f"could not be read: {exc}"))
            orders = None
            break
        if not orders or time.monotonic() >= deadline:
            break
        sleep(0.5)
    if orders is not None:
        rep.still_open = orders
        rep.steps.append(
            Step(
                "open orders",
                not orders,
                "none left" if not orders else f"{len(orders)} still open after {cancel_wait:.0f}s",
            )
        )
    if cancel_only:
        return rep

    # 3. What is held, and what of it is in scope.
    try:
        held = holdings()
    except Exception as exc:
        rep.steps.append(Step("positions", False, f"could not be read: {exc}"))
        return rep
    if symbols is None and not close_all:
        rep.steps.append(
            Step(
                "positions",
                not held,
                "the node's symbol list can't be read, so nothing was closed: "
                "run again with --all to close every stock position"
                if held
                else "none held",
            )
        )
        rep.left = [_left(p, "not closed: the node's symbols are unknown") for p in held]
        return rep
    known = _scope(symbols) or {}

    def by_name_only(p) -> bool:
        """The node traded this symbol but its contract ID wasn't recorded."""
        return not close_all and not known.get(p["symbol"])

    def the_nodes(p) -> bool:
        if close_all:
            return True
        if p["symbol"] not in known:
            return False
        ids = known[p["symbol"]]
        # With the contract known, only that listing is the node's: the same name held in
        # another currency or on another exchange is somebody else's position.
        return not ids or p.get("con_id") in ids

    in_scope = [p for p in held if the_nodes(p)]
    per_symbol: dict[str, int] = {}
    for p in in_scope:
        per_symbol[p["symbol"]] = per_symbol.get(p["symbol"], 0) + 1

    # 4. Close them, one at a time, looking again just before each order.
    targets: dict[Any, Decimal] = {}  # contract ID -> the position we set out to close
    for p in sorted(in_scope, key=lambda p: (p["symbol"], str(p.get("con_id")))):
        symbol, shares, con_id = p["symbol"], Decimal(str(p["shares"])), p.get("con_id")
        why = None
        if p.get("sec_type") != "STK":
            why = f"not closed: it is {p.get('sec_type')}, and the kill script closes stocks only"
        elif by_name_only(p) and per_symbol[symbol] > 1:
            why = (
                "not closed: the account holds this symbol in more than one listing, and the "
                "node's contract for it isn't on record"
            )
        elif not con_id:
            why = "not closed: IBKR gave no contract ID for it"
        elif shares != shares.to_integral_value():
            why = "not closed: a fractional position can't be closed with a whole-share order"
        if why is None:
            try:
                if any(o.get("symbol") == symbol for o in working()):
                    why = "not closed: an order in it is still open, and a second could oversell"
                else:
                    fresh = [x for x in holdings() if x.get("con_id") == con_id]
                    current = Decimal(str(fresh[0]["shares"])) if fresh else Decimal(0)
                    if current == 0:
                        continue  # closed by something else in the meantime: nothing to do
                    if current != shares:
                        why = (
                            f"not closed: it changed from {shares} to {current} while the kill "
                            "ran, so something else is still trading it"
                        )
            except Exception as exc:
                why = f"not closed: the book couldn't be read again just before the order ({exc})"
        if why:
            rep.left.append(_left(p, why))
            continue
        action, n = ("SELL", int(shares)) if shares > 0 else ("BUY", int(-shares))
        closing = Closed(symbol, action, n)
        rep.closed.append(closing)
        targets[con_id] = shares
        try:
            closing.order_id = session.place_market(con_id, action, n, account, REF)
        except Exception as exc:
            closing.problem = f"order not placed: {exc}"

    # 5. Wait for the fills; an order that didn't fill is cancelled, not left to fill later.
    for closing in rep.closed:
        if closing.order_id is None:
            continue
        try:
            closing.status = session.wait_status(closing.order_id, DONE, fill_wait)
            progress = session.order_progress(closing.order_id)
            closing.filled = str(progress.get("filled", "0"))
            price = progress.get("price")
            closing.price = str(price) if price else None
            if closing.status != "Filled":
                notes = "; ".join(session.order_messages(closing.order_id))
                closing.problem = f"not filled ({closing.status or 'no answer'})" + (
                    f": {notes}" if notes else ""
                )
        except Exception as exc:
            closing.problem = f"fill not confirmed: {exc}"
        if closing.status != "Filled":
            try:
                session.cancel(closing.order_id)
                closing.problem += "; the closing order was cancelled"
            except Exception as exc:
                closing.problem += f"; AND IT COULD NOT BE CANCELLED ({exc}): check IBKR"

    # 6. The account has the last word: read the positions once more.
    try:
        after = {p.get("con_id"): Decimal(str(p["shares"])) for p in holdings()}
        for con_id, was in targets.items():
            left = after.get(con_id, Decimal(0))
            if left == 0:
                continue
            name = next(p["symbol"] for p in in_scope if p.get("con_id") == con_id)
            flipped = (left > 0) != (was > 0)
            rep.left.append(
                {
                    "symbol": name,
                    "shares": str(left),
                    "why": (
                        "THE POSITION CHANGED SIGN: something else traded it while the kill "
                        "ran. Close it in IBKR now"
                        if flipped
                        else "still held after the closing order"
                    ),
                }
            )
        checked = "positions read again afterwards"
    except Exception as exc:
        checked = f"positions could NOT be read again afterwards ({exc})"
        rep.left.extend({"symbol": c.symbol, "why": c.problem} for c in rep.closed if c.problem)
    for closing in rep.closed:
        if closing.problem and not any(item["symbol"] == closing.symbol for item in rep.left):
            rep.left.append({"symbol": closing.symbol, "why": closing.problem})
    filled = [c for c in rep.closed if c.status == "Filled"]
    rep.steps.append(
        Step(
            "positions",
            not rep.left and "NOT" not in checked,
            (
                f"{len(filled)} of {len(rep.closed)} closed"
                + (f", {len(rep.left)} left" if rep.left else "")
                if rep.closed or rep.left
                else "nothing to close"
            )
            + f"; {checked}",
        )
    )
    return rep


def _left(position: dict[str, Any], why: str) -> dict[str, Any]:
    return {"symbol": position["symbol"], "shares": str(position["shares"]), "why": why}


def self_test(session: gw.KillSession, account: str | None) -> tuple[bool, str]:
    """The pre-open check: the kill script's own connection works and can read the book. It
    reads only. It sends no cancel and no order, so it is safe to run at any time."""
    try:
        account = gw.require_paper_account(session.accounts(), account)
        orders = [o for o in session.open_orders() if o.get("status") not in GONE]
        held = [p for p in session.positions_detail() if p["account"] == account]
        return True, (
            f"connected on its own client ID; it sees {len(orders)} open orders and "
            f"{len(held)} positions"
        )
    except Exception as exc:
        return False, str(exc)


# --- files ----------------------------------------------------------------------------------------


def save_report(root: Path, rep: KillReport) -> Path:
    folder = root / "kills"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(rep.at).strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stamp}.json"
    path.write_text(json.dumps(asdict(rep) | {"ok": rep.ok}, indent=1), encoding="utf-8")
    return path


def fallback_client_id(ids) -> int:
    """A second client ID for the kill, used only when its own is still held by a hung
    connection. Never one of the configured IDs."""
    taken = {ids.node, ids.kill, ids.check, getattr(ids, "fx_node", ids.node)}
    candidate = ids.kill + 1000 if ids.kill + 1000 <= 32767 else ids.kill - 1000
    while candidate in taken:
        candidate += 1
    return candidate


class _StocksOnly:
    """The kill session as the stock rule sees it: everything, less the account's forex
    (CASH) position rows, which belong to the forex rule set."""

    def __init__(self, session) -> None:
        self._session = session

    def __getattr__(self, name: str):
        return getattr(self._session, name)

    def positions_detail(self) -> list[dict[str, Any]]:
        return [p for p in self._session.positions_detail() if p.get("sec_type") != "CASH"]


def _close_forex(
    session, rep: KillReport, root: Path, account: str | None, cancel_only, close_all=False
) -> None:
    """Run the forex rule set after the stock one, once the cancel is out and the account is
    confirmed. A failure here is a reported step, never an exception."""
    confirmed = rep.cancel_sent and any(s.step == "account" and s.ok for s in rep.steps)
    if cancel_only or not confirmed:
        return
    try:
        from paper2prod.fx import kill as fx_kill

        scope, book = fx_kill.forex_scope(root)
        fx_kill.close_fx(
            session,
            rep,
            account=gw.require_paper_account(session.accounts(), account),
            scope=scope,
            book=book,
            close_all=close_all,
        )
    except Exception as exc:
        rep.steps.append(Step("forex positions", False, f"the forex rule failed: {exc!r}"))


def kill(
    settings: Settings,
    base: Path,
    *,
    close_all: bool = False,
    cancel_only: bool = False,
    open_session: Callable[[int], gw.KillSession] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> KillReport:
    """Run the kill against the paper gateway and leave the marker and the report.

    The marker is written before connecting: whatever happens next, the node stops. Raises
    ``GatewayError`` only if the gateway can't be reached at all.
    """
    paper = settings.ibkr.paper
    root = node_root(settings, base)
    at = now()
    marker_problem = None
    try:
        write_marker(root, at, closes=not cancel_only)
    except OSError as exc:
        # A full or read-only disk may be why the node is misbehaving. The kill goes on.
        marker_problem = f"the marker could not be written ({exc}): THE NODE MAY KEEP TRADING"
    open_session = open_session or (lambda cid: gw.ib_session(paper.host, paper.port, cid))
    try:
        try:
            session = open_session(paper.client_ids.kill)
        except gw.ClientIdInUse:
            # A hung earlier kill or check still holds the ID: use the spare one.
            session = open_session(fallback_client_id(paper.client_ids))
    except gw.GatewayError as exc:
        # Nothing was cancelled. Leave a report saying so, for whoever started this from
        # the monitor and is waiting to see what happened.
        failed = KillReport(at=at.isoformat(), scope="none: could not connect")
        failed.steps.append(Step("connect", False, _ACCOUNT_ID.sub("•••", str(exc))))
        with contextlib.suppress(OSError):
            save_report(root, failed)
        raise
    try:
        # The stock rule is handed the account without its forex rows: it closes stocks, by
        # contract ID, exactly as before. Forex has its own rule set (paper2prod.fx.kill).
        rep = run_kill(
            _StocksOnly(session),
            account=paper.account_id,
            symbols=read_symbols(root),
            close_all=close_all,
            cancel_only=cancel_only,
            now=lambda: at,
        )
        _close_forex(session, rep, root, paper.account_id, cancel_only, close_all)
    finally:
        with contextlib.suppress(Exception):
            session.close()
    rep.steps.insert(
        0,
        Step("marker", marker_problem is None, marker_problem or f"written to {root}"),
    )
    # The kill itself is done: a report that can't be saved must not hide that.
    with contextlib.suppress(OSError):
        save_report(root, rep)
    return rep

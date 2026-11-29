"""The kill script's forex rule set, beside the stock one in ``paper2prod.kill``.

The stock rule (close each stock position the node trades, by its contract ID) is not changed
and never sees a forex position. This module is what the kill script does about forex, after
the global cancel has gone out and the open orders have cleared. Like the rest of the kill
script it imports neither the node nor NautilusTrader: it reads two small files the forex node
leaves behind (its book, and the contracts it trades) and talks to IBKR over its own session.

**What is a forex position, for the kill script?** There are two figures, and neither is
enough alone:

- the forex node's **book**: each pair's position, built from the fills the node saw. It is
  the platform's record, but the node may have died before writing its last fill;
- IBKR's **pair position**: a bookmark kept apart from the cash balances, which depends on an
  account setting and can be edited by hand.

So a pair is closed only where **both agree on the direction**, and then for the **smaller** of
the two sizes, by a market order in the very contract IBKR reported it in. That can only reduce
what is held. Where they disagree, or only one of them shows a position, nothing is sent and
the pair is reported as left for you to close in IBKR: guessing could open a position.

**Flat, and what is left over.** After the close, IBKR's pair position is read again: the pair
is closed only if it shows zero. Closing a pair does not bring the account back to its base
currency: the result of the trades stays as a balance in the pair's quote currency. Those
balances are reported and never converted.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod.kill import DONE, GONE, REF, Closed, KillReport, Step, read_symbols

FX_REF = REF + "-fx"


def fx_root(stock_root: Path) -> Path:
    """The forex node's folder, beside the stock node's."""
    return Path(stock_root).parent / "paper-fx"


def read_book_positions(root: Path) -> dict[str, int] | None:
    """Each pair's position on the forex node's book (the paper-orders one), or None if it
    can't be read. No book at all means the forex node never traded: an empty record."""
    path = root / "book.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        out = {}
        for pair, units in (data.get("positions") or {}).items():
            if isinstance(units, bool) or not isinstance(units, int):
                return None  # not a book this script wrote: don't guess what it means
            if units:
                out[str(pair)] = units
        return out
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def close_fx(
    session,
    rep: KillReport,
    *,
    account: str,
    scope: dict[str, list[int]] | None,
    book: dict[str, int] | None,
    close_all: bool = False,
    fill_wait: float = 20.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Close the forex positions in scope, adding to the same report. ``scope`` maps each pair
    the forex node trades to its IBKR contract IDs. Never raises for a failed step."""

    def cash_rows() -> list[dict[str, Any]]:
        return [
            p
            for p in session.positions_detail()
            if p["account"] == account and p.get("sec_type") == "CASH"
        ]

    def left(pair: str, units: Any, why: str) -> None:
        rep.left.append({"symbol": pair, "shares": str(units), "why": why})

    if scope is None or book is None:
        what = "contracts" if scope is None else "book"
        try:
            held = [p for p in cash_rows() if Decimal(str(p["shares"])) != 0]
        except Exception as exc:
            rep.steps.append(Step("forex positions", False, f"could not be read: {exc}"))
            return
        for p in held:
            left(_name(p), p["shares"], f"not closed: the forex node's {what} can't be read")
        rep.steps.append(
            Step(
                "forex positions",
                not held,
                f"the forex node's {what} can't be read, so nothing was closed"
                if held
                else "none reported by IBKR",
            )
        )
        return
    by_id = {cid: pair for pair, ids in scope.items() for cid in ids}
    if sum(len(ids) for ids in scope.values()) != len(by_id):
        # One contract under two pairs: each would be closed against the same position.
        rep.steps.append(
            Step(
                "forex positions",
                False,
                "the forex node's contracts file lists one contract under two pairs, so "
                "nothing was closed: check the account in IBKR",
            )
        )
        return
    try:
        rows = cash_rows()
    except Exception as exc:
        rep.steps.append(Step("forex positions", False, f"could not be read: {exc}"))
        return
    ibkr = {p.get("con_id"): Decimal(str(p["shares"])) for p in rows if p.get("con_id") in by_id}

    # A forex position IBKR shows in a contract the forex node doesn't trade is not the
    # node's, and this rule never closes it. It is always said; under --all it is "left".
    others = [p for p in rows if p.get("con_id") not in by_id and Decimal(str(p["shares"])) != 0]
    for p in others:
        if close_all:
            left(
                _name(p),
                p["shares"],
                "not closed: it is not in a contract the forex node trades. Close it in IBKR",
            )
    if others:
        shown = ", ".join(f"{_name(p)} {p['shares']}" for p in others)
        rep.steps.append(
            Step(
                "other forex positions",
                not close_all,
                f"IBKR also shows {shown}, in contracts the forex node doesn't trade: not touched",
            )
        )

    targets: dict[int, tuple[str, Decimal]] = {}
    closing: list[tuple[Closed, int]] = []
    placed: set[int] = set()  # this kill's own closing orders, which IBKR reports back as open
    for pair in sorted(set(book) | {by_id[c] for c, v in ibkr.items() if v != 0}):
        ids = scope.get(pair) or []
        ours = Decimal(book.get(pair, 0))
        theirs = sum((ibkr.get(c, Decimal(0)) for c in ids), Decimal(0))
        if ours == 0 and theirs == 0:
            continue
        why = None
        if not ids:
            why = "not closed: the forex node's contract for it isn't on record"
        elif len(ids) > 1:
            why = "not closed: more than one contract is on record for it"
        elif ours == 0:
            why = (
                f"not closed: IBKR shows {theirs} but the forex node's book shows none. IBKR's "
                "pair position is a bookmark that can be edited by hand: check it in IBKR"
            )
        elif theirs == 0:
            why = (
                f"not closed: the forex node's book shows {ours} but IBKR shows no pair "
                "position, so it can't be confirmed. Check the cash balances in IBKR"
            )
        elif (ours > 0) != (theirs > 0):
            why = f"not closed: the book shows {ours} and IBKR shows {theirs}: they disagree"
        elif theirs != theirs.to_integral_value():
            why = "not closed: IBKR shows a fractional amount"
        con_id = ids[0] if ids else None
        if why is None:
            try:
                if any(
                    o.get("con_id") == con_id
                    for o in session.open_orders()
                    if o.get("status") not in GONE and o.get("id") not in placed
                ):
                    why = "not closed: an order in it is still open, and a second could overshoot"
                else:
                    fresh = {p.get("con_id"): Decimal(str(p["shares"])) for p in cash_rows()}
                    if fresh.get(con_id, Decimal(0)) != theirs:
                        why = (
                            f"not closed: IBKR's figure changed from {theirs} to "
                            f"{fresh.get(con_id, Decimal(0))} while the kill ran, so something "
                            "else is still trading it"
                        )
            except Exception as exc:
                why = f"not closed: the book couldn't be read again just before the order ({exc})"
        if why:
            left(pair, ours or theirs, why)
            continue
        # Both agree on the direction: close the smaller of the two, which can only reduce.
        units = int(min(abs(ours), abs(theirs)))
        action = "SELL" if theirs > 0 else "BUY"
        order = Closed(pair, action, units)
        rep.closed.append(order)
        targets[con_id] = (pair, theirs)
        try:
            order.order_id = session.place_fx_market(con_id, action, units, account, FX_REF)
            placed.add(order.order_id)
            closing.append((order, con_id))
        except Exception as exc:
            order.problem = f"order not placed: {exc}"

    for order, _con_id in closing:
        try:
            order.status = session.wait_status(order.order_id, DONE, fill_wait)
            progress = session.order_progress(order.order_id)
            order.filled = str(progress.get("filled", "0"))
            price = progress.get("price")
            order.price = str(price) if price else None
            if order.status != "Filled":
                notes = "; ".join(session.order_messages(order.order_id))
                order.problem = f"not filled ({order.status or 'no answer'})" + (
                    f": {notes}" if notes else ""
                )
        except Exception as exc:
            order.problem = f"fill not confirmed: {exc}"
        if order.status != "Filled":
            try:
                session.cancel(order.order_id)
                order.problem += "; the closing order was cancelled"
            except Exception as exc:
                order.problem += f"; AND IT COULD NOT BE CANCELLED ({exc}): check IBKR"

    # IBKR has the last word: read the pair positions once more.
    checked = "IBKR's pair positions read again afterwards"
    try:
        after = {p.get("con_id"): Decimal(str(p["shares"])) for p in cash_rows()}
        for con_id, (pair, was) in targets.items():
            now = after.get(con_id, Decimal(0))
            if now == 0:
                continue
            flipped = (now > 0) != (was > 0)
            left(
                pair,
                now,
                "THE POSITION CHANGED SIGN: something else traded it while the kill ran. "
                "Close it in IBKR now"
                if flipped
                else "still held after the closing order (the book and IBKR differed in size, "
                "or the order didn't fill)",
            )
    except Exception as exc:
        checked = f"IBKR's pair positions could NOT be read again afterwards ({exc})"
    for order in rep.closed:
        if order.problem and not any(item["symbol"] == order.symbol for item in rep.left):
            left(order.symbol, order.shares, order.problem)
    mine = [c for c in rep.closed if "/" in c.symbol]
    filled = [c for c in mine if c.status == "Filled"]
    if filled:
        # The forex node didn't see these fills, so its book still shows the positions.
        rep.steps.append(
            Step(
                "forex book",
                True,
                "the forex node's book still records what was just closed ("
                + ", ".join(c.symbol for c in filled)
                + "). Check the account in IBKR, then set the book flat with: "
                'uv run p2p node --asset fx reconcile --clear --note "closed by the kill script"',
            )
        )
    still = [item for item in rep.left if "/" in str(item.get("symbol"))]
    rep.steps.append(
        Step(
            "forex positions",
            not still and "NOT" not in checked,
            (
                f"{len(filled)} of {len(mine)} closed" + (f", {len(still)} left" if still else "")
                if mine or still
                else "nothing to close"
            )
            + f"; {checked}",
        )
    )
    # What is left in other currencies is reported, never converted.
    try:
        cash = {
            cur: val
            for _a, tag, val, cur in session.account_summary()
            if tag == "TotalCashValue" and cur not in ("", "BASE")
        }
        shown = ", ".join(f"{c} {v}" for c, v in sorted(cash.items())) or "none reported"
        rep.steps.append(
            Step("cash balances", True, f"{shown}. Reported only: nothing is converted")
        )
    except Exception as exc:
        rep.steps.append(Step("cash balances", True, f"could not be read ({exc}): check IBKR"))


def _name(position: dict[str, Any]) -> str:
    return f"{position.get('symbol')}/{position.get('currency')}"


def forex_scope(stock_root: Path) -> tuple[dict[str, list[int]] | None, dict[str, int] | None]:
    """(the forex node's contracts, its book's positions), each None if unreadable. A forex
    node that never ran has neither file: that is an empty scope and an empty book."""
    root = fx_root(stock_root)
    if not root.exists():
        return {}, {}
    scope = read_symbols(root)
    if scope is None and not (root / "kill-symbols.json").exists():
        scope = {}
    return scope, read_book_positions(root)

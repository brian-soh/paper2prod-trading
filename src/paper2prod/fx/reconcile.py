"""Forex reconciliation after the session: our records against IBKR's.

**Executions and cash movements are the truth.** What is compared, and what blocks the next
session on a mismatch:

- **Flat**: our book's position in every pair is zero.
- **Fills** (orders mode): each order's filled units and value in our records against IBKR's
  executions for it, matched by the contract ID as well as the order, and no execution on
  either side that the other lacks. Executions are only visible to the client ID that placed
  them, so this is the forex node's own trading and nothing of the stock node's.
- **Cash change per currency** (orders mode): what our fills moved in each currency against
  what IBKR's executions and commissions imply.

What is shown but **never decides anything**:

- IBKR's pair-style forex position. It is a bookmark kept apart from the cash balances; it
  depends on an account setting and can be edited by hand. It is a cross-check only.
- IBKR's cash balances. The account is shared with the stock node and holds whatever the paper
  account was seeded with, so they can't be attributed to forex.
- The residue: balances our book holds in other currencies while flat. Reported, not converted.

In shadow mode nothing was sent, so only the book is checked.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from paper2prod import gateway as gw
from paper2prod.fx.pairs import Pair
from paper2prod.node import reconcile
from paper2prod.node.reconcile import Recon, Row

ZERO = Decimal(0)
CENT = Decimal("0.01")


def _ours(fills: list[dict]) -> dict[str, dict[str, Any]]:
    """Our fills by order: units, value in the pair's quote currency, and what each moved."""
    out: dict[str, dict[str, Any]] = {}
    for f in fills:
        pair = Pair.parse(f["symbol"])
        o = out.setdefault(
            str(f["order_id"]),
            {
                "pair": pair.symbol,
                "con_id": f.get("con_id"),
                "units": ZERO,
                "value": ZERO,
                "moved": {},
            },
        )
        units, value = Decimal(str(f["shares"])), Decimal(str(f["value_quote"]))
        sign = 1 if f["side"] == "buy" else -1
        o["units"] += units
        o["value"] += value
        _move(o["moved"], pair.base, sign * units)
        _move(o["moved"], pair.quote, -sign * value)
        _move(o["moved"], f["cost_currency"], -Decimal(str(f["cost_charged"])))
    return out


def _theirs(execs: list[dict], account: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    out: dict[str, dict[str, Any]] = {}
    no_fee = []
    for e in execs:
        if e.get("account") not in (account, None) or e.get("sec_type") != "CASH":
            continue
        ref = str(e["order_ref"]).rsplit(":", 1)[0]
        pair = f"{e['symbol']}/{e.get('currency')}"
        o = out.setdefault(
            ref,
            {"pair": pair, "con_id": e.get("con_id"), "units": ZERO, "value": ZERO, "moved": {}},
        )
        units, value = (
            Decimal(str(e["shares"])),
            Decimal(str(e["shares"])) * Decimal(str(e["price"])),
        )
        sign = 1 if e["side"] == "buy" else -1
        o["units"] += units
        o["value"] += value
        _move(o["moved"], e["symbol"], sign * units)
        _move(o["moved"], e.get("currency"), -sign * value)
        if e.get("commission") is None:
            no_fee.append(e["exec_id"])
        else:
            _move(o["moved"], e.get("commission_currency"), -Decimal(str(e["commission"])))
    return out, no_fee


def _move(book: dict[str, Decimal], currency: str | None, amount: Decimal) -> None:
    book[currency or "?"] = book.get(currency or "?", ZERO) + amount


def _fill(o: dict[str, Any] | None) -> str:
    if o is None:
        return "none"
    return f"{o['units']:f} units of {o['pair']} (contract {o['con_id']}), value {o['value']:.2f}"


def compare_fx(
    *,
    session: date,
    mode: str,
    at: datetime,
    account: str,
    book_positions: dict[str, int],
    residue: dict[str, Decimal],
    contracts: dict[str, int | None],
    our_fills: list[dict] | None = None,
    ib_executions: list[dict] | None = None,
    ib_positions: list[dict] | None = None,
    ib_cash: dict[str, str] | None = None,
) -> Recon:
    rec = Recon(session.isoformat(), mode, at.isoformat())
    open_pairs = {p: u for p, u in book_positions.items() if u}
    rec.rows.append(
        Row(
            "Forex book flat",
            "flat"
            if not open_pairs
            else ", ".join(f"{p} {u:+}" for p, u in sorted(open_pairs.items())),
            "-",
            not open_pairs,
            "" if not open_pairs else "a position was carried past the session",
        )
    )
    if mode == "orders":
        mine = _ours(our_fills or [])
        ibkr, no_fee = _theirs(ib_executions or [], account)
        for ref in sorted(set(mine) | set(ibkr)):
            a, b = mine.get(ref), ibkr.get(ref)
            if a is None or b is None:
                side = "IBKR has no execution for it" if b is None else "we have no fill for it"
                rec.rows.append(Row(f"Forex order {ref}", _fill(a), _fill(b), False, side))
                continue
            same = (
                a["units"] == b["units"]
                and abs(a["value"] - b["value"]) < CENT
                and a["pair"] == b["pair"]
                and (a["con_id"] is None or a["con_id"] == b["con_id"])
            )
            rec.rows.append(Row(f"Forex order {ref}", _fill(a), _fill(b), same))
        ours_moved: dict[str, Decimal] = {}
        theirs_moved: dict[str, Decimal] = {}
        for o in mine.values():
            for c, v in o["moved"].items():
                _move(ours_moved, c, v)
        for o in ibkr.values():
            for c, v in o["moved"].items():
                _move(theirs_moved, c, v)
        for currency in sorted(set(ours_moved) | set(theirs_moved)):
            a, b = ours_moved.get(currency, ZERO), theirs_moved.get(currency, ZERO)
            # A cent per fill of rounding room, as commissions are rounded per fill.
            slack = CENT * (len(our_fills or []) + 1)
            rec.rows.append(
                Row(
                    f"{currency} cash change from forex today",
                    f"{a:.2f}",
                    f"{b:.2f}",
                    abs(a - b) <= slack and not no_fee,
                    "IBKR sent no commission for some executions" if no_fee else "",
                )
            )
        rec.rows.append(
            Row("Forex fills today", str(len(mine)), str(len(ibkr)), len(mine) == len(ibkr))
        )
    # Cross-checks and information: shown, never compared.
    ids = {cid: pair for pair, cid in contracts.items() if cid}
    for p in ib_positions or []:
        ours = p.get("account") == account and p.get("sec_type") == "CASH"
        if ours and p.get("con_id") in ids and Decimal(str(p["shares"])) != 0:
            rec.info.append(
                f"IBKR's virtual forex position: {ids[p['con_id']]} {p['shares']} (contract "
                f"{p['con_id']}). A cross-check only: it is a bookmark that can be edited "
                "by hand, and our book and IBKR's executions are the record."
            )
    for currency, amount in sorted(residue.items()):
        rec.info.append(
            f"Left in {currency} on our forex book: {amount:,.2f} (reported, not converted)"
        )
    for currency, amount in sorted((ib_cash or {}).items()):
        rec.info.append(
            f"IBKR paper cash {currency} {amount} (the whole account, shared with the stock "
            "node: not compared)"
        )
    return rec


def reconcile_fx_session(core, open_session, paper, result, now) -> Recon:
    """Compare with IBKR after the forex node has disconnected, and record the result."""
    orders = core.mode == "orders"
    contracts = {s: (c or {}).get("con_id") for s, c in (result.contracts or {}).items()}
    fills = [
        {
            **f,
            "symbol": core.strategies[sid].pair.symbol,
            "con_id": contracts.get(core.strategies[sid].pair.symbol),
        }
        for sid, ctx in core.contexts.items()
        for f in ctx.fills
    ]
    try:
        # Executions are only visible to the client ID that placed them: the forex node's.
        s = open_session(paper.client_ids.fx_node if orders else paper.client_ids.check)
    except gw.GatewayError as exc:
        rec = reconcile.could_not_run(core.session, core.mode, now(), str(exc))
    else:
        try:
            cash = {
                cur: val
                for _acct, tag, val, cur in s.account_summary()
                if tag == "TotalCashValue" and cur not in ("", "BASE")
            }
            rec = compare_fx(
                session=core.session,
                mode=core.mode,
                at=now(),
                account=core.account,
                book_positions=dict(core.book.positions),
                residue=core.book.residue(),
                contracts=contracts,
                our_fills=fills if orders else None,
                ib_executions=s.executions() if orders else None,
                ib_positions=s.positions_detail(),
                ib_cash=cash,
            )
        except gw.GatewayError as exc:
            rec = reconcile.could_not_run(core.session, core.mode, now(), str(exc))
        finally:
            s.close()
    reconcile.save(core.dirs, rec)
    core.record(
        "reconcile",
        {"ok": rec.ok, "ran": rec.ran, "rows": [vars(r) for r in rec.rows], "info": rec.info},
    )
    if not rec.ok:
        core.record(
            "alert",
            {"level": "critical", "what": "forex reconciliation mismatch", "session": rec.session},
        )
    core.mark_reconciled(rec.ok)
    return rec

"""Reconciliation after the close: our records against IBKR's.

Three comparisons:

- **Positions**: what we think the paper account holds, per symbol, against what IBKR reports.
- **Fills** (orders mode): each order's filled shares, value and commission in our records
  against IBKR's executions for it, and no execution on either side that the other lacks.
- **Cash** (orders mode): the change our fills made to the ledger against the change IBKR's
  executions imply. IBKR's absolute paper balance is shown but not compared: a paper account's
  cash is whatever IBKR seeded it with, on margin, in its own base currency, so it can never
  equal a ledger seeded from your sizing capital.

In shadow mode nothing was sent, so only positions are compared: IBKR must hold exactly what it
held before. A mismatch blocks the next session until it is cleared with a note.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from paper2prod.node.state import NodeDirs, read_json, write_json

ZERO = Decimal(0)
CENT = Decimal("0.01")


@dataclass
class Row:
    item: str
    ours: str
    ibkr: str
    ok: bool
    note: str = ""


@dataclass
class Recon:
    session: str
    mode: str
    at: str
    ran: bool = True  # False: IBKR couldn't be asked, which blocks like a mismatch
    rows: list[Row] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    cleared: dict[str, Any] | None = None  # {"at", "note"} once the user clears a mismatch

    @property
    def ok(self) -> bool:
        return self.ran and all(r.ok for r in self.rows)

    @property
    def blocking(self) -> bool:
        return not self.ok and self.cleared is None


def _positions(rows: list[tuple], account: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for acct, symbol, shares, _avg in rows:
        if acct == account and int(shares) != 0:
            out[symbol] = out.get(symbol, 0) + int(shares)
    return out


def _by_order(fills: list[dict], ref_key: str) -> dict[str, dict[str, Decimal]]:
    out: dict[str, dict[str, Decimal]] = {}
    for f in fills:
        ref = str(f[ref_key]).rsplit(":", 1)[0] if ref_key == "order_ref" else str(f[ref_key])
        o = out.setdefault(ref, {"shares": ZERO, "value": ZERO, "commission": ZERO, "cash": ZERO})
        shares, price = Decimal(str(f["shares"])), Decimal(str(f["price"]))
        commission = Decimal(str(f["commission"])) if f.get("commission") is not None else ZERO
        value = shares * price
        o["shares"] += shares
        o["value"] += value
        o["commission"] += commission
        o["cash"] += (value if f["side"] == "sell" else -value) - commission
    return out


def compare(
    *,
    session: date,
    mode: str,
    at: datetime,
    account: str,
    expected_positions: dict[str, int],
    ib_positions: list[tuple],
    our_fills: list[dict] | None = None,
    ib_executions: list[dict] | None = None,
    ib_cash: dict[str, str] | None = None,
) -> Recon:
    """Build the reconciliation. ``our_fills`` rows need order_id, side, shares, price,
    commission; ``ib_executions`` rows are ``NodeSession.executions()``'s."""
    rec = Recon(session.isoformat(), mode, at.isoformat())
    theirs = _positions(ib_positions, account)
    ours = {s: n for s, n in expected_positions.items() if n}
    for symbol in sorted(set(ours) | set(theirs)):
        a, b = ours.get(symbol, 0), theirs.get(symbol, 0)
        rec.rows.append(Row(f"Position {symbol}", str(a), str(b), a == b))
    if not ours and not theirs:
        rec.rows.append(Row("Positions", "flat", "flat", True))

    if mode == "orders":
        mine = _by_order(
            [
                {**f, "commission": f.get("total_cost", f.get("commission"))}
                for f in our_fills or []
            ],
            "order_id",
        )
        execs = [e for e in ib_executions or [] if e.get("account") in (account, None)]
        missing_fee = [e["exec_id"] for e in execs if e.get("commission") is None]
        ibkr = _by_order(execs, "order_ref")
        for ref in sorted(set(mine) | set(ibkr)):
            a, b = mine.get(ref), ibkr.get(ref)
            if a is None or b is None:
                side = "IBKR has no execution for it" if b is None else "we have no fill for it"
                rec.rows.append(Row(f"Order {ref}", _fill(a), _fill(b), False, side))
                continue
            same = (
                a["shares"] == b["shares"]
                and abs(a["value"] - b["value"]) < CENT
                and abs(a["commission"] - b["commission"]) < CENT
            )
            rec.rows.append(Row(f"Order {ref}", _fill(a), _fill(b), same))
        our_cash = sum((o["cash"] for o in mine.values()), ZERO)
        ib_change = sum((o["cash"] for o in ibkr.values()), ZERO)
        rec.rows.append(
            Row(
                "USD cash change today",
                f"{our_cash:.2f}",
                f"{ib_change:.2f}",
                abs(our_cash - ib_change) < CENT and not missing_fee,
                "IBKR sent no commission for some executions" if missing_fee else "",
            )
        )
        rec.rows.append(Row("Fills today", str(len(mine)), str(len(ibkr)), len(mine) == len(ibkr)))
    for currency, amount in sorted((ib_cash or {}).items()):
        rec.info.append(f"IBKR paper cash {currency} {amount} (not compared: see guide/node.md)")
    return rec


def _fill(o: dict[str, Decimal] | None) -> str:
    if o is None:
        return "none"
    return f"{o['shares']:f} sh, value {o['value']:.2f}, commission {o['commission']:.2f}"


def could_not_run(session: date, mode: str, at: datetime, why: str) -> Recon:
    rec = Recon(session.isoformat(), mode, at.isoformat(), ran=False)
    rec.info.append(f"Reconciliation could not run: {why}")
    return rec


# --- files ------------------------------------------------------------------------------------


def save(dirs: NodeDirs, rec: Recon) -> None:
    write_json(dirs.recon(date.fromisoformat(rec.session)), asdict(rec))


def _load(data: dict[str, Any]) -> Recon:
    rows = [Row(**r) for r in data.pop("rows", [])]
    return Recon(**data, rows=rows)


def latest(dirs: NodeDirs) -> Recon | None:
    folder = dirs.root / "recon"
    files = sorted(folder.glob("*.json")) if folder.exists() else []
    return _load(read_json(files[-1])) if files else None


def blocking(dirs: NodeDirs) -> Recon | None:
    """The reconciliation that blocks the next session, if any: an uncleared mismatch in any
    session's file (not only the latest: an older one stays blocking until it is cleared)."""
    folder = dirs.root / "recon"
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        rec = _load(read_json(path))
        if rec.blocking:
            return rec
    return None


def clear(dirs: NodeDirs, note: str, now: datetime) -> Recon:
    """Mark the blocking reconciliation as looked at. Needs a note; the mismatch stays on file."""
    if not note.strip():
        raise ValueError("clearing a mismatch needs a note saying what you found")
    rec = blocking(dirs)
    if rec is None:
        raise ValueError("no reconciliation mismatch is waiting to be cleared")
    rec.cleared = {"at": now.isoformat(), "note": note.strip()}
    save(dirs, rec)
    return rec

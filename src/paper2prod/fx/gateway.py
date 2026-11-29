"""What the paper gateway can do for forex: a read-only check, and the order test.

``run_fx_check`` only reads: the account's balances per currency, how IBKR reports a pair, its
quote, and how much history there is and how fast it comes. ``run_fx_order_test`` places one
limit order each way in a pair, far from the market so neither can fill, and cancels both. It
is the only thing here that sends an order, and it runs on the paper login only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from paper2prod.fx.pairs import Pair
from paper2prod.gateway import (
    CANCELLED,
    FINISHED,
    WORKING,
    GatewayError,
    is_paper_account,
)

# How far back to probe for 1-minute history, in days before now.
PROBE_DAYS = (7, 30, 180, 365, 730, 1825, 3650)


@dataclass
class PairFacts:
    pair: str
    contract: dict[str, Any] | None = None
    quote: dict[str, Any] | None = None
    head: dict[str, str | None] = field(default_factory=dict)  # what -> earliest data
    day: dict[str, dict[str, Any]] = field(default_factory=dict)  # what -> bars, seconds
    depth: list[dict[str, Any]] = field(default_factory=list)  # 1-minute bars N days back
    problems: list[str] = field(default_factory=list)


@dataclass
class FxCheckReport:
    accounts: list[str]
    paper_only: bool
    account_ok: bool | None
    summary: dict[str, dict[str, str]] = field(default_factory=dict)  # currency -> tag -> value
    positions: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[PairFacts] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def run_fx_check(
    session,
    pairs: list[Pair],
    *,
    expected_account: str | None = None,
    depth: bool = True,
    now: datetime | None = None,
) -> FxCheckReport:
    """Read what the gateway offers for these pairs. Places and cancels nothing."""
    now = now or datetime.now(UTC)
    accounts = session.accounts()
    rep = FxCheckReport(
        accounts=accounts,
        paper_only=bool(accounts) and all(is_paper_account(a) for a in accounts),
        account_ok=None if expected_account is None else expected_account in accounts,
    )
    if not rep.paper_only:
        rep.problems.append("IBKR reports non-paper accounts: this must be the paper login")
    try:
        for _account, tag, value, currency in session.account_summary():
            rep.summary.setdefault(currency or "-", {})[tag] = value
    except GatewayError as exc:
        rep.problems.append(f"account summary: {exc}")
    try:
        rep.positions = [
            {k: (str(v) if isinstance(v, Decimal) else v) for k, v in p.items()}
            for p in session.positions_detail()
        ]
    except GatewayError as exc:
        rep.problems.append(f"positions: {exc}")

    for pair in pairs:
        facts = PairFacts(pair.symbol)
        rep.pairs.append(facts)

        def attempt(what: str, fn, facts=facts) -> None:
            try:
                fn()
            except GatewayError as exc:
                facts.problems.append(f"{what}: {exc}")

        attempt(
            "contract",
            lambda f=facts, p=pair: setattr(f, "contract", session.fx_contract(p.base, p.quote)),
        )
        attempt(
            "quote", lambda f=facts, p=pair: setattr(f, "quote", session.fx_quote(p.base, p.quote))
        )
        for what in ("MIDPOINT", "BID", "ASK"):
            attempt(
                f"earliest {what}",
                lambda f=facts, p=pair, w=what: f.head.__setitem__(
                    w, session.fx_head(p.base, p.quote, w)
                ),
            )

        def one_day(what: str, f=facts, p=pair) -> None:
            start = time.monotonic()
            bars = session.fx_bars(p.base, p.quote, what=what, duration="1 D")
            f.day[what] = {
                "bars": len(bars),
                "seconds": round(time.monotonic() - start, 2),
                "first": bars[0]["time"] if bars else None,
                "last": bars[-1]["time"] if bars else None,
                "sample": bars[-1] if bars else None,
            }

        for what in ("MIDPOINT", "BID", "ASK"):
            attempt(f"1 day of 1-minute {what} bars", lambda w=what: one_day(w))
        if depth:
            for days in PROBE_DAYS:
                end = now - timedelta(days=days)
                started = time.monotonic()
                try:
                    bars = session.fx_bars(pair.base, pair.quote, what="BID", end=end)
                    facts.depth.append(
                        {
                            "days_back": days,
                            "bars": len(bars),
                            "seconds": round(time.monotonic() - started, 2),
                            "first": bars[0]["time"] if bars else None,
                        }
                    )
                except GatewayError as exc:
                    facts.depth.append({"days_back": days, "bars": 0, "error": str(exc)[:160]})
    return rep


# --- the order test: the one thing here that sends an order ------------------------------------


@dataclass
class FxOrderTestReport:
    pair: str
    steps: list[str] = field(default_factory=list)
    legs: dict[str, dict[str, Any]] = field(default_factory=dict)  # BUY / SELL -> what happened
    ok: bool = False


def far_prices(bid: Decimal, ask: Decimal, away: Decimal, tick: Decimal) -> dict[str, Decimal]:
    """A buy limit that far below the bid and a sell limit that far above the ask, each on the
    venue's price step: neither can fill unless the market moves by ``away`` (a fraction, e.g.
    0.05) in the moment before the cancel."""
    if not (Decimal(0) < away < Decimal(1)) or bid <= 0 or ask < bid or tick <= 0:
        raise GatewayError("the far-from-market prices need a sane quote, a tick and 0 < away < 1")
    buy = (bid * (1 - away) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    sell = (ask * (1 + away) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    return {"BUY": buy, "SELL": sell}


def run_fx_order_test(
    session,
    pair: Pair,
    *,
    units: int,
    away: Decimal,
    expected_account: str | None = None,
    timeout: float = 20.0,
) -> FxOrderTestReport:
    """One limit order each way in ``pair``, far from the market, each cancelled at once.

    It shows whether the paper account accepts a forex order in both directions (a sell with
    no balance in the base currency is a leveraged short). Paper login only. A leg that IBKR
    rejects is reported, and nothing else on the account is touched for it.
    """
    rep = FxOrderTestReport(pair.symbol)
    accounts = session.accounts()
    if not accounts or not all(is_paper_account(a) for a in accounts):
        raise GatewayError("refused: this is not a paper-only login. The order test is paper only.")
    if expected_account is not None and expected_account not in accounts:
        raise GatewayError("refused: the account in settings isn't the one the gateway reports")
    account = expected_account or (accounts[0] if len(accounts) == 1 else None)
    if account is None:
        raise GatewayError("refused: set ibkr.paper.account_id so the order names one account")
    if units <= 0:
        raise GatewayError("refused: units must be a positive whole number")
    quote = session.fx_quote(pair.base, pair.quote)
    if not quote.get("bid") or not quote.get("ask"):
        raise GatewayError(
            f"needs a {pair} quote to place its far-away limits, and IBKR sent none "
            f"({quote.get('kind')}): run it while the forex market is open"
        )
    tick = Decimal(str(session.fx_contract(pair.base, pair.quote)["min_tick"]))
    prices = far_prices(quote["bid"], quote["ask"], away, tick)
    rep.steps.append(f"quote {quote['bid']} / {quote['ask']} ({quote['kind']})")
    for action in ("BUY", "SELL"):
        leg: dict[str, Any] = {"price": str(prices[action]), "acknowledged": None}
        rep.legs[action] = leg
        oid = session.place_fx_limit(pair.base, pair.quote, action, units, prices[action], account)
        leg["order_id"] = oid
        rep.steps.append(f"placed order {oid}: {action} {units} {pair} LMT {prices[action]}")
        over = False
        try:
            leg["acknowledged"] = session.wait_status(oid, WORKING | FINISHED, timeout)
            rep.steps.append(f"  IBKR status: {leg['acknowledged'] or 'no answer'}")
            rep.steps.extend(f"  {m}" for m in session.order_messages(oid))
            if leg["acknowledged"] == "Filled":
                over = True
                rep.steps.append(
                    f"  IT FILLED, which a limit {away:.0%} from the market shouldn't. The paper "
                    f"account now holds a {pair} position: close it yourself in IBKR."
                )
            elif leg["acknowledged"] in FINISHED:
                over = True
                rep.steps.append("  IBKR rejected the order: nothing is working, nothing to cancel")
        finally:
            if not over:
                session.cancel(oid)
                leg["cancelled"] = session.wait_status(oid, CANCELLED, timeout)
                rep.steps.append(f"  cancel: {leg['cancelled'] or 'no answer'}")
                if leg["cancelled"] not in CANCELLED:
                    session.global_cancel()
                    rep.steps.append("  sent a global cancel as a backstop")
        if leg["acknowledged"] == "Filled":
            break  # don't place the other leg on top of an unexpected fill
    try:
        still = [o for o in session.open_orders() if o.get("status") not in CANCELLED | {"Filled"}]
        rep.steps.append(
            "open orders afterwards: none"
            if not still
            else f"open orders afterwards: {len(still)} STILL OPEN, check IBKR"
        )
        gone = not still
    except GatewayError as exc:
        rep.steps.append(f"open orders afterwards could not be read: {exc}")
        gone = False
    rep.ok = (
        gone
        and all(
            leg.get("acknowledged") in ("Submitted", "PreSubmitted")
            and leg.get("cancelled") in CANCELLED
            for leg in rep.legs.values()
        )
        and len(rep.legs) == 2
    )
    return rep

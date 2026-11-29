"""One forex session's trading state: the forex node's core.

``FxNodeCore`` is to the forex node what ``paper2prod.node.core.NodeCore`` is to the stock
node, and it reuses that class's mechanics unchanged: the event log, the once-a-second tick,
the command inbox, the kill marker, auto-pause and the flatten backstop. Everything about
*money and rules* is replaced:

- There is **no settled-cash ledger** here at all. The forex node keeps a per-currency book
  (``paper2prod.fx.book``), saved between sessions in its own folder. Nothing in this class
  can reach the stock node's ledger: it runs in another process, on another folder.
- The risk layer is ``FxRiskLayer`` and the gate is ``FxOrderGate``: the forex rule sets.
- Results, limits and the snapshot are in the account's base currency.

**Flat** means every pair's tally in the book is zero. Balances left in other currencies are
the residue: shown in the snapshot and the close, never converted.

Everything it can do to a strategy reduces risk: halt entries, pause, cancel, flatten.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from paper2prod import kill
from paper2prod.config import ForexRisk
from paper2prod.fx.book import FxBook
from paper2prod.fx.calendar import FxCalendar
from paper2prod.fx.data import fx_instrument_id
from paper2prod.fx.gate import FxOrderGate
from paper2prod.fx.pairs import VENUE, Pair
from paper2prod.fx.rates import NoRate, Rates
from paper2prod.fx.risk import FxRiskLayer
from paper2prod.fx.strategy import FxContext, Paper2ProdFxStrategy
from paper2prod.node import autopause, commands
from paper2prod.node.core import NodeCore
from paper2prod.node.eligibility import Runnable
from paper2prod.node.events import EventLog
from paper2prod.node.gate import Mode
from paper2prod.node.state import NodeDirs, load_state, money, read_json, save_state, write_json

ZERO = Decimal(0)
FOLDER = "paper-fx"


def fx_dirs(data_dir: Path) -> NodeDirs:
    """The forex node's own folder, beside the stock node's ``paper``."""
    return NodeDirs(Path(data_dir) / "node" / FOLDER)


def book_path(dirs: NodeDirs, mode: str) -> Path:
    return dirs.root / ("book.json" if mode == "orders" else "book-shadow.json")


def load_book(path: Path, base: str, seed: Decimal) -> tuple[FxBook, str | None]:
    """The saved book, or a fresh one holding ``seed`` (your forex sizing capital) in the base
    currency. A book saved in another base currency is refused, not converted."""
    data = read_json(path)
    if data is None:
        return FxBook.starting(base, seed), None
    if data.get("base") != base:
        raise ValueError(
            f"{path} is in {data.get('base')}, but base_currency is now {base}: move the file "
            "away to start a new forex book"
        )
    book = FxBook(
        base,
        {c: Decimal(v) for c, v in data["balances"].items()},
        {p: int(u) for p, u in data.get("positions", {}).items() if int(u)},
        Decimal(data.get("commission_paid", "0")),
    )
    return book, data.get("session")


def save_book(path: Path, book: FxBook, session: date) -> None:
    write_json(
        path,
        {
            "session": session.isoformat(),
            "base": book.base,
            "balances": {c: str(v) for c, v in sorted(book.balances.items())},
            "positions": dict(sorted(book.positions.items())),
            "commission_paid": str(book.commission_paid),
        },
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


class FxNodeCore(NodeCore):
    asset_class = "fx"

    def __init__(  # the stock core's __init__ builds stock state, so it is not called
        self,
        *,
        dirs: NodeDirs,
        risk_config: ForexRisk,
        calendar: FxCalendar,
        session: date,
        mode: Mode,
        data: str,
        account: str,
        runnables: list[Runnable],
        classes: dict[str, tuple[type, type]],
        base_currency: str,
        margin_rate: Decimal,
        rate_pairs: list[Pair],
        estimate_fees: Callable[[Pair], Callable[[int, Decimal, Decimal], Decimal]],
        contracts: dict[str, int | None] | None = None,
        venue: str = VENUE,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.dirs = dirs
        self.risk_config = risk_config
        self.calendar = calendar
        self.session = session
        self.mode: Mode = mode
        self.data = data
        self.account = account
        self.base = base_currency
        self.venue = venue
        self.runnables = {r.id: r for r in runnables}
        self.now = now
        self.log = EventLog(dirs.events(session), session=session, mode=mode, data=data, now=now)
        self.state = load_state(dirs.state)
        self.clean = True
        self.closed = False
        self._portfolio = None
        self._cache = None
        self._signals_seen: dict[str, int] = {}
        self._backstop_calls = 0
        self._backstop_last: dict[str, int] = {}
        self._dirty = False
        self._failing: set[str] = set()
        self._kill_seen = False
        self.phase = "starting"
        self._kill_backstop_said = False
        self._book_mismatch: set[str] = set()

        self.book, self.book_from = load_book(
            book_path(dirs, mode), base_currency, risk_config.sizing_capital
        )
        self.rates = Rates(rate_pairs, self._quote)
        self.gate = FxOrderGate(
            mode=mode,
            account=account,
            pairs={r.symbol for r in runnables},
            position=self.position_in,
            on_verdict=self._verdict,
            stop_entries=self.killed,
            stop_all=self.kill_closing,
        )
        self.risk = FxRiskLayer(
            risk_config,
            book=self.book,
            rates=self.rates,
            on_event=self._risk_event,
            gate=self.gate,
            on_decision=lambda d: self.record("risk", d, strategy=d["strategy"]),
        )

        # Whatever was stopped stays stopped: a restart never loosens anything.
        self._earlier = self.state.sessions.get(session.isoformat())
        died = self.state.session == session.isoformat() and not self.state.closed
        restarted = died or self._earlier is not None
        halted = self.state.halted_for(session)
        if restarted and not halted:
            halted = (
                "the node restarted during the session"
                if died
                else "the node already ran this session today"
            )
            self.state.halt = {
                "session": session.isoformat(),
                "reason": halted,
                "at": now().isoformat(),
                "by": "node",
            }
        if not halted and not self.book.flat:
            # The last session left a position on the book. Nothing new opens on top of it.
            halted = "the forex book isn't flat from an earlier session"
            self.state.halt = {
                "session": session.isoformat(),
                "reason": halted,
                "at": now().isoformat(),
                "by": "node",
            }
        if not halted and self.killed():
            halted = self.killed()
            self.state.halt = {
                "session": session.isoformat(),
                "reason": halted,
                "at": now().isoformat(),
                "by": "kill script",
            }
        if halted:
            self.risk.halt_entries(halted)
        commands.prune(dirs, keep=session)
        # Tell the kill script which forex contracts are this node's to close, by contract ID.
        with contextlib.suppress(OSError):
            kill.remember_symbols(
                dirs.root, {r.symbol: (contracts or {}).get(r.symbol) for r in runnables}
            )
        for sid in self.state.blocked_entries():
            self.risk.pause(sid)

        self.curves = autopause.load_curves(dirs.drawdown(mode))
        for r in runnables:
            self.curves.setdefault(r.id, autopause.Curve(base=risk_config.sizing_capital))

        self.contexts: dict[str, FxContext] = {}
        self.strategies: dict[str, Paper2ProdFxStrategy] = {}
        for r in runnables:
            strategy_cls, config_cls = classes[r.id]
            window = r.found.definition.window
            ctx = FxContext(
                calendar=calendar,
                sessions=[session],
                window=(window.start, window.end),
                book=self.book,
                rates=self.rates,
                margin_rate=margin_rate,
                estimate_fees=estimate_fees(Pair.parse(r.symbol)),
                risk=self.risk,
                closable=self.closable,
                strategy_id=r.id,
            )
            strategy = strategy_cls(config_cls(pair=r.symbol, venue=venue, **r.params))
            strategy.attach(ctx)
            self.contexts[r.id] = ctx
            self.strategies[r.id] = strategy

        self.state.session, self.state.mode, self.state.closed = session.isoformat(), mode, False
        save_state(dirs.state, self.state)
        self._beat()
        self._quietly("snapshot", self.write_snapshot)
        self.record(
            "node",
            {
                "event": "restarted" if restarted else "started",
                "asset_class": "fx",
                "account": account,
                "strategies": {
                    r.id: {"code_hash": r.code_hash, "promotion": r.promotion["id"]}
                    for r in runnables
                },
                "balances": {c: str(v) for c, v in sorted(self.book.balances.items())},
                "currency": self.base,
                "halted": halted,
                "paused": sorted(self.state.blocked_entries()),
            },
        )

    # --- what the engine knows --------------------------------------------------------------------

    def _quote(self, pair: Pair):
        if self._cache is None:
            return None
        tick = self._cache.quote_tick(fx_instrument_id(pair, self.venue))
        if tick is None:
            return None
        return tick.bid_price.as_decimal(), tick.ask_price.as_decimal()

    def position_in(self, pair: str) -> int:
        """The node's position in a pair, signed, from the engine's record of the venue's
        fills. This, not any strategy's own count, is what the gate lets an exit close."""
        return self.closable(pair)

    def engine_position(self, pair: str) -> int:
        """The pair's position as the engine has it: its own fills, plus, with paper orders
        on, whatever IBKR reported for the account when the node connected."""
        if self._portfolio is None:
            return 0
        return int(self._portfolio.net_position(fx_instrument_id(Pair.parse(pair), self.venue)))

    def closable(self, pair: str) -> int:
        """What an exit may close: the position the engine shows, but never more than the
        node's own book records, and nothing when the two disagree on the direction.

        IBKR's pair-style position is a bookmark that can be edited by hand, and with paper
        orders on the engine adopts it at start-up. The book, built from this node's own
        fills, is the record. So a position that only IBKR shows is not this node's to sell:
        an order against it is an entry, and needs the risk layer like any other.
        """
        engine, book = self.engine_position(pair), self.book.position(pair)
        if engine == 0 or book == 0 or (engine > 0) != (book > 0):
            return 0
        return engine if abs(engine) <= abs(book) else book

    def _check_book(self) -> None:
        """The engine's positions and the book must agree. If they don't, entries stop and it
        is said once: something traded that the node didn't record, or the reverse."""
        for strategy in self.strategies.values():
            pair = strategy.pair.symbol
            engine, book = self.engine_position(pair), self.book.position(pair)
            if engine != book and pair not in self._book_mismatch:
                self._book_mismatch.add(pair)
                self.clean = False
                if not self.risk.halted:
                    self.risk.halt_entries(f"the engine and the forex book disagree on {pair}")
                self.record(
                    "alert",
                    {
                        "level": "critical",
                        "what": "forex position mismatch",
                        "why": f"{pair}: the engine shows {engine}, the node's book {book}. "
                        "Entries are halted; check the account in IBKR",
                    },
                )

    def tick(self) -> None:
        super().tick()
        self._safely("book check", self._check_book)

    def held(self, symbol: str) -> int:
        return self.position_in(symbol)

    def _session_of(self, at: datetime) -> date | None:
        """The forex day a moment belongs to (a Sunday-evening moment is in Monday's)."""
        return self.calendar.session_of(at)

    def _kill_today(self) -> tuple[bool, bool]:
        """(the kill script fired during this forex day, it is closing positions itself). The
        kill is for the whole account, so a marker in the stock node's folder counts as well."""
        fired = closing = False
        _open, close = self.calendar.open_close(self.session)
        # Any kill since the last forex day ended counts for this one: a node started before
        # the open must not begin trading at the open because the kill came a little earlier.
        since = self.calendar.open_close(self.calendar.previous_session(self.session))[1]
        for root in (self.dirs.root, self.dirs.root.parent / "paper"):
            marker = kill.read_marker(root)
            if marker is None:
                continue
            if since < marker[0] <= close:
                fired, closing = True, closing or marker[1]
        return fired, closing

    # --- the snapshot the monitor reads -----------------------------------------------------------

    def _equity(self) -> Decimal | None:
        try:
            return self.book.equity(self.rates)
        except NoRate:
            return None

    def _unit_value(self, pair: Pair) -> Decimal | None:
        """One unit of the pair's base currency in the account's base currency, at the mid."""
        try:
            return self.rates.convert(self.rates.mid(pair), pair.quote, self.base)
        except NoRate:
            return None

    def snapshot(self) -> dict[str, Any]:
        """Where things stand right now, for the monitor. A read-out only. Money is a decimal
        string in the account's base currency."""
        open_, close = self.calendar.open_close(self.session)
        strategies: dict[str, Any] = {}
        positions: list[dict[str, Any]] = []
        orders: list[dict[str, Any]] = []
        flats = []
        for sid, strategy in self.strategies.items():
            ctx, runnable = self.contexts[sid], self.runnables[sid]
            held = self._position(strategy)
            working = self._orders_of(strategy)
            band = autopause.band_of(runnable.promotion)
            today = self._today(sid)
            window = strategy._windows.get(self.session)
            if window is not None:
                flats.append(window[2])
            if self.risk.halted:
                state = "halted"
            elif sid in self.state.autopaused:
                state = "auto-paused"
            elif sid in self.risk.paused:
                state = "paused"
            elif held or working:
                state = "running"
            else:
                state = "waiting"
            limit = self.risk_config.strategies[sid].max_notional
            strategies[sid] = {
                "state": state,
                "symbol": strategy.pair.symbol,
                "today": money(today),
                "budget": money(limit),
                "drawdown": f"{self.curves[sid].depth(today):.4f}",
                "band": f"{band:.4f}" if band is not None else None,
                "fills": len(ctx.fills),
                "blocked": sum(ctx.blocked.values()),
                "shrinks": ctx.risk_shrinks,
                "position": held,
                "window": [window[1].isoformat(), window[2].isoformat()] if window else None,
            }
            if held:
                value = self._unit_value(strategy.pair)
                mid = strategy.mid
                positions.append(
                    {
                        "strategy": sid,
                        "symbol": strategy.pair.symbol,
                        "units": held,
                        "last": str(mid) if mid is not None else None,
                        "value": money(abs(held) * value) if value is not None else None,
                    }
                )
            for order in working:
                orders.append(
                    {
                        "strategy": sid,
                        "order": order.client_order_id.value,
                        "symbol": strategy.pair.symbol,
                        "side": order.side.name,
                        "units": int(order.quantity.as_decimal()),
                        "filled": int(order.filled_qty.as_decimal()),
                        "type": order.order_type.name,
                        "limit": str(order.price) if order.has_price else None,
                        "status": order.status.name,
                    }
                )
        equity, result = self._equity(), self.risk.day_result()
        try:
            exposure = {c: money(v) for c, v in self.book.exposure(self.rates).items()}
            leverage = f"{self.risk.leverage():.2f}"
        except NoRate:
            exposure, leverage = None, None
        return {
            "asset_class": "fx",
            "as_of": self.now().isoformat(),
            "session": self.session.isoformat(),
            "mode": self.mode,
            "data": self.data,
            "phase": self.phase,
            "open": open_.isoformat(),
            "flatten": max(flats).isoformat() if flats else None,
            "close": close.isoformat(),
            "halted": self.risk.halted,
            "killed": self.killed(),
            "currency": self.base,
            "day_result": money(result) if result is not None else None,
            "equity": money(equity) if equity is not None else None,
            "sizing_capital": money(self.risk_config.sizing_capital),
            "balances": {c: str(v) for c, v in sorted(self.book.balances.items())},
            "flat": self.book.flat,
            "residue": {c: str(v) for c, v in self.book.residue().items()},
            "exposure": exposure,
            "leverage": leverage,
            "max_leverage": str(self.risk_config.max_leverage),
            "risk_blocks": sum(sum(c.blocked.values()) for c in self.contexts.values()),
            "strategies": strategies,
            "positions": positions,
            "orders": orders,
        }

    def persist(self) -> None:
        save_book(book_path(self.dirs, self.mode), self.book, self.session)
        save_state(self.dirs.state, self.state)
        self._dirty = False

    # --- commands ---------------------------------------------------------------------------------

    def _stale(self, cmd: dict[str, Any]) -> str | None:
        """As the stock node's, with the day a command belongs to read off the forex week."""
        try:
            sent = datetime.fromisoformat(cmd.get("ts") or "")
        except (TypeError, ValueError):
            return "the command has no readable time"
        if sent.tzinfo is None:
            return "the command has no readable time"
        open_, close = self.calendar.open_close(self.session)
        if not (open_ <= sent <= close):
            return "the command wasn't typed in this forex day: send it again"
        age = (self.now() - sent).total_seconds()
        if cmd["action"] in commands.PROMPT_ONLY and age > commands.PROMPT_SECONDS:
            return (
                f"the command waited {age:.0f}s before the node read it, so it was not "
                "carried out: send it again if you still want it"
            )
        paused = self.state.autopaused.get(cmd.get("strategy") or "")
        if (
            cmd["action"] == "resume_autopaused"
            and paused is not None
            and sent < datetime.fromisoformat(paused["at"])
        ):
            return "the resume was typed before this auto-pause happened: send it again"
        return None

    def _flatten(self, sid: str, strategy, why: str) -> None:
        """One strategy's flatten, through the forex base class's own (not the strategy's
        code, which may be what went wrong). It can only reduce the position."""
        try:
            held = strategy.position
            Paper2ProdFxStrategy._platform_flatten(strategy)
            self.record("flatten", {"why": why, "units": held}, strategy=sid)
        except Exception as exc:
            self.clean = False
            self.record(
                "alert",
                {"level": "critical", "what": f"flatten failed ({why})", "why": repr(exc)},
                strategy=sid,
            )

    # --- results ----------------------------------------------------------------------------------

    def _today(self, sid: str) -> Decimal:
        """One strategy's result for the forex day, after costs, in the base currency. Its
        fills carry their value in the base currency; what it still holds is valued at the mid."""
        strategy, ctx = self.strategies[sid], self.contexts[sid]
        held = self._position(strategy)
        value = None
        if held and strategy.mid is not None and strategy.session_rate is not None:
            value = strategy.mid * strategy.session_rate  # the rate its fills were shown at
        return autopause.day_result(ctx.fills, held, value)

    def _strategy_id_of(self, strategy) -> str:
        return next(sid for sid, s in self.strategies.items() if s is strategy)

    def all_flat(self) -> bool:
        """Every strategy flat with nothing working, by the engine's records."""
        return all(
            s.portfolio is None or (s.position == 0 and not self._working(s))
            for s in self.strategies.values()
        )

    # --- the close --------------------------------------------------------------------------------

    def close(self) -> dict[str, Any]:
        """Save everything and write the session's summary. Call once, after the session."""
        if self.closed:
            return self.state.sessions[self.session.isoformat()]
        self.closing()
        self._check_autopause()
        self._safely("book check", self._check_book)  # once more: nothing ticks after this
        positions: dict[str, int] = {}
        ran: dict[str, Any] = {}
        for sid, strategy in self.strategies.items():
            ctx = self.contexts[sid]
            today = self._today(sid)
            self.curves[sid].close_day(today)
            qty = self._position(strategy)
            if qty:
                self.clean = False
                positions[strategy.pair.symbol] = qty
            if strategy.portfolio is None or strategy.quote is None:
                # The engine never started this strategy, or no quote ever reached it: a
                # session in which nothing could have happened is not a clean session.
                self.clean = False
                self.record(
                    "alert",
                    {"level": "critical", "what": "the strategy never received a quote"},
                    strategy=sid,
                )
            ran[sid] = {
                "mode": self.mode,
                "code_hash": self.runnables[sid].code_hash,
                "result": money(today),
                "fills": len(ctx.fills),
                "blocked": dict(ctx.blocked),
                "shrinks": ctx.risk_shrinks,
                "forced_flattens": ctx.forced_flattens,
                "flat": qty == 0,
            }
        if not self.book.flat:
            self.clean = False
        autopause.save_curves(self.dirs.drawdown(self.mode), self.curves)
        if self.mode == "orders":
            self.state.positions = positions
        residue = {c: str(v) for c, v in self.book.residue().items()}
        self.record(
            "node",
            {
                "event": "closed",
                "asset_class": "fx",
                "clean": self.clean,
                "strategies": ran,
                "balances": {c: str(v) for c, v in sorted(self.book.balances.items())},
                "flat": self.book.flat,
                "residue": residue,
                "currency": self.base,
            },
        )
        earlier_clean = self._earlier is None or self._earlier.get("clean") is True
        summary = {
            "asset_class": "fx",
            "mode": self.mode,
            "data": self.data,
            "clean": self.clean and self.log.failed is None and earlier_clean,
            "reconciled": None,
            "runs": (self._earlier or {}).get("runs", 0) + 1,
            "events": self.log.seq,
            "head": self.log.head,
            "currency": self.base,
            "flat": self.book.flat,
            "residue": residue,
            "strategies": ran,
        }
        self.state.sessions[self.session.isoformat()] = summary
        self.state.closed = True
        self.closed = True
        self.persist()
        self._quietly("snapshot", self.write_snapshot)
        return summary

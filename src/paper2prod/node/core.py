"""One session's trading state, independent of which engine runs it.

``NodeCore`` owns the pieces every strategy shares for the session: the settled-cash ledger,
the risk layer, the order gate, the event log and the node's saved state. The live session
(``paper2prod.node.session``) drives it from a NautilusTrader ``TradingNode``; the tests drive
it from a backtest engine, so the same wiring is exercised without a gateway.

Everything it can do to a strategy reduces risk: halt entries, pause, cancel, flatten. The one
exception is lifting an auto-pause on the user's typed command (see ``commands``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from paper2prod import kill
from paper2prod.calendar import TradingCalendar
from paper2prod.config import RiskConfig
from paper2prod.node import autopause, commands
from paper2prod.node.eligibility import Runnable
from paper2prod.node.events import EventLog, EventLogError
from paper2prod.node.gate import Mode, OrderGate, Verdict
from paper2prod.node.state import (
    NodeDirs,
    load_state,
    money,
    save_state,
    write_heartbeat,
    write_json,
)
from paper2prod.risk import RiskEvent, RiskLayer, load_ledger, save_ledger
from paper2prod.strategy import Paper2ProdStrategy, TradingContext

ZERO = Decimal(0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class NodeCore:
    def __init__(
        self,
        *,
        dirs: NodeDirs,
        risk_config: RiskConfig,
        calendar: TradingCalendar,
        session: date,
        mode: Mode,
        data: str,
        account: str,
        runnables: list[Runnable],
        classes: dict[str, tuple[type, type]],
        venues: dict[str, str],
        estimate_fees: Callable[[int, Decimal, bool, Decimal], Decimal],
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.dirs = dirs
        self.risk_config = risk_config
        self.calendar = calendar
        self.session = session
        self.mode: Mode = mode
        self.data = data
        self.account = account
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
        self._backstop_last: dict[str, int] = {}  # strategy -> the call that last acted on it
        self._dirty = False
        self._failing: set[str] = set()
        self._kill_seen = False
        self.phase = "starting"  # running from the first tick; closing once the loop ends
        self._kill_backstop_said = False

        capital = risk_config.account.sizing_capital
        self.ledger, self.ledger_from = load_ledger(dirs.ledger(mode), calendar, seed=capital)
        self.ledger.roll(session)
        self.gate = OrderGate(
            mode=mode,
            account=account,
            held=self.held,
            on_verdict=self._verdict,
            stop_buys=self.killed,
            stop_all=self.kill_closing,
        )
        self.risk = RiskLayer(
            risk_config,
            on_event=self._risk_event,
            ledger=self.ledger,
            gate=self.gate,
            on_decision=lambda d: self.record("risk", d, strategy=d["strategy"]),
        )

        # Whatever was stopped stays stopped: a restart never loosens anything.
        # That covers a process that died mid-session, and also a second run on a day whose
        # session already ran to its close (after a crash, say): neither may open new positions.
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
        # Tell the kill script which symbols are the node's to close.
        kill.remember_symbols(dirs.root, [r.symbol for r in runnables])
        for sid in self.state.blocked_entries():
            self.risk.pause(sid)

        self.curves = autopause.load_curves(dirs.drawdown(mode))
        for r in runnables:
            share = risk_config.strategies[r.id].cash_share
            self.curves.setdefault(r.id, autopause.Curve(base=share * capital))

        self.contexts: dict[str, TradingContext] = {}
        self.strategies: dict[str, Paper2ProdStrategy] = {}
        for r in runnables:
            strategy_cls, config_cls = classes[r.id]
            ctx = TradingContext(
                calendar=calendar,
                sessions=[session],
                ledger=self.ledger,
                estimate_fees=estimate_fees,
                risk=self.risk,
                strategy_id=r.id,
            )
            config = config_cls(symbol=r.symbol, venue=venues[r.symbol], **r.params)
            strategy = strategy_cls(config)
            strategy.attach(ctx)
            self.contexts[r.id] = ctx
            self.strategies[r.id] = strategy

        self.state.session, self.state.mode, self.state.closed = session.isoformat(), mode, False
        save_state(dirs.state, self.state)
        self._beat()  # from here on the CLI sends commands to this process
        self._quietly("snapshot", self.write_snapshot)
        self.record(
            "node",
            {
                "event": "restarted" if restarted else "started",
                "account": account,
                "strategies": {
                    r.id: {"code_hash": r.code_hash, "promotion": r.promotion["id"]}
                    for r in runnables
                },
                "settled": money(self.ledger.settled),
                "unsettled": money(self.ledger.unsettled),
                "currency": "USD",
                "halted": halted,
                "paused": sorted(self.state.blocked_entries()),
            },
        )

    # --- wiring into an engine --------------------------------------------------------------------

    def wire(self, msgbus, exec_engine, cache, portfolio, clock) -> None:
        """Put the gate in front of the execution engine and listen to every order event."""
        self._portfolio = portfolio
        self._cache = cache
        self.gate.guard_engine(msgbus, exec_engine, cache, clock)
        msgbus.subscribe(topic="events.order.*", handler=self.on_order_event)

    def _kill_today(self) -> tuple[bool, bool]:
        """(the kill script fired during this session, it is closing positions itself). Read
        from the marker file on every order, so it holds even if the tick has stopped."""
        marker = kill.read_marker(self.dirs.root)
        if marker is None or self.calendar.to_exchange(marker[0]).date() != self.session:
            return False, False
        return True, marker[1]

    def killed(self) -> str | None:
        """Why no buy may go out, if the kill script fired during this session; else None."""
        return "the kill script fired today" if self._kill_today()[0] else None

    def kill_closing(self) -> str | None:
        """Why no order at all may go out: the kill script is closing the positions itself, and
        the node doesn't see those fills, so a sell of its own could take the account short."""
        fired, closes = self._kill_today()
        if fired and closes:
            return "the kill script is closing positions: the node sends nothing more today"
        return None

    def _obey_kill(self) -> None:
        reason = self.killed()
        if reason and not self._kill_seen:
            self._kill_seen = True
            if not self.risk.halted:
                self.risk.halt_entries(reason)
            self.state.halt = self.state.halt or {
                "session": self.session.isoformat(),
                "reason": reason,
                "at": self.now().isoformat(),
                "by": "kill script",
            }
            self._dirty = True
            self.record("node", {"event": "kill script fired: entries halted"})

    @staticmethod
    def _position(strategy) -> int:
        """The strategy's position; 0 if the engine never registered it (it never traded)."""
        return strategy.position if strategy.portfolio is not None else 0

    def held(self, symbol: str) -> int:
        """The account's long position in ``symbol``, from the engine's portfolio."""
        if self._portfolio is None:
            return 0
        total = 0
        for strategy in self.strategies.values():
            if strategy.config.symbol == symbol:
                total = max(total, int(self._portfolio.net_position(strategy.instrument_id)))
        return total

    # --- the event log ----------------------------------------------------------------------------

    def record(self, kind: str, payload: dict[str, Any], *, strategy: str | None = None) -> None:
        """Write an event. If the log can't be written, entries stop: no unlogged orders."""
        try:
            self.log.append(kind, payload, strategy=strategy)
        except EventLogError as exc:
            self.clean = False
            if not self.risk.halted:
                self.risk.halt_entries(str(exc))

    def _risk_event(self, ev: RiskEvent) -> None:
        if ev.action == "halt":  # blocks and shrinks arrive through on_decision
            self.record("risk", ev.to_dict(), strategy=ev.strategy)
            self.record("alert", {"level": "critical", "what": "daily loss halt", "why": ev.reason})

    def _verdict(self, v: Verdict) -> None:
        strategy = None
        if self._cache is not None:
            from nautilus_trader.model.identifiers import ClientOrderId

            try:
                order = self._cache.order(ClientOrderId(v.ref)) if v.ref else None
            except ValueError:
                order = None
            if order is not None:
                strategy = self._strategy_of(order.strategy_id.value)
        if v.passed:
            self.record("order", v.to_dict(), strategy=strategy)
            return
        self.record("gate_denied", v.to_dict(), strategy=strategy)
        self.clean = False  # an order reached the gate that the risk layer hadn't approved
        self.record(
            "alert",
            {"level": "critical", "what": "the order gate dropped an order", "why": v.reason},
            strategy=strategy,
        )

    def _strategy_of(self, nautilus_id: str) -> str | None:
        for sid, s in self.strategies.items():
            if s.id.value == nautilus_id:
                return sid
        return None

    # --- order events from the engine -------------------------------------------------------------

    def on_order_event(self, event) -> None:
        from nautilus_trader.model.enums import OrderSide
        from nautilus_trader.model.events import (
            OrderCanceled,
            OrderDenied,
            OrderExpired,
            OrderFilled,
            OrderRejected,
        )

        ref = event.client_order_id.value
        sid = self._strategy_of(event.strategy_id.value)
        if isinstance(event, OrderFilled):
            side = "buy" if event.order_side == OrderSide.BUY else "sell"
            shares = int(event.last_qty.as_decimal())
            self.gate.on_fill(ref, side, shares)
            order = self._cache.order(event.client_order_id) if self._cache is not None else None
            if order is None or order.is_closed:
                self.gate.order_done(ref)
            self.record(
                "fill",
                {
                    "order": ref,
                    "symbol": event.instrument_id.symbol.value,
                    "side": side,
                    "shares": shares,
                    "price": str(event.last_px.as_decimal()),
                    "commission": str(event.commission.as_decimal()),
                    "currency": event.commission.currency.code,
                    "simulated": self.mode == "shadow",
                },
                strategy=sid,
            )
            self._dirty = True
        elif isinstance(event, OrderCanceled | OrderRejected | OrderDenied | OrderExpired):
            self.gate.order_done(ref)
            self.record(
                "order",
                {
                    "order": ref,
                    "ended": type(event).__name__.removeprefix("Order").lower(),
                    "reason": getattr(event, "reason", None),
                },
                strategy=sid,
            )

    # --- the once-a-second tick -------------------------------------------------------------------

    def tick(self) -> None:
        """Heartbeat, new signals, commands, saved state. Called about once a second by the
        engine's own loop: if that loop hangs, the heartbeat stops."""
        if self.phase == "starting":
            self.phase = "running"
        # Each part is on its own: one that keeps failing must not stop the others, and above
        # all must not stop commands (halt, flatten) from being read.
        self._safely("heartbeat", self._beat)
        self._safely("kill marker", self._obey_kill)
        self._safely("commands", self._read_commands)
        self._safely("signals", self._log_signals)
        self._safely("auto-pause", self._check_autopause)
        if self._dirty:
            self._safely("saving state", self.persist)
        self._quietly("snapshot", self.write_snapshot)

    def _quietly(self, what: str, fn) -> None:
        """For read-outs only (the monitor's snapshot): a failure is reported once and changes
        nothing about trading. The monitor sees the snapshot stop and greys its numbers out."""
        try:
            fn()
        except Exception as exc:
            if what not in self._failing:
                self._failing.add(what)
                self.record(
                    "alert",
                    {"level": "warning", "what": f"node error in {what}", "why": repr(exc)},
                )

    def _safely(self, what: str, fn) -> None:
        try:
            fn()
        except Exception as exc:
            self.clean = False
            if not self.risk.halted:
                self.risk.halt_entries(f"node error in {what}: {exc!r}")
            if what not in self._failing:  # say it once, not once a second
                self._failing.add(what)
                self.record(
                    "alert",
                    {"level": "critical", "what": f"node error in {what}", "why": repr(exc)},
                )

    def _beat(self) -> None:
        write_heartbeat(
            self.dirs.heartbeat,
            session=self.session,
            mode=self.mode,
            seq=self.log.seq,
            now=self.now(),
            phase=self.phase,
        )

    def _log_signals(self) -> None:
        for sid, ctx in self.contexts.items():
            seen = self._signals_seen.get(sid, 0)
            for ts, name, value in ctx.signals[seen:]:
                self.record("signal", {"ts_ns": ts, "name": name, "value": value}, strategy=sid)
            self._signals_seen[sid] = len(ctx.signals)

    def _read_commands(self) -> None:
        # A bounded number per tick: a flood of commands can't hold the tick up.
        for stem, cmd in commands.pending(self.dirs)[: commands.PER_TICK]:
            try:
                self.handle_command(stem, cmd)
            except Exception as exc:
                # Never leave it pending: it would fail again every second.
                commands.write_ack(
                    self.dirs, stem, commands.Outcome(False, f"node error: {exc!r}"), self.now()
                )
                raise

    # --- the snapshot the monitor reads -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Where things stand right now, for the monitor. It is a read-out only: nothing reads
        it back into the node. Money is a decimal string in US dollars."""
        open_, close = self.calendar.open_close(self.session)
        strategies: dict[str, Any] = {}
        positions: list[dict[str, Any]] = []
        orders: list[dict[str, Any]] = []
        capital = self.risk_config.account.sizing_capital
        for sid, strategy in self.strategies.items():
            ctx, runnable = self.contexts[sid], self.runnables[sid]
            held = self._position(strategy)
            symbol = strategy.config.symbol
            working = self._orders_of(strategy)
            band = autopause.band_of(runnable.promotion)
            today = self._today(sid)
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
            share = self.risk_config.strategies[sid].cash_share
            strategies[sid] = {
                "state": state,
                "symbol": symbol,
                "today": money(today),
                "cash_share": str(share),
                "budget": money(share * capital),
                "drawdown": f"{self.curves[sid].depth(today):.4f}",
                "band": f"{band:.4f}" if band is not None else None,
                "fills": len(ctx.fills),
                "blocked": sum(ctx.blocked.values()),
                "shrinks": ctx.risk_shrinks,
                "position": held,
            }
            if held:
                holding = self.risk._holdings.get((sid, symbol))
                last = strategy._last_price
                cost = holding.cost if holding is not None and holding.shares else None
                positions.append(
                    {
                        "strategy": sid,
                        "symbol": symbol,
                        "shares": held,
                        "avg": f"{cost / holding.shares:.2f}" if cost is not None else None,
                        "last": f"{last:.2f}" if last else None,
                        "unrealized": (
                            money(last * held - cost) if last and cost is not None else None
                        ),
                    }
                )
            for order in working:
                orders.append(
                    {
                        "strategy": sid,
                        "order": order.client_order_id.value,
                        "symbol": symbol,
                        "side": order.side.name,
                        "shares": int(order.quantity.as_decimal()),
                        "filled": int(order.filled_qty.as_decimal()),
                        "type": order.order_type.name,
                        "limit": str(order.price) if order.has_price else None,
                        "status": order.status.name,
                    }
                )
        return {
            "as_of": self.now().isoformat(),
            "session": self.session.isoformat(),
            "mode": self.mode,
            "data": self.data,
            "phase": self.phase,
            "open": open_.isoformat(),
            "flatten": self.calendar.flatten_time(self.session).isoformat(),
            "close": close.isoformat(),
            "halted": self.risk.halted,
            "killed": self.killed(),
            "day_result": money(self.risk.day_result()),
            "sizing_capital": money(capital),
            "cash": {
                "currency": "USD",
                "settled": money(self.ledger.settled),
                "unsettled": money(self.ledger.unsettled),
                "pending": [[d.isoformat(), money(a)] for d, a in self.ledger.pending],
            },
            "max_open_positions": self.risk_config.limits.max_open_positions,
            "risk_blocks": sum(sum(c.blocked.values()) for c in self.contexts.values()),
            "strategies": strategies,
            "positions": positions,
            "orders": orders,
        }

    def _orders_of(self, strategy) -> list:
        if self._cache is None or strategy.portfolio is None:
            return []
        about = {"instrument_id": strategy.instrument_id, "strategy_id": strategy.id}
        return [*self._cache.orders_open(**about), *self._cache.orders_inflight(**about)]

    def write_snapshot(self) -> None:
        write_json(self.dirs.snapshot, self.snapshot())

    def persist(self) -> None:
        save_ledger(self.dirs.ledger(self.mode), self.ledger, self.session)
        save_state(self.dirs.state, self.state)
        self._dirty = False

    # --- commands: every one reduces risk ---------------------------------------------------------

    def handle_command(self, stem: str, cmd: Any) -> commands.Outcome:
        now = self.now()
        problem = commands.validate(cmd)
        if problem is None and cmd["id"] != stem:
            problem = "the command's id doesn't match its file name"
        if problem is None:
            problem = self._stale(cmd)
        if problem:
            outcome = commands.Outcome(False, problem)
            self.record("command", {"id": stem, "rejected": problem})
        else:
            self.record("command", {k: v for k, v in cmd.items() if v not in (None, "")})
            outcome = self._carry_out(cmd, now)
        ack = commands.write_ack(self.dirs, stem, outcome, now)
        self.record("ack", ack)
        self.persist()
        return outcome

    def _stale(self, cmd: dict[str, Any]) -> str | None:
        """A command acts on the session it was typed in. One left queued from another day (the
        node didn't answer, say) is refused rather than carried out against a later state."""
        try:
            sent = datetime.fromisoformat(cmd.get("ts") or "")
            typed_on = self.calendar.to_exchange(sent).date()
        except (TypeError, ValueError):
            return "the command has no readable time"
        if typed_on != self.session:
            return f"the command was typed on {typed_on}, not in this session: send it again"
        # A halt or a pause is always honoured, however late. Anything that acts on orders or
        # lifts a block is only carried out promptly: a node that was down or stuck must not
        # come back and flatten, cancel or resume on an instruction from minutes ago.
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

    def _carry_out(self, cmd: dict[str, Any], now: datetime) -> commands.Outcome:
        action, sid = cmd["action"], cmd.get("strategy")
        if action == "pause" and sid not in self.strategies and sid not in self.runnables:
            return commands.Outcome(False, f"{sid} isn't running here")
        outcome = commands.apply_to_state(self.state, cmd, session=self.session, now=now)
        if not outcome.ok:
            return outcome
        if action in ("halt_entries", "flatten_all"):
            self.risk.halt_entries(self.state.halted_for(self.session) or "manual halt")
        if action == "pause":
            self.risk.pause(sid)
        elif action == "resume_autopaused":
            if sid in self.curves:
                self.curves[sid].restart_from_here()
                autopause.save_curves(self.dirs.drawdown(self.mode), self.curves)
            if sid not in self.state.paused:
                self.risk.paused.discard(sid)
            self.record("autopause", {"event": "resumed", "note": cmd.get("note")}, strategy=sid)
        elif action == "cancel_all":
            self.cancel_all()
        elif action == "flatten_all":
            self.flatten_all("flatten-all command")
        return outcome

    def cancel_all(self) -> None:
        for sid, strategy in self.strategies.items():
            if strategy.portfolio is None:
                continue
            strategy.cancel_all_orders(strategy.instrument_id)
            self.record("order", {"event": "cancel all"}, strategy=sid)

    def flatten_all(self, why: str) -> None:
        """Cancel every order and sell every position at market, through the base class's own
        flatten (not the strategy's code, which may be what went wrong)."""
        for sid, strategy in self.strategies.items():
            if strategy.portfolio is None:
                continue
            self._flatten(sid, strategy, why)

    def _flatten(self, sid: str, strategy, why: str) -> None:
        """One strategy's flatten. A failure is reported and never stops the next strategy's."""
        try:
            held = strategy.position
            Paper2ProdStrategy._platform_flatten(strategy)
            self.record("flatten", {"why": why, "shares": held}, strategy=sid)
        except Exception as exc:
            self.clean = False
            self.record(
                "alert",
                {"level": "critical", "what": f"flatten failed ({why})", "why": repr(exc)},
                strategy=sid,
            )

    def _working(self, strategy) -> bool:
        """Whether the strategy has an order open or on its way, by the engine's records."""
        if self._cache is None:
            return False
        about = {"instrument_id": strategy.instrument_id, "strategy_id": strategy.id}
        return bool(self._cache.orders_open(**about) or self._cache.orders_inflight(**about))

    BACKSTOP_RETRY_CALLS = 5  # calls (about seconds) to give an action before trying again

    def flatten_backstop(self) -> bool:
        """After flatten time plus the grace period, called every second until the close: any
        strategy that still holds shares or still has an order working is cancelled and sold
        out by the node. It keeps trying until the strategy is flat with nothing working.
        Returns whether it acted on this call."""
        self._backstop_calls += 1
        acted = False
        if self.kill_closing():
            # The kill script took over the closing. A sell from here could sell twice.
            if not self._kill_backstop_said:
                self._kill_backstop_said = True
                self.clean = False
                self.record("flatten", {"why": "left to the kill script, which fired today"})
            return False
        for sid, strategy in self.strategies.items():
            if strategy.portfolio is None:
                continue
            held = strategy.position
            if held == 0 and not self._working(strategy):
                continue
            last = self._backstop_last.get(sid)
            if last is None:
                self.clean = False
                if not self.risk.halted:
                    self.risk.halt_entries("not flat after flatten time")
                self.record(
                    "alert",
                    {"level": "critical", "what": "not flat after flatten time", "shares": held},
                    strategy=sid,
                )
            elif self._backstop_calls - last < self.BACKSTOP_RETRY_CALLS:
                continue  # the last cancel or sell is still being worked: give it a moment
            self._backstop_last[sid] = self._backstop_calls
            self._flatten(sid, strategy, "flatten backstop")
            acted = True
        return acted

    # --- auto-pause -------------------------------------------------------------------------------

    def _today(self, sid: str) -> Decimal:
        strategy, ctx = self.strategies[sid], self.contexts[sid]
        return autopause.day_result(ctx.fills, self._position(strategy), strategy._last_price)

    def _check_autopause(self) -> None:
        for sid, r in self.runnables.items():
            if sid in self.state.autopaused:
                continue
            band = autopause.band_of(r.promotion)
            depth = self.curves[sid].depth(self._today(sid))
            if not autopause.breached(depth, band):
                continue
            self.risk.pause(sid)
            if self.mode == "orders":  # a shadow drawdown is shown, but it pauses nothing later
                self.state.autopaused[sid] = {
                    "at": self.now().isoformat(),
                    "depth": f"{depth:.4f}",
                    "band": f"{band:.4f}",
                }
            self._dirty = True
            info = {"event": "paused", "depth": f"{depth:.4f}", "band": f"{band:.4f}"}
            self.record("autopause", info, strategy=sid)
            self.record("alert", {"level": "warning", "what": "auto-pause", **info}, strategy=sid)

    # --- the close --------------------------------------------------------------------------------

    def close(self) -> dict[str, Any]:
        """Save everything and write the session's summary. Call once, after the close."""
        if self.closed:
            return self.state.sessions[self.session.isoformat()]
        self.closing()
        self._check_autopause()
        positions: dict[str, int] = {}
        ran: dict[str, Any] = {}
        for sid, strategy in self.strategies.items():
            ctx = self.contexts[sid]
            today = self._today(sid)
            self.curves[sid].close_day(today)
            qty = self._position(strategy)
            if qty:
                self.clean = False
                positions[strategy.config.symbol] = qty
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
        autopause.save_curves(self.dirs.drawdown(self.mode), self.curves)
        if self.mode == "orders":
            self.state.positions = positions
        self.record(
            "node",
            {
                "event": "closed",
                "clean": self.clean,
                "strategies": ran,
                "settled": money(self.ledger.settled),
                "unsettled": money(self.ledger.unsettled),
                "currency": "USD",
            },
        )
        earlier_clean = self._earlier is None or self._earlier.get("clean") is True
        summary = {
            "mode": self.mode,
            "data": self.data,
            # A second run on the same day can't wash out what the first one recorded.
            "clean": self.clean and self.log.failed is None and earlier_clean,
            "reconciled": None,  # True or False once the reconciliation after the close has run
            "runs": (self._earlier or {}).get("runs", 0) + 1,
            "events": self.log.seq,
            "head": self.log.head,
            "strategies": ran,
        }
        self.state.sessions[self.session.isoformat()] = summary
        self.state.closed = True
        self.closed = True
        self.persist()
        self._quietly("snapshot", self.write_snapshot)
        return summary

    def closing(self) -> None:
        """The loop is over and the engine is shutting down: say so in the heartbeat."""
        self.phase = "closing"
        self._safely("heartbeat", self._beat)

    def mark_reconciled(self, ok: bool) -> None:
        """A session only counts as clean if it also reconciled."""
        summary = self.state.sessions.get(self.session.isoformat())
        if summary is None:
            return
        summary["reconciled"] = ok
        if not ok:
            summary["clean"] = False
        # The reconciliation's own events come after the close: the recorded end moves with them.
        summary["events"], summary["head"] = self.log.seq, self.log.head
        save_state(self.dirs.state, self.state)

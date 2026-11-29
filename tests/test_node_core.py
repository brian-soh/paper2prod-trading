"""The node's session logic, run inside a backtest engine: shadow bookkeeping, restarts,
the flatten backstop, commands and auto-pause. No gateway is involved."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from nautilus_trader.model.enums import OrderStatus

from paper2prod.node import autopause, commands
from paper2prod.node.events import EventLogError, read_events, verify
from paper2prod.node.gate import OrderGate
from paper2prod.node.state import load_state

from . import node_harness as h
from .test_backtest import catalog  # noqa: F401 (fixture)

SID = "big-buyer"


def events(s, kind=None):
    out = read_events(s.core.dirs.events(s.core.session))
    return [e for e in out if kind is None or e["kind"] == kind]


def start(tmp_path, catalog, sid=SID, **kw):  # noqa: F811
    risk = kw.pop("risk", None) or h.risk_config({sid: "0.2"})
    return h.start(tmp_path, catalog, [h.runnable(sid, **kw.pop("runnable", {}))], risk, **kw)


def test_the_venue_in_these_tests_would_fill_anything_without_the_gate(
    tmp_path,
    catalog,  # noqa: F811
    monkeypatch,
):
    """The control: with the gate taken out, the same rogue order fills in full. So in the other
    tests it is the gate, not the venue, that stops it."""
    monkeypatch.setattr(OrderGate, "guard_engine", lambda self, *a, **k: None)
    s = h.run(start(tmp_path, catalog, "rogue-direct"))
    assert s.filled("BUY") == 500


def test_a_shadow_session_is_logged_and_saved_apart_from_the_paper_ledger(tmp_path, catalog):  # noqa: F811
    s = h.run(start(tmp_path, catalog))
    summary = s.core.close()
    dirs = s.core.dirs
    assert summary["mode"] == "shadow" and summary["data"] == "real-time" and summary["clean"]
    assert summary["strategies"][SID]["flat"] and summary["strategies"][SID]["fills"] == 2
    # The log's chain verifies against the end the node recorded.
    assert verify(dirs.events(s.core.session), head=summary["head"], count=summary["events"])
    kinds = {e["kind"] for e in events(s)}
    assert {"node", "risk", "order", "fill", "signal"} <= kinds
    assert all(e["mode"] == "shadow" and e["env"] == "paper" for e in events(s))
    assert all(e["payload"]["simulated"] for e in events(s, "fill"))
    # Shadow never touches the paper ledger or the paper drawdown.
    assert dirs.ledger("shadow").exists() and not dirs.ledger("orders").exists()
    assert dirs.drawdown("shadow").exists() and not dirs.drawdown("orders").exists()
    assert json.loads(dirs.heartbeat.read_text())["mode"] == "shadow"
    state = load_state(dirs.state)
    assert state.closed and state.positions == {}
    # Every entry decision carries the settled cash it was judged against (Gate 2 reads this).
    (decision,) = events(s, "risk")
    assert Decimal(decision["payload"]["settled_available"]) == Decimal("10000")
    assert Decimal(decision["payload"]["cost"]) <= Decimal("2000")


def test_a_restart_inside_the_session_comes_back_with_entries_halted(tmp_path, catalog):  # noqa: F811
    first = start(tmp_path, catalog)
    assert not first.core.risk.halted
    # The process dies here: the session was started and never closed. A new one starts.
    second = h.run(start(tmp_path, catalog))
    assert "restarted" in second.core.risk.halted
    assert second.orders() == [] and second.filled() == 0
    assert [e["payload"]["action"] for e in events(second, "risk")] == ["block"]
    assert load_state(second.core.dirs.state).halt["by"] == "node"
    assert [e["payload"]["event"] for e in events(second, "node")][:2] == ["started", "restarted"]


def test_a_halt_and_a_pause_survive_a_restart_and_a_halt_ends_with_its_session(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog)
    now = s.core.now()
    for action, strategy in (("halt_entries", None), ("pause", SID)):
        cmd = commands.new_command(action, user="test", strategy=strategy, now=now)
        commands.send(s.core.dirs, cmd)
    s.core.tick()
    s.core.close()

    same_day = start(tmp_path, catalog)
    assert same_day.core.risk.halted and SID in same_day.core.risk.paused
    same_day.core.close()

    next_day = start(tmp_path, catalog, session=h.SESSION.replace(day=22))
    assert not next_day.core.risk.halted  # the halt was for the 21st only
    assert SID in next_day.core.risk.paused  # the pause stays until it is lifted by hand


def test_the_backstop_sells_what_a_broken_strategy_still_holds(tmp_path, catalog):  # noqa: F811
    cal_open, _close = h.TradingCalendar().open_close(h.SESSION)
    flatten = h.TradingCalendar().flatten_time(h.SESSION)
    after = int((flatten - cal_open).total_seconds() // 60) + 1
    acted = []
    s = start(
        tmp_path,
        catalog,
        "never-sells",
        at=[(after, lambda core: acted.append(core.flatten_backstop()))],
    )
    h.run(s)
    assert acted == [True]
    assert s.filled("BUY") == 3 and s.filled("SELL") == 3 and s.position() == 0
    assert "not flat after flatten time" in s.core.risk.halted
    summary = s.core.close()
    assert not summary["clean"]  # a session that needed the backstop doesn't count
    assert [e["payload"]["why"] for e in events(s, "flatten")] == ["flatten backstop"]
    assert any(e["payload"]["what"] == "not flat after flatten time" for e in events(s, "alert"))


def test_the_backstop_does_nothing_when_everything_is_flat(tmp_path, catalog):  # noqa: F811
    s = h.run(start(tmp_path, catalog))
    assert s.core.flatten_backstop() is False
    assert s.core.clean and not s.core.risk.halted


def test_commands_reach_the_running_node_and_are_acknowledged(tmp_path, catalog):  # noqa: F811
    def send(action, **kw):
        def do(core):
            commands.send(
                core.dirs, commands.new_command(action, user="test", now=core.now(), **kw)
            )

        return do

    def send_raw(core):
        (core.dirs.commands).mkdir(parents=True, exist_ok=True)
        bad = {"id": "bad-1", "action": "set_limit", "user": "test", "value": "1000000"}
        (core.dirs.commands / "bad-1.json").write_text(json.dumps(bad))
        (core.dirs.commands / "bad-2.json").write_text("{not json")

    # The halt lands before the strategy's buy on its second bar.
    s = h.run(
        start(tmp_path, catalog, at=[(0, send("halt_entries", note="testing")), (0, send_raw)])
    )
    assert s.orders() == [] and "testing" in s.core.risk.halted
    acks = {e["payload"]["id"]: e["payload"] for e in events(s, "ack")}
    assert acks["bad-1"]["result"] == "reject" and "unknown action" in acks["bad-1"]["reason"]
    assert acks["bad-2"]["result"] == "reject"
    assert sorted(a["result"] for a in acks.values()) == ["ack", "reject", "reject"]
    assert commands.pending(s.core.dirs) == []


def test_flatten_all_sells_the_position_and_halts(tmp_path, catalog):  # noqa: F811
    def flatten(core):
        cmd = commands.new_command("flatten_all", user="test", note="out", now=core.now())
        commands.send(core.dirs, cmd)

    s = h.run(
        start(tmp_path, catalog, runnable={"params": {"sell_after": 300}}, at=[(10, flatten)])
    )
    assert s.filled("BUY") == s.filled("SELL") > 0 and s.position() == 0
    assert s.core.risk.halted == "out"
    assert [e["payload"]["why"] for e in events(s, "flatten")] == ["flatten-all command"]


def test_no_command_can_raise_what_the_gate_allows(tmp_path, catalog):  # noqa: F811
    """Every accepted action, then the same oversized order: still dropped."""
    s = start(tmp_path, catalog)
    core = s.core
    for i, action in enumerate(commands.ACTIONS):
        cmd = commands.new_command(
            action, user="test", strategy=SID, note="n", confirm=SID, now=core.now()
        )
        core.handle_command(cmd["id"], cmd)
        assert not core.gate.check("engine", f"O-{i}", "SPY", "BUY", 1).passed
        assert not core.gate.check("wire", f"W-{i}", "SPY", "BUY", 1, account=h.ACCOUNT).passed
    assert core.risk.halted and SID in core.risk.paused
    assert core.mode == "shadow"


def test_autopause_blocks_entries_and_only_a_typed_resume_lifts_it(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog, mode="orders", runnable={"band": -0.05})
    core = s.core
    core.curves[SID] = autopause.Curve(base=Decimal(1000), pnl=Decimal(-80), peak=Decimal(20))
    core.tick()
    assert SID in core.risk.paused and SID in core.state.autopaused
    assert [e["payload"]["event"] for e in events(s, "autopause")] == ["paused"]

    def resume(**kw):
        cmd = commands.new_command(
            "resume_autopaused", user="test", strategy=SID, now=core.now(), **kw
        )
        return core.handle_command(cmd["id"], cmd)

    assert not resume(note="looks fine").ok  # no typed ID
    assert not resume(confirm=SID).ok  # no note
    assert not resume(confirm="other", note="x").ok
    assert SID in core.risk.paused
    assert resume(confirm=SID, note="reviewed the fills").ok
    assert SID not in core.risk.paused and SID not in core.state.autopaused
    core.tick()  # measured from here on, so it isn't paused again at once
    assert SID not in core.risk.paused
    # A manual pause is not something a resume can lift.
    pause = commands.new_command("pause", user="test", strategy=SID, now=core.now())
    core.handle_command(pause["id"], pause)
    assert not resume(confirm=SID, note="x").ok and SID in core.risk.paused


def test_a_shadow_drawdown_never_leaves_a_standing_autopause(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog, runnable={"band": -0.05})
    s.core.curves[SID] = autopause.Curve(base=Decimal(1000), pnl=Decimal(-80), peak=Decimal(20))
    s.core.tick()
    assert SID in s.core.risk.paused  # entries stop for this shadow session
    assert s.core.state.autopaused == {}  # but nothing carries over to paper trading


def test_entries_stop_when_the_event_log_cannot_be_written(tmp_path, catalog, monkeypatch):  # noqa: F811
    s = start(tmp_path, catalog)

    def broken(*a, **k):
        raise EventLogError("the event log can't be written (disk full)")

    monkeypatch.setattr(s.core.log, "append", broken)
    h.run(s)
    assert "event log" in s.core.risk.halted
    assert s.orders() == [] or all(o.status == OrderStatus.DENIED for o in s.orders())
    assert s.filled() == 0 and not s.core.clean


def test_the_core_clock_is_the_engines(tmp_path, catalog):  # noqa: F811
    s = h.run(start(tmp_path, catalog))
    stamps = [datetime.fromisoformat(e["ts"]) for e in events(s)]
    assert stamps == sorted(stamps) and stamps[-1].tzinfo == UTC and stamps[-1].year == 2024


# --- found by the independent review: exits must never be blocked, safety states never lost ---


def minutes_to_flatten(extra=0):
    cal = h.TradingCalendar()
    return (
        int((cal.flatten_time(h.SESSION) - cal.open_close(h.SESSION)[0]).total_seconds() // 60)
        + extra
    )


def test_flatten_time_sells_out_even_with_a_take_profit_sell_working(tmp_path, catalog):  # noqa: F811
    s = h.run(start(tmp_path, catalog, "take-profit"))
    assert s.filled("BUY") == 3 and s.filled("SELL") == 3 and s.position() == 0
    assert not events(s, "gate_denied")
    statuses = sorted(o.status.name for o in s.orders())
    assert statuses == ["CANCELED", "FILLED", "FILLED"]
    assert s.core.close()["clean"]


def test_the_backstop_sells_out_with_a_take_profit_sell_working(tmp_path, catalog):  # noqa: F811
    s = start(
        tmp_path,
        catalog,
        "take-profit",
        runnable={"params": {"broken_flatten": True}},
        at=[(minutes_to_flatten(1), lambda core: core.flatten_backstop())],
    )
    h.run(s)
    assert s.filled("SELL") == 3 and s.position() == 0 and not events(s, "gate_denied")


def test_flatten_all_sells_out_with_a_take_profit_sell_working(tmp_path, catalog):  # noqa: F811
    def flatten(core):
        cmd = commands.new_command("flatten_all", user="test", now=core.now())
        commands.send(core.dirs, cmd)

    s = h.run(start(tmp_path, catalog, "take-profit", at=[(10, flatten)]))
    assert s.filled("SELL") == 3 and s.position() == 0 and not events(s, "gate_denied")
    assert s.core.risk.halted


def test_the_backstop_cancels_a_buy_still_working_when_nothing_is_held(tmp_path, catalog):  # noqa: F811
    acted = []
    s = start(
        tmp_path,
        catalog,
        "resting-buy",
        at=[(minutes_to_flatten(1), lambda core: acted.append(core.flatten_backstop()))],
    )
    h.run(s)
    assert acted == [True]
    assert [o.status for o in s.orders()] == [OrderStatus.CANCELED] and s.filled() == 0
    assert not s.core.close()["clean"]


def test_the_backstop_keeps_trying_until_flat(tmp_path, catalog, monkeypatch):  # noqa: F811
    """Its first sell is lost (as an order dropped downstream would be); a later call sells."""
    from paper2prod.strategy import Paper2ProdStrategy

    real, calls = Paper2ProdStrategy._platform_flatten, []

    def flaky(strategy, tag="forced_flatten"):
        calls.append(tag)
        if len(calls) == 1:
            raise RuntimeError("first attempt fails")
        return real(strategy, tag)

    s = start(
        tmp_path,
        catalog,
        "never-sells",
        at=[(minutes_to_flatten(m), lambda core: core.flatten_backstop()) for m in range(1, 5)],
    )
    monkeypatch.setattr(Paper2ProdStrategy, "_platform_flatten", flaky)
    # Simulated minutes stand in for the live loop's seconds.
    monkeypatch.setattr(type(s.core), "BACKSTOP_RETRY_CALLS", 2)
    h.run(s)
    assert len(calls) == 2 and s.position() == 0 and s.filled("SELL") == 3
    assert any("flatten failed" in e["payload"]["what"] for e in events(s, "alert"))


def test_a_command_file_that_cannot_be_read_never_stops_the_tick_or_the_backstop(tmp_path, catalog):  # noqa: F811
    def garbage(core):
        core.dirs.commands.mkdir(parents=True, exist_ok=True)
        (core.dirs.commands / "junk.json").write_bytes(b"\xff\xfe\x00not text")
        (core.dirs.commands / "deep.json").write_text("[" * 100_000)
        (core.dirs.commands / "typed.json").write_text(
            json.dumps({"id": "typed", "action": "pause", "strategy": ["x"], "ts": "x"})
        )

    s = start(
        tmp_path,
        catalog,
        "never-sells",
        at=[(0, garbage), (minutes_to_flatten(1), lambda core: core.flatten_backstop())],
    )
    h.run(s)
    assert s.position() == 0 and s.filled("SELL") == 3  # the backstop still ran
    acks = {e["payload"]["id"]: e["payload"]["result"] for e in events(s, "ack")}
    assert acks == {"junk": "reject", "deep": "reject", "typed": "reject"}
    assert commands.pending(s.core.dirs) == []  # nothing left to fail again every second
    assert json.loads(s.core.dirs.heartbeat.read_text())["seq"] > 0


def test_one_failing_part_of_the_tick_does_not_stop_the_others(tmp_path, catalog, monkeypatch):  # noqa: F811
    s = start(tmp_path, catalog)

    def broken():
        raise OSError("disk full")

    monkeypatch.setattr(s.core, "_beat", broken)
    cmd = commands.new_command("pause", user="test", strategy=SID, now=s.core.now())
    commands.send(s.core.dirs, cmd)
    s.core.tick()
    s.core.tick()
    assert SID in s.core.risk.paused  # the command was still read
    assert "heartbeat" in s.core.risk.halted and not s.core.clean
    alerts = [e for e in events(s, "alert") if "heartbeat" in e["payload"]["what"]]
    assert len(alerts) == 1  # reported once, not once a tick


def test_a_second_run_the_same_day_opens_nothing_and_keeps_the_first_verdict(tmp_path, catalog):  # noqa: F811
    first = h.run(start(tmp_path, catalog, "rogue-direct"))
    assert first.core.close()["clean"] is False  # the gate dropped an order
    again = h.run(start(tmp_path, catalog))
    assert "already ran this session" in again.core.risk.halted
    assert again.orders() == [] and again.filled() == 0
    summary = again.core.close()
    assert summary["clean"] is False and summary["runs"] == 2
    assert [e["payload"]["event"] for e in events(again, "node")].count("restarted") == 1


def test_a_session_is_not_a_clean_shadow_session_until_it_has_reconciled(tmp_path, catalog):  # noqa: F811
    from paper2prod.node.state import clean_shadow_sessions

    s = h.run(start(tmp_path, catalog))
    s.core.close()
    hash_ = s.core.runnables[SID].code_hash
    assert clean_shadow_sessions(load_state(s.core.dirs.state), SID, hash_) == 0
    s.core.mark_reconciled(True)
    assert clean_shadow_sessions(load_state(s.core.dirs.state), SID, hash_) == 1


def test_a_command_left_over_from_another_day_is_refused(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog, mode="orders", runnable={"band": -0.05})
    core = s.core
    yesterday = core.now() - timedelta(days=1)
    stale = commands.new_command("halt_entries", user="test", now=yesterday)
    assert "typed on 2024-05-20" in core.handle_command(stale["id"], stale).reason
    assert not core.risk.halted
    # A resume typed before the auto-pause it would lift is refused too.
    typed = core.now() - timedelta(seconds=30)
    core.curves[SID] = autopause.Curve(base=Decimal(1000), pnl=Decimal(-80), peak=Decimal(20))
    core.tick()
    early = commands.new_command(
        "resume_autopaused", user="test", strategy=SID, confirm=SID, note="x", now=typed
    )
    assert "before this auto-pause" in core.handle_command(early["id"], early).reason
    assert SID in core.risk.paused and SID in core.state.autopaused


def test_commands_change_nothing_but_halts_and_pauses(tmp_path, catalog):  # noqa: F811
    """Function level: after every accepted action, the limits, the mode, the account, the
    ledger and the gate's approvals are exactly what they were."""
    s = start(tmp_path, catalog)
    core = s.core

    def snapshot():
        return (
            core.risk.config.model_dump(),
            core.mode,
            core.gate.mode,
            core.gate.account,
            core.ledger.settled,
            dict(core.gate._approved),
            {sid: c.base for sid, c in core.curves.items()},
        )

    before = snapshot()
    for action in commands.ACTIONS:
        cmd = commands.new_command(
            action, user="test", strategy=SID, note="n", confirm=SID, now=core.now()
        )
        core.handle_command(cmd["id"], cmd)
        assert snapshot() == before
    assert core.risk.halted and SID in core.risk.paused  # and it only ever stopped things


# --- the kill script's marker ---------------------------------------------------------------------


def fire_kill(core, closes=True):
    from paper2prod import kill

    kill.write_marker(core.dirs.root, core.now(), closes=closes)


def test_after_a_closing_kill_the_node_sends_nothing_at_all(tmp_path, catalog):  # noqa: F811
    """The kill script sells the positions itself, and the node doesn't see those fills: a sell
    of its own could sell the same shares twice and leave the account short."""
    s = start(tmp_path, catalog, mode="orders")
    core, gate = s.core, s.core.gate
    gate.approve("O-1", SID, "SPY", 5)
    gate.held = lambda symbol: 5
    assert gate.check("engine", "O-1", "SPY", "BUY", 5).passed
    assert gate.check("engine", "S-0", "SPY", "SELL", 1).passed
    fire_kill(core)
    # Read from the marker on every order: no tick has run, and both are already dropped.
    for level in ("engine", "wire"):
        for ref, side in (("O-1", "BUY"), ("S-1", "SELL")):
            verdict = gate.check(level, ref, "SPY", side, 5, account=h.ACCOUNT)
            assert not verdict.passed and "sends nothing more today" in verdict.reason
    core.tick()
    assert "kill script fired" in core.risk.halted
    assert load_state(core.dirs.state).halt["by"] == "kill script"
    # The flatten backstop stands down too, and says so once.
    assert core.flatten_backstop() is False and core.flatten_backstop() is False
    assert [e["payload"]["why"] for e in events(s, "flatten")] == [
        "left to the kill script, which fired today"
    ]
    assert not core.clean


def test_after_a_cancel_only_kill_buys_stop_and_the_node_still_flattens(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog, mode="orders")
    core, gate = s.core, s.core.gate
    gate.approve("O-1", SID, "SPY", 5)
    gate.held = lambda symbol: 5
    fire_kill(core, closes=False)
    assert "kill script fired" in gate.check("engine", "O-1", "SPY", "BUY", 5).reason
    assert gate.check("engine", "S-1", "SPY", "SELL", 5).passed
    assert core.kill_closing() is None


def test_a_closing_kill_mid_session_leaves_the_position_to_the_kill_script(tmp_path, catalog):  # noqa: F811
    """The strategy holds shares when the kill fires: neither its own exit nor the platform's
    flatten sells them again."""
    s = h.run(start(tmp_path, catalog, at=[(10, fire_kill)]))
    assert s.filled("BUY") > 0 and s.filled("SELL") == 0
    denied = [e["payload"] for e in events(s, "gate_denied")]
    assert denied and all(d["side"] == "SELL" for d in denied)


def test_a_kill_mid_session_stops_the_strategys_entry(tmp_path, catalog):  # noqa: F811
    s = h.run(start(tmp_path, catalog, at=[(0, fire_kill)]))
    assert s.orders() == [] and s.filled() == 0
    assert [e["payload"]["action"] for e in events(s, "risk")] == ["block"]


def test_a_node_started_after_a_kill_the_same_day_comes_up_halted(tmp_path, catalog):  # noqa: F811
    from paper2prod import kill
    from paper2prod.node.state import NodeDirs

    # The kill ran before any node did today (the node was dead): only the marker exists.
    root = NodeDirs.under(tmp_path / "data").root
    opened = h.TradingCalendar().open_close(h.SESSION)[0]
    kill.write_marker(root, opened - timedelta(minutes=30))
    node = h.run(start(tmp_path, catalog))
    assert node.core.risk.halted == "the kill script fired today"
    assert node.orders() == [] and load_state(node.core.dirs.state).halt["by"] == "kill script"
    # A kill on an earlier day doesn't halt the next session.
    later = start(tmp_path, catalog, session=h.SESSION.replace(day=22))
    assert later.core.killed() is None


def test_the_node_tells_the_kill_script_which_symbols_are_its_own(tmp_path, catalog):  # noqa: F811
    from paper2prod import kill

    s = start(tmp_path, catalog)
    assert kill.read_symbols(s.core.dirs.root) == {"SPY": []}


# --- the snapshot, and the command rules the monitor relies on ------------------------------------


def test_the_snapshot_is_a_read_out_with_no_account_in_it(tmp_path, catalog):  # noqa: F811
    seen = []
    h.run(
        start(
            tmp_path, catalog, at=[(10, lambda core: seen.append(core.dirs.snapshot.read_text()))]
        )
    )
    snap = json.loads(seen[0])
    assert snap["mode"] == "shadow" and snap["strategies"][SID]["state"] == "running"
    assert snap["positions"][0]["shares"] == snap["strategies"][SID]["position"] > 0
    assert Decimal(snap["cash"]["settled"]) < Decimal("10000")  # money is a decimal string
    assert h.ACCOUNT not in seen[0] and "account" not in snap


def test_a_failing_snapshot_changes_nothing_about_trading(tmp_path, catalog, monkeypatch):  # noqa: F811
    s = start(tmp_path, catalog)

    def broken():
        raise KeyError("boom")

    monkeypatch.setattr(s.core, "snapshot", broken)
    h.run(s)
    assert s.filled("BUY") > 0 and not s.core.risk.halted and s.core.clean
    warnings = [e for e in events(s, "alert") if "snapshot" in e["payload"]["what"]]
    assert len(warnings) == 1 and warnings[0]["payload"]["level"] == "warning"  # said once


def test_the_node_reads_a_bounded_number_of_commands_per_tick(tmp_path, catalog):  # noqa: F811
    s = start(tmp_path, catalog)
    for i in range(commands.PER_TICK + 15):
        cmd = commands.new_command(
            "halt_entries", user="test", now=s.core.now() + timedelta(microseconds=i)
        )
        commands.send(s.core.dirs, cmd)
    s.core.tick()
    assert len(commands.pending(s.core.dirs)) == 15
    s.core.tick()
    assert commands.pending(s.core.dirs) == []


def test_a_late_flatten_cancel_or_resume_is_refused_but_a_late_halt_is_honoured(tmp_path, catalog):  # noqa: F811
    """A node that was down or stuck must not come back and act on orders from minutes ago."""
    s = start(tmp_path, catalog, mode="orders", runnable={"band": -0.05})
    core = s.core
    core.curves[SID] = autopause.Curve(base=Decimal(1000), pnl=Decimal(-80), peak=Decimal(20))
    core.tick()
    late = core.now() - timedelta(seconds=commands.PROMPT_SECONDS + 5)
    for action in commands.PROMPT_ONLY:
        cmd = commands.new_command(
            action, user="test", strategy=SID, confirm=SID, note="n", now=late
        )
        out = core.handle_command(cmd["id"], cmd)
        assert not out.ok and "was not carried out" in out.reason, action
    assert not core.risk.halted and SID in core.state.autopaused
    halt = commands.new_command("halt_entries", user="test", now=late)
    assert core.handle_command(halt["id"], halt).ok and core.risk.halted


def test_answered_commands_from_earlier_days_are_cleared_at_a_start(tmp_path, catalog):  # noqa: F811
    from paper2prod.node.state import NodeDirs

    dirs = NodeDirs.under(tmp_path / "data")
    old = datetime(2024, 5, 20, 15, tzinfo=UTC)
    answered = commands.new_command("halt_entries", user="test", now=old)
    waiting = commands.new_command("pause", user="test", strategy=SID, now=old)
    for cmd in (answered, waiting):
        commands.send(dirs, cmd)
    commands.write_ack(dirs, answered["id"], commands.Outcome(True, "ok"), old)
    commands.write_ack(dirs, "20240520-150000-000000-orphan", commands.Outcome(True, "ok"), old)
    s = start(tmp_path, catalog)
    left = sorted(p.stem for p in dirs.commands.glob("*.json"))
    assert left == [waiting["id"]] and list(dirs.acks.glob("*.json")) == []
    s.core.tick()  # the one never answered is refused as stale, not carried out
    assert SID not in s.core.risk.paused
    assert "typed on 2024-05-20" in commands.read_ack(dirs, waiting["id"])["reason"]

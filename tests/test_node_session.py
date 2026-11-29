"""``run_session`` end to end with a fake gateway and a fake engine: what starts, in which mode,
and what refuses. Also the node's NautilusTrader configuration (shadow has no IBKR execution).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from paper2prod import gateway as gw
from paper2prod.calendar import TradingCalendar
from paper2prod.cli import app as cli_app
from paper2prod.config import ConfigError, Settings
from paper2prod.node import reconcile
from paper2prod.node.build import has_ibkr_execution, node_config
from paper2prod.node.events import read_events
from paper2prod.node.session import NodeError, node_dirs, run_session
from paper2prod.node.state import load_state
from paper2prod.promotion import promote, revoke

from .test_backtest import settings as base_settings
from .test_promotion import (  # noqa: F401 (fixtures)
    RISK,
    SID,
    all_acks,
    catalog,
    kw,
    proj,
    template,
    vid,
)

ACCOUNT = "DU1234567"
CAL = TradingCalendar()
DAY1 = datetime(2024, 5, 21, tzinfo=UTC).date()
# Test values only: every one of these is the user's to choose in their own config.
NODE = {"shadow_sessions_required": 2, "max_clock_drift_seconds": "2", "flatten_grace_seconds": 60}
RISK_YAML = f"""
account: {{sizing_capital: "1000"}}
limits:
  max_daily_loss: "50"
  max_open_positions: 2
  max_position_share: "1"
  max_orders_per_minute: 10
  price_band_pct: "0.02"
  max_quote_age_seconds: 120
strategies: {{{SID}: {{cash_share: "0.5"}}}}
"""
COSTS_YAML = 'schedule: fixed\nfixed: {per_share: "0.005", min_per_order: "1.00"}\n'


def node_settings(project, *, orders=False, account=ACCOUNT, node=None) -> Settings:
    data = base_settings(project).model_dump()
    data["ibkr"] = {"paper": {"account_id": account}}
    data["node"] = {"paper": {"orders": orders}, **(NODE if node is None else node)}
    return Settings.model_validate(data)


def before_open(day) -> datetime:
    return CAL.open_close(day)[0] - timedelta(minutes=30)


class FakeGateway:
    """An IBKR session that reports what the test tells it to. It has no way to place an order."""

    def __init__(self, **over):
        self.accounts_list = [ACCOUNT]
        self.data = "real-time"
        self.held: list[tuple] = []
        self.execs: list[dict] = []
        self.working: list[dict] = []
        self.global_cancels = 0
        self.fail_on_open: set[int] = set()
        self.opened: list[int] = []
        self.clock = None
        self.__dict__.update(over)

    def open(self, client_id: int):
        if client_id in self.fail_on_open:
            raise gw.GatewayError("nothing answers on 127.0.0.1:4002")
        self.opened.append(client_id)
        return self

    def accounts(self):
        return list(self.accounts_list)

    def contract(self, symbol):
        return {"symbol": symbol, "primary_exchange": "ARCA", "con_id": 756733}

    def market_data(self, symbol):
        return self.data, 500.0

    def positions(self):
        return list(self.held)

    def server_time(self):
        return self.clock()

    def account_summary(self):
        return [(ACCOUNT, "TotalCashValue", "1000000.00", "CAD")]

    def executions(self):
        return list(self.execs)

    # What the kill script's self-test reads. The fake records a global cancel; it has no
    # method that could place an order.
    def open_orders(self):
        return list(self.working)

    def positions_detail(self):
        return [
            {"account": a, "symbol": s, "sec_type": "STK", "currency": "USD", "shares": n}
            for a, s, n, _avg in self.held
        ]

    def global_cancel(self):
        self.global_cancels += 1

    def close(self):
        pass


@pytest.fixture
def env(proj, monkeypatch):  # noqa: F811
    """A project with hold-session promoted to paper trading and a complete config folder."""
    cfg = proj / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "risk.yaml").write_text(RISK_YAML)
    (cfg / "costs.yaml").write_text(COSTS_YAML)
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("P2P_ENV", raising=False)
    promote(
        SID, base_settings(proj), note="ok", typed_id=SID, acknowledged=all_acks(proj), **kw(proj)
    )
    return proj


def session(project, gateway, *, day=DAY1, settings=None, node=None, **over):
    """Run one session with the fake gateway. ``node`` stands in for the NautilusTrader node."""
    started = []

    def run_node(core, **_kw):
        started.append(core)
        if node is not None:
            node(core)

    now = lambda: before_open(day)  # noqa: E731
    gateway.clock = now
    out = run_session(
        settings or node_settings(project),
        project,
        open_session=gateway.open,
        run_node=run_node,
        now=now,
        **over,
    )
    return out, started


def log(project, day=DAY1):
    return read_events(node_dirs(node_settings(project), project).events(day))


# --- what starts, and in which mode ------------------------------------------------------------


def test_a_promoted_strategy_runs_in_shadow_by_default(env):
    out, started = session(env, FakeGateway())
    assert out.ok and out.mode == "shadow" and len(started) == 1
    core = started[0]
    assert core.mode == "shadow" and core.gate.mode == "shadow" and list(core.strategies) == [SID]
    assert out.shadow_because == ["node.paper.orders is false"]
    assert out.recon.ok and out.summary["clean"]
    state = load_state(core.dirs.state)
    assert state.sessions[DAY1.isoformat()]["mode"] == "shadow"
    kinds = [e["kind"] for e in log(env)]
    assert kinds.count("check") == 8 and "reconcile" in kinds


def test_the_session_records_the_contract_it_trades_for_the_kill_script(env):
    from paper2prod import kill

    out, started = session(env, FakeGateway())
    assert out.ok
    assert kill.read_symbols(started[0].dirs.root) == {"SPY": [756733]}


def test_orders_need_the_config_switch_and_finished_shadow_sessions(env):
    gateway = FakeGateway()
    on = node_settings(env, orders=True)
    days = CAL.sessions(DAY1, DAY1 + timedelta(days=10))[:3]
    modes, why = [], []
    for day in days:
        out, _started = session(env, gateway, day=day, settings=on)
        assert out.ok, out.problem
        modes.append(out.mode)
        why.append(out.shadow_because)
    # Two clean shadow sessions were required: the third session may send paper orders.
    assert modes == ["shadow", "shadow", "orders"]
    assert "0 of 2 clean shadow sessions" in why[0][0] and "1 of 2" in why[1][0] and why[2] == []
    logged = [e["payload"] for e in log(env, days[0]) if e["kind"] == "node"]
    assert {"event": "shadow session", "why": why[0]} in logged


def test_shadow_sessions_on_delayed_data_never_count_toward_orders(env):
    gateway = FakeGateway(data="delayed")
    off = node_settings(env)
    days = CAL.sessions(DAY1, DAY1 + timedelta(days=10))[:3]
    for day in days[:2]:
        out, started = session(env, gateway, day=day, settings=off)
        assert out.ok and out.mode == "shadow" and started[0].data == "delayed"
    # With orders switched on, the two delayed sessions count for nothing...
    gateway.data = "real-time"
    out, _ = session(env, gateway, day=days[2], settings=node_settings(env, orders=True))
    assert out.mode == "shadow" and "0 of 2" in out.shadow_because[0]


def test_paper_orders_on_delayed_data_fail_the_checks_and_start_nothing(env):
    gateway = FakeGateway()
    on = node_settings(env, orders=True, node={**NODE, "shadow_sessions_required": 1})
    day1, day2 = CAL.sessions(DAY1, DAY1 + timedelta(days=10))[:2]
    assert session(env, gateway, day=day1, settings=on)[0].ok
    gateway.data = "delayed"
    out, started = session(env, gateway, day=day2, settings=on)
    assert not out.started and started == []
    assert "paper orders need real-time data" in out.problem


def test_a_session_the_gate_had_to_step_into_is_not_a_clean_shadow_session(env):
    def misbehave(core):
        core.gate.check("engine", "O-x", "SPY", "BUY", 500)  # an unapproved order reached it

    on = node_settings(env, orders=True, node={**NODE, "shadow_sessions_required": 1})
    day1, day2 = CAL.sessions(DAY1, DAY1 + timedelta(days=10))[:2]
    out, _ = session(env, FakeGateway(), day=day1, settings=on, node=misbehave)
    assert not out.summary["clean"]
    out, _ = session(env, FakeGateway(), day=day2, settings=on)
    assert out.mode == "shadow"


# --- what refuses to start ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        {"data": "none"},
        {"accounts_list": ["U7654321"]},
        {"accounts_list": ["DU7654321"]},
        {"held": [(ACCOUNT, "SPY", Decimal(3), 500.0)]},
        {"fail_on_open": {9}},
    ],
)
def test_one_failed_check_starts_nothing(env, broken):
    out, started = session(env, FakeGateway(**broken))
    assert not out.started and started == []
    assert "pre-open checks failed" in out.problem
    assert log(env)[-1]["kind"] == "alert" and log(env)[-1]["payload"]["level"] == "critical"


def test_a_clock_that_has_drifted_starts_nothing(env):
    class Drifted(FakeGateway):
        def server_time(self):
            return self.clock() + timedelta(seconds=10)  # the limit in NODE is 2 seconds

    out, started = session(env, Drifted())
    assert not out.started and started == []
    assert "Clock in sync" in out.problem


def test_only_promoted_unchanged_strategies_start(env):
    # Revoked: nothing can run, and the engine is never built.
    revoke(SID, base_settings(env), note="stop", base_dir=env)
    out, started = session(env, FakeGateway())
    assert not out.started and started == [] and out.problem == "no promoted strategy can run"


def test_a_strategy_edited_after_promotion_is_refused(env):
    path = env / "strategies" / SID / "strategy.py"
    path.write_text(path.read_text() + "\n# a change after the validation\n")
    out, started = session(env, FakeGateway())
    assert started == [] and not out.started
    (refusal,) = out.refusals
    assert refusal.strategy == SID and any("code changed" in r for r in refusal.reasons)
    assert [e["strategy"] for e in log(env) if e["kind"] == "refused"] == [SID]


def test_platform_code_changed_after_promotion_is_refused(env):
    (env / "src" / "platform.py").write_text("# changed\n")
    out, started = session(env, FakeGateway())
    assert started == [] and any("uncommitted" in r for r in out.refusals[0].reasons)


@pytest.mark.parametrize(
    "change, expect",
    [
        ({"node": {}}, "node.shadow_sessions_required"),
        ({"node": {**NODE, "max_clock_drift_seconds": None}}, "node.max_clock_drift_seconds"),
        ({"node": {**NODE, "flatten_grace_seconds": None}}, "node.flatten_grace_seconds"),
        ({"account": None}, "ibkr.paper.account_id"),
    ],
)
def test_unset_values_refuse_before_anything_connects(env, change, expect):
    gateway = FakeGateway()
    with pytest.raises(NodeError, match=expect):
        session(env, gateway, settings=node_settings(env, **change))
    assert gateway.opened == []


def test_a_grace_period_that_would_run_past_the_close_is_refused(env):
    data = node_settings(env).model_dump() | {"flatten_minutes_before_close": 1}
    with pytest.raises(NodeError, match="shorter than"):
        session(env, FakeGateway(), settings=Settings.model_validate(data))


def test_blank_risk_config_refuses_before_anything_connects(env):
    (env / "config" / "risk.yaml").write_text("account: {sizing_capital: null}\n")
    gateway = FakeGateway()
    with pytest.raises(NodeError, match="sizing_capital"):
        session(env, gateway)
    (env / "config" / "risk.yaml").unlink()
    with pytest.raises(NodeError, match=r"risk\.yaml doesn't exist"):
        session(env, gateway)
    assert gateway.opened == []


# --- never live -----------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["live", "LIVE", "prod"])
def test_p2p_env_other_than_paper_refuses(env, monkeypatch, value):
    monkeypatch.setenv("P2P_ENV", value)
    gateway = FakeGateway()
    with pytest.raises(NodeError, match="only 'paper' is supported"):
        session(env, gateway)
    assert gateway.opened == []


@pytest.mark.parametrize(
    "bad",
    [
        {"ibkr": {"paper": {"port": 4001}}},
        {"ibkr": {"paper": {"port": 7496}}},
        {"ibkr": {"paper": {"host": "10.0.0.5"}}},
        {"ibkr": {"paper": {"account_id": "U1234567"}}},
        {"ibkr": {"live": {"port": 4001}}},
        {"node": {"live": {"orders": True}}},
        {"node": {"paper": {"orders": True, "account": "U1"}}},
        {"live": {"enabled": True}},
        {"account_type": "margin"},
    ],
)
def test_settings_cannot_describe_a_live_node(env, bad):
    data = base_settings(env).model_dump() | bad
    with pytest.raises(ValueError):
        Settings.model_validate(data)


def test_orders_are_off_unless_config_turns_them_on(env):
    plain = Settings.model_validate(base_settings(env).model_dump())
    assert plain.node.paper.orders is False
    assert plain.node.missing() == [
        "node.shadow_sessions_required",
        "node.max_clock_drift_seconds",
        "node.flatten_grace_seconds",
    ]


# --- the NautilusTrader configuration -------------------------------------------------------------


def config(env, mode, data="real-time", account=ACCOUNT, settings=None):
    return node_config(
        settings or node_settings(env),
        RISK_FULL(),
        mode=mode,
        data=data,
        account=account,
        venues={"SPY": "XNAS"},
        contracts={"SPY": {"primary_exchange": "ARCA"}},
        dirs=node_dirs(node_settings(env), env),
    )


def RISK_FULL():
    import yaml

    from paper2prod.config import RiskConfig

    return RiskConfig.model_validate(yaml.safe_load(RISK_YAML))


def test_a_shadow_node_has_no_way_to_send_an_order_to_ibkr(env):
    cfg = config(env, "shadow")
    assert not has_ibkr_execution(cfg)
    assert [type(c).__name__ for c in cfg.exec_clients.values()] == ["SandboxExecutionClientConfig"]
    (sandbox,) = cfg.exec_clients.values()
    assert sandbox.account_type == "CASH" and sandbox.starting_balances == ["1000 USD"]
    assert cfg.exec_engine.reconciliation is False
    # Delayed data is allowed in shadow, and asked for as delayed (IBKR's type 3; 1 is real-time).
    assert int(cfg.data_clients["IB"].market_data_type) == 1
    assert int(config(env, "shadow", data="delayed").data_clients["IB"].market_data_type) == 3


def test_an_orders_node_trades_only_the_configured_paper_account(env):
    cfg = config(env, "orders")
    assert has_ibkr_execution(cfg)
    (client,) = cfg.exec_clients.values()
    data = cfg.data_clients["IB"]
    assert client.account_id == ACCOUNT
    assert (client.ibg_host, client.ibg_port, client.ibg_client_id) == ("127.0.0.1", 4002, 1)
    assert (data.ibg_port, data.ibg_client_id) == (4002, 1)
    assert data.instrument_provider.symbol_to_mic_venue == {"SPY": "XNAS"}
    # NautilusTrader's own caps are left at their defaults: the limits from risk.yaml would
    # apply to sells too, and so could deny a flatten.
    assert cfg.risk_engine.max_notional_per_order == {} and not cfg.risk_engine.bypass


def test_the_node_config_refuses_orders_on_delayed_data_and_other_accounts(env, monkeypatch):
    with pytest.raises(gw.GatewayError, match="real-time"):
        config(env, "orders", data="delayed")
    with pytest.raises(gw.GatewayError, match="reports DU7654321"):
        config(env, "orders", account="DU7654321")
    with pytest.raises(gw.GatewayError, match="unknown node mode"):
        config(env, "live")
    monkeypatch.setenv("P2P_ENV", "live")
    with pytest.raises(gw.GatewayError, match="only 'paper'"):
        config(env, "shadow")


# --- reconciliation blocks the next session -------------------------------------------------------


def test_a_mismatch_blocks_the_next_session_until_it_is_cleared_with_a_note(env):
    gateway = FakeGateway()

    def appear(core):  # a position shows up at IBKR that the shadow node never ordered
        gateway.held = [(ACCOUNT, "QQQ", Decimal(5), 400.0)]

    out, _ = session(env, gateway, node=appear)
    assert out.started and not out.recon.ok and not out.ok
    assert (
        load_state(node_dirs(node_settings(env), env).state).sessions[DAY1.isoformat()]["clean"]
        is False
    )

    day2 = CAL.session_after(DAY1)
    out, started = session(env, gateway, day=day2)
    assert started == [] and "didn't reconcile" in out.problem

    dirs = node_dirs(node_settings(env), env)
    with pytest.raises(ValueError):
        reconcile.clear(dirs, "  ", before_open(day2))
    reconcile.clear(dirs, "closed the QQQ position by hand in IBKR", before_open(day2))
    gateway.held = []
    out, started = session(env, gateway, day=day2)
    assert out.ok and len(started) == 1


def test_a_reconciliation_that_cannot_run_blocks_like_a_mismatch(env):
    gateway = FakeGateway()

    def drop(core):
        gateway.fail_on_open = {9}

    out, _ = session(env, gateway, node=drop)
    assert not out.recon.ran and not out.ok
    gateway.fail_on_open = set()
    out, started = session(env, gateway, day=CAL.session_after(DAY1))
    assert started == [] and "didn't reconcile" in out.problem


def test_the_node_crashing_is_recorded_and_the_books_are_still_closed(env):
    def crash(core):
        raise RuntimeError("boom")

    out, _ = session(env, FakeGateway(), node=crash)
    assert out.started and not out.ok and "boom" in out.problem
    assert out.summary is not None and out.summary["clean"] is False
    assert load_state(node_dirs(node_settings(env), env).state).closed


# --- CLI ------------------------------------------------------------------------------------------


def test_cli_halt_and_pause_are_recorded_and_unpause_needs_the_id_and_a_note(env, monkeypatch):
    monkeypatch.chdir(env)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: node_settings(env))
    runner = CliRunner()
    assert runner.invoke(cli_app, ["node", "pause", SID, "--note", "looking"]).exit_code == 0
    assert runner.invoke(cli_app, ["node", "halt"]).exit_code == 0
    state = load_state(node_dirs(node_settings(env), env).state)
    assert SID in state.paused and state.halt is not None
    # Cancel and flatten need a running node; a resume needs an auto-pause.
    for args in (["cancel-all"], ["flatten-all"], ["resume", SID, "--confirm", SID, "--note", "x"]):
        res = runner.invoke(cli_app, ["node", *args])
        assert res.exit_code == 1, res.output
    for args in ([], ["--confirm", SID], ["--note", "x"], ["--confirm", "nope", "--note", "x"]):
        assert runner.invoke(cli_app, ["node", "unpause", SID, *args]).exit_code == 1
    ok = runner.invoke(cli_app, ["node", "unpause", SID, "--confirm", SID, "--note", "done"])
    assert ok.exit_code == 0, ok.output
    assert SID not in load_state(node_dirs(node_settings(env), env).state).paused
    status = runner.invoke(cli_app, ["node", "status"])
    assert status.exit_code == 0 and "PAPER" in status.output and "not running" in status.output


def test_cli_has_no_command_that_turns_orders_on_or_changes_a_limit():
    import typer.main

    group = typer.main.get_command(cli_app).commands["node"]
    assert sorted(group.commands) == [
        "cancel-all",
        "check",
        "events",
        "flatten-all",
        "halt",
        "pause",
        "reconcile",
        "resume",
        "run",
        "status",
        "unpause",
    ]
    run = group.commands["run"]
    assert [p.name for p in run.params] == []  # no flag can switch mode, account or port


def test_config_error_surfaces_as_a_node_error(env):
    (env / "config" / "risk.yaml").write_text("account: [not, a, mapping]\n")
    with pytest.raises((NodeError, ConfigError)):
        session(env, FakeGateway())

"""The pre-open checks, against a fake IBKR session: what blocks trading and what doesn't."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from paper2prod.calendar import TradingCalendar
from paper2prod.config import Settings
from paper2prod.gateway import GatewayError
from paper2prod.node import checks, reconcile
from paper2prod.node.checks import CheckResult, data_kind, mask, run_checks
from paper2prod.node.state import NodeDirs, NodeState, read_json

ACCOUNT = "DU1234567"
OTHER_ACCOUNT = "DU7654321"
CALENDAR = TradingCalendar()
TODAY = date(2024, 5, 21)  # a regular session
SATURDAY = date(2024, 5, 25)
OPEN, CLOSE = CALENDAR.open_close(TODAY)  # from the exchange calendar, never typed in
NOW = OPEN - timedelta(minutes=30)
# Test value only: sizing capital is the user's to set in config/risk.yaml.
CAPITAL = Decimal("10000")

NAMES = [
    "IB Gateway up and logged in",
    "Session found in exchange calendar",
    "Market data",
    "Positions match IBKR",
    "Settled cash loaded",
    "Clock in sync",
    "Kill-script self-test",
    "No uncleared reconciliation mismatch",
]
GATEWAY, SESSION, DATA, POSITIONS, CASH, CLOCK, KILL, RECON = NAMES


def settings(account_id=ACCOUNT, **node) -> Settings:
    # Test values only: the node's three settings are the user's to choose.
    node = {
        "max_clock_drift_seconds": "2",
        "shadow_sessions_required": 1,
        "flatten_grace_seconds": 60,
    } | node
    return Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "ibkr": {"paper": {"account_id": account_id} if account_id else {}},
            "node": {k: v for k, v in node.items() if v is not None},
        }
    )


class FakeNodeSession:
    """A read-only stand-in for ``gateway.NodeSession``. Any step named in ``fail`` raises."""

    def __init__(
        self,
        accounts=(ACCOUNT,),
        kinds="real-time",
        positions=(),
        drift=timedelta(0),
        fail=(),
        now=lambda: NOW,
    ):
        self._accounts = list(accounts)
        self._kinds = kinds  # one kind for every symbol, or {symbol: kind}
        self._positions = list(positions)
        self._drift = drift
        self._fail = set(fail)
        self._now = now
        self.calls: list[str] = []

    def _step(self, name):
        self.calls.append(name)
        if name in self._fail:
            raise GatewayError(f"{name} failed")

    def accounts(self):
        self._step("accounts")
        return self._accounts

    def contract(self, symbol):
        self._step("contract")
        return {"symbol": symbol, "con_id": 756733, "exchange": "SMART", "currency": "USD"}

    def market_data(self, symbol):
        self._step("market_data")
        kind = self._kinds[symbol] if isinstance(self._kinds, dict) else self._kinds
        return (kind, 500.0 if kind != "none" else None)

    def positions(self):
        self._step("positions")
        return self._positions

    def server_time(self):
        self._step("server_time")
        return self._now() + self._drift

    def __getattr__(self, name):
        # The checks read only: anything else (placing, cancelling) is a test failure.
        raise AssertionError(f"the pre-open checks called {name}()")


@pytest.fixture
def dirs(tmp_path) -> NodeDirs:
    return NodeDirs.under(tmp_path / "data")


def check(dirs, session=None, **kw) -> CheckResult:
    args = {
        "settings": settings(),
        "calendar": CALENDAR,
        "dirs": dirs,
        "state": NodeState(),
        "today": TODAY,
        "symbols": ["SPY"],
        "sizing_capital": CAPITAL,
        "want_orders": False,
        "kill_test": (True, "connected on its own client ID; global cancel on an empty book"),
        "now": lambda: NOW,
    } | kw
    return run_checks(session if session is not None else FakeNodeSession(), **args)


def by_name(result: CheckResult) -> dict[str, checks.Check]:
    assert [c.name for c in result.checks] == NAMES  # all eight, in order, every time
    return {c.name: c for c in result.checks}


def failed_names(result: CheckResult) -> list[str]:
    by_name(result)
    return [c.name for c in result.failed()]


def mismatch(session: date = date(2024, 5, 20)) -> reconcile.Recon:
    return reconcile.compare(
        session=session,
        mode="shadow",
        at=NOW,
        account=ACCOUNT,
        expected_positions={},
        ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0)],
    )


# --- everything passes --------------------------------------------------------------------------


@pytest.mark.parametrize("want_orders", [False, True])
def test_all_pass_on_real_time_data(dirs, want_orders):
    result = check(dirs, want_orders=want_orders)
    assert result.ok, result.failed()
    assert result.failed() == []
    found = by_name(result)
    assert all(c.ok for c in found.values())
    assert result.session == "2024-05-21" and result.account == ACCOUNT
    assert result.data == "real-time" and result.ib_positions == {}
    assert result.contracts == {
        "SPY": {"symbol": "SPY", "con_id": 756733, "exchange": "SMART", "currency": "USD"}
    }
    assert all(c.at == NOW.isoformat() for c in result.checks)
    assert found[POSITIONS].detail == "flat"
    assert "10000.00" in found[CASH].detail and "seeded from sizing capital" in found[CASH].detail
    assert found[DATA].detail == "SPY real-time"


def test_the_account_is_shown_masked(dirs):
    detail = by_name(check(dirs))[GATEWAY].detail
    assert "DU•••4567" in detail and ACCOUNT not in detail and "4002" in detail


def test_the_session_times_come_from_the_calendar_in_display_time(dirs):
    detail = by_name(check(dirs))[SESSION].detail
    shown = [CALENDAR.to_display(t).strftime("%H:%M") for t in (OPEN, CLOSE)]
    assert f"open {shown[0]}" in detail and f"close {shown[1]}" in detail
    assert "early close" not in detail and "already over" not in detail


def test_the_checks_only_read(dirs):
    session = FakeNodeSession()
    check(dirs, session, want_orders=True)
    assert set(session.calls) == {"accounts", "contract", "market_data", "positions", "server_time"}


def test_mask():
    assert mask("DU1234567") == "DU•••4567"
    assert mask("DU1234821") == "DU•••4821"
    assert mask("DU1234") == "DU•••"  # too short to show a tail without showing it all
    assert "1234567" not in mask("DU1234567")


def test_data_kind():
    assert data_kind("real-time") == "real-time"
    assert data_kind("delayed") == "delayed"
    assert data_kind("delayed-frozen") == "delayed"
    assert data_kind("frozen") == "none"
    assert data_kind("none") == "none"
    assert data_kind("") == "none"


# --- market data --------------------------------------------------------------------------------


def test_delayed_data_passes_for_shadow_only(dirs):
    result = check(dirs, FakeNodeSession(kinds="delayed"), want_orders=False)
    assert result.ok and result.data == "delayed"
    detail = by_name(result)[DATA].detail
    assert "shadow mode only" in detail and "won't count for Gate 2" in detail


def test_delayed_data_fails_when_orders_are_wanted(dirs):
    result = check(dirs, FakeNodeSession(kinds="delayed"), want_orders=True)
    assert not result.ok and failed_names(result) == [DATA]
    assert result.data == "delayed"
    assert "paper orders need real-time data" in by_name(result)[DATA].detail


@pytest.mark.parametrize("want_orders", [False, True])
@pytest.mark.parametrize("kind", ["none", "frozen", ""])
def test_no_data_fails(dirs, want_orders, kind):
    result = check(dirs, FakeNodeSession(kinds=kind), want_orders=want_orders)
    assert not result.ok and failed_names(result) == [DATA]
    assert result.data == "none" and "no market data" in by_name(result)[DATA].detail


@pytest.mark.parametrize("want_orders", [False, True])
def test_no_symbols_means_no_data(dirs, want_orders):
    result = check(dirs, symbols=[], want_orders=want_orders)
    assert failed_names(result) == [DATA] and result.data == "none"


def test_the_worst_symbol_decides(dirs):
    mixed = FakeNodeSession(kinds={"SPY": "real-time", "QQQ": "delayed"})
    result = check(dirs, mixed, symbols=["SPY", "QQQ"], want_orders=True)
    assert failed_names(result) == [DATA] and result.data == "delayed"
    assert set(result.contracts) == {"SPY", "QQQ"}
    mixed = FakeNodeSession(kinds={"SPY": "real-time", "QQQ": "delayed"})
    assert check(dirs, mixed, symbols=["SPY", "QQQ"], want_orders=False).ok
    none = FakeNodeSession(kinds={"SPY": "delayed", "QQQ": "none"})
    result = check(dirs, none, symbols=["SPY", "QQQ"], want_orders=False)
    assert failed_names(result) == [DATA] and result.data == "none"
    both = FakeNodeSession(kinds={"SPY": "real-time", "QQQ": "real-time"})
    result = check(dirs, both, symbols=["SPY", "QQQ"], want_orders=True)
    assert result.ok and result.data == "real-time"


# --- the account --------------------------------------------------------------------------------


def test_a_missing_account_id_fails(dirs):
    result = check(dirs, settings=settings(account_id=None))
    assert not result.ok and result.account is None
    assert failed_names(result) == [GATEWAY, POSITIONS]
    found = by_name(result)
    assert "set ibkr.paper.account_id" in found[GATEWAY].detail
    assert found[POSITIONS].detail == "not checked: no paper account"


@pytest.mark.parametrize(
    "reported", [["U1234567"], ["DU1234567", "U1234567"], ["DF1234567"], ["du1234567"], []]
)
def test_a_login_that_reports_a_non_paper_account_fails(dirs, reported):
    result = check(dirs, FakeNodeSession(accounts=reported))
    assert not result.ok and result.account is None
    assert failed_names(result) == [GATEWAY, POSITIONS]
    assert "paper-only login" in by_name(result)[GATEWAY].detail


def test_an_account_that_is_not_among_those_reported_fails(dirs):
    result = check(dirs, FakeNodeSession(accounts=[OTHER_ACCOUNT]))
    assert not result.ok and result.account is None
    assert failed_names(result) == [GATEWAY, POSITIONS]
    assert f"the gateway reports {OTHER_ACCOUNT}" in by_name(result)[GATEWAY].detail


def test_the_configured_account_among_several_paper_accounts_passes(dirs):
    result = check(dirs, FakeNodeSession(accounts=[OTHER_ACCOUNT, ACCOUNT]))
    assert result.ok and result.account == ACCOUNT


# --- the session --------------------------------------------------------------------------------


def test_a_non_session_day_fails(dirs):
    assert not CALENDAR.is_session(SATURDAY)
    result = check(dirs, today=SATURDAY)
    assert not result.ok and failed_names(result) == [SESSION]
    assert by_name(result)[SESSION].detail == "2024-05-25 isn't a trading day"
    assert result.session == "2024-05-25"


def test_a_session_that_is_already_over_fails(dirs):
    after = CLOSE + timedelta(minutes=1)
    session = FakeNodeSession(now=lambda: after)
    result = check(dirs, session, now=lambda: after)
    assert failed_names(result) == [SESSION]
    assert by_name(result)[SESSION].detail.endswith("already over")
    at_close = FakeNodeSession(now=lambda: CLOSE)
    assert failed_names(check(dirs, at_close, now=lambda: CLOSE)) == [SESSION]


def test_during_the_session_passes(dirs):
    midday = OPEN + (CLOSE - OPEN) / 2
    result = check(dirs, FakeNodeSession(now=lambda: midday), now=lambda: midday)
    assert result.ok


def test_an_early_close_is_shown(dirs):
    early = date(2024, 11, 29)
    assert CALENDAR.is_early_close(early)
    before = CALENDAR.open_close(early)[0] - timedelta(minutes=30)
    session = FakeNodeSession(now=lambda: before)
    result = check(dirs, session, today=early, now=lambda: before)
    assert result.ok and "(early close)" in by_name(result)[SESSION].detail


# --- positions ----------------------------------------------------------------------------------


@pytest.mark.parametrize("shares", [10, 1, -5])
def test_a_position_in_a_traded_symbol_fails(dirs, shares):
    session = FakeNodeSession(positions=[(ACCOUNT, "SPY", Decimal(shares), 500.0)])
    # Even when our own records agree it is there.
    result = check(dirs, session, state=NodeState(positions={"SPY": shares}))
    assert not result.ok and failed_names(result) == [POSITIONS]
    assert f"already holds SPY {shares}" in by_name(result)[POSITIONS].detail
    assert result.ib_positions == {"SPY": shares}


def test_positions_differing_from_our_records_fail(dirs):
    held = [(ACCOUNT, "QQQ", Decimal(5), 400.0)]
    # IBKR holds what we have no record of.
    result = check(dirs, FakeNodeSession(positions=held))
    assert failed_names(result) == [POSITIONS]
    assert "our records say nothing" in by_name(result)[POSITIONS].detail
    # We record what IBKR doesn't hold.
    result = check(dirs, state=NodeState(positions={"QQQ": 5}))
    assert failed_names(result) == [POSITIONS]
    assert "IBKR holds nothing" in by_name(result)[POSITIONS].detail
    # Same symbol, different size.
    result = check(dirs, FakeNodeSession(positions=held), state=NodeState(positions={"QQQ": 6}))
    assert failed_names(result) == [POSITIONS]
    # Different symbol.
    result = check(dirs, FakeNodeSession(positions=held), state=NodeState(positions={"IWM": 5}))
    assert failed_names(result) == [POSITIONS]


def test_a_recorded_position_outside_the_traded_symbols_passes(dirs):
    session = FakeNodeSession(positions=[(ACCOUNT, "QQQ", Decimal(5), 400.0)])
    result = check(dirs, session, state=NodeState(positions={"QQQ": 5, "IWM": 0}))
    assert result.ok and result.ib_positions == {"QQQ": 5}
    assert "none in a traded symbol" in by_name(result)[POSITIONS].detail


def test_positions_of_another_account_are_ignored(dirs):
    session = FakeNodeSession(
        accounts=[ACCOUNT, OTHER_ACCOUNT], positions=[(OTHER_ACCOUNT, "SPY", Decimal(10), 500.0)]
    )
    result = check(dirs, session)
    assert result.ok and result.ib_positions == {}


# --- settled cash -------------------------------------------------------------------------------


def test_each_mode_reads_its_own_ledger(dirs):
    dirs.root.mkdir(parents=True)
    dirs.ledger("orders").write_text("{not json")
    assert check(dirs, want_orders=False).ok
    result = check(dirs, want_orders=True)
    assert failed_names(result) == [CASH]
    assert "the saved ledger can't be read" in by_name(result)[CASH].detail


def test_a_negative_settled_balance_fails(dirs):
    dirs.root.mkdir(parents=True)
    dirs.ledger("shadow").write_text('{"settled": "-1.00", "pending": [], "session": "2024-05-20"}')
    result = check(dirs)
    assert failed_names(result) == [CASH]
    assert "settled cash is negative (-1.00)" in by_name(result)[CASH].detail


def test_a_saved_ledger_is_rolled_to_today(dirs):
    dirs.root.mkdir(parents=True)
    dirs.ledger("shadow").write_text(
        '{"settled": "400.00", "pending": [["2024-05-21", "600.00"], ["2024-05-22", "50.00"]],'
        ' "session": "2024-05-20"}'
    )
    detail = by_name(check(dirs))[CASH].detail
    assert "settled 1000.00" in detail and "unsettled 50.00" in detail and "2024-05-20" in detail


# --- the clock ----------------------------------------------------------------------------------


@pytest.mark.parametrize("seconds", [10, -10, 3.5, -3.5, 3600])
def test_clock_drift_over_the_limit_fails(dirs, seconds):
    result = check(dirs, FakeNodeSession(drift=timedelta(seconds=seconds)))
    assert not result.ok and failed_names(result) == [CLOCK]
    detail = by_name(result)[CLOCK].detail
    assert f"drift about {abs(seconds):.1f}s" in detail and "limit 2s" in detail


@pytest.mark.parametrize("seconds", [0, 0.4, -0.4, 2, -2])
def test_clock_drift_within_the_limit_passes(dirs, seconds):
    assert check(dirs, FakeNodeSession(drift=timedelta(seconds=seconds))).ok


def test_the_clock_limit_is_the_users_with_nothing_added(dirs):
    # The limit is 2s. IBKR reports whole seconds, which can only make the gap read larger.
    assert check(dirs, FakeNodeSession(drift=timedelta(seconds=-2.0))).ok
    assert not check(dirs, FakeNodeSession(drift=timedelta(seconds=-2.1))).ok


def test_an_unset_clock_limit_fails(dirs):
    session = FakeNodeSession()
    result = check(dirs, session, settings=settings(max_clock_drift_seconds=None))
    assert not result.ok and failed_names(result) == [CLOCK]
    assert by_name(result)[CLOCK].detail == "node.max_clock_drift_seconds isn't set"


# --- reconciliation -----------------------------------------------------------------------------


def test_an_uncleared_mismatch_fails_until_it_is_cleared(dirs):
    reconcile.save(dirs, mismatch())
    result = check(dirs)
    assert not result.ok and failed_names(result) == [RECON]
    detail = by_name(result)[RECON].detail
    assert "2024-05-20 didn't reconcile" in detail and "p2p node reconcile --clear" in detail

    reconcile.clear(dirs, "A leftover test position; closed in IBKR.", NOW)
    result = check(dirs)
    assert result.ok and by_name(result)[RECON].ok
    assert reconcile.latest(dirs).ok is False  # the mismatch is still on file


def test_an_older_mismatch_blocks_even_after_a_clean_session(dirs):
    reconcile.save(dirs, mismatch(date(2024, 5, 16)))
    clean = reconcile.compare(
        session=date(2024, 5, 20),
        mode="shadow",
        at=NOW,
        account=ACCOUNT,
        expected_positions={},
        ib_positions=[],
    )
    reconcile.save(dirs, clean)
    result = check(dirs)
    assert failed_names(result) == [RECON]
    assert "2024-05-16 didn't reconcile" in by_name(result)[RECON].detail


def test_a_reconciliation_that_could_not_run_blocks(dirs):
    reconcile.save(dirs, reconcile.could_not_run(date(2024, 5, 20), "orders", NOW, "no answer"))
    assert failed_names(check(dirs)) == [RECON]


# --- the kill script ----------------------------------------------------------------------------


def test_the_kill_script_self_test_blocks_the_start_when_it_fails_or_was_not_run(dirs):
    passed = by_name(check(dirs))[KILL]
    assert passed.ok and passed.blocking and "own client ID" in passed.detail
    failed = check(dirs, kill_test=(False, "nothing answers on 127.0.0.1:4002"))
    assert failed_names(failed) == [KILL] and "nothing answers" in by_name(failed)[KILL].detail
    not_run = check(dirs, kill_test=None)
    assert failed_names(not_run) == [KILL] and "wasn't run" in by_name(not_run)[KILL].detail
    assert all(c.blocking for c in check(dirs).checks)  # every check blocks now


def test_a_non_blocking_check_never_makes_the_result_fail():
    result = CheckResult("2024-05-21")
    result.checks.append(checks.Check("Kill-script self-test", False, "failed", blocking=False))
    assert result.ok and result.failed() == []
    result.checks.append(checks.Check("Clock in sync", False, "drift", blocking=True))
    assert not result.ok and [c.name for c in result.failed()] == ["Clock in sync"]


# --- a failing check never hides the later ones -------------------------------------------------


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("accounts", [GATEWAY, POSITIONS]),
        ("contract", [DATA]),
        ("market_data", [DATA]),
        ("positions", [POSITIONS]),
        ("server_time", [CLOCK]),
    ],
)
def test_a_gateway_error_in_one_check_does_not_stop_the_later_ones(dirs, step, expected):
    session = FakeNodeSession(fail=[step])
    result = check(dirs, session)
    assert not result.ok
    assert failed_names(result) == expected  # by_name asserts all eight are reported
    assert by_name(result)[expected[0]].detail == f"{step} failed"
    # The session was still asked for what the later checks need.
    assert session.calls[0] == "accounts"
    assert session.calls[-1] == "server_time"


def test_everything_failing_at_once_is_all_reported(dirs):
    reconcile.save(dirs, mismatch())
    dirs.ledger("orders").write_text("{not json")
    session = FakeNodeSession(fail=["accounts", "market_data", "positions", "server_time"])
    result = check(dirs, session, today=SATURDAY, want_orders=True)
    assert failed_names(result) == [GATEWAY, SESSION, DATA, POSITIONS, CASH, CLOCK, RECON]
    assert by_name(result)[KILL].ok


def test_unreachable_is_a_single_blocking_failure():
    result = checks.unreachable(TODAY, "nothing answers on 127.0.0.1:4002", NOW)
    assert not result.ok and result.session == "2024-05-21"
    (only,) = result.checks
    assert (only.name, only.ok, only.blocking) == (GATEWAY, False, True)
    assert only.detail == "nothing answers on 127.0.0.1:4002" and only.at == NOW.isoformat()


def test_an_unreachable_gateway_is_reported_as_one_failed_check():
    result = checks.unreachable(TODAY, "nothing answers on 127.0.0.1:4002", NOW)
    assert not result.ok and [c.name for c in result.checks] == [NAMES[0]]
    assert "nothing answers" in result.checks[0].detail


# --- the file -----------------------------------------------------------------------------------


def test_save_writes_the_result(dirs):
    result = check(dirs, FakeNodeSession(kinds="delayed"), want_orders=True)
    checks.save(dirs, result)
    path = dirs.checks(TODAY)
    assert path == dirs.root / "checks" / "2024-05-21.json" and path.exists()
    data = read_json(path)
    assert data["session"] == "2024-05-21" and data["data"] == "delayed"
    assert data["account"] == ACCOUNT and data["ib_positions"] == {}
    assert [c["name"] for c in data["checks"]] == NAMES
    saved = {c["name"]: c for c in data["checks"]}
    assert saved[DATA] == {
        "name": DATA,
        "ok": False,
        "detail": "SPY delayed: paper orders need real-time data",
        "blocking": True,
        "at": NOW.isoformat(),
    }
    assert saved[KILL]["blocking"] is True and saved[KILL]["ok"] is True
    # a second run on the same day replaces the file
    checks.save(dirs, check(dirs))
    assert read_json(path)["data"] == "real-time"


def test_now_defaults_to_the_machine_clock(dirs):
    session = FakeNodeSession(now=lambda: datetime.now(UTC))
    result = run_checks(
        session,
        settings=settings(),
        calendar=CALENDAR,
        dirs=dirs,
        state=NodeState(),
        today=SATURDAY,
        symbols=["SPY"],
        sizing_capital=CAPITAL,
        kill_test=(True, "ok"),
        want_orders=False,
    )
    assert failed_names(result) == [SESSION]  # a Saturday; everything else passes

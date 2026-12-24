"""IB Gateway (paper only): settings, the pinned image, the compose file, check and order test."""

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from paper2prod import gateway as gw
from paper2prod.cli import app as cli_app
from paper2prod.config import IbkrSettings, Settings

ROOT = Path(__file__).resolve().parents[1]


def settings(**ibkr) -> Settings:
    return Settings.model_validate(
        {"display_timezone": "America/Vancouver", "base_currency": "CAD", "ibkr": ibkr}
    )


# --- settings ----------------------------------------------------------------------------------


def test_paper_defaults():
    p = settings().ibkr.paper
    assert (p.host, p.port) == ("127.0.0.1", 4002)
    assert (p.client_ids.node, p.client_ids.kill, p.client_ids.check) == (1, 2, 9)


@pytest.mark.parametrize(
    ("paper", "message"),
    [
        ({"port": 4001}, "only the paper port"),
        ({"port": 7496}, "only the paper port"),
        ({"host": "192.168.1.20"}, "only reached on this machine"),
        ({"account_id": "U1234567"}, "starts with DU"),
        ({"restart_time": "11:45 PM"}, "HH:MM"),
        ({"client_ids": {"node": 1, "kill": 1, "check": 9}}, "different client IDs"),
    ],
)
def test_paper_settings_refusals(paper, message):
    with pytest.raises(ValidationError, match=message):
        settings(paper=paper)


def test_trader_workstations_paper_port_is_accepted(monkeypatch):
    assert settings(paper={"port": 7497}).ibkr.paper.port == 7497
    monkeypatch.setattr(gw, "port_open", lambda host, port: False)
    with pytest.raises(gw.GatewayError, match=r"127\.0\.0\.1:7497: sign in to Trader Workstation"):
        gw.ib_session("127.0.0.1", 7497, 9)


def test_live_is_refused():
    with pytest.raises(ValidationError, match=r"ibkr\.live isn't supported"):
        IbkrSettings.model_validate({"live": {"port": 4001}})


def test_example_settings_are_valid():
    data = yaml.safe_load((ROOT / "config" / "settings.example.yaml").read_text())
    p = Settings.model_validate(data).ibkr.paper
    assert p.port == 4002 and p.account_id is None and p.restart_time is None


# --- the image and compose file ---------------------------------------------------------------


def test_compose_binds_the_api_to_this_machine_only():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    svc = compose["services"][gw.SERVICE]
    assert svc["ports"] == ["127.0.0.1:4002:4004"]
    assert "/tmp" in svc["tmpfs"] and svc["cap_drop"] == ["ALL"]
    assert set(compose["services"]) == {gw.SERVICE}


def test_dockerfile_verifies_both_downloads_and_runs_unprivileged():
    text = (ROOT / "docker" / "ib-gateway" / "Dockerfile").read_text()
    assert text.count("sha256sum -c") == 2
    assert "USER ibg" in text and "--platform=linux/amd64" in text
    assert "download2.interactivebrokers.com" in text and "github.com/IbcAlpha/IBC" in text
    assert "inst_jre.cfg" in text  # rewrite the installer's temp JRE path


def test_entrypoint_keeps_the_login_out_of_logs_and_disk():
    text = (ROOT / "docker" / "ib-gateway" / "entrypoint.sh").read_text()
    assert "set -x" not in text
    assert "ini_dir=/tmp/ibc" in text and "umask 077" in text
    assert "unset TWS_PASSWORD_PAPER" in text
    assert "TradingMode=paper" in text and "AcceptIncomingConnectionAction=reject" in text
    assert "--java-path=" in text
    # the password is only ever written into the ini file, never echoed elsewhere
    lines = [
        ln
        for ln in text.splitlines()
        if "TWS_PASSWORD_PAPER" in ln and not ln.lstrip().startswith("#")
    ]
    assert lines
    assert all(("IbPassword=" in ln) or (":?" in ln) or ("unset" in ln) for ln in lines)


def test_committed_lock_holds_versions_and_checksums_only():
    lock = gw.read_lock(ROOT)
    assert set(gw.LOCK_KEYS) <= set(lock)
    for key in ("IBG_SHA256", "IBC_SHA256"):
        assert lock[key] == "" or (len(lock[key]) == 64 and int(lock[key], 16) >= 0)
    text = gw.lock_path(ROOT).read_text().lower()
    assert "password" not in text and "userid" not in text


def test_env_example_has_names_only():
    text = (ROOT / ".env.example").read_text()
    assert "TWS_USERID_PAPER=\n" in text and "TWS_PASSWORD_PAPER=\n" in text


# --- lock and compose environment ---------------------------------------------------------------


UNPINNED_LOCK = """# What the IB Gateway image is built from. Test copy.
BASE_IMAGE=
IBG_CHANNEL=stable
IBG_VERSION=
IBG_SHA256=
IBC_VERSION=3.24.1
IBC_SHA256=
"""


def project(tmp_path: Path) -> Path:
    (tmp_path / "docker" / "ib-gateway").mkdir(parents=True)
    (tmp_path / "docker" / "ib-gateway" / "versions.lock").write_text(UNPINNED_LOCK)
    return tmp_path


PINNED = {
    "BASE_IMAGE": "debian:bookworm-slim@sha256:" + "a" * 64,
    "IBG_CHANNEL": "stable",
    "IBG_VERSION": "1037",
    "IBG_SHA256": "b" * 64,
    "IBC_VERSION": "3.24.1",
    "IBC_SHA256": "c" * 64,
}


def test_lock_round_trip_keeps_the_comments(tmp_path):
    base = project(tmp_path)
    gw.write_lock(base, PINNED)
    text = gw.lock_path(base).read_text()
    assert text.startswith("# What the IB Gateway image is built from. Test copy.")
    assert gw.read_lock(base) == PINNED and gw.unpinned(PINNED) == []


def test_compose_env_needs_a_pinned_lock(tmp_path):
    base = project(tmp_path)
    with pytest.raises(gw.GatewayError, match="isn't pinned"):
        gw.compose_env(base, settings())
    gw.write_lock(base, PINNED)
    env = gw.compose_env(base, settings(paper={"restart_time": "23:45"}))
    assert env["IBG_VERSION"] == "1037" and env["IBC_RESTART_TIME"] == "11:45 PM"
    assert env["TZ"] == "America/Vancouver"


@pytest.mark.parametrize(
    ("hhmm", "ibc"),
    [("23:45", "11:45 PM"), ("00:05", "12:05 AM"), ("12:00", "12:00 PM"), (None, "")],
)
def test_restart_time_for_ibc(hhmm, ibc):
    assert gw.restart_time_for_ibc(hhmm) == ibc


def test_ibg_version_number():
    assert gw.ibg_version_number("10.37") == "1037"
    assert gw.ibg_version_number("10.37.1g") == "1037"
    with pytest.raises(gw.GatewayError):
        gw.ibg_version_number("latest")


def test_env_file_ready_never_reads_values_out(tmp_path):
    assert gw.env_file_ready(tmp_path) == ["TWS_USERID_PAPER", "TWS_PASSWORD_PAPER"]
    (tmp_path / ".env").write_text("TWS_USERID_PAPER=someone\nTWS_PASSWORD_PAPER=\n")
    assert gw.env_file_ready(tmp_path) == ["TWS_PASSWORD_PAPER"]
    (tmp_path / ".env").write_text("TWS_USERID_PAPER=someone\nTWS_PASSWORD_PAPER=secret\n")
    assert gw.env_file_ready(tmp_path) == []


@pytest.mark.parametrize("port", [4001, 7496])
def test_session_refuses_the_live_ports(port):
    with pytest.raises(gw.GatewayError, match="only the paper port"):
        gw.ib_session("127.0.0.1", port, 9)


# --- check and order test, against a fake IBKR -------------------------------------------------


class FakeIb:
    def __init__(
        self,
        accounts=("DU1234567",),
        last=500.0,
        fail=(),
        status_after_cancel="Cancelled",
        status_on_place="Submitted",
    ):
        self._on_place = status_on_place
        self.order_accounts: list[str | None] = []
        self._accounts = list(accounts)
        self._last = last
        self._fail = set(fail)
        self._after_cancel = status_after_cancel
        self.placed: list[tuple] = []
        self.cancelled: list[int] = []
        self.global_cancels = 0
        self.status: dict[int, str] = {}
        self.messages: list[str] = []
        self.bars_end = None
        self._kind = "delayed"

    def _maybe(self, step):
        if step in self._fail:
            raise gw.GatewayError(f"{step} failed")

    def accounts(self):
        return self._accounts

    def account_summary(self):
        self._maybe("summary")
        return [
            ("DU1234567", "NetLiquidation", "1000000", "USD"),
            ("DU1234567", "SettledCash", "999000", "USD"),
            ("DU1234567", "CashBalance", "5000", "CAD"),
        ]

    def positions(self):
        return [("DU1234567", "SPY", Decimal(10), 500.0)]

    def open_orders(self):
        return []

    def contract(self, symbol):
        return {
            "symbol": symbol,
            "con_id": 756733,
            "exchange": "SMART",
            "primary_exchange": "ARCA",
            "currency": "USD",
            "name": "SPDR S&P 500",
            "min_tick": 0.01,
        }

    def bars(self, symbol, end=None):
        self.bars_end = end
        self._maybe("bars")
        if "bars-unsubscribed" in self._fail:
            raise gw.NotSubscribed("IBKR 2188 on SPY's 1-minute bars: needs a subscription")
        return [
            {
                "time": "20261127 09:31:00",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 499.5,
                "volume": 10,
            }
        ]

    def market_data(self, symbol):
        return (self._kind, self._last)

    def place_limit_buy(self, symbol, shares, price, account=None):
        self.placed.append((symbol, shares, price))
        self.order_accounts.append(account)
        self.status[7] = self._on_place
        return 7

    def wait_status(self, order_id, statuses, timeout):
        return self.status.get(order_id)

    def order_messages(self, order_id):
        return self.messages

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        self.status[order_id] = self._after_cancel

    def global_cancel(self):
        self.global_cancels += 1

    def close(self):
        pass


def test_check_reports_account_cash_contract_bars_and_data_type():
    rep = gw.run_check(FakeIb(), expected_account="DU1234567")
    assert rep.paper_only and rep.account_ok and rep.problems == []
    assert (
        rep.summary["USD"]["SettledCash"] == "999000"
        and rep.summary["CAD"]["CashBalance"] == "5000"
    )
    assert rep.contract["primary_exchange"] == "ARCA" and len(rep.bars) == 1
    assert rep.data_type == "delayed" and rep.last_price == 500.0


def test_check_flags_a_non_paper_login_and_keeps_going_past_failures():
    rep = gw.run_check(FakeIb(accounts=("U7654321",), fail={"bars"}), expected_account="DU1234567")
    assert not rep.paper_only and rep.account_ok is False
    assert any("non-paper accounts" in p for p in rep.problems)
    assert any(p.startswith("bars:") for p in rep.problems)
    assert rep.contract is not None  # later steps still ran


def test_order_test_places_far_away_and_cancels():
    ib = FakeIb(last=500.0)
    rep = gw.run_order_test(ib, expected_account="DU1234567")
    assert ib.placed == [("SPY", 1, 250.0)]
    assert rep.ok and rep.acknowledged == "Submitted" and rep.cancelled == "Cancelled"
    assert ib.cancelled == [7] and ib.global_cancels == 0


def test_order_test_backstops_a_failed_cancel_with_a_global_cancel():
    ib = FakeIb(status_after_cancel="Submitted")
    rep = gw.run_order_test(ib)
    assert not rep.ok and ib.global_cancels == 1
    assert any("global cancel" in s for s in rep.steps)


def test_order_test_refuses_anything_but_paper():
    ib = FakeIb(accounts=("U7654321",))
    with pytest.raises(gw.GatewayError, match="paper login only"):
        gw.run_order_test(ib)
    assert ib.placed == []
    with pytest.raises(gw.GatewayError, match="isn't among"):
        gw.run_order_test(FakeIb(), expected_account="DU0000001")


def test_order_test_falls_back_to_the_last_bar_for_a_price():
    ib = FakeIb(last=None)
    gw.run_order_test(ib)
    assert ib.placed == [("SPY", 1, 249.75)]


# --- CLI --------------------------------------------------------------------------------------


def test_cli_up_refuses_without_the_login(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings())
    out = CliRunner().invoke(cli_app, ["gateway", "up"])
    assert out.exit_code == 1 and "PAPER" in out.output and "TWS_USERID_PAPER" in out.output


def test_cli_status_when_nothing_runs(tmp_path, monkeypatch):
    project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings())
    monkeypatch.setattr(gw, "port_open", lambda host, port, timeout=1.0: False)
    out = CliRunner().invoke(cli_app, ["gateway", "status"])
    assert out.exit_code == 1
    assert "not pinned yet" in out.output and "127.0.0.1:4002: no answer" in out.output


def test_cli_order_test_needs_confirmation(monkeypatch):
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings())
    called = []
    monkeypatch.setattr("paper2prod.cli._session", lambda s: called.append(1))
    out = CliRunner().invoke(cli_app, ["gateway", "order-test"], input="n\n")
    assert out.exit_code == 1 and called == []


# --- no data subscription yet (weekend, unfunded) -------------------------------------------------


def test_subscription_codes_are_recognised():
    assert gw.needs_subscription(10167, "Requested market data is not subscribed.")
    assert gw.needs_subscription(2188, "Up-to-the-second historical data requires ...")
    assert gw.needs_subscription(
        162, "Historical Market Data Service error message: No market data permissions"
    )
    assert not gw.needs_subscription(162, "HMDS query returned no data")
    assert not gw.needs_subscription(200, "No security definition has been found")


def test_check_lists_what_waits_on_a_subscription_without_failing():
    from datetime import UTC, datetime

    ib = FakeIb(fail={"bars-unsubscribed"})
    end = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    rep = gw.run_check(ib, bars_end=end)
    assert rep.problems == []
    assert rep.waiting == ["real-time quotes", "IBKR historical bars"]
    assert ib.bars_end == end  # asked for bars ending at the last session's close


def test_check_notes_that_paper_reports_no_settled_cash():
    class NoSettled(FakeIb):
        def account_summary(self):
            return [("DU1234567", "NetLiquidation", "1000000", "CAD")]

    rep = gw.run_check(NoSettled())
    assert any("Reg T margin" in n and "settled-cash ledger" in n for n in rep.notes)


def test_order_test_without_any_price_says_so():
    ib = FakeIb(last=None, fail={"bars-unsubscribed"})
    with pytest.raises(gw.GatewayError, match="needs a SPY price"):
        gw.run_order_test(ib)
    assert ib.placed == []


def test_order_test_shows_ibkrs_own_messages():
    ib = FakeIb()
    ib.messages = ["IBKR 399: Order will be placed at the next regular trading session"]
    rep = gw.run_order_test(ib)
    assert "IBKR 399: Order will be placed at the next regular trading session" in rep.steps


def test_ib_session_only_connects_to_this_machine(monkeypatch):
    tried = []
    monkeypatch.setattr(gw, "port_open", lambda host, port: tried.append(host) or False)
    with pytest.raises(gw.GatewayError, match="only reached on this machine"):
        gw.ib_session("192.168.1.50", 4002, 9)
    assert tried == []  # refused before anything is dialled
    with pytest.raises(gw.GatewayError, match="nothing answers"):
        gw.ib_session("127.0.0.1", 4002, 9)
    assert tried == ["127.0.0.1"]


def test_ib_session_refuses_any_environment_but_paper(monkeypatch):
    monkeypatch.setattr(gw, "port_open", lambda host, port: False)
    monkeypatch.setenv("P2P_ENV", "live")
    with pytest.raises(gw.GatewayError, match="P2P_ENV is 'live'"):
        gw.ib_session("127.0.0.1", 4002, 9)
    monkeypatch.setenv("P2P_ENV", "paper")
    with pytest.raises(gw.GatewayError, match="nothing answers"):
        gw.ib_session("127.0.0.1", 4002, 9)


def test_order_test_names_the_account_on_the_order():
    ib = FakeIb(accounts=("DU1234567", "DU7654321"))
    gw.run_order_test(ib, expected_account="DU7654321")
    assert ib.order_accounts == ["DU7654321"]  # not whichever account IBKR defaults to
    one = FakeIb()
    gw.run_order_test(one)
    assert one.order_accounts == ["DU1234567"]


def test_a_rejected_order_test_cancels_nothing_else():
    # IBKR marks a rejected order Inactive. Nothing is working, so there is nothing to cancel,
    # and a global cancel would hit every other open order on the account.
    ib = FakeIb(status_on_place="Inactive")
    rep = gw.run_order_test(ib)
    assert not rep.ok and rep.acknowledged == "Inactive"
    assert ib.cancelled == [] and ib.global_cancels == 0
    assert any("rejected" in s for s in rep.steps)


def test_a_filled_order_test_says_a_share_is_held_and_cancels_nothing_else():
    ib = FakeIb(status_on_place="Filled")
    rep = gw.run_order_test(ib)
    assert not rep.ok and rep.acknowledged == "Filled"
    assert ib.cancelled == [] and ib.global_cancels == 0
    assert any("holds 1 SPY share" in s for s in rep.steps)

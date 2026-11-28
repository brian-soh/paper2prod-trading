"""`p2p config check`: valid files, and what a backtest still needs from them."""

from pathlib import Path

from typer.testing import CliRunner

from paper2prod.cli import app

CONFIG = Path(__file__).resolve().parents[1] / "config"


def test_cli_config_check_says_what_backtests_still_need(monkeypatch):
    # The example files are valid but blank where a backtest needs your numbers.
    monkeypatch.setenv("P2P_CONFIG_DIR", str(CONFIG))
    result = CliRunner().invoke(app, ["config", "check", "--example"])
    assert result.exit_code == 0, result.output
    assert "backtest.starting_cash" in result.output and "fixed.per_share" in result.output
    assert "--costs none" in result.output

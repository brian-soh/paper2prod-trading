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


def test_the_hint_after_strategy_new_names_what_a_first_run_still_needs(tmp_path):
    from paper2prod.cli import _next_steps
    from paper2prod.config import Settings

    def settings(cash):
        return Settings.model_validate(
            {
                "display_timezone": "America/New_York",
                "base_currency": "USD",
                "data": {"synthetic_catalog_path": str(tmp_path / "synthetic")},
                "backtest": {"starting_cash": cash},
            }
        )

    fresh = "\n".join(_next_steps("my-strategy", settings(None), tmp_path))
    assert "backtest.starting_cash" in fresh and "uv run p2p data synth" in fresh
    assert fresh.rstrip().endswith("uv run p2p backtest run my-strategy --data synthetic")
    from paper2prod.data.manifest import Manifest, save_manifest

    save_manifest(tmp_path / "synthetic", Manifest(synthetic=True))
    ready = "\n".join(_next_steps("my-strategy", settings("25000"), tmp_path))
    assert "starting_cash" not in ready and "p2p data synth" not in ready

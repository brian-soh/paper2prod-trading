from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from paper2prod.cli import app
from paper2prod.config import ConfigError, CostsConfig, Settings, load_costs, load_settings

CONFIG = Path(__file__).resolve().parents[1] / "config"


def write(tmp_path: Path, name: str, data: dict) -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def example_settings() -> dict:
    return yaml.safe_load((CONFIG / "settings.example.yaml").read_text())


# --- shipped examples ---------------------------------------------------------------------


def test_example_settings_load():
    settings = load_settings(CONFIG / "settings.example.yaml")
    assert isinstance(settings, Settings)
    assert settings.account_type == "cash"
    assert settings.flatten_minutes_before_close == 5


def test_example_costs_load():
    costs = load_costs(CONFIG / "costs.example.yaml")
    assert isinstance(costs, CostsConfig)
    assert costs.schedule == "fixed"


# --- Decimal enforcement ------------------------------------------------------------------


def test_money_strings_become_decimal(tmp_path):
    path = write(
        tmp_path,
        "costs.yaml",
        {"schedule": "fixed", "fixed": {"per_share": "0.005", "min_per_order": "1.00"}},
    )
    costs = load_costs(path)
    assert costs.fixed.per_share == Decimal("0.005")
    assert isinstance(costs.fixed.min_per_order, Decimal)


def test_money_floats_are_rejected(tmp_path):
    path = tmp_path / "costs.yaml"
    path.write_text("schedule: fixed\nfixed:\n  per_share: 0.005\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="quoted strings"):
        load_costs(path)


@pytest.mark.parametrize("bad", ["abc", "NaN", "Infinity", True])
def test_money_rejects_non_numbers(tmp_path, bad):
    path = write(tmp_path, "costs.yaml", {"schedule": "fixed", "fixed": {"per_share": bad}})
    with pytest.raises(ConfigError):
        load_costs(path)


# --- settings validation ------------------------------------------------------------------


def test_margin_is_rejected(tmp_path):
    data = example_settings() | {"account_type": "margin"}
    with pytest.raises(ConfigError, match="margin"):
        load_settings(write(tmp_path, "settings.yaml", data))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("display_timezone", "Mars/Olympus"),
        ("base_currency", "usd"),
        ("flatten_minutes_before_close", 0),
        ("unknown_field", "x"),
    ],
)
def test_invalid_settings_are_rejected(tmp_path, field, value):
    data = example_settings() | {field: value}
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path, "settings.yaml", data))


def test_missing_file_says_how_to_fix(tmp_path):
    with pytest.raises(ConfigError, match=r"settings\.example\.yaml"):
        load_settings(tmp_path / "settings.yaml")


# --- CLI ----------------------------------------------------------------------------------


def test_cli_config_check_example(monkeypatch):
    monkeypatch.setenv("P2P_CONFIG_DIR", str(CONFIG))
    result = CliRunner().invoke(app, ["config", "check", "--example"])
    assert result.exit_code == 0, result.output
    assert "OK" in result.output


def test_cli_config_check_fails_without_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("P2P_CONFIG_DIR", str(tmp_path))
    result = CliRunner().invoke(app, ["config", "check"])
    assert result.exit_code == 1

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


# --- values that make no sense ---------------------------------------------------------------


@pytest.mark.parametrize(
    "costs",
    [
        {"schedule": "fixed", "fixed": {"per_share": "-0.005"}},
        {"schedule": "fixed", "fixed": {"min_per_order": "-1"}},
        {"schedule": "fixed", "fixed": {"max_pct_of_trade": "-5"}},
        {"schedule": "tiered", "tiered": {"tiers": [{"per_share": "-0.0035"}]}},
        {"schedule": "tiered", "tiered": {"pass_through_per_share": "-0.0002"}},
        {"schedule": "fixed", "sell_fees": {"sec_fee_rate": "-0.00002"}},
        {"schedule": "fixed", "sell_fees": {"finra_taf_per_share": "-0.0001"}},
    ],
)
def test_negative_costs_are_rejected(tmp_path, costs):
    # A negative rate would turn a commission into a rebate.
    with pytest.raises(ConfigError, match="can't be negative"):
        load_costs(write(tmp_path, "costs.yaml", costs))


def test_gates_band_and_shuffle_counts_must_make_sense(tmp_path):
    from paper2prod.config import load_gates

    good = yaml.safe_load((CONFIG / "gates.yaml").read_text())
    assert load_gates(write(tmp_path, "gates.yaml", good)).version
    for band in ([95, 5], [-5, 50], [5, 500], [50, 50]):
        bad = yaml.safe_load((CONFIG / "gates.yaml").read_text())
        bad["gate1"]["trade_reshuffle"]["band"] = band
        with pytest.raises(ConfigError, match="band"):
            load_gates(write(tmp_path, "gates.yaml", bad))
    bad = yaml.safe_load((CONFIG / "gates.yaml").read_text())
    bad["gate1"]["permutation"]["quick_permutations"] = 5000
    with pytest.raises(ConfigError, match="quick_permutations"):
        load_gates(write(tmp_path, "gates.yaml", bad))


def test_a_missing_gates_file_says_where_it_comes_from(tmp_path):
    from paper2prod.config import load_gates

    with pytest.raises(ConfigError) as e:
        load_gates(tmp_path / "gates.yaml")
    msg = str(e.value)
    assert "Copy config/gates.yaml to" not in msg  # it used to say: copy the file onto itself
    assert "ships with the repo" in msg and "git checkout" in msg

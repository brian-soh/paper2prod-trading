import re
import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from paper2prod.calendar import TradingCalendar
from paper2prod.cli import app
from paper2prod.data.synthetic import SynthConfig, build_catalog

from .test_backtest import COSTS

HERE = Path(__file__).resolve().parent
runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    settings = {
        "display_timezone": "America/Vancouver",
        "base_currency": "CAD",
        "data": {"synthetic_catalog_path": "synthetic", "catalog_path": "real"},
        "research": {"library_path": "library"},
        "backtest": {"starting_cash": "25000"},
    }
    (cfg / "settings.yaml").write_text(yaml.safe_dump(settings))
    (cfg / "costs.yaml").write_text(COSTS)
    shutil.copytree(HERE / "strategies", tmp_path / "strategies")
    build_catalog(
        SynthConfig(seed=3, start=date(2026, 11, 2), end=date(2026, 11, 6)),
        TradingCalendar(),
        tmp_path / "synthetic",
    )
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_then_list_then_show(project):
    out = runner.invoke(app, ["backtest", "run", "hold-session", "--data", "synthetic"])
    assert out.exit_code == 0, out.output
    assert "SYNTHETIC" in out.output and "(ok)" in out.output and "commission US$" in out.output
    run_id = re.search(r"^Run\s+(\S+)\s+\(ok\)", out.output, re.M).group(1)

    listing = runner.invoke(app, ["backtest", "runs"])
    assert listing.exit_code == 0 and run_id in listing.output and "SYNTH" in listing.output

    show = runner.invoke(app, ["backtest", "show", run_id])
    assert show.exit_code == 0 and "snapshot sha256:" in show.output


def test_params_and_cost_level_are_passed_through(project):
    args = ["backtest", "run", "hold-session", "--data", "synthetic", "--costs", "2x"]
    out = runner.invoke(app, [*args, "--param", "shares=3"])
    assert out.exit_code == 0, out.output
    assert "Costs     2x (fixed)" in out.output and "'shares': 3" in out.output


def test_a_failed_run_exits_non_zero_and_is_listed(project):
    args = ["backtest", "run", "hold-session", "--data", "synthetic", "--param", "shares=-1"]
    out = runner.invoke(app, args)
    assert out.exit_code == 1 and "(failed)" in out.output
    assert "failed" in runner.invoke(app, ["backtest", "runs"]).output


def test_refusals_are_plain_errors(project):
    out = runner.invoke(app, ["backtest", "run", "hold-session"])  # no real catalog yet
    assert out.exit_code == 1 and "p2p data fetch" in out.output
    out = runner.invoke(
        app, ["backtest", "run", "hold-session", "--data", "synthetic", "--param", "x"]
    )
    assert out.exit_code != 0 and "name=value" in out.output


def test_strategies_lists_what_it_finds(project):
    out = runner.invoke(app, ["backtest", "strategies"])
    assert out.exit_code == 0 and "hold-session" in out.output and "testpaper2020" in out.output

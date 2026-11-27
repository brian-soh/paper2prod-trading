from datetime import date

import pytest
import yaml
from typer.testing import CliRunner

import paper2prod.data.databento as dbmod
from paper2prod.cli import app

from .test_data_databento import FakeClient, FakeLoader

runner = CliRunner()


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    settings = {
        "display_timezone": "America/Vancouver",
        "base_currency": "CAD",
        "data": {
            "catalog_path": str(tmp_path / "catalog"),
            "synthetic_catalog_path": str(tmp_path / "synthetic"),
            "raw_path": str(tmp_path / "raw"),
        },
    }
    (cfg / "settings.yaml").write_text(yaml.safe_dump(settings))
    (cfg / "costs.yaml").write_text("schedule: fixed\n")
    monkeypatch.setenv("P2P_CONFIG_DIR", str(cfg))
    return tmp_path


@pytest.fixture
def fake_databento(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(dbmod, "read_api_key", lambda *a, **k: "db-test")
    monkeypatch.setattr(dbmod, "make_client", lambda key: client)
    real_load = dbmod.load
    monkeypatch.setattr(
        dbmod, "load", lambda req, plans, path: real_load(req, plans, path, loader=FakeLoader())
    )
    return client


RANGE = ["--start", "2026-11-02", "--end", "2026-11-03"]


def test_synth_then_info_says_synthetic(config):
    result = runner.invoke(app, ["data", "synth", "--seed", "5", *RANGE])
    assert result.exit_code == 0, result.output
    assert "SYNTHETIC" in result.output and "780 records" in result.output
    info = runner.invoke(app, ["data", "info", "--synthetic", "--verify"])
    assert info.exit_code == 0 and "OK, files match" in info.output


def test_synth_rejects_bad_effect(config):
    result = runner.invoke(app, ["data", "synth", "--effect", "abc", *RANGE])
    assert result.exit_code != 0


def test_info_without_catalog_explains(config):
    result = runner.invoke(app, ["data", "info"])
    assert result.exit_code == 1 and "No catalog" in result.output


def test_estimate_downloads_nothing(config, fake_databento):
    result = runner.invoke(app, ["data", "estimate", *RANGE])
    assert result.exit_code == 0, result.output
    assert "US$1.24" in result.output and "Total     US$1.74" in result.output
    assert fake_databento.timeseries.calls == []


def test_fetch_without_terminal_or_yes_refuses(config, fake_databento):
    result = runner.invoke(app, ["data", "fetch", *RANGE])
    assert result.exit_code == 1 and "Refused" in result.output
    assert fake_databento.timeseries.calls == []


def test_fetch_max_cost_refuses(config, fake_databento):
    result = runner.invoke(app, ["data", "fetch", "--yes", "--max-cost", "1", *RANGE])
    assert result.exit_code == 1 and "above --max-cost" in result.output
    assert fake_databento.timeseries.calls == []


def test_fetch_with_yes_downloads_and_loads(config, fake_databento):
    result = runner.invoke(app, ["data", "fetch", "--yes", *RANGE])
    assert result.exit_code == 0, result.output
    assert len(fake_databento.timeseries.calls) == 2
    assert "real market data" in result.output and "Spent     US$1.74" in result.output
    assert (config / "catalog" / "manifest.json").is_file()
    assert date(2026, 11, 2).isoformat() in result.output

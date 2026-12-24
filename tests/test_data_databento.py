"""Databento flow with a fake client: no network, no API key, no spend."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from paper2prod.calendar import TradingCalendar
from paper2prod.data.catalog import read_bars
from paper2prod.data.databento import (
    DataError,
    Request,
    download,
    load,
    plan,
    read_api_key,
    to_money,
    total,
)
from paper2prod.data.manifest import Manifest, load_manifest, save_manifest
from paper2prod.data.synthetic import SynthConfig, generate

REQ = Request(
    dataset="XNAS.ITCH",
    symbols=("SPY",),
    schemas=("ohlcv-1m", "bbo-1m"),
    start=date(2026, 11, 2),
    end=date(2026, 11, 3),
)


class FakeMetadata:
    def __init__(self):
        self.cost_calls = []

    def get_dataset_range(self, dataset):
        rng = {"start": "2018-05-01T00:00:00Z", "end": "2026-11-27T00:00:00Z"}
        return {**rng, "schema": {"ohlcv-1m": rng, "bbo-1m": rng}}

    def get_cost(self, **kwargs):
        self.cost_calls.append(kwargs)
        return 1.231 if kwargs["schema"] == "ohlcv-1m" else 0.5


class FakeTimeseries:
    def __init__(self):
        self.calls = []

    def get_range(self, **kwargs):
        self.calls.append(kwargs)
        Path(kwargs["path"]).write_bytes(b"DBN fake")


class FakeClient:
    def __init__(self):
        self.metadata = FakeMetadata()
        self.timeseries = FakeTimeseries()


class FakeLoader:
    """Returns synthetic bars for any file, standing in for DatabentoDataLoader."""

    def __init__(self):
        cfg = SynthConfig(seed=1, start=REQ.start, end=REQ.end, quotes=False)
        self.bars = [b for d in generate(cfg, TradingCalendar()) for b in d.bars]

    def from_dbn_file(self, path, instrument_id, price_precision):
        assert str(instrument_id) == "SPY.XNAS" and price_precision == 2
        return self.bars if "ohlcv" in str(path) else []


def test_to_money_rounds_up_to_the_cent():
    assert to_money(1.231) == Decimal("1.24")
    assert to_money(0.5) == Decimal("0.50")
    assert to_money(0.0) == Decimal("0.00")


def test_plan_prices_each_file_with_exclusive_end(tmp_path):
    client = FakeClient()
    plans = plan(client, REQ, tmp_path)
    assert [(p.schema, p.cost, p.cached) for p in plans] == [
        ("ohlcv-1m", Decimal("1.24"), False),
        ("bbo-1m", Decimal("0.50"), False),
    ]
    assert total(plans) == Decimal("1.74")
    call = client.metadata.cost_calls[0]
    assert call["end"] == "2026-11-04" and call["symbols"] == ["SPY"]


def test_plan_refuses_dates_outside_the_dataset(tmp_path):
    with pytest.raises(DataError, match="starts on 2018-05-01"):
        plan(
            FakeClient(),
            Request("XNAS.ITCH", ("SPY",), ("ohlcv-1m",), date(2017, 1, 3), date(2017, 2, 1)),
            tmp_path,
        )
    with pytest.raises(DataError, match="available through 2026-11-26"):
        plan(
            FakeClient(),
            Request("XNAS.ITCH", ("SPY",), ("ohlcv-1m",), date(2026, 11, 2), date(2026, 11, 27)),
            tmp_path,
        )


def test_already_downloaded_files_are_free_and_not_priced(tmp_path):
    client = FakeClient()
    first = plan(client, REQ, tmp_path)
    download(client, REQ, first)
    assert all(p.path.is_file() for p in first)
    assert not list(tmp_path.rglob("*.part"))

    client2 = FakeClient()
    again = plan(client2, REQ, tmp_path)
    assert all(p.cached and p.cost == 0 for p in again)
    assert client2.metadata.cost_calls == []
    download(client2, REQ, again)
    assert client2.timeseries.calls == []


def test_load_writes_catalog_and_records_cost(tmp_path):
    client = FakeClient()
    plans = plan(client, REQ, tmp_path / "raw")
    download(client, REQ, plans)
    loader = FakeLoader()
    manifest = load(REQ, plans, tmp_path / "cat", loader=loader)
    assert not manifest.synthetic
    assert manifest.total_cost() == Decimal("1.74")
    assert [e.records for e in manifest.entries] == [len(loader.bars), 0]
    assert manifest.entries[0].raw_files[0].endswith(".dbn.zst")
    assert load_manifest(tmp_path / "cat") == manifest
    assert len(read_bars(tmp_path / "cat", "SPY", "XNAS")) == len(loader.bars)


class UndefinedPriceLoader(FakeLoader):
    """Like Databento's SPY file: a couple of bars carry the undefined-price sentinel."""

    def __init__(self):
        super().__init__()
        from nautilus_trader.model.data import Bar
        from nautilus_trader.model.objects import HIGH_PRECISION, Price

        # The largest raw price: 128-bit on Linux and macOS, 64-bit in the Windows wheel.
        undef = Price.from_raw(2 ** (127 if HIGH_PRECISION else 63) - 1, 0)
        good = self.bars[5]
        bad = Bar(good.bar_type, undef, undef, undef, undef, good.volume, 1, 1)
        self.bars = [*self.bars[:5], bad, *self.bars[5:]]


def test_load_drops_undefined_prices_and_records_them(tmp_path):
    client = FakeClient()
    plans = plan(client, REQ, tmp_path / "raw")
    download(client, REQ, plans)
    loader = UndefinedPriceLoader()
    manifest = load(REQ, plans, tmp_path / "cat", loader=loader)
    assert manifest.entries[0].dropped == 1
    assert manifest.entries[0].records == len(loader.bars) - 1
    assert len(read_bars(tmp_path / "cat", "SPY", "XNAS")) == len(loader.bars) - 1


def test_load_refuses_a_half_loaded_catalog(tmp_path):
    client = FakeClient()
    plans = plan(client, REQ, tmp_path / "raw")
    download(client, REQ, plans)
    load(REQ, plans, tmp_path / "cat", loader=FakeLoader())
    (tmp_path / "cat" / "manifest.json").unlink()
    with pytest.raises(DataError, match="no manifest"):
        load(REQ, plans, tmp_path / "cat", loader=FakeLoader())


def test_load_refuses_overlap_and_synthetic_catalogs(tmp_path):
    client = FakeClient()
    plans = plan(client, REQ, tmp_path / "raw")
    download(client, REQ, plans)
    load(REQ, plans, tmp_path / "cat", loader=FakeLoader())
    with pytest.raises(DataError, match="already in"):
        load(REQ, plans, tmp_path / "cat", loader=FakeLoader())
    save_manifest(tmp_path / "synth", Manifest(synthetic=True))
    with pytest.raises(DataError, match="synthetic"):
        load(REQ, plans, tmp_path / "synth", loader=FakeLoader())


def test_api_key_from_env_then_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
    with pytest.raises(DataError, match="No Databento API key"):
        read_api_key(tmp_path / ".env")
    (tmp_path / ".env").write_text('OTHER=1\nDATABENTO_API_KEY="db-from-file"\n')
    assert read_api_key(tmp_path / ".env") == "db-from-file"
    monkeypatch.setenv("DATABENTO_API_KEY", "db-from-env")
    assert read_api_key(tmp_path / ".env") == "db-from-env"

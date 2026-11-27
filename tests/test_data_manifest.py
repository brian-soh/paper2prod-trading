from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paper2prod.data.manifest import (
    Entry,
    Manifest,
    compute_snapshot_id,
    load_manifest,
    save_manifest,
)

NOW = datetime(2026, 11, 27, tzinfo=UTC)


def entry(schema="ohlcv-1m", start=date(2018, 5, 1), end=date(2026, 11, 25), cost="12.34"):
    return Entry(
        source="databento",
        dataset="XNAS.ITCH",
        schema=schema,
        symbols=["SPY"],
        start=start,
        end=end,
        records=10,
        cost_usd=cost,
        loaded_at=NOW,
    )


def test_round_trip_and_snapshot(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "x.parquet").write_bytes(b"abc")
    saved = save_manifest(tmp_path, Manifest(synthetic=False, entries=[entry()]))
    assert saved.snapshot_id.startswith("sha256:")
    assert load_manifest(tmp_path) == saved
    assert '"schema": "ohlcv-1m"' in (tmp_path / "manifest.json").read_text()


def test_snapshot_ignores_manifest_and_changes_with_data(tmp_path):
    (tmp_path / "a.parquet").write_bytes(b"one")
    first = compute_snapshot_id(tmp_path)
    save_manifest(tmp_path, Manifest(synthetic=True))
    assert compute_snapshot_id(tmp_path) == first
    (tmp_path / "a.parquet").write_bytes(b"two")
    assert compute_snapshot_id(tmp_path) != first


def test_coverage_cost_and_overlaps():
    m = Manifest(
        synthetic=False,
        entries=[entry(), entry("bbo-1m", start=date(2020, 1, 2), cost=None)],
    )
    assert m.coverage() == (date(2018, 5, 1), date(2026, 11, 25))
    assert m.total_cost() == Decimal("12.34")
    assert m.overlaps("ohlcv-1m", "SPY", date(2026, 1, 1), date(2026, 2, 1)) is not None
    assert m.overlaps("ohlcv-1m", "QQQ", date(2026, 1, 1), date(2026, 2, 1)) is None
    assert m.overlaps("ohlcv-1m", "SPY", date(2026, 11, 26), date(2026, 11, 30)) is None
    assert Manifest(synthetic=True).coverage() is None


def test_cost_must_not_be_a_float():
    with pytest.raises(ValueError):
        entry(cost=12.34)


def test_missing_manifest_is_none(tmp_path):
    assert load_manifest(tmp_path) is None

from datetime import date
from decimal import Decimal

import numpy as np
import pytest

from paper2prod.calendar import TradingCalendar
from paper2prod.data.catalog import read_bars, read_quotes
from paper2prod.data.manifest import load_manifest
from paper2prod.data.synthetic import SynthConfig, build_catalog, generate

NOV = SynthConfig(seed=42, start=date(2026, 11, 2), end=date(2026, 11, 30))
NS = 1_000_000_000


@pytest.fixture(scope="module")
def cal() -> TradingCalendar:
    return TradingCalendar()


def test_bar_count_respects_holidays_and_early_close(cal):
    days = list(generate(NOV, cal))
    assert len(days) == 20
    by_day = {d.session: len(d.bars) for d in days}
    assert by_day[date(2026, 11, 27)] == 210  # 09:30-13:00 ET
    assert date(2026, 11, 26) not in by_day  # Thanksgiving
    assert sum(by_day.values()) == 19 * 390 + 210


def test_bars_stay_inside_sessions_and_are_well_formed(cal):
    for day in generate(NOV, cal):
        open_, close = cal.open_close(day.session)
        lo, hi = int(open_.timestamp()) * NS, int(close.timestamp()) * NS
        for bar in day.bars:
            assert lo < bar.ts_event <= hi  # stamped at the bar's close
            o, h, low, c = (
                bar.open.as_double(),
                bar.high.as_double(),
                bar.low.as_double(),
                bar.close.as_double(),
            )
            assert h >= max(o, c) and low <= min(o, c)
            assert bar.close.precision == 2
        for quote in day.quotes:
            assert quote.ask_price > quote.bid_price


def test_same_seed_same_snapshot_different_seed_differs(cal, tmp_path):
    a = build_catalog(NOV, cal, tmp_path / "a")
    b = build_catalog(NOV, cal, tmp_path / "b")
    c = build_catalog(SynthConfig(seed=7, start=NOV.start, end=NOV.end), cal, tmp_path / "c")
    assert a.snapshot_id == b.snapshot_id
    assert a.snapshot_id != c.snapshot_id


def test_catalog_round_trip_and_manifest(cal, tmp_path):
    days = list(generate(NOV, cal))
    expected = [bar for d in days for bar in d.bars]
    manifest = build_catalog(NOV, cal, tmp_path / "cat")
    bars = read_bars(tmp_path / "cat", "SPY", "XNAS")
    assert len(bars) == len(expected)
    assert bars[0] == expected[0] and bars[-1] == expected[-1]
    assert len(read_quotes(tmp_path / "cat", "SPY", "XNAS")) == len(expected)

    loaded = load_manifest(tmp_path / "cat")
    assert loaded == manifest
    assert loaded.synthetic and loaded.generator.seed == 42
    assert loaded.coverage() == (date(2026, 11, 2), date(2026, 11, 30))
    assert [e.schema_ for e in loaded.entries] == ["ohlcv-1m", "bbo-1m"]


def test_rebuild_replaces_old_catalog(cal, tmp_path):
    build_catalog(NOV, cal, tmp_path / "cat")
    short = SynthConfig(seed=42, start=date(2026, 11, 2), end=date(2026, 11, 3), quotes=False)
    build_catalog(short, cal, tmp_path / "cat")
    assert len(read_bars(tmp_path / "cat", "SPY", "XNAS")) == 2 * 390
    assert read_quotes(tmp_path / "cat", "SPY", "XNAS") == []


def _first_and_last_half_hour(cfg, cal):
    first, last, prev_close = [], [], cfg.start_price
    prev_close = float(prev_close)
    for day in generate(cfg, cal):
        closes = np.array([b.close.as_double() for b in day.bars])
        first.append(np.log(closes[29] / prev_close))
        last.append(np.log(closes[-1] / closes[-31]))
        prev_close = closes[-1]
    return np.array(first), np.array(last)


def test_planted_effect_shows_up_and_zero_effect_does_not(cal):
    window = {"start": date(2025, 1, 2), "end": date(2025, 7, 1)}
    strong = SynthConfig(seed=3, effect=Decimal("3"), **window)
    none = SynthConfig(seed=3, effect=Decimal("0"), **window)
    corr_strong = np.corrcoef(*_first_and_last_half_hour(strong, cal))[0, 1]
    corr_none = np.corrcoef(*_first_and_last_half_hour(none, cal))[0, 1]
    assert corr_strong > 0.5
    assert abs(corr_none) < 0.25


def test_end_before_start_is_refused(cal):
    with pytest.raises(ValueError):
        list(generate(SynthConfig(start=date(2026, 11, 30), end=date(2026, 11, 2)), cal))

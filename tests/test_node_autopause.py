"""Auto-pause: the drawdown curve, the promoted band, and a strategy's result for the day."""

import random
from decimal import Decimal as D

import pytest

from paper2prod.node.autopause import (
    Curve,
    band_of,
    breached,
    day_result,
    load_curves,
    save_curves,
)
from paper2prod.node.state import read_json

# Test values only: a strategy's budget is its cash share of the user's own sizing capital.
BASE = D("1000")


# --- the curve ----------------------------------------------------------------------------------


def test_depth_is_zero_before_anything_happens():
    assert Curve(BASE).depth() == 0
    assert Curve(BASE).depth(D("0")) == 0


def test_depth_at_a_new_high_is_zero():
    curve = Curve(BASE)
    assert curve.depth(D("25")) == 0  # today's gain is itself the new high
    curve.close_day(D("25"))
    assert curve.depth() == 0
    assert curve.depth(D("10")) == 0
    curve.close_day(D("10"))
    assert (curve.pnl, curve.peak) == (D("35"), D("35"))
    assert curve.depth() == 0


def test_depth_after_gains_then_a_loss_is_the_fall_from_the_peak_equity():
    curve = Curve(BASE)
    curve.close_day(D("100"))  # equity 1100: the peak
    curve.close_day(D("-55"))  # equity 1045
    assert curve.peak == D("100") and curve.pnl == D("45")
    assert curve.depth() == D("-55") / D("1100") == D("-0.05")
    # during the next session, before its close
    assert curve.depth(D("-55")) == D("-110") / D("1100") == D("-0.1")
    assert curve.depth(D("55")) == 0  # back at the peak
    assert curve.depth(D("60")) == 0  # a new high


def test_depth_is_a_fraction_of_the_peak_equity_not_of_the_base_or_the_gain():
    curve = Curve(BASE, pnl=D("200"), peak=D("250"))
    assert curve.depth() == D("-50") / D("1250") == D("-0.04")
    assert curve.depth() != D("-50") / BASE and curve.depth() != D("-50") / D("250")


def test_a_loss_from_the_start_is_measured_from_the_base():
    curve = Curve(BASE)
    assert curve.depth(D("-86")) == D("-0.086")
    curve.close_day(D("-86"))
    assert curve.peak == 0  # the peak result is never below zero
    assert curve.depth() == D("-0.086")
    curve.close_day(D("-14"))
    assert curve.depth() == D("-0.1")


def test_close_day_accumulates():
    curve = Curve(BASE)
    days = [D("10.25"), D("-3.10"), D("7.00"), D("-20.15"), D("0")]
    peaks = []
    for day in days:
        curve.close_day(day)
        peaks.append(curve.peak)
    assert curve.pnl == sum(days) == D("-6.00")
    assert peaks == [D("10.25"), D("10.25"), D("14.15"), D("14.15"), D("14.15")]
    assert curve.depth() == (D("-6.00") - D("14.15")) / (BASE + D("14.15"))


def test_depth_is_zero_when_there_is_no_equity_to_measure_against():
    assert Curve(D("0")).depth() == 0
    assert Curve(D("0")).depth(D("-5")) == 0


def test_restart_from_here_measures_the_band_from_now():
    curve = Curve(BASE)
    curve.close_day(D("100"))
    curve.close_day(D("-200"))
    assert curve.depth() == D("-200") / D("1100")
    curve.restart_from_here()
    assert curve.peak == curve.pnl == D("-100")
    assert curve.depth() == 0
    # A further loss is measured from the equity at the restart (900).
    assert curve.depth(D("-45")) == D("-45") / D("900") == D("-0.05")
    curve.close_day(D("-45"))
    assert curve.peak == D("-100") and curve.depth() == D("-0.05")
    curve.close_day(D("200"))
    assert curve.peak == curve.pnl == D("55") and curve.depth() == 0


def test_depth_is_never_positive_and_matches_a_direct_calculation():
    rng = random.Random(20240521)  # fixed seed
    for _ in range(200):
        base = D(rng.randrange(100, 100_000))
        curve = Curve(base)
        equity, high = base, base
        for _ in range(rng.randrange(1, 40)):
            day = D(rng.randrange(-5_000, 5_001)) / 100
            today = D(rng.randrange(-5_000, 5_001)) / 100
            curve.close_day(day)
            equity += day
            high = max(high, equity)
            assert curve.depth() <= 0
            assert curve.depth() == (equity - high) / high
            intraday_high = max(high, equity + today)
            assert curve.depth(today) == (equity + today - intraday_high) / intraday_high
            assert curve.depth(today) <= 0


# --- the band -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "promotion",
    [
        {},
        {"setup": None},
        {"setup": {}},
        {"setup": {"auto_pause_drawdown": None}},
        {"setup": {"auto_pause_drawdown": 0}},
        {"setup": {"auto_pause_drawdown": "0"}},
        {"setup": {"auto_pause_drawdown": 0.0}},
        {"setup": {"auto_pause_drawdown": "-0.000"}},
    ],
)
def test_band_of_is_none_when_there_is_no_band(promotion):
    assert band_of(promotion) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (-0.086, D("-0.086")),
        (0.086, D("-0.086")),
        ("-0.086", D("-0.086")),
        ("0.086", D("-0.086")),
        (D("-0.25"), D("-0.25")),
        (D("0.25"), D("-0.25")),
        (-1, D("-1")),
        (1, D("-1")),
        ("0.0001", D("-0.0001")),
    ],
)
def test_band_of_is_always_a_negative_decimal(raw, expected):
    band = band_of({"setup": {"auto_pause_drawdown": raw}})
    assert isinstance(band, D) and band == expected and band < 0


def test_band_of_is_negative_or_none_for_random_inputs():
    rng = random.Random(86)  # fixed seed
    for _ in range(500):
        raw = rng.choice([rng.uniform(-1, 1), str(D(rng.randrange(-999, 1000)) / 1000), 0, None])
        band = band_of({"setup": {"auto_pause_drawdown": raw}})
        assert band is None or (isinstance(band, D) and band < 0)
        if raw is not None and D(str(raw)) != 0:
            assert band == -abs(D(str(raw)))


def test_breached():
    band = D("-0.086")
    assert breached(D("-0.09"), band) is True
    assert breached(D("-0.086"), band) is True  # reaching the band is enough
    assert breached(D("-0.0859"), band) is False
    assert breached(D("0"), band) is False
    assert breached(D("-0.99"), None) is False  # no band: never pauses on drawdown
    assert breached(D("0"), None) is False


def test_curve_and_band_together():
    band = band_of({"setup": {"auto_pause_drawdown": -0.05}})
    curve = Curve(BASE)
    curve.close_day(D("100"))
    assert not breached(curve.depth(D("-54.99")), band)
    assert breached(curve.depth(D("-55")), band)
    curve.close_day(D("-55"))
    assert breached(curve.depth(), band)
    curve.restart_from_here()
    assert not breached(curve.depth(), band)


# --- a day's result -----------------------------------------------------------------------------


def fill(side, shares, price, cost="1"):
    return {
        "side": side,
        "shares": shares,
        "price": D(price),
        "value": D(price) * shares,
        "total_cost": D(cost),
    }


def test_day_result_of_a_round_trip_is_after_costs():
    fills = [fill("buy", 10, "100"), fill("sell", 10, "101")]
    assert day_result(fills) == D("8")
    assert isinstance(day_result(fills), D)


def test_day_result_with_no_fills_is_zero():
    assert day_result([]) == 0
    assert day_result([], position=0, mark=D("100")) == 0


def test_day_result_values_an_open_position_at_the_mark():
    fills = [fill("buy", 10, "100")]
    assert day_result(fills, position=10, mark=D("101")) == D("9")  # -1000 - 1 + 1010
    assert day_result(fills, position=10, mark=D("99.50")) == D("-6.00")
    # part sold, part still held
    fills = [fill("buy", 10, "100"), fill("sell", 4, "102")]
    assert day_result(fills, position=6, mark=D("101")) == D("-1000") - 1 + D("408") - 1 + D("606")


def test_day_result_without_a_mark_counts_the_cash_only():
    fills = [fill("buy", 10, "100")]
    assert day_result(fills, position=10) == D("-1001")
    assert day_result(fills, position=0, mark=D("101")) == D("-1001")


def test_day_result_reads_decimal_strings_exactly():
    fills = [
        {"side": "buy", "value": "1000.10", "total_cost": "0.35"},
        {"side": "sell", "value": "1000.30", "total_cost": "0.35"},
    ]
    assert day_result(fills) == D("-0.50")


# --- files --------------------------------------------------------------------------------------


def test_no_file_means_no_curves(tmp_path):
    assert load_curves(tmp_path / "drawdown.json") == {}


def test_save_and_load_keep_exact_decimals(tmp_path):
    path = tmp_path / "node" / "drawdown.json"
    curves = {
        "s1": Curve(D("500.00"), D("-12.3456789012345678901234567890"), D("0.10")),
        "s2": Curve(D("1E+3"), D("0.1") + D("0.2"), D("1234567.89")),
        "s3": Curve(BASE),
    }
    save_curves(path, curves)
    loaded = load_curves(path)
    assert loaded == curves
    for sid, curve in curves.items():
        for name in ("base", "pnl", "peak"):
            # the same digits, not merely an equal number
            assert str(getattr(loaded[sid], name)) == str(getattr(curve, name))
            assert isinstance(getattr(loaded[sid], name), D)
    raw = read_json(path)
    assert raw["s1"] == {
        "base": "500.00",
        "pnl": "-12.3456789012345678901234567890",
        "peak": "0.10",
    }
    assert raw["s2"]["pnl"] == "0.3"  # written as a string, never a float
    assert loaded["s1"].depth() == curves["s1"].depth()

"""Run metrics: round trips."""

from datetime import date
from decimal import Decimal as D

from paper2prod.backtest.metrics import round_trips


def fill(side, shares, price, cost="0", day=1):
    value = D(price) * shares
    return {
        "session": date(2024, 1, day),
        "side": side,
        "shares": shares,
        "value": value,
        "total_cost": D(cost),
    }


def test_a_plain_round_trip():
    (trip,) = round_trips([fill("buy", 10, "100", "1"), fill("sell", 10, "101", "1")])
    assert trip["pnl"] == D("8") and trip["bought"] == D("1000")


def test_a_fill_through_zero_closes_one_trip_and_opens_the_next():
    # Replication mode only: long 10, sell 15 (now short 5), buy 5 back.
    fills = [
        fill("buy", 10, "100", day=1),
        fill("sell", 15, "102", "3", day=2),
        fill("buy", 5, "101", day=3),
    ]
    first, second = round_trips(fills)
    # The long: 10 bought at 100, 10 of the 15 sold at 102, with 10/15 of that fill's cost.
    assert first["bought"] == D("1000") and first["pnl"] == D("20") - D("2")
    assert first["opened"] == date(2024, 1, 1) and first["closed"] == date(2024, 1, 2)
    # The short: 5 sold at 102 (the rest of that fill and its cost), bought back at 101.
    assert second["pnl"] == D("5") - D("1") and second["bought"] == D("505")
    assert second["opened"] == date(2024, 1, 2) and second["closed"] == date(2024, 1, 3)

from datetime import date
from decimal import Decimal as D

from paper2prod.calendar import TradingCalendar
from paper2prod.settlement import SettledCash, settlement_lag

CAL = TradingCalendar()


def test_lag_is_t2_then_t1_from_may_28_2024():
    assert settlement_lag(date(2024, 5, 24)) == 2
    assert settlement_lag(date(2024, 5, 28)) == 1


def test_settle_dates_skip_weekends_and_holidays():
    ledger = SettledCash(CAL, D("1000"))
    assert ledger.settle_date(date(2024, 5, 24)) == date(2024, 5, 29)  # Fri, Memorial Day Mon
    assert ledger.settle_date(date(2024, 5, 28)) == date(2024, 5, 29)
    assert ledger.settle_date(date(2025, 12, 24)) == date(2025, 12, 26)  # T+1 over Christmas


def test_proceeds_are_unsettled_until_their_date():
    ledger = SettledCash(CAL, D("1000"))
    ledger.on_buy(D("901.00"))
    ledger.on_sell(date(2024, 5, 24), D("905.50"))
    assert (ledger.settled, ledger.unsettled, ledger.total) == (
        D("99.00"),
        D("905.50"),
        D("1004.50"),
    )
    ledger.roll(date(2024, 5, 28))
    assert ledger.settled == D("99.00")
    ledger.roll(date(2024, 5, 29))
    assert (ledger.settled, ledger.unsettled) == (D("1004.50"), D("0"))


def test_nothing_settles_on_bank_holidays_the_exchange_trades_through():
    # Columbus Day and Veterans Day: the exchange is open, banks are closed, nothing settles.
    ledger = SettledCash(CAL, D(0))
    assert ledger.settle_date(date(2024, 10, 11)) == date(2024, 10, 15)  # Columbus Day, Mon 14th
    assert ledger.settle_date(date(2024, 11, 8)) == date(2024, 11, 12)  # Veterans Day, Mon 11th
    assert ledger.settle_date(date(2026, 11, 10)) == date(2026, 11, 12)  # Veterans Day, a Wed
    assert ledger.settle_date(date(2023, 10, 5)) == date(2023, 10, 10)  # T+2 across Columbus Day
    # A sale ON the holiday settles the next day as usual.
    assert ledger.settle_date(date(2024, 10, 14)) == date(2024, 10, 15)
    # Veterans Day on a Saturday (2023) closes no bank on a weekday: nothing to skip.
    assert ledger.settle_date(date(2023, 11, 9)) == date(2023, 11, 13)
    # Veterans Day on a Sunday (2018) is observed on the Monday.
    assert ledger.settle_date(date(2018, 11, 8)) == date(2018, 11, 13)

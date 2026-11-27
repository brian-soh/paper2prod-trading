from datetime import UTC, date, datetime

import pytest

from paper2prod.calendar import TradingCalendar


@pytest.fixture(scope="module")
def cal() -> TradingCalendar:
    return TradingCalendar(display_timezone="America/Vancouver")


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


def test_early_close_day_after_thanksgiving_2026(cal):
    assert cal.open_close(date(2026, 11, 27)) == (utc(2026, 11, 27, 14, 30), utc(2026, 11, 27, 18))
    assert cal.is_early_close(date(2026, 11, 27))
    # 13:00 ET. British Columbia moved to permanent UTC-7 in Nov 2026 (tzdata 2026f), so this
    # early close shows as 11:00 in Vancouver, not the 10:00 that older notes assumed.
    assert cal.to_display(utc(2026, 11, 27, 18)).hour == 11


def test_holiday_is_not_a_session(cal):
    assert not cal.is_session(date(2026, 11, 26))
    with pytest.raises(ValueError):
        cal.open_close(date(2026, 11, 26))
    assert cal.sessions(date(2026, 11, 25), date(2026, 11, 30)) == [
        date(2026, 11, 25),
        date(2026, 11, 27),
        date(2026, 11, 30),
    ]


@pytest.mark.parametrize(
    ("day", "open_hour_utc"),
    [
        (date(2026, 3, 6), 14),  # before DST starts (Mar 8)
        (date(2026, 3, 9), 13),  # after
        (date(2026, 10, 30), 13),  # before DST ends (Nov 1)
        (date(2026, 11, 2), 14),  # after
    ],
)
def test_dst_transitions_move_the_open_in_utc(cal, day, open_hour_utc):
    open_, close = cal.open_close(day)
    assert (open_.hour, open_.minute) == (open_hour_utc, 30)
    assert (close - open_).total_seconds() == 6.5 * 3600


def test_flatten_time_is_close_minus_config_minutes(cal):
    assert cal.flatten_time(date(2026, 11, 27)) == utc(2026, 11, 27, 17, 55)
    ten = TradingCalendar(flatten_minutes_before_close=10)
    assert ten.flatten_time(date(2026, 11, 25)) == utc(2026, 11, 25, 20, 50)


def test_last_completed_session(cal):
    # Before Friday Nov 27 opens, the last completed session is Wednesday (Thursday: holiday).
    assert cal.last_completed_session(utc(2026, 11, 27, 12)) == date(2026, 11, 25)
    assert cal.last_completed_session(utc(2026, 11, 27, 18, 1)) == date(2026, 11, 27)


def test_previous_session_skips_holiday(cal):
    assert cal.previous_session(date(2026, 11, 27)) == date(2026, 11, 25)


def test_flatten_minutes_must_be_positive():
    with pytest.raises(ValueError):
        TradingCalendar(flatten_minutes_before_close=0)

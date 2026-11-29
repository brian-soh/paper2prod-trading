"""The forex week, built from your settings.

A forex **day** is named by the date (on the market's clock) on which it closes. With the week
opening Sunday 17:15 and a daily break from 17:00 to 17:15 New York time, Monday's day runs from
Sunday 17:15 to Monday 17:00, Tuesday's from Monday 17:15 to Tuesday 17:00, and Friday's ends at
the week's close. Nothing here is hard-coded: the week's open and close, the daily break and the
holidays all come from ``forex:`` in ``settings.yaml``, on the market's clock, so daylight saving
is handled by the timezone database.

``FxCalendar`` has the same interface as ``paper2prod.calendar.TradingCalendar``, plus
``session_of``: a moment on Sunday evening belongs to Monday's day, so "which day is it now"
can't be read off the date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from paper2prod.config import ConfigError, ForexSettings

_DAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def _hhmm(text: str) -> time:
    hours, minutes = text.split(":")
    return time(int(hours), int(minutes))


def _week_time(text: str) -> tuple[int, time]:
    day, clock = text.split(" ")
    return _DAYS[day], _hhmm(clock)


class FxCalendar:
    def __init__(self, forex: ForexSettings, *, display_timezone: str = "America/New_York") -> None:
        missing = [m for m in forex.missing() if m not in ("forex.pairs",)]
        if missing:
            raise ConfigError(
                "set these in config/settings.yaml before using forex: " + ", ".join(missing)
            )
        self.exchange = "forex"
        self.tz = ZoneInfo(forex.timezone)
        self.display_tz = ZoneInfo(display_timezone)
        self.open_day, self.open_time = _week_time(forex.week_open)
        self.close_day, self.close_time = _week_time(forex.week_close)
        self.break_start = _hhmm(forex.daily_break_start)
        self.break_end = _hhmm(forex.daily_break_end)
        self.roll = _hhmm(forex.roll_time)
        self.holidays = frozenset(forex.holidays)
        self.flatten_minutes = forex.flatten_lead_minutes
        # The first trading day of the week is the one that closes the day after the week opens.
        self.first_day = (self.open_day + 1) % 7
        days, d = [], self.first_day
        while True:
            days.append(d)
            if d == self.close_day:
                break
            d = (d + 1) % 7
            if len(days) > 7:
                raise ConfigError("forex.week_open and forex.week_close don't describe a week")
        self.weekdays = frozenset(days)

    @classmethod
    def from_settings(cls, settings) -> FxCalendar:
        return cls(settings.forex, display_timezone=settings.display_timezone)

    # --- the same interface as TradingCalendar ------------------------------------------------

    @property
    def exchange_tz(self) -> ZoneInfo:
        return self.tz

    def is_session(self, day: date) -> bool:
        return day.weekday() in self.weekdays and day not in self.holidays

    def sessions(self, start: date | str, end: date | str) -> list[date]:
        """Every forex day from start to end, inclusive."""
        a = date.fromisoformat(start) if isinstance(start, str) else start
        b = date.fromisoformat(end) if isinstance(end, str) else end
        return [
            a + timedelta(days=i)
            for i in range((b - a).days + 1)
            if self.is_session(a + timedelta(days=i))
        ]

    def _check(self, session: date) -> None:
        if not self.is_session(session):
            raise ValueError(f"{session} is not a forex day")

    def _at(self, day: date, clock: time) -> datetime:
        """That wall-clock time on the market's clock, as UTC. Daylight saving is the zone's."""
        return datetime.combine(day, clock, tzinfo=self.tz).astimezone(UTC)

    def open_close(self, session: date) -> tuple[datetime, datetime]:
        """The forex day's open and close as timezone-aware UTC datetimes."""
        self._check(session)
        before = session - timedelta(days=1)
        opens = self.open_time if session.weekday() == self.first_day else self.break_end
        closes = self.close_time if session.weekday() == self.close_day else self.break_start
        return self._at(before, opens), self._at(session, closes)

    def is_early_close(self, session: date) -> bool:
        self._check(session)
        return False  # a short day is a holiday setting here, not a calendar rule

    def flatten_time(self, session: date) -> datetime:
        """When forex positions must be flat: the close minus your lead time."""
        open_, close = self.open_close(session)
        return max(open_, close - timedelta(minutes=self.flatten_minutes))

    def previous_session(self, session: date) -> date:
        self._check(session)
        day = session - timedelta(days=1)
        while not self.is_session(day):
            day -= timedelta(days=1)
        return day

    def session_after(self, session: date, n: int = 1) -> date:
        if n < 1:
            raise ValueError("n must be at least 1")
        self._check(session)
        day = session
        for _ in range(n):
            day += timedelta(days=1)
            while not self.is_session(day):
                day += timedelta(days=1)
        return day

    def last_completed_session(self, now: datetime | None = None) -> date:
        """The most recent forex day whose close is in the past."""
        now = now or datetime.now(UTC)
        day = now.astimezone(self.tz).date()
        for candidate in reversed(self.sessions(day - timedelta(days=14), day)):
            if self.open_close(candidate)[1] <= now:
                return candidate
        raise ValueError("no completed forex day in the last 14 days")

    def to_display(self, ts: datetime) -> datetime:
        return ts.astimezone(self.display_tz)

    def to_exchange(self, ts: datetime) -> datetime:
        return ts.astimezone(self.tz)

    # --- forex only -------------------------------------------------------------------------------

    def session_of(self, ts: datetime) -> date | None:
        """The forex day a moment belongs to: the one that is open then, or None if the market
        is shut (the weekend, the daily break, a holiday)."""
        local = ts.astimezone(self.tz).date()
        for day in (local, local + timedelta(days=1)):
            if self.is_session(day):
                open_, close = self.open_close(day)
                if open_ <= ts < close:
                    return day
        return None

    def next_session(self, ts: datetime) -> date:
        """The forex day open at ``ts``, or the next one to open after it."""
        day = ts.astimezone(self.tz).date()
        for _ in range(21):
            if self.is_session(day) and ts < self.open_close(day)[1]:
                return day
            day += timedelta(days=1)
        raise ValueError("no forex day in the next three weeks: check forex.holidays")

    def roll_time(self, session: date) -> datetime:
        """When this forex day rolls into the next (a position held past it is carried)."""
        self._check(session)
        return self._at(session, self.roll)

    def at(self, session: date, clock: str) -> datetime:
        """A wall-clock time (HH:MM, market's clock) inside this forex day, as UTC: the evening
        before the close date if the time is after the day's opening time, else the close date."""
        self._check(session)
        t = _hhmm(clock)
        open_, close = self.open_close(session)
        for day in (session - timedelta(days=1), session):
            moment = self._at(day, t)
            if open_ <= moment <= close:
                return moment
        raise ValueError(f"{clock} is not inside the forex day {session}")

"""Exchange sessions, from an exchange calendar and never hard-coded.

Wraps ``exchange_calendars`` (XNYS by default) so the rest of the code asks one place for:
which days are sessions, when each opens and closes (early closes included), when intraday
positions must be flat, and how to show a time in the user's display timezone.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import cached_property
from zoneinfo import ZoneInfo

import exchange_calendars as xc
import pandas as pd

UTC = ZoneInfo("UTC")


class TradingCalendar:
    def __init__(
        self,
        exchange: str = "XNYS",
        *,
        flatten_minutes_before_close: int = 5,
        display_timezone: str = "America/New_York",
        start: str | date = "2000-01-01",
    ) -> None:
        if flatten_minutes_before_close < 1:
            raise ValueError("flatten_minutes_before_close must be at least 1")
        self.exchange = exchange
        self.flatten_minutes = flatten_minutes_before_close
        self.display_tz = ZoneInfo(display_timezone)
        self._start = pd.Timestamp(start)

    @classmethod
    def from_settings(cls, settings) -> TradingCalendar:
        return cls(
            settings.data.exchange_calendar,
            flatten_minutes_before_close=settings.flatten_minutes_before_close,
            display_timezone=settings.display_timezone,
        )

    @cached_property
    def _cal(self) -> xc.ExchangeCalendar:
        return xc.get_calendar(self.exchange, start=self._start)

    @property
    def exchange_tz(self) -> ZoneInfo:
        return ZoneInfo(str(self._cal.tz))

    @property
    def first_session(self) -> date:
        return self._cal.first_session.date()

    @property
    def last_session(self) -> date:
        return self._cal.last_session.date()

    def is_session(self, day: date) -> bool:
        return bool(self._cal.is_session(pd.Timestamp(day)))

    def sessions(self, start: date | str, end: date | str) -> list[date]:
        """Every session from start to end, inclusive."""
        return [ts.date() for ts in self._cal.sessions_in_range(start, end)]

    def _check(self, session: date) -> pd.Timestamp:
        ts = pd.Timestamp(session)
        if not self._cal.is_session(ts):
            raise ValueError(f"{session} is not a {self.exchange} session")
        return ts

    def open_close(self, session: date) -> tuple[datetime, datetime]:
        """Session open and close as timezone-aware UTC datetimes."""
        ts = self._check(session)
        return (
            self._cal.session_open(ts).to_pydatetime(),
            self._cal.session_close(ts).to_pydatetime(),
        )

    def is_early_close(self, session: date) -> bool:
        ts = self._check(session)
        return bool(ts in self._cal.early_closes)

    def flatten_time(self, session: date) -> datetime:
        """When intraday positions must be flat: close minus the configured minutes."""
        open_, close = self.open_close(session)
        return max(open_, close - timedelta(minutes=self.flatten_minutes))

    def previous_session(self, session: date) -> date:
        return self._cal.previous_session(self._check(session)).date()

    def session_after(self, session: date, n: int = 1) -> date:
        """The n-th session after ``session`` (which must itself be a session)."""
        if n < 1:
            raise ValueError("n must be at least 1")
        return self._cal.session_offset(self._check(session), n).date()

    def last_completed_session(self, now: datetime | None = None) -> date:
        """The most recent session whose close is in the past."""
        now = now or datetime.now(UTC)
        day = now.astimezone(self.exchange_tz).date()
        for candidate in reversed(self.sessions(day - timedelta(days=10), day)):
            if self.open_close(candidate)[1] <= now:
                return candidate
        raise ValueError("no completed session in the last 10 days")

    def to_display(self, ts: datetime) -> datetime:
        return ts.astimezone(self.display_tz)

    def to_exchange(self, ts: datetime) -> datetime:
        return ts.astimezone(self.exchange_tz)

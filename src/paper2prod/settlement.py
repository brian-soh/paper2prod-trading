"""Settled cash in a cash account: sale proceeds only become spendable once they settle.

A buy may use settled cash only. A sale's proceeds (after commission and fees) settle a fixed
number of sessions after the trade date: T+2 for trades before 2024-05-28, T+1 from then on,
when the SEC's shortened settlement cycle took effect (SEC Release 34-96930).

Settlement follows bank business days, not exchange sessions. On Columbus Day and Veterans Day
the exchange is open and banks are closed: trades happen, but nothing settles (DTCC's holiday
notices: "although there is no settlement, NSCC will be open to receive and process trades").
Those two days are skipped when counting the lag, so cash is never released a day early.
Every other bank holiday is an exchange holiday too, and the exchange calendar covers it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from paper2prod.calendar import TradingCalendar

T_PLUS_1_FROM = date(2024, 5, 28)
ZERO = Decimal(0)


def is_bank_holiday_session(day: date) -> bool:
    """Whether banks are closed on a day the exchange trades: Columbus Day or Veterans Day.

    Columbus Day is the second Monday of October. Veterans Day is November 11; on a Sunday
    banks observe it on the Monday, and on a Saturday no weekday is taken.
    """
    if day.month == 10:
        return day.weekday() == 0 and 8 <= day.day <= 14
    if day.month == 11:
        return (day.day == 11 and day.weekday() < 5) or (day.day == 12 and day.weekday() == 0)
    return False


def settlement_lag(trade_date: date) -> int:
    """Sessions from trade date to settlement: 2 before 2024-05-28, 1 from then on."""
    return 1 if trade_date >= T_PLUS_1_FROM else 2


@dataclass
class SettledCash:
    """Tracks settled and unsettled USD cash through a run."""

    calendar: TradingCalendar
    settled: Decimal
    pending: list[tuple[date, Decimal]] = field(default_factory=list)

    @property
    def unsettled(self) -> Decimal:
        return sum((amount for _, amount in self.pending), ZERO)

    @property
    def total(self) -> Decimal:
        return self.settled + self.unsettled

    def settle_date(self, trade_date: date) -> date:
        """The settlement date: the lag counted in sessions on which banks are open."""
        left, day = settlement_lag(trade_date), trade_date
        while left:
            day = self.calendar.session_after(day, 1)
            if not is_bank_holiday_session(day):
                left -= 1
        return day

    def roll(self, session: date) -> None:
        """Release every amount due on or before ``session`` (call at each session's open)."""
        due = [(d, a) for d, a in self.pending if d <= session]
        if due:
            self.settled += sum((a for _, a in due), ZERO)
            self.pending = [(d, a) for d, a in self.pending if d > session]

    def on_buy(self, cost: Decimal) -> None:
        """A buy filled: ``cost`` is price x shares plus commission, paid from settled cash."""
        self.settled -= cost

    def on_sell(self, trade_date: date, proceeds: Decimal) -> None:
        """A sale filled: ``proceeds`` (after commission and fees) settle later."""
        self.pending.append((self.settle_date(trade_date), proceeds))


@dataclass
class PlainCash:
    """Cash with no settlement, for research-only *replication mode* (the paper's own version).

    Replication mode replicates a paper's rules, shorts included, to compare with its numbers. It is
    never tradable: there is no settlement and no cash-account rule, so proceeds are
    spendable at once. Same interface as ``SettledCash``.
    """

    settled: Decimal

    @property
    def unsettled(self) -> Decimal:
        return ZERO

    @property
    def total(self) -> Decimal:
        return self.settled

    def roll(self, session: date) -> None:
        pass

    def on_buy(self, cost: Decimal) -> None:
        self.settled -= cost

    def on_sell(self, trade_date: date, proceeds: Decimal) -> None:
        self.settled += proceeds

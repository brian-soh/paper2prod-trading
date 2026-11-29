"""The forex week from config, and forex data: quotes, the bars built from them, synthetic
data and the IBKR history fetch (against a fake session)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from typer.testing import CliRunner

from paper2prod.cli import app as cli_app
from paper2prod.config import ConfigError, ForexSettings
from paper2prod.data.manifest import load_manifest
from paper2prod.fx import data as fxd
from paper2prod.fx.calendar import FxCalendar

from . import fx_helpers as fx
from .fx_helpers import DAY, EURUSD, USDCAD

# --- the calendar ---------------------------------------------------------------------------------


def test_a_forex_day_is_named_by_the_date_it_closes_on():
    cal = fx.fx_calendar()
    monday, tuesday, friday = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 4)
    assert cal.open_close(monday) == (  # Sunday 17:15 to Monday 17:00, New York (UTC-5)
        datetime(2026, 11, 29, 22, 15, tzinfo=UTC),
        datetime(2026, 11, 30, 22, 0, tzinfo=UTC),
    )
    assert cal.open_close(tuesday)[0] == datetime(2026, 11, 30, 22, 15, tzinfo=UTC)
    assert cal.open_close(friday)[1] == datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    assert cal.sessions("2026-11-28", "2026-12-07") == [
        date(2026, 11, 30) + timedelta(days=i) for i in range(5)
    ] + [date(2026, 12, 7)]
    assert not cal.is_session(date(2026, 11, 28)) and not cal.is_session(date(2026, 11, 29))
    assert cal.previous_session(monday) == date(2026, 11, 27)
    assert cal.session_after(friday) == date(2026, 12, 7) and cal.session_after(monday, 2) == (
        date(2026, 12, 2)
    )


def test_daylight_saving_moves_the_utc_times_not_the_new_york_ones():
    cal = fx.fx_calendar()
    winter, summer = cal.open_close(date(2026, 3, 6)), cal.open_close(date(2026, 3, 10))
    assert winter[1].hour == 22 and summer[1].hour == 21  # 17:00 New York either way
    for day in (date(2026, 3, 6), date(2026, 3, 9), date(2026, 3, 10), date(2026, 11, 2)):
        open_, close = cal.open_close(day)
        assert cal.to_exchange(close).strftime("%H:%M") == "17:00"
        assert cal.to_exchange(open_).strftime("%H:%M") == "17:15"
    # The Monday after the clocks go forward is an hour shorter in UTC terms, not in local ones.
    spring = cal.open_close(date(2026, 3, 9))
    assert (spring[1] - spring[0]) == timedelta(hours=23, minutes=45)


def test_which_day_a_moment_belongs_to():
    cal = fx.fx_calendar()
    assert cal.session_of(datetime(2026, 11, 29, 23, 0, tzinfo=UTC)) == date(2026, 11, 30)
    assert cal.session_of(datetime(2026, 11, 30, 21, 59, tzinfo=UTC)) == date(2026, 11, 30)
    assert cal.session_of(datetime(2026, 11, 30, 22, 5, tzinfo=UTC)) is None  # the daily break
    assert cal.session_of(datetime(2026, 11, 30, 22, 15, tzinfo=UTC)) == date(2026, 12, 1)
    assert cal.session_of(datetime(2026, 11, 28, 12, 0, tzinfo=UTC)) is None  # Saturday
    assert cal.next_session(datetime(2026, 11, 28, 12, 0, tzinfo=UTC)) == date(2026, 11, 30)
    assert cal.next_session(datetime(2026, 11, 30, 22, 5, tzinfo=UTC)) == date(2026, 12, 1)
    assert cal.last_completed_session(datetime(2026, 11, 30, 12, 0, tzinfo=UTC)) == date(
        2026, 11, 27
    )
    assert cal.at(date(2026, 11, 30), "20:00") == datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
    assert cal.at(date(2026, 11, 30), "03:00") == datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
    with pytest.raises(ValueError):
        cal.at(date(2026, 11, 30), "17:05")  # inside the break: in no forex day


def test_holidays_and_the_flatten_lead_come_from_config():
    cal = fx.fx_calendar(holidays=["2026-12-25"], flatten_lead_minutes=90)
    assert not cal.is_session(date(2026, 12, 25))
    assert cal.session_after(date(2026, 12, 24)) == date(2026, 12, 28)
    close = cal.open_close(date(2026, 12, 1))[1]
    assert cal.flatten_time(date(2026, 12, 1)) == close - timedelta(minutes=90)
    assert cal.roll_time(date(2026, 12, 1)) == close
    with pytest.raises(ValueError):
        cal.open_close(date(2026, 12, 25))


def test_nothing_about_the_week_is_assumed_when_config_is_blank():
    blank = ForexSettings()
    assert blank.missing() == [
        "forex.pairs",
        "forex.week_open",
        "forex.week_close",
        "forex.daily_break_start",
        "forex.daily_break_end",
        "forex.roll_time",
        "forex.flatten_lead_minutes",
    ]
    with pytest.raises(ConfigError, match=r"forex\.week_open"):
        FxCalendar(blank)
    for bad in (
        {"week_open": "Sunday 17:15"},
        {"week_close": "Fri 5pm"},
        {"daily_break_start": "17:30"},  # after its end
        {"roll_time": "18:00"},  # outside the break
        {"pairs": ["EURUSD"]},
        {"pairs": ["EUR/USD", "EUR.USD"]},
        {"timezone": "Mars/Olympus"},
        {"flatten_lead_minutes": 0},
    ):
        with pytest.raises(ValueError):
            fx.forex(**bad)


def test_the_calendar_is_not_the_librarys_24_5_calendar():
    """The library's "24/5" runs midnight to midnight UTC, Monday to Friday: not the forex week."""
    import exchange_calendars as xc

    lib = xc.get_calendar("24/5")
    cal = fx.fx_calendar()
    monday = date(2024, 5, 20)
    assert lib.session_open(monday.isoformat()).hour == 0
    assert cal.open_close(monday)[0] == datetime(2024, 5, 19, 21, 15, tzinfo=UTC)  # Sunday evening


# --- quotes, and the bars built from them ---------------------------------------------------------


class BarCatcher(Actor):
    def __init__(self, bar_types):
        super().__init__()
        self.bar_types = bar_types
        self.bars = {str(bt): [] for bt in bar_types}

    def on_start(self):
        for bt in self.bar_types:
            self.subscribe_bars(bt)

    def on_bar(self, bar):
        self.bars[str(bar.bar_type)].append(bar)


def test_the_platform_rebuilds_each_minutes_bid_and_ask_bars_from_the_quotes(tmp_path):
    """Correction 8: 1-minute bid and ask bars are built inside the platform from quote ticks.
    They must come out with the open, high, low and close the source minute had."""
    cal = fx.fx_calendar()
    _session, minutes = next(fxd.generate_fx(fx.synth(start=DAY, end=DAY), cal))
    quotes = fxd.quotes_from_minutes(EURUSD, minutes)
    assert len(quotes) == 4 * len(minutes) == 4 * 1425
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR", bypass_logging=True))
    )
    engine.add_venue(
        Venue("IDEALPRO"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1_000_000, USD)],
    )
    engine.add_instrument(fxd.make_fx_pair(EURUSD, tick=Decimal("0.00005")))
    engine.add_data(quotes)
    catcher = BarCatcher([fxd.fx_bar_type(EURUSD, "BID"), fxd.fx_bar_type(EURUSD, "ASK")])
    engine.add_actor(catcher)
    engine.run()
    for side, index in (("BID", "bid"), ("ASK", "ask")):
        bars = catcher.bars[str(fxd.fx_bar_type(EURUSD, side))]
        assert len(bars) >= len(minutes) - 1
        for bar, minute in zip(bars, minutes, strict=False):
            want = getattr(minute, index)
            got = tuple(x.as_decimal() for x in (bar.open, bar.high, bar.low, bar.close))
            assert got == want and bar.ts_event == (minute.start + 60) * fxd.NS
    engine.dispose()


def test_a_minute_whose_bid_is_above_its_ask_is_dropped():
    good = fxd.MinuteQuote(60, (Decimal("1.1"),) * 4, (Decimal("1.1001"),) * 4)
    crossed = fxd.MinuteQuote(120, (Decimal("1.2"),) * 4, (Decimal("1.1"),) * 4)
    zero = fxd.MinuteQuote(180, (Decimal("0"),) * 4, (Decimal("1.1"),) * 4)
    quotes = fxd.quotes_from_minutes(EURUSD, [good, crossed, zero])
    assert len(quotes) == 4 and all(q.ts_event // fxd.NS < 120 for q in quotes)


def test_the_price_step_comes_from_the_contract_never_from_a_guess():
    inst = fxd.make_fx_pair(EURUSD, tick=Decimal("0.00005"))
    assert str(inst.id) == "EUR/USD.IDEALPRO" and str(inst.price_increment) == "0.00005"
    assert inst.size_precision == 0 and inst.base_currency.code == "EUR"
    assert inst.quote_currency.code == "USD"
    for bad in (Decimal(0), Decimal("0.000001"), Decimal("-0.0001")):
        with pytest.raises(fxd.FxDataError):
            fxd.make_fx_pair(EURUSD, tick=bad)


# --- synthetic ------------------------------------------------------------------------------------


def test_synthetic_forex_is_seeded_stays_in_the_forex_week_and_is_marked(tmp_path):
    cal = fx.fx_calendar()
    a = [m for _d, ms in fxd.generate_fx(fx.synth(), cal) for m in ms]
    b = [m for _d, ms in fxd.generate_fx(fx.synth(), cal) for m in ms]
    other = [m for _d, ms in fxd.generate_fx(fx.synth(seed=99), cal) for m in ms]
    assert a == b and a != other
    for m in a[:: len(a) // 200]:
        moment = datetime.fromtimestamp(m.start, tz=UTC)
        assert cal.session_of(moment) is not None  # never in the weekend or the daily break
        assert all(bid < ask for bid, ask in zip(m.bid, m.ask, strict=True))
        assert all(p % Decimal("0.00005") == 0 for p in (*m.bid, *m.ask))
    path = fx.build(tmp_path / "fx", fx.synth(), fx.synth(USDCAD))
    manifest = load_manifest(path)
    assert manifest.synthetic and [e.symbols for e in manifest.entries] == [
        ["EUR/USD"],
        ["USD/CAD"],
    ]
    assert fxd.read_fx_instrument(path, USDCAD).quote_currency.code == "CAD"
    open_, close = cal.open_close(DAY)
    assert len(fxd.read_fx_quotes(path, EURUSD, open_, close)) == 5700
    with pytest.raises(fxd.FxDataError):
        fxd.read_fx_instrument(path, fx.Pair.parse("GBP/USD"))


def test_the_planted_effect_is_there_only_when_asked_for():
    cal = fx.fx_calendar()

    def follow_through(effect):
        cfg = fx.synth(start=date(2024, 1, 1), end=date(2024, 6, 28), effect=Decimal(effect))
        same = 0
        days = 0
        for _d, ms in fxd.generate_fx(cfg, cal):
            mid = [float(m.bid[3] + m.ask[3]) / 2 for m in ms]
            lead = mid[cfg.anchor + cfg.lead - 1] - mid[cfg.anchor - 1]
            follow = mid[cfg.anchor + cfg.lead + cfg.follow - 1] - mid[cfg.anchor + cfg.lead - 1]
            same += (lead > 0) == (follow > 0)
            days += 1
        return same / days

    assert follow_through("3") > 0.75  # the planted edge
    assert 0.38 < follow_through("0") < 0.62  # none


# --- IBKR history (a fake session) ----------------------------------------------------------------


class FakeHistory:
    def __init__(self, cal):
        self.cal = cal
        self.requests = []

    def fx_contract(self, base, quote):
        return {"min_tick": 5e-05, "con_id": 12087792}

    def fx_bars(self, base, quote, *, what, end, duration):
        self.requests.append((what, end, duration))
        day = self.cal.session_of(end - timedelta(minutes=5))
        open_, close = self.cal.open_close(day)
        n = int((close - open_).total_seconds() // 60)
        px = 1.09 if what == "BID" else 1.0901
        rows = [
            {"time": str(int(open_.timestamp()) + i * 60), "open": px, "high": px + 0.0002}
            | {"low": px - 0.0002, "close": px, "volume": "-1"}
            for i in range(n)
        ]
        # IBKR also returns a little of the day before: it must not land in this day.
        rows.insert(0, {**rows[0], "time": str(int(open_.timestamp()) - 3600)})
        return rows


def test_history_is_fetched_a_forex_day_at_a_time_into_the_real_catalog(tmp_path):
    cal = fx.fx_calendar()
    plan = fxd.plan_fetch(EURUSD, date(2024, 5, 20), date(2024, 5, 22), cal)
    assert (len(plan.days), plan.requests) == (3, 6)
    assert "6 requests" in plan.describe() and "charges nothing" in plan.describe()
    session, slept = FakeHistory(cal), []
    manifest = fxd.fetch_fx_history(
        session, EURUSD, plan, cal, tmp_path / "real", sleep=slept.append
    )
    assert [r[0] for r in session.requests] == ["BID", "ASK"] * 3 and len(slept) == 6
    assert not manifest.synthetic and manifest.entries[0].source == "ibkr"
    assert manifest.entries[0].records == 3 * 1425 * 4
    assert str(fxd.read_fx_instrument(tmp_path / "real", EURUSD).price_increment) == "0.00005"
    # A second fetch adds an entry; it never replaces the catalog.
    more = fxd.plan_fetch(EURUSD, date(2024, 5, 23), date(2024, 5, 23), cal)
    again = fxd.fetch_fx_history(session, EURUSD, more, cal, tmp_path / "real", sleep=slept.append)
    assert len(again.entries) == 2


def test_real_data_never_goes_into_the_synthetic_catalog(tmp_path):
    cal = fx.fx_calendar()
    path = fx.build(tmp_path / "fx")
    plan = fxd.plan_fetch(EURUSD, DAY, DAY, cal)
    with pytest.raises(fxd.FxDataError, match="synthetic"):
        fxd.fetch_fx_history(FakeHistory(cal), EURUSD, plan, cal, path, sleep=lambda s: None)


# --- CLI ------------------------------------------------------------------------------------------


def test_cli_makes_synthetic_forex_and_refuses_until_the_week_is_set(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = fx.fx_settings(tmp_path)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: settings)
    args = ["data", "fx-synth", "--start", "2024-05-20", "--end", "2024-05-22"]
    res = CliRunner().invoke(cli_app, args)
    assert res.exit_code == 0 and "SYNTHETIC" in res.output and "USD/CAD" in res.output
    assert load_manifest(settings.forex.synthetic_catalog_path).synthetic
    assert CliRunner().invoke(cli_app, [*args, "--pair", "GBP/USD"]).exit_code == 1
    blank = fx.fx_settings(tmp_path, forex={"week_open": None})
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: blank)
    res = CliRunner().invoke(cli_app, args)
    assert res.exit_code == 1 and "forex.week_open" in res.output

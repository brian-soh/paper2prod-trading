"""Load and validate the YAML files in ``config/``.

Personal values (timezone, currency, account type, usernames) live in config, never in code.
Money and rates are ``Decimal``. Config files must write them as quoted strings, because YAML
reads an unquoted ``0.005`` as a float, and a float can't hold an exact money value.
"""

from __future__ import annotations

import os
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

__all__ = [
    "BacktestSettings",
    "ConfigError",
    "CostsConfig",
    "ResearchSettings",
    "Settings",
    "config_dir",
    "load_costs",
    "load_settings",
]


class ConfigError(Exception):
    """A config file is missing, unreadable or invalid."""


def _to_decimal(value: Any) -> Any:
    """Accept str, int or Decimal; reject floats so money is never rounded on load."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("expected a decimal number, got a boolean")
    if isinstance(value, float):
        raise ValueError(
            f'write money and rates as quoted strings (e.g. "{value}"), not bare numbers: '
            "YAML reads them as floats, which can't hold exact decimal values"
        )
    if isinstance(value, int | str | Decimal):
        try:
            result = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"{value!r} is not a decimal number") from exc
        if not result.is_finite():
            raise ValueError(f"{value!r} is not a finite decimal number")
        return result
    raise ValueError(f"expected a decimal number, got {type(value).__name__}")


Money = Annotated[Decimal, BeforeValidator(_to_decimal)]
"""A money amount. Always ``Decimal``; floats are rejected."""

Rate = Annotated[Decimal, BeforeValidator(_to_decimal)]
"""A fraction such as 0.01 for 1%. Always ``Decimal``; floats are rejected."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- settings.yaml -------------------------------------------------------------------------


# The two paper ports. The live ones (4001, 7496) aren't built until phase 3.
PAPER_PORT = 4002  # IB Gateway, the default
TWS_PAPER_PORT = 7497  # Trader Workstation
PAPER_PORTS = (PAPER_PORT, TWS_PAPER_PORT)
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class IbkrClientIds(_Strict):
    """One IBKR client ID per connection, so each can be told apart (and cancelled) by IBKR."""

    node: int = Field(default=1, ge=0, le=32767)
    kill: int = Field(default=2, ge=0, le=32767)
    check: int = Field(default=9, ge=0, le=32767)
    fx_node: int = Field(default=3, ge=0, le=32767)  # the forex node, a separate process

    @model_validator(mode="after")
    def _distinct(self) -> IbkrClientIds:
        ids = [self.node, self.kill, self.check, self.fx_node]
        if len(set(ids)) != len(ids):
            raise ValueError("node, kill, check and fx_node need different client IDs")
        return self


class IbkrPaperSettings(_Strict):
    """The IBKR paper account, through our IB Gateway container or Trader Workstation on this
    machine (127.0.0.1 only)."""

    host: str = "127.0.0.1"
    port: int = PAPER_PORT
    client_ids: IbkrClientIds = Field(default_factory=IbkrClientIds)
    account_id: str | None = Field(
        default=None, description="Your paper account ID (starts with DU); checked against IBKR."
    )
    restart_time: str | None = Field(
        default=None, description="IBC's daily Gateway restart, HH:MM in display_timezone."
    )

    @field_validator("host")
    @classmethod
    def _local(cls, v: str) -> str:
        if v not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("the gateway is only reached on this machine: use 127.0.0.1")
        return v

    @field_validator("port")
    @classmethod
    def _paper_port(cls, v: int) -> int:
        if v not in PAPER_PORTS:
            raise ValueError(
                f"only the paper ports are allowed: {PAPER_PORT} (IB Gateway) or "
                f"{TWS_PAPER_PORT} (Trader Workstation); live is phase 3"
            )
        return v

    @field_validator("account_id")
    @classmethod
    def _paper_account(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"DU[A-Z0-9]+", v):
            raise ValueError("an IBKR paper account ID starts with DU")
        return v

    @field_validator("restart_time")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v is not None and not _HHMM.fullmatch(v):
            raise ValueError("use 24-hour HH:MM, e.g. 23:45")
        return v


class IbkrSettings(_Strict):
    paper: IbkrPaperSettings = Field(default_factory=IbkrPaperSettings)

    @model_validator(mode="before")
    @classmethod
    def _no_live(cls, data):
        if isinstance(data, dict) and "live" in data:
            raise ValueError(
                "ibkr.live isn't supported: live trading needs a Gate 2 promotion, P2P_ENV=live "
                "and live.enabled, and is built in phase 3"
            )
        return data

    manual_username: str | None = Field(
        default=None,
        description=(
            "Your second IBKR username, for IBKR Mobile when the bot can't be reached. "
            "Signing in with the bot's username would disconnect IB Gateway."
        ),
    )


class DataSettings(_Strict):
    catalog_path: Path = Field(
        default=Path("data/catalog"), description="Catalog of real market data (Databento)."
    )
    synthetic_catalog_path: Path = Field(
        default=Path("data/catalog-synthetic"),
        description="Catalog of generated bars, kept apart so it never mixes with real data.",
    )
    raw_path: Path = Field(
        default=Path("data/raw"),
        description="Downloaded Databento files, kept so reloads are free.",
    )
    dataset: str = Field(
        default="XNAS.ITCH",
        description="Databento dataset. XNAS.ITCH (Nasdaq TotalView) has history from 2018-05-01.",
    )
    symbols: list[str] = Field(default_factory=lambda: ["SPY"], min_length=1)
    schemas: list[str] = Field(default_factory=lambda: ["ohlcv-1m", "bbo-1m"], min_length=1)
    history_start: str = Field(default="2018-05-01", pattern=r"^\d{4}-\d{2}-\d{2}$")
    exchange_calendar: str = Field(default="XNYS")

    @field_validator("schemas")
    @classmethod
    def _known_schemas(cls, value: list[str]) -> list[str]:
        allowed = {"ohlcv-1m", "bbo-1m"}
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"unsupported schemas {unknown}; supported: {sorted(allowed)}")
        return value


class ResearchSettings(_Strict):
    library_path: Path = Field(
        default=Path("library"),
        description="Folder holding one sub-folder per paper. Keep it out of any public repo.",
    )
    seeds_path: Path = Field(default=Path("seeds"), description="Folder of seed paper lists.")
    max_pdf_mb: int = Field(default=100, ge=1, le=2000)
    strategies_path: Path = Field(
        default=Path("strategies"),
        description="Your own strategies, one folder each. Gitignored; can be a private repo.",
    )
    db_path: Path = Field(
        default=Path("data/paper2prod.db"),
        description="SQLite file holding every backtest run.",
    )


class BacktestSettings(_Strict):
    starting_cash: Money | None = Field(
        default=None,
        description="Cash a backtest starts with, in USD. Required before any backtest runs.",
    )

    @field_validator("starting_cash")
    @classmethod
    def _positive(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and value <= 0:
            raise ValueError("starting_cash must be more than 0")
        return value


class NodePaperSettings(_Strict):
    orders: bool = Field(
        default=False,
        description=(
            "False: shadow mode, nothing is sent to IBKR. True: promoted strategies that have "
            "finished their shadow sessions send orders to the paper account."
        ),
    )


class NodeSettings(_Strict):
    """The trading node (paper account only). The three values below are yours to choose;
    the node refuses to start while any of them is unset."""

    paper: NodePaperSettings = Field(default_factory=NodePaperSettings)
    shadow_sessions_required: int | None = Field(
        default=None,
        ge=1,
        le=250,
        description=(
            "Clean shadow sessions on real-time data a strategy needs, at its promoted code, "
            "before it may send paper orders."
        ),
    )
    max_clock_drift_seconds: Rate | None = Field(
        default=None, description="Largest gap allowed between this machine's clock and IBKR's."
    )
    flatten_grace_seconds: int | None = Field(
        default=None,
        ge=1,
        le=240,
        description=(
            "Seconds after flatten time before the node itself cancels and sells whatever a "
            "strategy still holds."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _no_live(cls, data):
        if isinstance(data, dict) and "live" in data:
            raise ValueError("node.live isn't supported: the node trades the paper account only")
        return data

    @field_validator("max_clock_drift_seconds")
    @classmethod
    def _drift(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not (1 <= v <= 60):
            # IBKR reports its time in whole seconds, so a tighter limit could never pass.
            raise ValueError("must be between 1 and 60 seconds")
        return v

    def missing(self) -> list[str]:
        names = ("shadow_sessions_required", "max_clock_drift_seconds", "flatten_grace_seconds")
        return [f"node.{n}" for n in names if getattr(self, n) is None]


class AlertSettings(_Strict):
    """Phone alerts through ntfy. The server and topic are secrets in ``.env``; these two
    timings are yours to choose, and the alerter refuses to start while either is unset."""

    heartbeat_critical_seconds: int | None = Field(
        default=None,
        ge=5,
        le=3600,
        description=(
            "During an open session, how long the node's heartbeat may be silent before a "
            "critical 'heartbeat lost' alert."
        ),
    )
    critical_repeat_seconds: int | None = Field(
        default=None,
        ge=10,
        le=3600,
        description="How often a critical alert repeats until you acknowledge it.",
    )
    max_messages_per_day: int | None = Field(
        default=None,
        ge=10,
        le=100000,
        description=(
            "Optional. Your ntfy server's daily message limit. Near it, info and warning "
            "alerts stop so that critical ones still get through."
        ),
    )

    def missing(self) -> list[str]:
        names = ("heartbeat_critical_seconds", "critical_repeat_seconds")
        return [f"alerts.{n}" for n in names if getattr(self, n) is None]


_WEEK_TIME = re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([01]\d|2[0-3]):[0-5]\d$")


class ForexSettings(_Strict):
    """Spot forex (paper account only). The market's week is yours to describe: it comes from
    your broker's published hours, not from code. Forex commands refuse to run while any of
    the values marked "yours to set" is null. Every time here is on the market's clock
    (``timezone``, New York by convention), which handles daylight saving."""

    pairs: list[str] = Field(
        default_factory=list, description="Pairs the platform may use, e.g. [EUR/USD, USD/CAD]."
    )
    timezone: str = Field(
        default="America/New_York",
        description="The clock every forex time below is written in.",
    )
    week_open: str | None = Field(
        default=None, description='When the trading week opens, e.g. "Sun 17:15". Yours to set.'
    )
    week_close: str | None = Field(
        default=None, description='When the trading week closes, e.g. "Fri 17:00". Yours to set.'
    )
    daily_break_start: str | None = Field(
        default=None, description='Start of the daily break, HH:MM, e.g. "17:00". Yours to set.'
    )
    daily_break_end: str | None = Field(
        default=None, description='End of the daily break, HH:MM, e.g. "17:15". Yours to set.'
    )
    roll_time: str | None = Field(
        default=None,
        description=(
            "When one forex day rolls into the next (positions held past it are carried a "
            'day), HH:MM, e.g. "17:00". Yours to set.'
        ),
    )
    holidays: list[date] = Field(
        default_factory=list,
        description="Dates (on the market's clock) whose forex day does not trade.",
    )
    flatten_lead_minutes: int | None = Field(
        default=None,
        ge=1,
        le=720,
        description=(
            "Minutes before the day's close by which every forex position must be flat. "
            "Yours to set; be generous (see guide/forex.md)."
        ),
    )
    starting_cash: Money | None = Field(
        default=None,
        gt=0,
        description=(
            "What a forex backtest starts with, in base_currency. Yours to set before any "
            "forex backtest runs."
        ),
    )
    margin_rate: Rate | None = Field(
        default=None,
        description=(
            "The share of a forex position's value your broker holds as margin, e.g. 0.05. "
            "An entry that would need more margin than the account's equity is blocked. "
            "Yours to set, from your broker's margin page."
        ),
    )
    paper_orders: bool = Field(
        default=False,
        description=(
            "Whether the forex node may send orders to the PAPER account once its strategies "
            "have finished their shadow sessions. Separate from node.paper.orders: turning "
            "stock paper orders on never turns forex ones on."
        ),
    )
    catalog_path: Path = Field(default=Path("data/catalog-fx"))
    synthetic_catalog_path: Path = Field(default=Path("data/catalog-fx-synthetic"))

    @field_validator("pairs")
    @classmethod
    def _pairs(cls, v: list[str]) -> list[str]:
        out = []
        for text in v:
            m = re.fullmatch(r"([A-Z]{3})[/.]([A-Z]{3})", str(text).strip().upper())
            if not m or m.group(1) == m.group(2):
                raise ValueError(f"{text!r} isn't a currency pair: write it like EUR/USD")
            out.append(f"{m.group(1)}/{m.group(2)}")
        if len(set(out)) != len(out):
            raise ValueError("each pair once")
        return out

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"{v!r} is not an IANA timezone name") from exc
        return v

    @field_validator("week_open", "week_close")
    @classmethod
    def _week_time(cls, v: str | None) -> str | None:
        if v is not None and not _WEEK_TIME.fullmatch(v):
            raise ValueError('write a weekday and a 24-hour time, e.g. "Sun 17:15"')
        return v

    @field_validator("daily_break_start", "daily_break_end", "roll_time")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v is not None and not _HHMM.fullmatch(v):
            raise ValueError("use 24-hour HH:MM, e.g. 17:00")
        return v

    @model_validator(mode="after")
    def _roll_in_the_break(self) -> ForexSettings:
        a, b, r = self.daily_break_start, self.daily_break_end, self.roll_time
        if a and b and a >= b:
            raise ValueError("daily_break_start must be before daily_break_end")
        if a and b and r and not (a <= r <= b):
            raise ValueError("roll_time must fall inside the daily break")
        if self.week_close and r and self.week_close.split(" ")[1] > r:
            raise ValueError("week_close can't be later in the day than roll_time")
        return self

    def missing(self) -> list[str]:
        names = (
            "week_open",
            "week_close",
            "daily_break_start",
            "daily_break_end",
            "roll_time",
            "flatten_lead_minutes",
        )
        out = [f"forex.{n}" for n in names if getattr(self, n) is None]
        if not self.pairs:
            out.insert(0, "forex.pairs")
        return out


class MonitorSettings(_Strict):
    """The monitor web app (`p2p monitor`). It listens on 127.0.0.1 only; `tailscale serve`
    publishes it inside your own tailnet."""

    hostname: str | None = Field(
        default=None,
        description=(
            "This machine's name in your tailnet, e.g. laptop.tail1234.ts.net. Leave null to "
            "use the monitor from this machine's own browser only."
        ),
    )
    port: int = Field(
        default=8100, ge=1024, le=65535, description="For this machine's own browser."
    )
    serve_port: int = Field(
        default=8101,
        ge=1024,
        le=65535,
        description=(
            "A second port on 127.0.0.1, only for `tailscale serve`. Every request on it must "
            "carry a signed-in Tailscale user."
        ),
    )
    allowed_users: list[str] = Field(
        default_factory=list,
        description=(
            "The Tailscale logins (e.g. you@example.com) that may use the monitor from the "
            "tailnet. Required with hostname: being in the tailnet is not enough by itself."
        ),
    )
    heartbeat_stale_seconds: int | None = Field(
        default=None,
        ge=2,
        le=3600,
        description=(
            "Seconds without a heartbeat before the monitor greys its numbers out as stale. "
            "Yours to choose; the monitor refuses to start while it is unset."
        ),
    )

    @field_validator("hostname")
    @classmethod
    def _tailnet_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", v):
            raise ValueError("use the machine's full tailnet name, e.g. laptop.tail1234.ts.net")
        if not v.endswith(".ts.net"):
            raise ValueError(
                "only a Tailscale name ending in .ts.net is accepted: the monitor is published "
                "with `tailscale serve`, inside your tailnet, never on the public internet"
            )
        return v

    @field_validator("allowed_users")
    @classmethod
    def _logins(cls, v: list[str]) -> list[str]:
        out = [u.strip().lower() for u in v]
        if any(not re.fullmatch(r"[!-~]{3,100}", u) for u in out):
            raise ValueError("each entry is a Tailscale login, e.g. you@example.com")
        return out

    @model_validator(mode="after")
    def _ports_differ(self) -> MonitorSettings:
        if self.port == self.serve_port:
            raise ValueError("monitor.port and monitor.serve_port must differ")
        return self

    def missing(self) -> list[str]:
        out = (
            [] if self.heartbeat_stale_seconds is not None else ["monitor.heartbeat_stale_seconds"]
        )
        if self.hostname and not self.allowed_users:
            out.append("monitor.allowed_users")
        return out


class Settings(_Strict):
    display_timezone: str = Field(
        description="IANA timezone for showing times, e.g. America/Vancouver."
    )
    base_currency: str = Field(description="Your IBKR account's base currency, e.g. CAD or USD.")
    account_type: Literal["cash", "margin"] = "cash"
    flatten_minutes_before_close: int = Field(default=5, ge=1, le=60)
    ibkr: IbkrSettings = Field(default_factory=IbkrSettings)
    data: DataSettings = Field(default_factory=DataSettings)
    research: ResearchSettings = Field(default_factory=ResearchSettings)
    backtest: BacktestSettings = Field(default_factory=BacktestSettings)
    node: NodeSettings = Field(default_factory=NodeSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    monitor: MonitorSettings = Field(default_factory=MonitorSettings)
    forex: ForexSettings = Field(default_factory=ForexSettings)

    @model_validator(mode="before")
    @classmethod
    def _no_live(cls, data):
        if isinstance(data, dict) and "live" in data:
            raise ValueError(
                "a live section isn't supported: live trading needs a Gate 2 promotion, "
                "P2P_ENV=live and live.enabled, and is built in phase 3"
            )
        return data

    @field_validator("display_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"{value!r} is not an IANA timezone name") from exc
        return value

    @field_validator("base_currency")
    @classmethod
    def _valid_currency(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError(f"{value!r} is not a 3-letter ISO currency code such as USD or CAD")
        return value

    @field_validator("account_type")
    @classmethod
    def _margin_not_built(cls, value: str) -> str:
        if value == "margin":
            raise ValueError(
                "account_type 'margin' isn't supported yet. Only 'cash' is implemented: its "
                "settled-cash rules are what the risk layer enforces"
            )
        return value


# --- costs.yaml ----------------------------------------------------------------------------
# Every value comes from your IBKR account's commission page; none are guessed in code.
# A missing value only matters when a backtest needs it: costs.py says which one is missing.


def _non_negative(v: Decimal | None) -> Decimal | None:
    # A negative commission or fee would be paid to you: never what IBKR's page says.
    if v is not None and v < 0:
        raise ValueError("can't be negative")
    return v


class FixedSchedule(_Strict):
    per_share: Money | None = None
    min_per_order: Money | None = None
    max_pct_of_trade: Rate | None = None

    @field_validator("per_share", "min_per_order", "max_pct_of_trade")
    @classmethod
    def _not_negative(cls, v: Decimal | None) -> Decimal | None:
        return _non_negative(v)


class Tier(_Strict):
    up_to_shares_per_month: int | None = Field(
        default=None, ge=1, description="Upper bound of this tier; null for the last tier."
    )
    per_share: Money

    @field_validator("per_share")
    @classmethod
    def _not_negative(cls, v: Decimal | None) -> Decimal | None:
        return _non_negative(v)


class TieredSchedule(_Strict):
    tiers: list[Tier] = Field(default_factory=list)
    min_per_order: Money | None = None
    max_pct_of_trade: Rate | None = None
    pass_through_per_share: Money | None = Field(
        default=None,
        description="Exchange and clearing fees per share, added on top (from your statements).",
    )

    @field_validator("min_per_order", "max_pct_of_trade", "pass_through_per_share")
    @classmethod
    def _not_negative(cls, v: Decimal | None) -> Decimal | None:
        return _non_negative(v)

    @field_validator("tiers")
    @classmethod
    def _ordered(cls, tiers: list[Tier]) -> list[Tier]:
        bounds = [t.up_to_shares_per_month for t in tiers]
        if any(b is None for b in bounds[:-1]):
            raise ValueError("only the last tier may have up_to_shares_per_month: null")
        finite = [b for b in bounds if b is not None]
        if finite != sorted(set(finite)):
            raise ValueError("tiers must be in increasing up_to_shares_per_month order")
        return tiers


class SellFees(_Strict):
    """Regulatory fees on sales, passed through by IBKR. Leave null to leave them out."""

    sec_fee_rate: Rate | None = Field(default=None, description="Fraction of sale value.")
    finra_taf_per_share: Money | None = None
    finra_taf_max_per_trade: Money | None = None

    @field_validator("sec_fee_rate", "finra_taf_per_share", "finra_taf_max_per_trade")
    @classmethod
    def _not_negative(cls, v: Decimal | None) -> Decimal | None:
        return _non_negative(v)


class ForexCosts(_Strict):
    """Forex commission, from your broker's forex commission page. Every value is yours and
    ships blank. ``currency`` is the currency ``min_per_order`` and ``odd_lot_below`` are
    written in; the commission itself is charged in the account's base currency."""

    currency: str | None = None
    commission_rate: Rate | None = (
        None  # fraction of trade value, e.g. 0.00005 for half a basis point
    )
    min_per_order: Money | None = None  # in ``currency``
    odd_lot_below: Money | None = None  # trade value under which an order is an odd lot
    odd_lot_penalty_bps: Decimal | None = Field(default=None, ge=0, le=100)

    @field_validator("currency")
    @classmethod
    def _ccy(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"[A-Z]{3}", v):
            raise ValueError("a three-letter currency code, e.g. USD")
        return v

    @field_validator("min_per_order", "odd_lot_below")
    @classmethod
    def _not_negative(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and v < 0:
            raise ValueError("can't be negative")
        return v

    def missing(self) -> list[str]:
        names = (
            "currency",
            "commission_rate",
            "min_per_order",
            "odd_lot_below",
            "odd_lot_penalty_bps",
        )
        return [f"forex.{n}" for n in names if getattr(self, n) is None]


class CostsConfig(_Strict):
    schedule: Literal["fixed", "tiered"]
    currency: str = "USD"
    fixed: FixedSchedule = Field(default_factory=FixedSchedule)
    tiered: TieredSchedule = Field(default_factory=TieredSchedule)
    sell_fees: SellFees = Field(default_factory=SellFees)
    forex: ForexCosts = Field(default_factory=ForexCosts)


# --- risk.yaml -------------------------------------------------------------------------------


class RiskAccount(_Strict):
    sizing_capital: Money | None = None

    @field_validator("sizing_capital")
    @classmethod
    def _positive(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and v <= 0:
            raise ValueError("must be more than 0")
        return v


class RiskLimits(_Strict):
    max_daily_loss: Money | None = None
    max_open_positions: int | None = Field(default=None, ge=1)
    max_position_share: Rate | None = None
    max_orders_per_minute: int | None = Field(default=None, ge=1)
    price_band_pct: Rate | None = None
    max_quote_age_seconds: int | None = Field(default=None, ge=1, le=3600)

    @field_validator("max_daily_loss")
    @classmethod
    def _loss_positive(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and v <= 0:
            raise ValueError("a positive amount: the loss that halts new entries")
        return v

    @field_validator("max_position_share", "price_band_pct")
    @classmethod
    def _fraction(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not (0 < v <= 1):
            raise ValueError("a fraction more than 0 and at most 1, e.g. 0.5")
        return v


class StrategyRisk(_Strict):
    cash_share: Rate | None = None

    @field_validator("cash_share")
    @classmethod
    def _share(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not (0 < v <= 1):
            raise ValueError("must be more than 0 and at most 1 (a fraction, e.g. 0.5)")
        return v


class ForexStrategyRisk(_Strict):
    max_notional: Money | None = None  # the largest position value it may hold, base currency

    @field_validator("max_notional")
    @classmethod
    def _positive(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and v <= 0:
            raise ValueError("must be more than 0")
        return v


class ForexRisk(_Strict):
    """The forex limits in config/risk.yaml. Ships blank: every value is the user's to set.

    **Every amount is in the account's base currency** (``base_currency`` in settings.yaml),
    whatever pair is traded. These limits are separate from the stock limits above them and
    change none of them.
    """

    sizing_capital: Money | None = None  # the fixed capital forex limits are sized from
    max_daily_loss: Money | None = None  # halt new forex entries for the day once lost
    max_leverage: Decimal | None = None  # all forex positions' value / sizing_capital
    max_pair_notional: Money | None = None  # one pair's position value, across strategies
    max_currency_exposure: Money | None = None  # net long or short in any one foreign currency
    max_orders_per_minute: int | None = Field(default=None, ge=1)
    price_band_pct: Rate | None = None  # block limit prices this far from the mid
    max_quote_age_seconds: int | None = Field(default=None, ge=1, le=3600)
    strategies: dict[str, ForexStrategyRisk] = Field(default_factory=dict)

    @field_validator(
        "sizing_capital",
        "max_daily_loss",
        "max_leverage",
        "max_pair_notional",
        "max_currency_exposure",
        mode="before",
    )
    @classmethod
    def _positive(cls, v):
        d = _to_decimal(v)
        if d is not None and d <= 0:
            raise ValueError("must be more than 0")
        return d

    @field_validator("price_band_pct")
    @classmethod
    def _fraction(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not (0 < v <= 1):
            raise ValueError("a fraction more than 0 and at most 1, e.g. 0.01")
        return v

    def missing(self, strategy_ids: list[str] | tuple[str, ...] = ()) -> list[str]:
        """Every value the forex risk layer needs that isn't set yet, as dotted keys."""
        out = [
            f"forex.{name}"
            for name in type(self).model_fields
            if name != "strategies" and getattr(self, name) is None
        ]
        for sid in strategy_ids:
            s = self.strategies.get(sid)
            if s is None or s.max_notional is None:
                out.append(f"forex.strategies.{sid}.max_notional")
        return out


class RiskConfig(_Strict):
    """config/risk.yaml. Ships blank: every value is the user's to set."""

    account: RiskAccount = Field(default_factory=RiskAccount)
    limits: RiskLimits = Field(default_factory=RiskLimits)
    strategies: dict[str, StrategyRisk] = Field(default_factory=dict)
    # Forex has its own limits; nothing in this section changes a stock limit above.
    forex: ForexRisk = Field(default_factory=ForexRisk)

    @model_validator(mode="after")
    def _shares_fit(self) -> RiskConfig:
        # Each settled dollar funds one buy a day, so the shares can't add up to more than all.
        total = sum((s.cash_share for s in self.strategies.values() if s.cash_share), Decimal(0))
        if total > 1:
            raise ValueError(
                f"strategies: cash shares total {total:.0%}; together they can be at most 100%"
            )
        return self

    def missing(self, strategy_ids: list[str] | tuple[str, ...] = ()) -> list[str]:
        """Every value the risk layer needs that isn't set yet, as dotted keys."""
        out = []
        if self.account.sizing_capital is None:
            out.append("account.sizing_capital")
        for name in RiskLimits.model_fields:
            if getattr(self.limits, name) is None:
                out.append(f"limits.{name}")
        for sid in strategy_ids:
            s = self.strategies.get(sid)
            if s is None or s.cash_share is None:
                out.append(f"strategies.{sid}.cash_share")
        return out


# --- gates.yaml ------------------------------------------------------------------------------


class _Gate(_Strict):
    pass


class ReplicationRule(_Gate):
    sharpe_band: float = Field(gt=0, le=1)


class PermutationRule(_Gate):
    n_permutations: int = Field(ge=10, le=100_000)
    quick_permutations: int = Field(ge=5, le=100_000)
    p_max: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def _quick_is_the_smaller(self) -> PermutationRule:
        if self.quick_permutations > self.n_permutations:
            raise ValueError("quick_permutations can't be more than n_permutations")
        return self


class WalkForwardRule(_Gate):
    train_months: int = Field(ge=1, le=240)
    test_months: int = Field(ge=1, le=120)
    step_months: int = Field(ge=1, le=120)
    min_positive_share: float = Field(ge=0, le=1)


class ReturnRule(_Gate):
    min_total_return: float = 0.0


class CostStressRule(ReturnRule):
    level: Literal["2x"] = "2x"


class DeflatedSharpeRule(_Gate):
    min: float = Field(gt=0, lt=1)


class ReshuffleRule(_Gate):
    n_reshuffles: int = Field(ge=10, le=1_000_000)
    band: tuple[float, float]
    auto_pause_percentile: float = Field(gt=0, lt=100)

    @field_validator("band")
    @classmethod
    def _band_in_order(cls, band: tuple[float, float]) -> tuple[float, float]:
        lo, hi = band
        if not (0 <= lo < hi <= 100):
            raise ValueError("band: two percentiles, low then high, between 0 and 100")
        return band


class Gate1Rules(_Gate):
    replication: ReplicationRule
    permutation: PermutationRule
    walk_forward: WalkForwardRule
    post_publication: ReturnRule
    cost_stress: CostStressRule
    deflated_sharpe: DeflatedSharpeRule
    trade_reshuffle: ReshuffleRule


class GatesConfig(BaseModel):
    """config/gates.yaml. Gate 2 and 3 are kept as written until phase 2 reads them."""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1)
    gate1: Gate1Rules
    gate2: dict[str, Any] = Field(default_factory=dict)
    gate3: dict[str, Any] = Field(default_factory=dict)


# --- loading -------------------------------------------------------------------------------


def config_dir() -> Path:
    """The config folder: ``$P2P_CONFIG_DIR`` if set, else ``./config``."""
    return Path(os.environ.get("P2P_CONFIG_DIR", "config"))


def _read_yaml(path: Path, example_name: str) -> dict[str, Any]:
    if not path.is_file():
        if example_name == path.name:  # a file that ships with the repo, not one you copy
            raise ConfigError(
                f"{path} not found. It ships with the repo: restore it with "
                f"`git checkout -- config/{example_name}`."
            )
        raise ConfigError(f"{path} not found. Copy config/{example_name} to {path} and edit it.")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return data


def _validate[T: BaseModel](model: type[T], data: dict[str, Any], path: Path) -> T:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{exc}") from exc


def load_settings(path: Path | None = None) -> Settings:
    path = path or config_dir() / "settings.yaml"
    return _validate(Settings, _read_yaml(path, "settings.example.yaml"), path)


def load_gates(path: Path | None = None) -> GatesConfig:
    path = path or config_dir() / "gates.yaml"
    return _validate(GatesConfig, _read_yaml(path, "gates.yaml"), path)


def load_risk(path: Path | None = None) -> RiskConfig | None:
    """config/risk.yaml, or None if it doesn't exist yet."""
    path = path or config_dir() / "risk.yaml"
    if not path.is_file():
        return None
    return _validate(RiskConfig, _read_yaml(path, "risk.example.yaml"), path)


def load_costs(path: Path | None = None) -> CostsConfig:
    path = path or config_dir() / "costs.yaml"
    return _validate(CostsConfig, _read_yaml(path, "costs.example.yaml"), path)

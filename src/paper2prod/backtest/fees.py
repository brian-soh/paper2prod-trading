"""The Nautilus fee model that applies ``paper2prod.costs`` inside a backtest.

Nautilus calls ``get_commission`` once per fill. IBKR's minimums and caps are per *order*, so
this charges each fill the order's cost so far minus what earlier fills already paid. The
spread part of a cost level (the midpoint credit at ``none``, the extra half spread at ``2x``)
is charged here too, so Nautilus's cash balance and the reported results agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo

from nautilus_trader.backtest.models import FeeModel
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.objects import Money

from paper2prod.costs import CENT, ZERO, CommissionModel, CostLevel, FillCost

NS = 1_000_000_000


@dataclass
class _OrderState:
    month_shares_before: int
    filled: int = 0
    notional: Decimal = ZERO
    charged: FillCost = field(default_factory=FillCost)


class IbkrFeeModel(FeeModel):
    """Charges IBKR commission, sell fees and the cost level's spread adjustment."""

    def __init__(
        self,
        model: CommissionModel | None,
        level: CostLevel,
        *,
        exchange_tz: ZoneInfo,
        quote_lookup=None,
        now_ns=None,
    ) -> None:
        super().__init__()
        if model is None and level != "none":
            raise ValueError("a commission model is needed for cost levels other than none")
        self.model = model
        self.level = level
        self.exchange_tz = exchange_tz
        self._quote_lookup = quote_lookup  # instrument_id -> QuoteTick | None
        self._now_ns = now_ns  # () -> int
        self._orders: dict[str, _OrderState] = {}
        self._month: tuple[int, int] | None = None
        self._month_shares = 0
        self.last_fill: dict[str, FillCost] = {}  # client order id -> this fill's cost

    def bind(self, quote_lookup, now_ns) -> None:
        self._quote_lookup = quote_lookup
        self._now_ns = now_ns

    def _month_key(self) -> tuple[int, int]:
        from datetime import datetime

        ts = datetime.fromtimestamp(self._now_ns() / NS, tz=self.exchange_tz)
        return ts.year, ts.month

    def _half_spread(self, instrument_id) -> Decimal:
        quote = self._quote_lookup(instrument_id) if self._quote_lookup else None
        if quote is None:
            return ZERO
        return (quote.ask_price.as_decimal() - quote.bid_price.as_decimal()) / 2

    def get_commission(self, order, fill_qty, fill_px, instrument):
        key = order.client_order_id.value
        month = self._month_key()
        if month != self._month:
            self._month, self._month_shares = month, 0
        state = self._orders.get(key)
        if state is None:
            state = self._orders[key] = _OrderState(month_shares_before=self._month_shares)

        shares = int(fill_qty.as_decimal())
        state.filled += shares
        state.notional += fill_px.as_decimal() * shares
        self._month_shares += shares
        avg_px = state.notional / state.filled

        # Commission and fees: the whole order's so far, minus what earlier fills paid.
        if self.level == "none" or self.model is None:
            so_far = FillCost()
        else:
            so_far = self.model.order_cost(
                shares=state.filled,
                price=avg_px,
                is_sell=order.side == OrderSide.SELL,
                level=self.level,
                crosses_spread=False,  # the spread part is priced per fill below
                month_shares_before=state.month_shares_before,
            )
        # Spread: priced on this fill's shares at the quote it filled against.
        crosses = order.order_type in (OrderType.MARKET, OrderType.STOP_MARKET)
        spread = ZERO
        if crosses and self.level != "1x":
            sign = -1 if self.level == "none" else 1
            spread = (sign * self._half_spread(instrument.id) * shares).quantize(CENT)
        this_fill = FillCost(
            commission=so_far.commission - state.charged.commission,
            sell_fees=so_far.sell_fees - state.charged.sell_fees,
            spread=spread,
        )
        state.charged = so_far
        self.last_fill[key] = this_fill
        return Money(this_fill.total, USD)

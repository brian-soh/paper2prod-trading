"""The NautilusTrader fee model that applies ``paper2prod.fx.costs`` inside a backtest.

NautilusTrader asks for a commission once per fill. The minimum and the odd-lot test are per
*order*, so each fill is charged the order's cost so far minus what earlier fills paid. The
spread part of a cost level (the midpoint credit at ``none``, the extra half spread at ``2x``)
is charged here too. Everything is charged in the account's base currency, converted at the
platform's latest mids.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from nautilus_trader.backtest.models import FeeModel
from nautilus_trader.model.currencies import Currency
from nautilus_trader.model.enums import OrderType
from nautilus_trader.model.objects import Money

from paper2prod.costs import CostLevel
from paper2prod.fx.costs import ZERO, FxCommissionModel, FxOrderCost
from paper2prod.fx.pairs import Pair
from paper2prod.fx.rates import Rates


@dataclass(frozen=True)
class FxFillCost:
    """One fill's cost, in the account's base currency, split by kind."""

    commission: Decimal = ZERO
    odd_lot: Decimal = ZERO
    spread: Decimal = ZERO

    @property
    def total(self) -> Decimal:
        return self.commission + self.odd_lot + self.spread


@dataclass
class _OrderState:
    value: Decimal = ZERO  # trade value so far, in the pair's quote currency
    charged: FxOrderCost = field(default_factory=FxOrderCost)  # in the base currency


def estimate_cost(
    model: FxCommissionModel | None,
    level: CostLevel,
    rates: Rates,
    pair: Pair,
    base: str,
    units: int,
    price: Decimal,
    half_spread: Decimal = ZERO,
) -> Decimal:
    """What a market order of ``units`` at ``price`` would be charged, in the base currency."""
    value = price * units
    out = ZERO
    if model is not None and level != "none":
        cost = model.order_cost(rates.convert(value, pair.quote, model.currency), level)
        out += rates.convert(cost.total, model.currency, base)
    if level == "2x":
        out += rates.convert(half_spread * units, pair.quote, base)
    return out


class FxFeeModel(FeeModel):
    def __init__(
        self, model: FxCommissionModel | None, level: CostLevel, *, base: str, rates: Rates
    ) -> None:
        super().__init__()
        if model is None and level != "none":
            raise ValueError("a commission model is needed for cost levels other than none")
        self.model = model
        self.level = level
        self.base = base
        self.rates = rates
        self._currency = Currency.from_str(base)
        self._cent = Decimal(1).scaleb(-self._currency.precision)
        self._orders: dict[str, _OrderState] = {}
        self.last_fill: dict[str, FxFillCost] = {}  # client order id -> this fill's cost

    def _round(self, value: Decimal) -> Decimal:
        return value.quantize(self._cent, rounding=ROUND_HALF_UP)

    def get_commission(self, order, fill_qty, fill_px, instrument):
        key = order.client_order_id.value
        pair = Pair.parse(instrument.id.symbol.value)
        state = self._orders.setdefault(key, _OrderState())
        units = fill_qty.as_decimal()
        state.value += fill_px.as_decimal() * units

        so_far = FxOrderCost()
        if self.model is not None and self.level != "none":
            in_fee_ccy = self.model.order_cost(
                self.rates.convert(state.value, pair.quote, self.model.currency), self.level
            )
            to_base = self.rates.rate(self.model.currency, self.base)
            so_far = FxOrderCost(
                self._round(in_fee_ccy.commission * to_base),
                self._round(in_fee_ccy.odd_lot * to_base),
            )
        spread = ZERO
        # The midpoint credit at ``none`` is for market orders only. The extra half spread at
        # ``2x`` is charged on every fill: a limit order that takes liquidity fills like a
        # market order, and a stress test shouldn't be softer for strategies that use them.
        crosses = order.order_type in (OrderType.MARKET, OrderType.STOP_MARKET)
        if self.level == "2x" or (crosses and self.level == "none"):
            quote = self.rates._lookup(pair)
            if quote is not None:
                half = (quote[1] - quote[0]) / 2
                sign = -1 if self.level == "none" else 1
                spread = self._round(self.rates.convert(sign * half * units, pair.quote, self.base))
        this_fill = FxFillCost(
            commission=so_far.commission - state.charged.commission,
            odd_lot=so_far.odd_lot - state.charged.odd_lot,
            spread=spread,
        )
        state.charged = so_far
        self.last_fill[key] = this_fill
        return Money(this_fill.total, self._currency)

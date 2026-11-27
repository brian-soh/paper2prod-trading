"""The Nautilus fee model charges IBKR's per-order minimum once, however an order fills."""

from decimal import Decimal as D
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from nautilus_trader.model.enums import OrderSide, OrderType

from paper2prod.backtest.fees import IbkrFeeModel
from paper2prod.config import CostsConfig
from paper2prod.costs import CommissionModel

MODEL = CommissionModel(
    CostsConfig.model_validate(
        {"schedule": "fixed", "fixed": {"per_share": "0.005", "min_per_order": "1.00"}}
    )
)
QUOTE = NS(
    bid_price=NS(as_decimal=lambda: D("100.00")), ask_price=NS(as_decimal=lambda: D("100.02"))
)
INSTRUMENT = NS(id="SPY.XNAS")


def order(oid: str, side=OrderSide.BUY, kind=OrderType.MARKET):
    return NS(client_order_id=NS(value=oid), side=side, order_type=kind)


def qty(n: int):
    return NS(as_decimal=lambda: D(n))


def px(p: str):
    return NS(as_decimal=lambda: D(p))


def fee_model(level="1x") -> IbkrFeeModel:
    m = IbkrFeeModel(
        MODEL if level != "none" else None, level, exchange_tz=ZoneInfo("America/New_York")
    )
    m.bind(lambda _iid: QUOTE, lambda: 1_700_000_000 * 1_000_000_000)
    return m


def charge(m, o, n, p) -> D:
    return m.get_commission(o, qty(n), px(p), INSTRUMENT).as_decimal()


def test_minimum_is_charged_once_per_order_across_partial_fills():
    m = fee_model()
    o = order("O-1")
    assert charge(m, o, 50, "100.02") == D("1.00")
    assert charge(m, o, 50, "100.02") == D("0.00")  # 100 shares x 0.005 = 0.50: still the minimum
    assert charge(m, o, 300, "100.02") == D("1.00")  # 400 x 0.005 = 2.00 in all
    assert charge(m, order("O-2"), 10, "100.02") == D("1.00")  # a new order pays its own minimum


def test_spread_adjustment_per_fill_and_only_for_market_orders():
    none = fee_model("none")
    assert charge(none, order("A"), 100, "100.02") == D("-1.00")  # half of 0.02 x 100 back
    two = fee_model("2x")
    assert charge(two, order("B"), 100, "100.02") == D("3.00")  # 2 x 1.00 + 1.00 spread
    assert charge(two, order("C", kind=OrderType.LIMIT), 100, "100.00") == D("2.00")
    assert two.last_fill["C"].spread == 0

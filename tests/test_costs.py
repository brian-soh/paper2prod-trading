"""Commission formulas. The rates here are test inputs, not IBKR's: costs.yaml holds yours."""

from decimal import Decimal as D

import pytest

from paper2prod.config import CostsConfig
from paper2prod.costs import CommissionModel, CostsError

FIXED = {"per_share": "0.005", "min_per_order": "1.00", "max_pct_of_trade": "0.01"}
TIERS = [
    {"up_to_shares_per_month": 300000, "per_share": "0.0035"},
    {"up_to_shares_per_month": 3000000, "per_share": "0.002"},
    {"up_to_shares_per_month": None, "per_share": "0.001"},
]


def fixed(**extra) -> CommissionModel:
    return CommissionModel(
        CostsConfig.model_validate({"schedule": "fixed", "fixed": FIXED, **extra})
    )


def tiered(**tier_extra) -> CommissionModel:
    cfg = {"tiers": TIERS, "min_per_order": "0.35", "max_pct_of_trade": "0.01", **tier_extra}
    return CommissionModel(CostsConfig.model_validate({"schedule": "tiered", "tiered": cfg}))


def test_fixed_minimum_dominates_small_orders():
    assert fixed().commission(1, D("600")) == D("1.00")
    assert fixed().commission(100, D("600")) == D("1.00")  # 100 x 0.005 = 0.50 < 1.00


def test_fixed_per_share_above_the_minimum():
    assert fixed().commission(1000, D("600")) == D("5.00")


def test_fixed_cap_applies_last():
    # 1 share at $5: the 1% cap ($0.05) is below the $1 minimum, and the cap wins.
    assert fixed().commission(1, D("5")) == D("0.05")


def test_tiered_rate_follows_month_to_date_volume_before_the_order():
    m = tiered()
    assert m.commission(1000, D("600"), month_shares_before=0) == D("3.50")
    assert m.commission(1000, D("600"), month_shares_before=299_999) == D("3.50")
    assert m.commission(1000, D("600"), month_shares_before=300_000) == D("2.00")
    assert m.commission(1000, D("600"), month_shares_before=10_000_000) == D("1.00")


def test_tiered_minimum_and_pass_through():
    assert tiered().commission(10, D("600")) == D("0.35")
    m = tiered(pass_through_per_share="0.0003")
    assert m.commission(1000, D("600")) == D("3.80")  # 3.50 + 1000 x 0.0003


def test_sell_fees_round_up_and_cap():
    m = fixed(
        sell_fees={
            "sec_fee_rate": "0.0000278",
            "finra_taf_per_share": "0.000166",
            "finra_taf_max_per_trade": "8.30",
        }
    )
    # SEC: 0.0000278 x 6000 = 0.1668 -> 0.17; TAF: 0.000166 x 10 = 0.00166 -> 0.01
    assert m.sell_fees(10, D("600")) == D("0.18")
    assert m.sell_fees(1_000_000, D("1")) == D("27.80") + D("8.30")
    assert m.sell_fees_configured


def test_cost_levels():
    m = fixed()
    one = m.order_cost(
        shares=100, price=D("600"), is_sell=False, level="1x", half_spread=D("0.005")
    )
    assert (one.commission, one.spread) == (D("1.00"), D("0"))
    two = m.order_cost(
        shares=100, price=D("600"), is_sell=False, level="2x", half_spread=D("0.005")
    )
    assert (two.commission, two.spread) == (D("2.00"), D("0.50"))
    none = m.order_cost(
        shares=100, price=D("600"), is_sell=False, level="none", half_spread=D("0.005")
    )
    assert none.total == D("-0.50")
    limit = m.order_cost(
        shares=100,
        price=D("600"),
        is_sell=False,
        level="2x",
        half_spread=D("0.005"),
        crosses_spread=False,
    )
    assert limit.spread == 0


def test_missing_values_are_refused_with_the_field_named():
    with pytest.raises(CostsError, match=r"fixed\.per_share"):
        CommissionModel(CostsConfig.model_validate({"schedule": "fixed"}))
    with pytest.raises(CostsError, match="tiers is empty"):
        CommissionModel(CostsConfig.model_validate({"schedule": "tiered"}))


def test_tiers_must_be_ordered_with_an_open_last_tier():
    with pytest.raises(ValueError, match="increasing"):
        CostsConfig.model_validate({"schedule": "tiered", "tiered": {"tiers": TIERS[1::-1]}})
    with pytest.raises(CostsError, match="last tier"):
        CommissionModel(
            CostsConfig.model_validate(
                {"schedule": "tiered", "tiered": {"tiers": TIERS[:2], "min_per_order": "0.35"}}
            )
        )


def test_floats_are_rejected():
    with pytest.raises(ValueError, match="quoted strings"):
        CostsConfig.model_validate({"schedule": "fixed", "fixed": {"per_share": 0.005}})

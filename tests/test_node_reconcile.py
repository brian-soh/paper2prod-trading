"""Reconciliation after the close: positions, fills and cash against IBKR, and what blocks."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paper2prod.node import reconcile
from paper2prod.node.reconcile import Recon, Row, compare, could_not_run
from paper2prod.node.state import NodeDirs, read_json

SESSION = date(2024, 5, 21)
AT = datetime(2024, 5, 21, 20, 5, tzinfo=UTC)
ACCOUNT = "DU1234567"
OTHER_ACCOUNT = "DU7654321"


@pytest.fixture
def dirs(tmp_path) -> NodeDirs:
    return NodeDirs.under(tmp_path / "data")


def run(mode="shadow", **kw) -> Recon:
    args = {"expected_positions": {}, "ib_positions": []} | kw
    return compare(session=SESSION, mode=mode, at=AT, account=ACCOUNT, **args)


def row(rec: Recon, item: str) -> Row:
    (found,) = [r for r in rec.rows if r.item == item]
    return found


def ours(order_id="O-1", side="buy", shares=10, price="100.00", total_cost="1.00") -> dict:
    return {
        "order_id": order_id,
        "side": side,
        "shares": shares,
        "price": Decimal(price),
        "total_cost": Decimal(total_cost),
    }


def theirs(
    order_ref="O-1:1",
    side="buy",
    shares=10,
    price="100.00",
    commission="1.00",
    exec_id=None,
    account=ACCOUNT,
) -> dict:
    return {
        "exec_id": exec_id or f"0001.{order_ref}.{side}.{shares}.{price}",
        "order_ref": order_ref,
        "account": account,
        "symbol": "SPY",
        "side": side,
        "shares": Decimal(shares),
        "price": float(price),
        "commission": None if commission is None else float(commission),
    }


# A round trip in one symbol: buy 10 at 100.00, sell 10 at 101.00, a dollar of commission each.
OUR_FILLS = [ours("O-1", "buy", 10, "100.00"), ours("O-2", "sell", 10, "101.00")]
IB_FILLS = [theirs("O-1:1", "buy", 10, "100.00"), theirs("O-2:1", "sell", 10, "101.00")]


def orders(our_fills=OUR_FILLS, ib_executions=IB_FILLS, **kw) -> Recon:
    return run("orders", our_fills=our_fills, ib_executions=ib_executions, **kw)


# --- positions ----------------------------------------------------------------------------------


def test_all_flat_matches():
    rec = run()
    assert rec.ok and not rec.blocking and rec.ran
    assert rec.rows == [Row("Positions", "flat", "flat", True)]
    assert (rec.session, rec.mode, rec.at) == ("2024-05-21", "shadow", AT.isoformat())


def test_zero_share_rows_count_as_flat():
    rec = run(expected_positions={"SPY": 0}, ib_positions=[(ACCOUNT, "SPY", Decimal(0), 0.0)])
    assert rec.ok and rec.rows == [Row("Positions", "flat", "flat", True)]


def test_matching_positions_reconcile():
    rec = run(
        expected_positions={"QQQ": 5, "SPY": 10},
        ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0), (ACCOUNT, "QQQ", Decimal(5), 400.0)],
    )
    assert rec.ok
    assert rec.rows == [Row("Position QQQ", "5", "5", True), Row("Position SPY", "10", "10", True)]


def test_ibkr_holds_what_we_do_not():
    rec = run(ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0)])
    assert not rec.ok and rec.blocking
    assert rec.rows == [Row("Position SPY", "0", "10", False)]


def test_we_hold_what_ibkr_does_not():
    rec = run(expected_positions={"SPY": 10})
    assert not rec.ok and rec.blocking
    assert rec.rows == [Row("Position SPY", "10", "0", False)]


def test_a_different_share_count_in_the_same_symbol():
    rec = run(expected_positions={"SPY": 10}, ib_positions=[(ACCOUNT, "SPY", Decimal(7), 500.0)])
    assert not rec.ok and rec.rows == [Row("Position SPY", "10", "7", False)]


def test_one_wrong_symbol_among_right_ones_fails_the_whole():
    rec = run(
        expected_positions={"QQQ": 5, "SPY": 10},
        ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0), (ACCOUNT, "QQQ", Decimal(6), 400.0)],
    )
    assert not rec.ok
    assert row(rec, "Position SPY").ok and not row(rec, "Position QQQ").ok


def test_positions_of_another_account_are_ignored():
    rec = run(
        ib_positions=[
            (OTHER_ACCOUNT, "SPY", Decimal(100), 500.0),
            (OTHER_ACCOUNT, "QQQ", Decimal(-5), 400.0),
        ]
    )
    assert rec.ok and rec.rows == [Row("Positions", "flat", "flat", True)]
    rec = run(
        expected_positions={"SPY": 10},
        ib_positions=[(OTHER_ACCOUNT, "SPY", Decimal(10), 500.0)],
    )
    assert not rec.ok and rec.rows == [Row("Position SPY", "10", "0", False)]


# --- fills (orders mode) ------------------------------------------------------------------------


def test_matching_fills_reconcile():
    rec = orders()
    assert rec.ok and not rec.blocking, rec.rows
    assert [r.item for r in rec.rows] == [
        "Positions",
        "Order O-1",
        "Order O-2",
        "USD cash change today",
        "Fills today",
    ]
    assert row(rec, "Order O-1").ours == "10 sh, value 1000.00, commission 1.00"
    assert row(rec, "Order O-1").ours == row(rec, "Order O-1").ibkr
    # -1000 - 1 + 1010 - 1
    cash = row(rec, "USD cash change today")
    assert (cash.ours, cash.ibkr, cash.ok, cash.note) == ("8.00", "8.00", True, "")
    assert row(rec, "Fills today") == Row("Fills today", "2", "2", True)


def test_no_fills_on_either_side_reconciles():
    rec = orders(our_fills=[], ib_executions=[])
    assert rec.ok
    assert row(rec, "USD cash change today").ours == "0.00"
    assert row(rec, "Fills today") == Row("Fills today", "0", "0", True)
    assert orders(our_fills=None, ib_executions=None).ok


def test_our_fills_may_name_the_cost_commission():
    renamed = [
        {k: v for k, v in f.items() if k != "total_cost"} | {"commission": f["total_cost"]}
        for f in OUR_FILLS
    ]
    assert orders(our_fills=renamed).ok


def test_an_order_filled_in_parts_is_summed_under_one_reference():
    ib = [
        theirs("O-1:1", "buy", 4, "100.00", "0.40", exec_id="e1"),
        theirs("O-1:1", "buy", 6, "100.00", "0.60", exec_id="e2"),
        theirs("O-2:7", "sell", 10, "101.00", "1.00", exec_id="e3"),
    ]
    rec = orders(ib_executions=ib)
    assert rec.ok, rec.rows
    assert row(rec, "Fills today") == Row("Fills today", "2", "2", True)


def test_an_order_ref_without_a_suffix_matches_too():
    ib = [theirs("O-1", "buy", 10, "100.00"), theirs("O-2", "sell", 10, "101.00")]
    assert orders(ib_executions=ib).ok


def test_executions_of_another_account_are_ignored():
    stray = theirs("X-9:1", "buy", 500, "50.00", account=OTHER_ACCOUNT)
    assert orders(ib_executions=[*IB_FILLS, stray]).ok


def test_a_fill_we_have_that_ibkr_lacks():
    rec = orders(ib_executions=IB_FILLS[:1])
    assert not rec.ok and rec.blocking
    missing = row(rec, "Order O-2")
    assert not missing.ok and missing.ibkr == "none"
    assert missing.note == "IBKR has no execution for it"
    assert row(rec, "Order O-1").ok
    assert not row(rec, "USD cash change today").ok
    assert row(rec, "Fills today") == Row("Fills today", "2", "1", False)


def test_an_execution_ibkr_has_that_we_lack():
    rec = orders(our_fills=OUR_FILLS[:1])
    assert not rec.ok and rec.blocking
    extra = row(rec, "Order O-2")
    assert not extra.ok and extra.ours == "none" and extra.note == "we have no fill for it"
    assert row(rec, "Fills today") == Row("Fills today", "1", "2", False)


def test_an_execution_under_a_reference_we_never_used():
    rec = orders(ib_executions=[*IB_FILLS, theirs("MANUAL", "buy", 1, "100.00", "0.00")])
    assert not rec.ok
    assert row(rec, "Order MANUAL").note == "we have no fill for it"


def test_a_share_count_difference():
    ib = [theirs("O-1:1", "buy", 9, "100.00"), IB_FILLS[1]]
    rec = orders(ib_executions=ib)
    assert not rec.ok and rec.blocking
    assert not row(rec, "Order O-1").ok and row(rec, "Order O-2").ok
    assert row(rec, "Order O-1").ibkr == "9 sh, value 900.00, commission 1.00"


def test_a_price_difference():
    ib = [theirs("O-1:1", "buy", 10, "100.01"), IB_FILLS[1]]
    rec = orders(ib_executions=ib)
    assert not rec.ok and rec.blocking
    assert not row(rec, "Order O-1").ok and row(rec, "Order O-2").ok
    assert not row(rec, "USD cash change today").ok


def test_a_commission_difference_of_more_than_a_cent():
    ib = [theirs("O-1:1", "buy", 10, "100.00", "1.02"), IB_FILLS[1]]
    rec = orders(ib_executions=ib)
    assert not rec.ok and rec.blocking
    assert not row(rec, "Order O-1").ok and row(rec, "Order O-2").ok
    assert not row(rec, "USD cash change today").ok


def test_a_commission_difference_under_a_cent_is_rounding():
    ib = [theirs("O-1:1", "buy", 10, "100.00", "1.004"), IB_FILLS[1]]
    assert orders(ib_executions=ib).ok


def test_a_missing_commission():
    ib = [theirs("O-1:1", "buy", 10, "100.00", None), IB_FILLS[1]]
    rec = orders(ib_executions=ib)
    assert not rec.ok and rec.blocking
    cash = row(rec, "USD cash change today")
    assert not cash.ok and cash.note == "IBKR sent no commission for some executions"


def test_a_missing_commission_fails_even_when_our_cost_was_zero():
    # Nothing else differs: without the commission report the cash can't be vouched for.
    mine = [ours("O-1", "buy", 10, "100.00", "0")]
    ib = [theirs("O-1:1", "buy", 10, "100.00", None)]
    rec = orders(
        our_fills=mine,
        ib_executions=ib,
        expected_positions={"SPY": 10},
        ib_positions=[(ACCOUNT, "SPY", Decimal(10), 100.0)],
    )
    assert row(rec, "Order O-1").ok and row(rec, "Position SPY").ok
    assert not row(rec, "USD cash change today").ok
    assert not rec.ok


def test_a_side_difference():
    ib = [theirs("O-1:1", "sell", 10, "100.00"), IB_FILLS[1]]
    rec = orders(ib_executions=ib)
    assert not rec.ok
    assert not row(rec, "USD cash change today").ok


def test_fills_and_positions_are_both_needed():
    rec = orders(ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0)])
    assert not rec.ok
    assert not row(rec, "Position SPY").ok and row(rec, "Order O-1").ok


# --- shadow mode, cash info, could-not-run ------------------------------------------------------


def test_shadow_mode_compares_positions_only():
    # Executions that would never match are passed, and ignored: nothing was sent.
    rec = run(
        "shadow",
        our_fills=OUR_FILLS,
        ib_executions=[theirs("X-1:1", "buy", 999, "1.00", None)],
    )
    assert rec.ok and rec.rows == [Row("Positions", "flat", "flat", True)]
    rec = run(
        "shadow",
        ib_positions=[(ACCOUNT, "SPY", Decimal(10), 500.0)],
        our_fills=OUR_FILLS,
        ib_executions=IB_FILLS,
    )
    assert not rec.ok and rec.rows == [Row("Position SPY", "0", "10", False)]


@pytest.mark.parametrize("mode", ["shadow", "orders"])
def test_ib_cash_only_produces_info_lines(mode):
    without = run(mode, our_fills=OUR_FILLS, ib_executions=IB_FILLS)
    with_cash = run(
        mode,
        our_fills=OUR_FILLS,
        ib_executions=IB_FILLS,
        ib_cash={"USD": "999000.00", "CAD": "-5000.00"},
    )
    assert with_cash.rows == without.rows and with_cash.ok and without.info == []
    assert len(with_cash.info) == 2
    assert with_cash.info[0].startswith("IBKR paper cash CAD -5000.00 (not compared")
    assert with_cash.info[1].startswith("IBKR paper cash USD 999000.00 (not compared")


def test_ib_cash_never_rescues_a_mismatch():
    rec = run(expected_positions={"SPY": 10}, ib_cash={"USD": "1000000"})
    assert not rec.ok and rec.blocking and len(rec.info) == 1


@pytest.mark.parametrize("mode", ["shadow", "orders"])
def test_could_not_run_is_blocking(mode):
    rec = could_not_run(SESSION, mode, AT, "the gateway didn't answer")
    assert rec.ran is False and not rec.ok and rec.blocking
    assert rec.rows == []
    assert rec.info == ["Reconciliation could not run: the gateway didn't answer"]
    assert (rec.session, rec.mode, rec.at) == ("2024-05-21", mode, AT.isoformat())


# --- files --------------------------------------------------------------------------------------


def mismatch(session: date) -> Recon:
    return compare(
        session=session,
        mode="orders",
        at=AT,
        account=ACCOUNT,
        expected_positions={"SPY": 10},
        ib_positions=[],
        our_fills=[],
        ib_executions=[],
    )


def clean(session: date) -> Recon:
    return compare(
        session=session,
        mode="shadow",
        at=AT,
        account=ACCOUNT,
        expected_positions={},
        ib_positions=[],
        ib_cash={"USD": "1000000"},
    )


def test_nothing_on_file(dirs):
    assert reconcile.latest(dirs) is None
    assert reconcile.blocking(dirs) is None


def test_save_and_latest_round_trip(dirs):
    rec = orders(ib_cash={"USD": "1000000"})
    reconcile.save(dirs, rec)
    assert dirs.recon(SESSION).exists()
    assert reconcile.latest(dirs) == rec
    assert reconcile.blocking(dirs) is None
    newer = mismatch(date(2024, 5, 22))
    reconcile.save(dirs, newer)
    assert reconcile.latest(dirs) == newer
    assert reconcile.blocking(dirs) == newer


def test_a_reconciliation_that_could_not_run_blocks_from_file(dirs):
    reconcile.save(dirs, could_not_run(SESSION, "orders", AT, "no answer"))
    waiting = reconcile.blocking(dirs)
    assert waiting is not None and waiting.ran is False and waiting.session == "2024-05-21"


def test_an_older_uncleared_mismatch_still_blocks_after_a_clean_session(dirs):
    reconcile.save(dirs, mismatch(date(2024, 5, 20)))
    reconcile.save(dirs, clean(date(2024, 5, 21)))
    reconcile.save(dirs, clean(date(2024, 5, 22)))
    assert reconcile.latest(dirs).session == "2024-05-22" and reconcile.latest(dirs).ok
    waiting = reconcile.blocking(dirs)
    assert waiting is not None and waiting.session == "2024-05-20"


def test_clear_needs_a_note(dirs):
    reconcile.save(dirs, mismatch(SESSION))
    for blank in ("", " ", "\n\t "):
        with pytest.raises(ValueError, match="needs a note"):
            reconcile.clear(dirs, blank, AT)
    assert reconcile.blocking(dirs) is not None
    assert read_json(dirs.recon(SESSION))["cleared"] is None


def test_clear_raises_when_nothing_is_waiting(dirs):
    with pytest.raises(ValueError, match="no reconciliation mismatch is waiting"):
        reconcile.clear(dirs, "nothing to see", AT)
    reconcile.save(dirs, clean(SESSION))
    with pytest.raises(ValueError, match="no reconciliation mismatch is waiting"):
        reconcile.clear(dirs, "nothing to see", AT)
    assert read_json(dirs.recon(SESSION))["cleared"] is None


def test_clearing_unblocks_and_keeps_the_mismatch_on_file(dirs):
    original = mismatch(SESSION)
    reconcile.save(dirs, original)
    later = datetime(2024, 5, 22, 12, 0, tzinfo=UTC)
    cleared = reconcile.clear(dirs, "  IBKR showed a late fill; sold by hand.  ", later)
    assert cleared.cleared == {
        "at": later.isoformat(),
        "note": "IBKR showed a late fill; sold by hand.",
    }
    assert reconcile.blocking(dirs) is None
    on_file = reconcile.latest(dirs)
    assert on_file.rows == original.rows and not on_file.ok  # still a mismatch, now looked at
    assert on_file.cleared == cleared.cleared and not on_file.blocking
    with pytest.raises(ValueError, match="no reconciliation mismatch is waiting"):
        reconcile.clear(dirs, "again", later)


def test_clear_takes_one_mismatch_at_a_time_oldest_first(dirs):
    reconcile.save(dirs, mismatch(date(2024, 5, 20)))
    reconcile.save(dirs, mismatch(date(2024, 5, 21)))
    assert reconcile.clear(dirs, "first", AT).session == "2024-05-20"
    assert reconcile.blocking(dirs).session == "2024-05-21"
    assert reconcile.clear(dirs, "second", AT).session == "2024-05-21"
    assert reconcile.blocking(dirs) is None

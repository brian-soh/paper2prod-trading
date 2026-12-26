"""The result page's returns by year and month, its cost levels and trade figures, the runs list's
filters and settings, and how far a running validation has got."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from paper2prod.web import compare, result
from paper2prod.web.latest import ago, shuffles

from .test_pipeline import T0, client, run, validation  # noqa: F401


def test_years_and_months_multiply_back_to_the_whole_return():
    daily = {
        "session": ["2023-11-30", "2023-12-29", "2024-01-31", "2024-12-31", "2025-02-14"],
        "equity": ["1100", "1210", "1089", "1210", "1331"],
    }
    years = result.years_of(daily, "1000")
    assert [(y.year, round(y.total, 6), y.part) for y in years] == [
        (2023, 0.21, "from Nov 30"),
        (2024, 0.0, ""),
        (2025, 0.1, "to Feb 14"),
    ]
    assert years[0].months[9] is None and round(years[0].months[10], 6) == 0.1
    assert round(years[1].months[0], 6) == -0.1 and years[1].months[5] is None
    whole = 1.0
    for y in years:
        whole *= 1 + y.total
    assert whole == pytest.approx(1.331)
    assert result.years_of({"session": [], "equity": []}, "1000") == []


def test_a_rate_a_year_needs_a_year():
    assert result.a_year({"total_return": 0.21, "sessions": 504}) == pytest.approx(0.1)
    assert result.a_year({"total_return": 0.05, "sessions": 20}) is None
    assert result.a_year({"total_return": -1.2, "sessions": 504}) is None
    assert result.a_year(None) is None
    assert result.a_year({"total_return": 0.1, "sessions": 250}) == pytest.approx(0.1, abs=0.002)


def trade(day: int, pnl: str, bps: float | None = 1.0):
    at = datetime(2024, 5, day, 14, tzinfo=UTC)
    return SimpleNamespace(
        opened=f"2024-05-{day:02}",
        entered=at,
        left=at + timedelta(minutes=30),
        pnl=Decimal(pnl),
        bps=bps,
    )


def test_trade_figures_and_orders():
    trades = [trade(d, p) for d, p in ((6, "4"), (5, "-1"), (4, "-3"), (3, "0"), (2, "-2"))]
    f = result.trade_figures(trades)  # newest first, as the page has them
    assert (f.wins, f.losses, f.losing_streak, f.held) == (1, 3, 2, "30 min")
    assert (f.avg_win, f.avg_loss) == (Decimal(4), Decimal(-2))
    assert f.profit_factor == Decimal(4) / Decimal(6)
    assert (f.best.opened, f.worst.opened) == ("2024-05-06", "2024-05-04")
    assert [t.pnl for t in result.sorted_trades(trades, "losses")][:2] == [-3, -2]
    assert [t.pnl for t in result.sorted_trades(trades, "wins")][:2] == [4, 0]
    assert result.sorted_trades(trades, "") is trades
    assert result.trade_figures([trade(2, "1")]).profit_factor is None
    assert result.trade_figures([]) is None


def test_the_other_cost_levels_are_only_true_twins(client):  # noqa: F811
    mine = {"costs_hash": "sha256:c"}
    others = {
        "twin-old": {"cost_level": "2x"},
        "twin": {"cost_level": "2x"},
        "free": {"cost_level": "none", "costs_hash": None, "commission_plan": None},
        "cash": {"cost_level": "2x", "starting_cash": "99.00"},
        "paper": {"cost_level": "2x", "replication_mode": True},
        "other-costs": {"cost_level": "2x", "costs_hash": "sha256:other"},
        "failed": {"cost_level": "2x", "status": "failed"},
        "going": {"cost_level": "none", "costs_hash": None, "status": "running"},
        "other-platform": {"cost_level": "2x", "git_commit": "abc"},
        "me": {},
    }
    for n, (rid, over) in enumerate(others.items()):
        run(client, rid, at=T0 + timedelta(minutes=n), **(mine | over))
    runs = client.app.state.runs.list()
    me = client.app.state.runs.get("me")
    assert [r.id for r in result.cost_levels(me, runs)] == ["free", "me", "twin"]
    limited = [r.model_copy(update={"warnings": ["RISK LAYER ON: risk.yaml 1"]}) for r in runs]
    assert result.cost_levels(me, limited) == []  # other risk limits are not "other costs"
    page = client.get("/runs/me").text
    assert "The same run at other costs" in page and 'href="/runs/twin"' in page
    assert 'href="/runs/cash"' not in page and 'href="/runs/twin-old"' not in page
    for unfinished in ("failed", "going"):  # nothing of its own to compare
        page = client.get(f"/runs/{unfinished}")
        assert page.status_code == 200 and "The same run at other costs" not in page.text
    alone = client.app.state.runs.get("cash")
    assert result.cost_levels(alone, runs) == []


def test_a_stress_run_links_back_to_the_validation_that_made_it(client):  # noqa: F811
    run(client, "r1")
    run(client, "stress", cost_level="2x")
    validation(client, "v1", chosen="r1", made=["stress"])
    page = client.get("/runs/stress").text
    assert 'href="/validations/v1"' in page and "judged another one" in page
    assert "judged another one" not in client.get("/runs/r1").text


def test_the_runs_list_filters_from_its_address_and_never_sorts_by_result(client):  # noqa: F811
    run(client, "good", cost_level="none")
    run(client, "bad", status="failed", at=T0 + timedelta(minutes=1))
    page = client.get("/runs").text
    assert 'href="/runs?status=failed"' in page and "sort=" not in page
    failed = client.get("/runs?status=failed").text
    assert 'href="/runs/bad"' in failed and 'href="/runs/good"' not in failed
    assert "1 of 2 runs" in failed
    nothing = client.get("/runs?status=failed&costs=none").text
    assert "No run matches" in nothing and 'href="/runs"' in nothing
    # an unknown value shows everything rather than nothing
    odd = client.get("/runs?status=%22%3E&costs=9x").text
    assert 'href="/runs/bad"' in odd and 'href="/runs/good"' in odd


def test_settings_that_differ_are_named_and_the_rest_left_out():
    def r(rid, **params):
        return SimpleNamespace(id=rid, params=params)

    lines = compare.telling_settings(
        {"a": [r("1", n=1, k=5), r("2", n=2, k=5)], "b": [r("3", x=1), r("4", y=1)], "c": [r("5")]}
    )
    assert lines == {"1": "n=1", "2": "n=2", "3": "x=1", "4": "y=1", "5": ""}


def test_shuffles_are_counted_from_the_file_with_the_time_of_the_last(tmp_path):
    v = SimpleNamespace(id="v1", permutations_done=0, n_permutations=1000)
    tz = ZoneInfo("UTC")
    assert shuffles(v, tmp_path, tz).startswith("No shuffle saved yet")
    (tmp_path / "v1").mkdir()
    file = tmp_path / "v1" / "perms.jsonl"
    file.write_text('{"seed": 1}\n{"seed": 2}\n')
    at = datetime.now(UTC) - timedelta(minutes=5, seconds=10)
    os.utime(file, (at.timestamp(), at.timestamp()))
    assert shuffles(v, tmp_path, tz).startswith(
        "2 of 1,000 shuffles saved, the last one 5 minutes ago ("
    )
    now = datetime(2026, 12, 25, tzinfo=UTC)
    assert ago(now - timedelta(hours=1), now) == "1 hour ago"
    assert ago(now + timedelta(seconds=5), now) == "less than a minute ago"


def test_the_progress_track_says_what_is_missing_and_never_that_work_is_under_way():
    from paper2prod.web.workspace import STEPS, Item

    def label(*marks):
        rest = [""] * (len(STEPS) - len(marks))
        word = Item("x", "x", "Backtest", "SPY", "equity", False, None, [*marks, *rest], "")
        return word.label

    assert "Validation not done yet" in label("ok", "ok", "ok", "ok", "now")
    assert "Paper missing, Spec missing" in label("half", "half", "ok", "now")
    assert "in progress" not in label("ok", "now", "ok", "now")

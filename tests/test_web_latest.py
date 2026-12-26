"""What the research pages say about a strategy's latest run and validation: the same on every
page, with the cost level in words, and never calling something failed or under way that isn't."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml

from paper2prod.validation.store import ValidationStore
from paper2prod.web.latest import clock, headline_run, running_validation, unfinished_validations
from paper2prod.web.workspace import Workspace

from .test_pipeline import T0, client, run, validation  # noqa: F401 (client is a fixture)
from .test_web_strategies import main, text

SID = "hold-session"


def later(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


@pytest.fixture
def paper(client):  # noqa: F811
    """The strategy's own paper, being read."""
    store = client.app.state.store
    from paper2prod.research.store import PaperMeta

    p = store.create(PaperMeta.model_validate({"title": "Tester paper", "authors": ["Tester"]}))
    folder = store.folder(p.id)
    folder.rename(folder.parent / "tester2020")
    meta = folder.parent / "tester2020" / "paper.yaml"
    meta.write_text(yaml.safe_dump(yaml.safe_load(meta.read_text()) | {"id": "tester2020"}))
    store.set_status("tester2020", "reading")
    return store


def item(client):  # noqa: F811
    return Workspace(client.app.state).items[SID]


def test_after_a_validation_every_page_shows_the_run_it_judged(client):  # noqa: F811
    run(client, "r1", sharpe=1.23)
    run(client, "r2", sharpe=2.5, at=later(1), cost_level="none")
    run(client, "r3", sharpe=-3.0, at=later(2), cost_level="2x")
    run(client, "r4", sharpe=9.0, at=later(3), cost_level="none", replication_mode=True)
    validation(client, "v-ok", made=("r2", "r3", "r4"))
    path = text(main(client, f"/strategies/{SID}"))
    assert "Latest Sharpe 1.23, 1x costs" in path
    assert "1.23 Sharpe, long-only, 1x costs" in text(main(client, "/"))
    assert item(client).latest_run == "r1"

    run(client, "r5", sharpe=0.4, at=later(9))  # a newer backtest is the latest again
    assert "Latest Sharpe 0.40, 1x costs" in text(main(client, f"/strategies/{SID}"))
    assert "0.40 Sharpe, long-only, 1x costs" in text(main(client, "/"))
    assert item(client).latest_run == "r5"


def test_a_run_without_costs_is_never_called_after_costs(client):  # noqa: F811
    run(client, "free", cost_level="none")
    run(client, "paid", at=later(1))
    page = text(main(client, "/runs/free"))
    assert "Sharpe, before costs" in page and "Equity, before costs" in page
    assert "after costs" not in page
    assert "Sharpe, 1x costs" in text(main(client, "/runs/paid"))


def test_backtested_and_unfinished_runs_are_not_shown_as_failures(client):  # noqa: F811
    run(client, "r1", status="running")
    now = item(client)
    assert now.word == "Started Nov 27, not finished" and now.tone == "" and now.marks[3] == "now"
    path = text(main(client, f"/strategies/{SID}"))
    assert "Not finished" in path and "Failed" not in path

    run(client, "r2", at=later(1), replication_mode=True)
    assert item(client).tone == "" and item(client).stage == "Code"
    run(client, "r3", at=later(2))
    now = item(client)
    assert (now.word, now.tone, now.marks[3]) == ("Backtested", "", "ok")


def test_a_failed_first_run_still_says_so(client):  # noqa: F811
    run(client, "r1", status="failed")
    now = item(client)
    assert (now.word, now.tone, now.marks[3]) == ("Runs failed", "bad", "bad")


def test_an_old_interrupted_validation_does_not_hide_a_newer_finished_one(client):  # noqa: F811
    run(client, "r1")
    validation(client, "v-old", status="running", done=3)
    vals = ValidationStore(client.app.state.runs).list()
    assert running_validation(vals).id == "v-old" and unfinished_validations(vals) == []

    validation(client, "v-new", at=later(5))
    vals = ValidationStore(client.app.state.runs).list()
    assert running_validation(vals) is None
    assert [v.id for v in unfinished_validations(vals)] == ["v-old"]
    home = text(main(client, "/"))
    assert "Gate 1 review waiting" in home and "Validating" not in home
    path = text(main(client, f"/strategies/{SID}"))
    assert "3 of 10 shuffles saved" in path
    assert "--resume v-old" in path and "never while it is still going" in path
    assert "Not finished" in text(main(client, "/reports"))

    validation(client, "v-again", status="running", at=later(9))  # really a new one
    assert running_validation(ValidationStore(client.app.state.runs).list()).id == "v-again"
    assert "Don&#39;t run it while the validation is still going" in main(
        client, f"/strategies/{SID}"
    ) or "isn&#39;t in your library" in main(client, f"/strategies/{SID}")


def test_failed_rules_are_called_failed_on_the_card_and_in_reports(client):  # noqa: F811
    run(client, "r1")
    validation(client, "v-ok", failed=("cost_stress", "walk_forward"))
    home = text(main(client, "/"))
    assert "2 rules failed" in home and "Ready for Gate 1" not in home
    page = text(main(client, "/reports"))
    assert "2 failed" in page and "Failed: Walk-forward, Cost stress" in page
    assert "COUNTS" not in page


def test_a_rejected_paper_leaves_nothing_under_way(client, paper):  # noqa: F811
    run(client, "r1")
    validation(client, "v-ok", failed=("cost_stress",))
    before = client.get(f"/strategies/{SID}").text
    assert "/reports/v-ok/promote" in before and "Reject the paper…" in before

    paper.reject("tester2020", "Nothing left after costs")
    now = item(client)
    assert now.stage == "Rejected" and not {"now", "wait"} & set(now.marks)
    assert now.label.startswith("2 of 12 steps done: Paper rejected")
    page = client.get(f"/strategies/{SID}").text
    words = text(page)
    assert "/reports/v-ok/promote" not in page and "Only you" not in words
    assert "Nothing left after costs" in words and "Closed" in words
    assert 'href="/reports/v-ok"' in page  # what the validation found stays open to read
    assert "/checks" not in page and "Reject the paper…" not in page


def test_the_reject_form_opens_filled_in_but_rejects_nothing(client, paper):  # noqa: F811
    run(client, "r1")
    validation(client, "v-ok", failed=("cost_stress",))
    assert "?reject=1#reject" in client.get(f"/strategies/{SID}").text
    page = client.get("/papers/tester2020?reject=1").text
    assert '<details id="reject" open>' in page
    assert "hold-session failed 1 rule. Cost stress: cost_stress is negative" in page
    assert paper.get("tester2020").status == "reading"
    assert '<details id="reject">' in client.get("/papers/tester2020").text


def test_library_search_keeps_the_status_and_finds_a_rejection(client, paper):  # noqa: F811
    from paper2prod.research.store import PaperMeta

    paper.reject("tester2020", "Nothing left after costs")
    paper.create(PaperMeta.model_validate({"title": "An open paper", "authors": ["Open"]}))
    paper.reject(
        paper.create(PaperMeta.model_validate({"title": "Another one", "authors": ["B"]})).id, "No"
    )
    hx = {"hx-request": "true", "hx-target": "results"}
    part = client.get("/papers?status=rejected&q=left+after", headers=hx).text
    assert 'name="status" form="library-filters" value="rejected"' in part
    assert "Tester paper" in part and "Another one" not in part
    assert "Tester paper" in client.get(f"/papers?q={SID}", headers=hx).text
    everything = client.get("/papers?holding=any", headers=hx).text
    assert everything.index("An open paper") < everything.index("Another one")
    home = client.get("/").text
    assert 'href="/papers/tester2020"' in home and "1 paper in your library is still" in home


def test_the_headline_run_is_never_just_the_last_variant_a_validation_tried():
    def r(rid, cost="1x", replication=False, **params):
        return SimpleNamespace(
            id=rid, status="ok", cost_level=cost, replication_mode=replication, params=params
        )

    def v(vid, runs, chosen=None, status="ok", params=None):
        result = {"chosen_run_id": chosen} if chosen else None
        return SimpleNamespace(
            id=vid, status=status, run_ids=runs, result=result, chosen_params=params
        )

    first = [r("a-2x", "2x", n=1), r("a-none", "none", n=1), r("a2", n=2), r("a1", n=1)]
    done = v("v1", ["a1", "a2", "a-none", "a-2x"], chosen="a1")
    assert headline_run(first, [done]).id == "a1"
    # one more run at 2x costs must not switch it to the last variant
    assert headline_run([r("mine-2x", "2x", n=1), *first], [done]).id == "a1"
    # nor must a second validation that hasn't finished, or one that failed
    second = [r("b-2x", "2x", n=1), r("b3", n=3), r("b1", n=1)]
    for status in ("running", "failed"):
        going = v("v2", ["b1", "b3", "b-2x"], status=status, params={"n": 1})
        assert headline_run([*second, *first], [going, done]).id == "a1"
        assert headline_run(second, [going]).id == "b1"  # the settings it chose
        assert headline_run([r("mine", n=9), *second, *first], [going, done]).id == "mine"


def test_headline_run_and_clock():
    assert headline_run([], []) is None
    now = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    assert clock(T0, UTC, now) == "15:00" and clock(T0 - timedelta(days=3), UTC, now) == "Nov 24"

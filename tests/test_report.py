"""The Gate 1 report: built from a finished validation, self-contained, and shown in the app."""

import re
from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from paper2prod.calendar import TradingCalendar
from paper2prod.report import charts
from paper2prod.report.data import ReportError, build, infer_window
from paper2prod.report.render import write_report
from paper2prod.research.store import PaperStore
from paper2prod.validation.store import ValidationStore
from paper2prod.web.app import create_app

from .test_backtest import settings
from .test_validation import catalog, project, validate  # noqa: F401 (fixtures)


@pytest.fixture
def finished(project):  # noqa: F811 (the imported fixture)
    v = validate(project, n=3)
    assert v.status == "ok", v.error
    return project, v


def test_a_finished_validation_writes_its_report(finished):
    proj, v = finished
    path = proj / "data" / "reports" / f"{v.id}.html"
    assert path.exists()  # written by run_validation itself
    html = path.read_text()
    assert "<script" not in html  # works anywhere, no JavaScript
    assert not re.search(r'(src|href)="https?://', html)  # nothing fetched from the network
    assert "@font-face" in html and "base64," in html  # fonts inlined
    assert (
        "<title>SYNTHETIC" in html
        and 'class="stamp">SYNTHETIC' in html
        and 'class="stamp">DEMO' in html
    )
    assert "can&#39;t count toward Gate 1" in html or "can't count toward Gate 1" in html
    assert html.count('class="r-test r-') == 8
    assert f"{v.result['passed']} of {v.result['of']}" in html
    assert "rules v0.4" in html


def test_report_content(finished):
    proj, v = finished
    ctx = build(v.id, settings(proj), base_dir=proj, library=PaperStore(proj / "library"))
    names = [s.name for s in ctx["series"]]
    assert names[0] == "Long-only, after costs"
    assert any(n.startswith("Paper's version (long-short), before costs") for n in names)
    assert any(n.startswith("Buy and hold SPY") for n in names)
    assert ctx["benchmark_note"] == "close \u2212 30 min to close \u2212 6 min"
    assert ctx["cost_rows"][0]["label"] == "None" and len(ctx["cost_rows"]) == 3
    assert all(r["trades"] for r in ctx["cost_rows"])
    assert ctx["n_variants"] == 1 and ctx["variant_rows"][0]["chosen"]
    assert any(
        "research only" in r["version"] for r in ctx["variant_rows"]
    )  # the paper run, listed
    assert len(ctx["perm"]["values"]) == 3
    assert ctx["paper_label"] == "Gao (2024)"
    assert not ctx["gate_eligible"]


def test_report_refuses_unfinished_or_unknown_validations(finished):
    proj, v = finished
    s = settings(proj)
    with pytest.raises(ReportError, match="no validation"):
        write_report("nope", s, base_dir=proj)
    from paper2prod.backtest.runs import RunStore

    ValidationStore(RunStore(proj / "data" / "p2p.db")).update(v.id, status="running")
    with pytest.raises(ReportError, match="hasn't finished"):
        write_report(v.id, s, base_dir=proj)


def test_report_in_the_app(finished):
    proj, v = finished
    app = create_app(settings(proj), allowed_hosts={"testserver"}, base_dir=proj)
    client = TestClient(app)
    page = client.get(f"/reports/{v.id}").text
    assert 'id="growth-data"' in page and "/static/report.js" in page and 'href="/runs/' in page
    assert 'aria-current="page">Reports' in page
    listing = client.get("/reports").text
    assert f'href="/reports/{v.id}"' in listing and "SYNTHETIC" in listing
    redirect = client.get(f"/validations/{v.id}", follow_redirects=False)
    assert redirect.headers["location"] == f"/reports/{v.id}"
    assert client.get("/reports/nope").status_code == 404
    assert client.get("/static/report.js").status_code == 200


def test_benchmark_window_override(finished):
    import yaml

    proj, v = finished
    yml = proj / "examples" / "gao2018-demo" / "strategy.yaml"
    data = yaml.safe_load(yml.read_text())
    data["benchmark_window"] = {"start": "open+0", "end": "close-0"}
    yml.write_text(yaml.safe_dump(data))
    ctx = build(v.id, settings(proj), base_dir=proj)
    assert ctx["benchmark_note"] == "open to close"


# --- pieces --------------------------------------------------------------------------------------


def test_infer_window_measures_from_the_nearer_edge():
    cal = TradingCalendar()
    rows = []
    for day in (date(2024, 7, 2), date(2024, 7, 3)):  # 07-03 closes early, at 13:00
        _, close = cal.open_close(day)
        for side, before in (("buy", 30), ("sell", 6)):
            ts = pd.Timestamp(close) - pd.Timedelta(minutes=before)
            rows.append({"session": day, "ts": ts.value, "side": side})
    assert infer_window(pd.DataFrame(rows), cal) == ("close-30", "close-6")
    assert infer_window(pd.DataFrame(columns=["session", "ts", "side"]), cal) is None


def test_chart_ticks_and_empty_states():
    assert charts._ticks(0.8, 1.8) == pytest.approx([0.8, 1.0, 1.2, 1.4, 1.6, 1.8])
    assert charts._fmt(1.25, 0.25) == "1.25" and charts._fmt(-1.0, 0.5) == "\u22121.0"
    assert "No shuffle results" in charts.histogram([], None)
    assert "not enough data" in charts.window_bars([])
    assert "Too few trades" in charts.drawdown_band({"low": None})

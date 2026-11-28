from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from paper2prod.config import Settings
from paper2prod.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"origin": "http://testserver"}


def make_client(tmp_path: Path, **research) -> TestClient:
    settings = Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "research": {
                "library_path": str(tmp_path / "library"),
                "seeds_path": str(ROOT / "seeds"),
                "max_pdf_mb": 1,
            }
            | research,
        }
    )
    app = create_app(settings, allowed_hosts={"testserver"}, base_dir=tmp_path)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def client(tmp_path) -> TestClient:
    return make_client(tmp_path)


def add_gao(client: TestClient, **extra) -> str:
    form = {
        "title": "Market Intraday Momentum",
        "authors": "Gao; Han; Li; Zhou",
        "venue": "Journal of Financial Economics",
        "published": "2018",
        "holding_bucket": "intraday",
        "holding_note": "30 min, last half hour",
        "long_only": "yes",
        "universe": "SPY",
        "sample_start": "1993",
        "sample_end": "2013",
    } | extra
    resp = client.post("/papers/new", data=form, headers=ORIGIN)
    assert resp.status_code == 303, resp.text
    return resp.headers["location"].split("?")[0].rsplit("/", 1)[1]


# --- security --------------------------------------------------------------------------


def test_bad_host_is_refused(client):
    assert client.get("/papers", headers={"host": "evil.example"}).status_code == 403


def test_cross_origin_post_is_refused(client):
    resp = client.post(
        "/papers/new", data={"title": "x"}, headers={"origin": "https://evil.example"}
    )
    assert resp.status_code == 403


def test_post_without_origin_or_referer_is_refused(client):
    assert client.post("/papers/new", data={"title": "x"}).status_code == 403


def test_same_origin_referer_is_accepted(client):
    resp = client.post(
        "/papers/new", data={"title": "x"}, headers={"referer": "http://testserver/papers/new"}
    )
    assert resp.status_code == 303


def test_security_headers(client):
    resp = client.get("/papers")
    assert "default-src 'self'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"


# --- library ---------------------------------------------------------------------------


def test_empty_library_shows_empty_state(client):
    resp = client.get("/papers")
    assert resp.status_code == 200
    assert "Your library is empty" in resp.text


def test_add_paper_then_it_is_listed(client, tmp_path):
    pid = add_gao(client)
    assert pid == "gao2018"
    assert (tmp_path / "library" / "gao2018" / "paper.yaml").is_file()
    resp = client.get("/papers")
    assert "Market Intraday Momentum" in resp.text
    assert "Gao, Han, Li &amp; Zhou" in resp.text


def test_add_paper_with_bad_date_rerenders_with_values(client):
    resp = client.post(
        "/papers/new", data={"title": "Keep me", "published": "June 2018"}, headers=ORIGIN
    )
    assert resp.status_code == 422
    assert "YYYY" in resp.text
    assert 'value="Keep me"' in resp.text


def test_filters_and_status_tabs(client):
    add_gao(client)
    add_gao(client, title="Overnight thing", authors="Smith", holding_bucket="overnight")
    default = client.get("/papers")
    assert "Market Intraday Momentum" in default.text
    assert "Overnight thing" not in default.text  # default holding filter: intraday or not set
    assert "Overnight thing" in client.get("/papers?holding=any").text
    assert "Market Intraday" not in client.get("/papers?q=overnight&holding=any").text
    assert "Market Intraday" not in client.get("/papers?status=rejected").text
    partial = client.get("/papers", headers={"hx-request": "true", "hx-target": "results"})
    assert "<html" not in partial.text and "<table>" in partial.text


# --- paper page, edit, status ----------------------------------------------------------


def test_paper_page_renders_spec_fields(client):
    pid = add_gao(client)
    resp = client.get(f"/papers/{pid}")
    assert resp.status_code == 200
    for label in ["Universe and data", "Signal, entry and exit", "Costs the paper assumed"]:
        assert label in resp.text
    assert "No PDF yet" in resp.text


def test_unknown_paper_is_404(client):
    assert client.get("/papers/nope2000").status_code == 404
    assert client.get("/papers/..%2F..%2Fetc").status_code == 404


def test_edit_marks_reports_stale(client, tmp_path):
    pid = add_gao(client)
    form = {"title": "Market Intraday Momentum", "authors": "Gao", "published": "2018-06-01"}
    form |= {"sample_start": "1993", "sample_end": "2013"}
    assert client.post(f"/papers/{pid}/edit", data=form, headers=ORIGIN).status_code == 303
    page = client.get(f"/papers/{pid}").text
    assert "Publication date changed" in page and "Reports made before then are stale" in page


def test_reject_needs_reason_and_reopen_works(client):
    pid = add_gao(client)
    url = f"/papers/{pid}/status"
    bad = client.post(url, data={"action": "reject", "reason": ""}, headers=ORIGIN)
    assert bad.status_code == 422
    ok = client.post(url, data={"action": "reject", "reason": "No edge"}, headers=ORIGIN)
    assert ok.status_code == 303
    assert "Rejected: No edge" in client.get("/papers?status=rejected").text
    reopen = client.post(url, data={"action": "reopen"}, headers=ORIGIN)
    assert reopen.status_code == 303
    assert "No edge" in client.get(f"/papers/{pid}?tab=history").text


def test_system_status_cant_be_set_from_ui(client):
    pid = add_gao(client)
    resp = client.post(
        f"/papers/{pid}/status", data={"action": "set", "to": "live"}, headers=ORIGIN
    )
    assert resp.status_code == 422


# --- spec, notes, PDF ------------------------------------------------------------------


def test_save_spec_with_citations(client, tmp_path):
    pid = add_gao(client)
    form = {
        "signal_entry_exit-value": "Buy at 15:30 ET if the signal > 0",
        "signal_entry_exit-deviation": "long only",
        "signal_entry_exit-page": ["9", ""],
        "signal_entry_exit-quote": ["The first half-hour return predicts the last.", ""],
    }
    assert client.post(f"/papers/{pid}/spec", data=form, headers=ORIGIN).status_code == 303
    raw = yaml.safe_load((tmp_path / "library" / pid / "spec.yaml").read_text())
    field = raw["fields"]["signal_entry_exit"]
    assert field["citations"] == [
        {"page": 9, "quote": "The first half-hour return predicts the last."}
    ]
    assert field["deviation"] == "long only"
    page = client.get(f"/papers/{pid}").text
    assert 'data-goto-page="9"' in page and "1 of 5 fields" in page


def test_citation_without_page_is_refused(client):
    pid = add_gao(client)
    form = {"costs-page": [""], "costs-quote": ["a quote but no page"]}
    assert client.post(f"/papers/{pid}/spec", data=form, headers=ORIGIN).status_code == 422


def test_save_notes_writes_file(client, tmp_path):
    pid = add_gao(client)
    resp = client.post(
        f"/papers/{pid}/notes", data={"notes": "# Notes\nGood paper"}, headers=ORIGIN
    )
    assert resp.status_code == 303
    assert (tmp_path / "library" / pid / "notes.md").read_text() == "# Notes\nGood paper"


def test_pdf_upload_rejects_non_pdf_and_serves_pdf(client):
    pid = add_gao(client)
    bad = client.post(
        f"/papers/{pid}/pdf", files={"pdf": ("x.pdf", b"<html>", "application/pdf")}, headers=ORIGIN
    )
    assert bad.status_code == 422
    ok = client.post(
        f"/papers/{pid}/pdf",
        files={"pdf": ("x.pdf", b"%PDF-1.7 x", "application/pdf")},
        headers=ORIGIN,
    )
    assert ok.status_code == 303
    got = client.get(f"/papers/{pid}/pdf")
    assert got.headers["content-type"] == "application/pdf"
    assert got.content == b"%PDF-1.7 x"


# --- import ----------------------------------------------------------------------------


def test_import_screen_and_import(client):
    page = client.get("/papers/import")
    assert page.status_code == 200 and "Equities" in page.text and "1/N" in page.text
    resp = client.post(
        "/papers/import",
        data={"list": "awesome-systematic-trading", "entry": ["0", "1"]},
        headers=ORIGIN,
    )
    assert resp.status_code == 303 and "imported=2" in resp.headers["location"]
    again = client.get("/papers/import")
    assert again.text.count("In library") == 2
    empty = client.get("/papers/import?list=intraday")
    assert "Intraday is empty" in empty.text


def test_library_path_setting_is_honoured(tmp_path):
    client = make_client(tmp_path, library_path=str(tmp_path / "elsewhere"))
    add_gao(client)
    assert (tmp_path / "elsewhere" / "gao2018" / "paper.yaml").is_file()


# --- data overlap (M1) -----------------------------------------------------------------


def write_catalog_manifest(path: Path, *, synthetic: bool = False) -> None:
    from datetime import UTC, date, datetime

    from paper2prod.data.manifest import Entry, GeneratorInfo, Manifest, save_manifest

    entry = Entry(
        source="synthetic" if synthetic else "databento",
        dataset="gbm-ushape-v1" if synthetic else "XNAS.ITCH",
        schema="ohlcv-1m",
        symbols=["SPY"],
        start=date(2018, 5, 1),
        end=date(2026, 11, 26),
        records=1,
        loaded_at=datetime(2026, 11, 27, tzinfo=UTC),
    )
    generator = GeneratorInfo(model="m", seed=1, effect="0", start_price="1") if synthetic else None
    save_manifest(path, Manifest(synthetic=synthetic, generator=generator, entries=[entry]))


def make_client_with_catalog(tmp_path: Path, *, synthetic: bool = False) -> TestClient:
    catalog = tmp_path / "catalog"
    write_catalog_manifest(catalog, synthetic=synthetic)
    settings = Settings.model_validate(
        {
            "display_timezone": "America/Vancouver",
            "base_currency": "CAD",
            "data": {"catalog_path": str(catalog)},
            "research": {
                "library_path": str(tmp_path / "library"),
                "seeds_path": str(ROOT / "seeds"),
            },
        }
    )
    app = create_app(settings, allowed_hosts={"testserver"}, base_dir=tmp_path)
    return TestClient(app, follow_redirects=False)


def test_overlap_shown_and_filterable_with_real_catalog(tmp_path):
    client = make_client_with_catalog(tmp_path)
    add_gao(client)  # sample 1993-2013, published 2018
    add_gao(
        client,
        title="Recent paper",
        authors="Zarattini",
        published="2024",
        sample_start="2019",
        sample_end="2023",
    )
    page = client.get("/papers").text
    assert "2018-05-01 → 2026-11-26" in page
    assert "None in catalog · post-pub only" in page and ">Full<" in page
    inside = client.get("/papers?data=inside").text
    assert "Recent paper" in inside and "Market Intraday Momentum" not in inside
    post = client.get("/papers?data=post_pub").text
    assert "Market Intraday Momentum" in post and "Recent paper" not in post
    assert "None in catalog · post-pub only" in client.get("/papers/gao2018").text


def test_synthetic_catalog_never_counts_as_coverage(tmp_path):
    client = make_client_with_catalog(tmp_path, synthetic=True)
    add_gao(client)
    page = client.get("/papers").text
    assert "not built yet" in page and "No catalog yet" in page
    # The filter is disabled and ignored without a real catalog.
    assert "Market Intraday Momentum" in client.get("/papers?data=inside").text


def test_a_page_number_in_non_ascii_digits_is_a_form_error_not_a_crash(client):
    pid = add_gao(client)
    form = {"costs-value": "x", "costs-page": "\N{SUPERSCRIPT TWO}", "costs-quote": "A quote."}
    resp = client.post(f"/papers/{pid}/spec", data=form, headers=ORIGIN)
    assert resp.status_code == 422 and "page number" in resp.text

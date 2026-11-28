"""The spec check: complete fields, citations, and quotes found on their page of the PDF."""

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from paper2prod.cli import app
from paper2prod.research.spec import FIELD_KEYS, Citation, Replication, Spec, SpecField
from paper2prod.research.store import LibraryError, PaperMeta, PaperStore
from paper2prod.research.validate import check_paper, check_spec, normalize

from .pdfgen import make_pdf

ROOT = Path(__file__).resolve().parents[1]
SHARPE_QUOTE = "The timing strategy earns an annualized Sharpe ratio of 1.25 over the sample."
PAGES = [
    ["A test document for the spec check.", "It is not a real paper."],
    [
        "The first half hour return predicts the last half hour return.",
        "We use one minute bars of the index fund over the whole sample.",
        "Positions are closed at the end of every trading day without exc-",
        "eption, so nothing is held overnight.",
    ],
    [
        "Trading costs are one basis point per side in our tests.",
        "The sample is 1993 to 2013.",
        "The timing strategy earns an annualized Sharpe ratio of 1.25 over the sample.",
    ],
]
QUOTES = {
    "universe_data": (2, "We use one minute bars of the index fund over the whole sample."),
    "signal_entry_exit": (2, "The first half hour return predicts the last half hour return."),
    "holding_flatten": (
        2,
        "Positions are closed at the end of every trading day without exception, "
        "so nothing is held overnight.",
    ),
    "costs": (3, "Trading costs are one basis point per side in our tests."),
    "sample_results": (3, "The sample is 1993 to 2013."),
}


def full_spec(paper_id: str, **overrides) -> Spec:
    fields = {}
    for key in FIELD_KEYS:
        page, quote = overrides.get(key, QUOTES[key])
        fields[key] = SpecField(value=f"Our {key}", citations=[Citation(page=page, quote=quote)])
    replication = Replication(
        sharpe=1.25,
        citations=[
            Citation(
                page=3,
                quote=SHARPE_QUOTE,
            )
        ],
    )
    return Spec(paper_id=paper_id, fields=fields, replication=replication)


@pytest.fixture
def store(tmp_path) -> PaperStore:
    return PaperStore(tmp_path / "library")


def add_paper(store: PaperStore, *, pdf: bool = True, **meta) -> str:
    fields = {
        "title": "A test paper",
        "authors": ["Tester"],
        "published": "2018",
        "sample": {"start": "1993", "end": "2013"},
    } | meta
    paper = store.create(PaperMeta.model_validate(fields))
    if pdf:
        store.save_pdf(paper.id, make_pdf(PAGES))
    return paper.id


def errors(check) -> list[str]:
    return [f"{i.field}: {i.message}" for i in check.errors]


# --- matching ------------------------------------------------------------------------------


def test_normalize_handles_ligatures_quotes_dashes_and_line_breaks():
    assert normalize("e\ufb03cient \u201cfirst\u201d half\u2013hour") == normalize(
        'efficient "first" half-hour'
    )
    assert normalize("without exc-\neption") == normalize("without exception")
    assert normalize("Return") != normalize("return")  # case still matters


def test_a_complete_spec_passes(store):
    pid = add_paper(store)
    store.save_spec(full_spec(pid))
    check = check_paper(store, pid)
    assert check.ok, errors(check)
    assert check.warnings == []


def test_a_quote_on_the_wrong_page_names_the_right_one(store):
    pid = add_paper(store)
    store.save_spec(full_spec(pid, costs=(2, QUOTES["costs"][1])))
    check = check_paper(store, pid)
    assert errors(check) == [
        "costs: p. 2: the quote isn't on that page; it is on page 3: "
        "\u201cTrading costs are one basis point per side in our tests.\u201d"
    ]


def test_a_quote_not_in_the_paper_is_an_error(store):
    pid = add_paper(store)
    store.save_spec(full_spec(pid, costs=(3, "Trading costs are ten basis points per side.")))
    (err,) = errors(check_paper(store, pid))
    assert err.startswith("costs: p. 3: the quote isn't on that page:") and "it is on" not in err


def test_page_past_the_end_and_empty_quote(store):
    pid = add_paper(store)
    store.save_spec(full_spec(pid, costs=(9, QUOTES["costs"][1]), sample_results=(3, "  ")))
    assert errors(check_paper(store, pid)) == [
        "costs: p. 9: the PDF has only 3 pages",
        "sample_results: p. 3: the quote is empty",
    ]


def test_empty_fields_and_missing_citations(store):
    pid = add_paper(store)
    spec = full_spec(pid)
    spec.fields["costs"] = SpecField()
    spec.fields["sample_results"] = SpecField(value="Our results, no citation")
    store.save_spec(spec)
    assert errors(check_paper(store, pid)) == [
        "costs: empty",
        "sample_results: no citation: add the page and the exact sentence it rests on",
    ]


def test_no_pdf_is_an_error(store):
    pid = add_paper(store, pdf=False)
    store.save_spec(full_spec(pid))
    assert errors(check_paper(store, pid)) == [
        "None: no paper.pdf: add the PDF so each quote can be checked"
    ]


def test_a_pdf_without_text_is_an_error(store):
    pid = add_paper(store, pdf=False)
    store.save_pdf(pid, make_pdf([[], []]))
    store.save_spec(full_spec(pid))
    assert "no text layer" in errors(check_paper(store, pid))[0]


def test_warnings_short_quotes_and_missing_paper_dates(store):
    pid = add_paper(store, published=None, sample={})
    store.save_spec(full_spec(pid, sample_results=(3, "1993 to 2013")))
    check = check_paper(store, pid)
    assert check.ok, errors(check)
    assert [i.message for i in check.warnings] == [
        "p. 3: a short quote; copy the whole sentence",
        "no publication date: the post-publication test (M5) needs it",
        "no sample period: the replication test (M5) needs it",
    ]


def test_demo_specs_only_warn_about_citations_and_the_pdf():
    spec = Spec.model_validate(
        yaml.safe_load((ROOT / "examples/gao2018-demo/spec.yaml").read_text())
    )
    assert spec.demo and spec.filled_count == 5
    check = check_spec(spec)
    assert check.ok and len(check.warnings) == 6  # 5 citations, and no replication target


# --- what it gates ---------------------------------------------------------------------------


def test_spec_written_needs_a_passing_check(store):
    pid = add_paper(store)
    with pytest.raises(LibraryError, match="the spec check found 5 errors"):
        store.set_status(pid, "spec_written")
    store.save_spec(full_spec(pid))
    assert store.set_status(pid, "spec_written").status == "spec_written"
    assert store.set_status(pid, "reading").status == "reading"  # other moves aren't checked


def test_cli_spec_check(store, tmp_path, monkeypatch):
    pid = add_paper(store)
    monkeypatch.setattr("paper2prod.cli._paper_store", lambda settings: store)
    monkeypatch.setattr("paper2prod.cli._settings_or_exit", lambda: None)
    runner = CliRunner()
    bad = runner.invoke(app, ["spec", "check", pid])
    assert bad.exit_code == 1 and "5 errors" in bad.output
    store.save_spec(full_spec(pid))
    good = runner.invoke(app, ["spec", "check", pid])
    assert good.exit_code == 0 and "No errors" in good.output
    demo = runner.invoke(
        app, ["spec", "check", "--file", str(ROOT / "examples/gao2018-demo/spec.yaml")]
    )
    assert demo.exit_code == 0 and "No errors, 6 warnings" in demo.output


def test_replication_target_needs_a_citation_that_checks_out(store):
    pid = add_paper(store)
    spec = full_spec(pid)
    spec.replication = Replication(sharpe=1.25)
    store.save_spec(spec)
    assert errors(check_paper(store, pid)) == [
        "replication: the paper's Sharpe has no citation: add its page and sentence"
    ]
    spec.replication = Replication(
        sharpe=1.25,
        citations=[
            Citation(
                page=2,
                quote=SHARPE_QUOTE,
            )
        ],
    )
    store.save_spec(spec)
    assert "it is on page 3" in errors(check_paper(store, pid))[0]
    spec.replication = Replication()
    store.save_spec(spec)
    check = check_paper(store, pid)
    assert check.ok and any(i.field == "replication" for i in check.warnings)


@pytest.mark.parametrize("quote", ["-", "\N{EM DASH} \N{EM DASH}", "\N{SOFT HYPHEN}", "- -- -"])
def test_a_quote_of_only_dashes_is_empty_not_found_everywhere(store, quote):
    # Matching ignores hyphens and whitespace, so such a quote has nothing left to look for.
    pid = add_paper(store)
    store.save_spec(full_spec(pid, costs=(2, quote)))
    assert errors(check_paper(store, pid)) == ["costs: p. 2: the quote is empty"]


def test_the_demo_flag_relaxes_nothing_for_a_paper_in_the_library(store):
    # demo: true is for the specs shipped in examples/. Hand-set on a library paper, it must not
    # wave through a spec with no citations and no PDF (its strategy would be promotable).
    pid = add_paper(store, pdf=False)
    fields = {k: SpecField(value=f"Our {k}") for k in FIELD_KEYS}
    store.save_spec(Spec(paper_id=pid, fields=fields, demo=True))
    check = check_paper(store, pid)
    assert not check.ok
    errs = errors(check)
    assert any("no paper.pdf" in e for e in errs) and sum("no citation" in e for e in errs) == 5
    assert any("demo: true is ignored" in w.message for w in check.warnings)
    with pytest.raises(LibraryError):
        store.set_status(pid, "spec_written")

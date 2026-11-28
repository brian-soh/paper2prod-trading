from pathlib import Path

import pytest
import yaml

from paper2prod.research.ids import InvalidPaperId, make_id, validate_id
from paper2prod.research.spec import Citation, Spec, SpecField
from paper2prod.research.store import LibraryError, PaperMeta, PaperNotFound, PaperStore


@pytest.fixture
def store(tmp_path: Path) -> PaperStore:
    return PaperStore(tmp_path / "library", max_pdf_bytes=1024)


def gao(**overrides) -> PaperMeta:
    data = {
        "title": "Market Intraday Momentum",
        "authors": ["Gao", "Han", "Li", "Zhou"],
        "venue": "Journal of Financial Economics",
        "published": "2018",
        "sample": {"start": "1993", "end": "2013"},
    } | overrides
    return PaperMeta.model_validate(data)


# --- ids --------------------------------------------------------------------------------


def test_id_from_first_author_and_year():
    assert make_id(authors=["Lei Gao", "Han"], published="2018-06-01", title="x", taken=[]) == (
        "gao2018"
    )


def test_id_collision_gets_letter_suffix():
    assert make_id(authors=["Gao"], published="2018", title="x", taken=["gao2018"]) == "gao2018b"
    taken = ["gao2018", "gao2018b"]
    assert make_id(authors=["Gao"], published="2018", title="x", taken=taken) == "gao2018c"


def test_id_from_title_without_authors():
    pid = make_id(authors=[], published=None, title="Beat the Market: SPY Momentum!", taken=[])
    assert pid == "beat-the-market-spy-momentum"
    validate_id(pid)


@pytest.mark.parametrize("bad", ["", "../etc", "Gao2018", "a/b", "-x", "x" * 41])
def test_invalid_ids_are_refused(bad):
    with pytest.raises(InvalidPaperId):
        validate_id(bad)


# --- create, read, paths -------------------------------------------------------------------


def test_create_makes_folder_with_files(store):
    paper = store.create(gao())
    folder = store.root / paper.id
    assert paper.id == "gao2018"
    assert {p.name for p in folder.iterdir()} == {"paper.yaml", "spec.yaml", "notes.md"}
    assert paper.status == "to_read"
    assert paper.history[0].to == "to_read"


def test_round_trip_keeps_every_field(store):
    meta = gao(
        link="https://doi.org/10.1016/j.jfineco.2018.05.009",
        universe="SPY",
        asset_class="Equities",
        holding={"bucket": "intraday", "note": "30 min, last half hour"},
        long_only="yes",
    )
    created = store.create(meta)
    loaded = store.get(created.id)
    assert loaded == created
    assert loaded.holding.note == "30 min, last half hour"
    assert loaded.authors_display == "Gao, Han, Li & Zhou"


def test_second_paper_same_author_year_gets_suffix(store):
    assert store.create(gao()).id == "gao2018"
    assert store.create(gao(title="Another")).id == "gao2018b"


@pytest.mark.parametrize("bad", ["../outside", "..", "Gao2018", "a/b"])
def test_paths_outside_the_library_are_refused(store, bad):
    with pytest.raises(PaperNotFound):
        store.folder(bad)


def test_no_temp_files_left_after_writes(store):
    paper = store.create(gao())
    store.save_notes(paper.id, "hello")
    leftovers = [p.name for p in (store.root / paper.id).iterdir() if p.name.startswith(".")]
    assert leftovers == []


def test_invalid_metadata_is_rejected():
    with pytest.raises(ValueError):
        gao(published="June 2018")
    with pytest.raises(ValueError):
        gao(link="ftp://x")
    with pytest.raises(ValueError):
        gao(title="   ")


def test_unreadable_folder_is_reported_not_fatal(store):
    store.create(gao())
    broken = store.root / "broken"
    broken.mkdir()
    (broken / "paper.yaml").write_text("title: [unclosed", encoding="utf-8")
    papers, errors = store.all()
    assert [p.id for p in papers] == ["gao2018"]
    assert len(errors) == 1


# --- status --------------------------------------------------------------------------------


def test_reject_needs_a_reason(store):
    paper = store.create(gao())
    with pytest.raises(LibraryError, match="reason"):
        store.reject(paper.id, "  ")


def test_history_is_append_only_with_reasons_and_reopen(store):
    pid = store.create(gao()).id
    store.set_status(pid, "reading")
    store.reject(pid, "Edge is gone after costs")
    store.reopen(pid, "Try the long-only version")
    store.reject(pid, "Still negative")
    paper = store.get(pid)
    assert [h.to for h in paper.history] == [
        "to_read",
        "reading",
        "rejected",
        "reading",
        "rejected",
    ]
    assert [h.reason for h in paper.history if h.to == "rejected"] == [
        "Edge is gone after costs",
        "Still negative",
    ]
    assert paper.latest_rejection.reason == "Still negative"
    assert paper.history[3].reason == "Try the long-only version"


def test_rejected_paper_must_be_reopened_first(store):
    pid = store.create(gao()).id
    store.reject(pid, "no")
    with pytest.raises(LibraryError, match="reopen"):
        store.set_status(pid, "reading")


@pytest.mark.parametrize("system_status", ["backtested", "paper_trading", "live"])
def test_system_statuses_cant_be_set_by_hand(store, system_status):
    pid = store.create(gao()).id
    with pytest.raises(LibraryError, match="platform"):
        store.set_status(pid, system_status)


def test_reopen_only_from_rejected(store):
    pid = store.create(gao()).id
    with pytest.raises(LibraryError):
        store.reopen(pid)


# --- stale marks ---------------------------------------------------------------------------


def test_changing_published_or_sample_adds_stale_marks(store):
    pid = store.create(gao()).id
    store.update_meta(pid, gao(published="2018-06-01"))
    store.update_meta(pid, gao(published="2018-06-01", sample={"start": "1993", "end": "2014"}))
    marks = store.get(pid).stale_marks
    assert [(m.field, m.old, m.new) for m in marks] == [
        ("published", "2018", "2018-06-01"),
        ("sample", "1993\u20132013", "1993\u20132014"),
    ]


def test_other_edits_and_first_fill_dont_add_stale_marks(store):
    pid = store.create(PaperMeta(title="Imported, no details yet")).id
    store.update_meta(pid, gao(title="Imported, no details yet"))  # fills blanks
    store.update_meta(pid, gao(title="Imported, no details yet", universe="SPY"))
    assert store.get(pid).stale_marks == []


# --- spec, notes, PDF ----------------------------------------------------------------------


def test_spec_citations_round_trip(store):
    pid = store.create(gao()).id
    spec = Spec(
        paper_id=pid,
        fields={
            "signal_entry_exit": SpecField(
                value="Buy at 15:30 ET when the first half-hour return > 0",
                citations=[Citation(page=9, quote="The first half-hour return predicts ...")],
                deviation="long only",
            )
        },
    )
    store.save_spec(spec)
    loaded = store.get_spec(pid)
    assert loaded == spec
    assert loaded.filled_count == 1
    assert list(loaded.fields) == [
        "universe_data",
        "signal_entry_exit",
        "holding_flatten",
        "costs",
        "sample_results",
    ]
    raw = yaml.safe_load((store.root / pid / "spec.yaml").read_text())
    assert raw["fields"]["signal_entry_exit"]["citations"] == [
        {"page": 9, "quote": "The first half-hour return predicts ..."}
    ]


def test_citation_page_must_be_positive():
    with pytest.raises(ValueError):
        Citation(page=0, quote="x")


def test_unknown_spec_field_is_rejected():
    with pytest.raises(ValueError):
        Spec(paper_id="gao2018", fields={"made_up": SpecField()})


def test_pdf_must_be_a_pdf_and_under_the_limit(store):
    pid = store.create(gao()).id
    with pytest.raises(LibraryError, match="isn't a PDF"):
        store.save_pdf(pid, b"<html>")
    with pytest.raises(LibraryError, match="limit"):
        store.save_pdf(pid, b"%PDF-" + b"0" * 2000)
    store.save_pdf(pid, b"%PDF-1.7 tiny")
    assert store.pdf_path(pid).read_bytes() == b"%PDF-1.7 tiny"


def test_notes_round_trip(store):
    pid = store.create(gao()).id
    store.save_notes(pid, "line 1\r\nline 2")
    assert store.get_notes(pid) == "line 1\nline 2"


def test_a_copied_folder_never_writes_to_the_original(store):
    import shutil

    from paper2prod.research.store import LibraryError

    paper = store.create(gao())
    shutil.copytree(store.folder(paper.id), store.root / "gao2018-copy")
    with pytest.raises(LibraryError, match="says its id is 'gao2018'"):
        store.get("gao2018-copy")
    with pytest.raises(LibraryError):
        store.reject("gao2018-copy", "not for us")
    assert store.get(paper.id).status == "to_read"  # the original is untouched
    papers, errors = store.all()  # the library still lists, and names the bad folder
    assert [p.id for p in papers] == [paper.id] and "gao2018-copy" in errors[0]
    # The spec file carries the paper's id too.
    (store.root / "gao2018-copy" / "paper.yaml").unlink()
    store.save_spec(store.get_spec(paper.id))
    shutil.copy(store.file(paper.id, "spec.yaml"), store.root / "gao2018-copy" / "spec.yaml")
    with pytest.raises(LibraryError, match="says its paper_id is 'gao2018'"):
        store.get_spec("gao2018-copy")


def test_a_stray_folder_with_the_next_id_doesnt_break_adding_a_paper(store):
    (store.root / "gao2018").mkdir(parents=True)  # no paper.yaml: left behind, or made by hand
    paper = store.create(gao())
    assert paper.id == "gao2018b" and store.get("gao2018b").title == paper.title

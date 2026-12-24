import re
from pathlib import Path

import pytest
import yaml

from paper2prod.research.seeds import (
    import_entries,
    load_seed_file,
    load_seeds,
    parse_awesome_systematic_trading,
)
from paper2prod.research.store import PaperStore

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "awesome-systematic-trading-ebe8534-README.md"


def test_parse_readme_gives_84_entries_with_classes_and_links():
    entries = parse_awesome_systematic_trading(FIXTURE.read_text(encoding="utf-8"))
    assert len(entries) == 84
    classes = {e.asset_class for e in entries}
    assert classes == {
        "Equities",
        "Bonds",
        "Commodities",
        "Currencies",
        "Cryptocurrencies",
        "Derivatives",
        "Multi-asset",
    }
    assert all(e.link.startswith("https://paperswithbacktest.com/strategies/") for e in entries)
    assert entries[0].title == "1/N"


def test_parse_skips_header_and_separator_rows():
    entries = parse_awesome_systematic_trading(FIXTURE.read_text(encoding="utf-8"))
    assert not any(e.title in {"Strategy", "---"} for e in entries)


def test_parse_needs_the_markers():
    with pytest.raises(ValueError):
        parse_awesome_systematic_trading("# no table here")


def test_shipped_seed_matches_fixture_and_has_no_figures():
    seed = load_seed_file(ROOT / "seeds" / "awesome-systematic-trading.yaml")
    parsed = parse_awesome_systematic_trading(FIXTURE.read_text(encoding="utf-8"))
    assert seed.entries == parsed
    assert "ebe853462f7ddbedaa14e77daa4caf3bb6676e0d" in seed.source
    raw = yaml.safe_load(
        (ROOT / "seeds" / "awesome-systematic-trading.yaml").read_text(encoding="utf-8")
    )
    # Only titles, links and asset classes: no Sharpe, t-stat or other figures.
    assert all(set(e) == {"title", "link", "asset_class"} for e in raw["entries"])
    assert not any(re.fullmatch(r"[-0-9.%]+", e["title"]) for e in raw["entries"])


def test_shipped_intraday_list_is_empty_and_loads():
    seed = load_seed_file(ROOT / "seeds" / "intraday.yaml")
    assert seed.key == "intraday"
    assert seed.entries == []


def test_load_seeds_reads_every_file():
    keys = [s.key for s in load_seeds(ROOT / "seeds")]
    assert keys == ["awesome-systematic-trading", "intraday"]


def test_import_twice_never_duplicates(tmp_path):
    store = PaperStore(tmp_path / "library")
    seed = load_seed_file(ROOT / "seeds" / "awesome-systematic-trading.yaml")
    created, skipped = import_entries(store, seed, [0, 1, 1])
    assert (len(created), skipped) == (2, 0)
    created, skipped = import_entries(store, seed, [0, 1, 2])
    assert (len(created), skipped) == (1, 2)
    papers, _ = store.all()
    assert len(papers) == 3
    paper = store.get(created[0].id)
    assert paper.status == "to_read"
    assert paper.source.list == "Awesome Systematic Trading"
    assert paper.authors == [] and paper.published is None and paper.long_only == "unknown"
    assert paper.history[0].reason == "Imported from Awesome Systematic Trading"

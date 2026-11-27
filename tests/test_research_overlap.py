from datetime import UTC, date, datetime

import pytest

from paper2prod.research.overlap import overlap, period_end, period_start
from paper2prod.research.store import Paper

CATALOG = (date(2018, 5, 1), date(2026, 11, 26))
NOW = datetime(2026, 11, 27, tzinfo=UTC)


def paper(start=None, end=None, published=None) -> Paper:
    return Paper(
        id="x2020",
        title="x",
        published=published,
        sample={"start": start, "end": end},
        created_at=NOW,
        updated_at=NOW,
    )


def test_period_bounds():
    assert period_start("1993") == date(1993, 1, 1)
    assert period_start("1993-05") == date(1993, 5, 1)
    assert period_end("2013") == date(2013, 12, 31)
    assert period_end("2024-02") == date(2024, 2, 29)
    assert period_end("2013-05-17") == date(2013, 5, 17)
    assert period_start(None) is None


@pytest.mark.parametrize(
    ("start", "end", "published", "kind", "label"),
    [
        ("2019", "2023", "2024", "full", "Full"),
        ("2016", "2023", "2024", "partial", "Partial · from 2018-05"),
        ("2019", "2027", None, "partial", "Partial · to 2026-11"),
        ("1993", "2013", "2018", "post_pub_only", "None in catalog · post-pub only"),
        ("1993", "2013", None, "none", "None in catalog"),
        ("1993", "2013", "2026-12", "none", "None in catalog"),
        (None, "2013", "2018", "sample_unset", "Set the sample period"),
    ],
)
def test_overlap_kinds(start, end, published, kind, label):
    result = overlap(paper(start, end, published), CATALOG)
    assert (result.kind, result.label) == (kind, label)


def test_no_catalog():
    assert overlap(paper("2019", "2023"), None).kind == "no_catalog"


def test_year_only_publication_counts_from_year_end():
    # Published "2026": the post-publication window starts 2026-12-31, after the catalog ends.
    assert overlap(paper("1993", "2013", "2026"), CATALOG).kind == "none"

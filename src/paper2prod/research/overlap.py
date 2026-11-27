"""How a paper's sample period overlaps the real data catalog.

This drives the Library's "data overlap" column and filter, and later the Replication state:
a paper whose sample sits inside the catalog can be replicated in full; one whose sample ended
before the catalog starts can only be tested after publication.

Only the real catalog counts. Synthetic data is never evidence about a paper's period.
"""

from __future__ import annotations

import calendar as _cal
from dataclasses import dataclass
from datetime import date
from typing import Literal

from paper2prod.research.store import Paper

Kind = Literal["no_catalog", "sample_unset", "full", "partial", "post_pub_only", "none"]


@dataclass(frozen=True)
class Overlap:
    kind: Kind
    label: str

    @property
    def tone(self) -> str:
        return {"full": "good", "none": "warn", "post_pub_only": "warn"}.get(self.kind, "muted")


def period_start(value: str | None) -> date | None:
    """'1993' -> 1993-01-01, '1993-05' -> 1993-05-01, '1993-05-17' -> itself."""
    if not value:
        return None
    parts = [int(p) for p in value.split("-")]
    return date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)


def period_end(value: str | None) -> date | None:
    """'2013' -> 2013-12-31, '2013-05' -> 2013-05-31, '2013-05-17' -> itself."""
    if not value:
        return None
    parts = [int(p) for p in value.split("-")]
    if len(parts) == 1:
        return date(parts[0], 12, 31)
    if len(parts) == 2:
        return date(parts[0], parts[1], _cal.monthrange(parts[0], parts[1])[1])
    return date(*parts)


def overlap(paper: Paper, coverage: tuple[date, date] | None) -> Overlap:
    if coverage is None:
        return Overlap("no_catalog", "No catalog yet")
    start, end = period_start(paper.sample.start), period_end(paper.sample.end)
    if start is None or end is None:
        return Overlap("sample_unset", "Set the sample period")
    cat_start, cat_end = coverage
    if start >= cat_start and end <= cat_end:
        return Overlap("full", "Full")
    if end < cat_start:
        # Publication with only a year counts from the end of that year, so no in-sample data
        # leaks into the post-publication window.
        published = period_end(paper.published)
        if published is not None and published < cat_end:
            return Overlap("post_pub_only", "None in catalog · post-pub only")
        return Overlap("none", "None in catalog")
    if start > cat_end:
        return Overlap("none", "After the catalog ends")
    if start < cat_start:
        return Overlap("partial", f"Partial · from {cat_start:%Y-%m}")
    return Overlap("partial", f"Partial · to {cat_end:%Y-%m}")

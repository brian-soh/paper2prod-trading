"""Paper IDs: short, lowercase, stable slugs used for folder names and strategy IDs."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

ID_PATTERN = re.compile(r"^[a-z0-9-]{1,40}$")
_MAX_BASE = 36


class InvalidPaperId(ValueError):
    """The text isn't a valid paper ID."""


def validate_id(paper_id: str) -> str:
    if not isinstance(paper_id, str) or not ID_PATTERN.fullmatch(paper_id):
        raise InvalidPaperId(f"{paper_id!r} is not a paper ID (lowercase letters, digits, '-')")
    if paper_id.startswith("-") or paper_id.endswith("-"):
        raise InvalidPaperId(f"{paper_id!r} can't start or end with '-'")
    return paper_id


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")


def _surname(author: str) -> str:
    """'Lei Gao' -> 'gao'; 'Gao' -> 'gao'; 'Gao, Lei' -> 'gao'."""
    name = author.split(",")[0] if "," in author else author.strip().split(" ")[-1]
    return slugify(name).replace("-", "")


def _title_base(title: str) -> str:
    words = slugify(title).split("-")
    base = ""
    for word in words:
        candidate = f"{base}-{word}" if base else word
        if len(candidate) > _MAX_BASE - 5:
            break
        base = candidate
    return base or slugify(title)[: _MAX_BASE - 5]


def make_id(*, authors: list[str], published: str | None, title: str, taken: Iterable[str]) -> str:
    """First author's surname + year (``gao2018``), else a slug of the title.

    Collisions get a letter suffix (``gao2018b``), then a number.
    """
    year = (published or "")[:4] if published and published[:4].isdigit() else ""
    surname = _surname(authors[0]) if authors and authors[0].strip() else ""
    if surname:
        base = f"{surname}{year}"
    else:
        base = _title_base(title)
        if year:
            base = f"{base}-{year}"
    base = base[:_MAX_BASE].strip("-") or "paper"

    taken_set = set(taken)
    if base not in taken_set:
        return validate_id(base)
    for letter in "bcdefghijklmnopqrstuvwxyz":
        candidate = f"{base}{letter}" if base[-1].isdigit() else f"{base}-{letter}"
        if candidate not in taken_set:
            return validate_id(candidate)
    n = 2
    while f"{base}-{n}" in taken_set:
        n += 1
    return validate_id(f"{base}-{n}")

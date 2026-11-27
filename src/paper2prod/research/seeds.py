"""Seed lists: published lists of papers you can pick from to start your library.

A seed file is ``seeds/<name>.yaml`` holding a name, a source URL and entries of
``{title, link, asset_class}``. Imports copy the title, link and asset class only. Authors,
dates, sample periods, holding periods and long-only status are left for you to fill in from
the paper itself, and no performance figures are ever imported.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from paper2prod.research.store import LibraryError, Paper, PaperMeta, PaperStore, Source


class SeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    link: str = Field(pattern=r"^https?://")
    asset_class: str = ""


class SeedList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    source: str = ""
    retrieved: str = ""
    entries: list[SeedEntry] = Field(default_factory=list)
    key: str = Field(default="", exclude=True)

    def groups(self) -> dict[str, list[tuple[int, SeedEntry]]]:
        """Entries by asset class, in file order, each with its index in the file."""
        out: dict[str, list[tuple[int, SeedEntry]]] = {}
        for i, entry in enumerate(self.entries):
            out.setdefault(entry.asset_class or "Other", []).append((i, entry))
        return out


def load_seed_file(path: Path) -> SeedList:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        seed = SeedList.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise LibraryError(f"{path} is not a valid seed list:\n{exc}") from exc
    seed.key = path.stem
    return seed


def load_seeds(folder: Path) -> list[SeedList]:
    if not folder.is_dir():
        return []
    return [load_seed_file(p) for p in sorted(folder.glob("*.yaml"))]


def import_entries(
    store: PaperStore, seed: SeedList, indices: list[int]
) -> tuple[list[Paper], int]:
    """Create To read papers for the chosen entries. Entries already in the library (matched
    by link) are skipped, so importing twice never duplicates. Returns (created, skipped)."""
    existing = store.links()
    created: list[Paper] = []
    skipped = 0
    for i in sorted(set(indices)):
        if not 0 <= i < len(seed.entries):
            raise LibraryError(f"entry {i} is not in {seed.name}")
        entry = seed.entries[i]
        if entry.link in existing:
            skipped += 1
            continue
        paper = store.create(
            PaperMeta(title=entry.title, link=entry.link, asset_class=entry.asset_class),
            source=Source(list=seed.name, url=seed.source or None),
            reason=f"Imported from {seed.name}",
        )
        existing.add(entry.link)
        created.append(paper)
    return created, skipped


# --- building the Awesome Systematic Trading seed from its README --------------------------

_ROW = re.compile(r"^\|\s*(?P<title>.+?)\s*\|\s*\[[^\]]*\]\((?P<link>https?://[^)\s]+)\)\s*\|\s*$")


def parse_awesome_systematic_trading(readme: str) -> list[SeedEntry]:
    """Parse the generated Strategies table (between the STRATEGIES:START/END markers).

    Takes the asset class from each ``## Heading`` and the title and link from each row.
    Rows have only a title and a link; any other column would be ignored.
    """
    try:
        body = readme.split("STRATEGIES:START", 1)[1].split("STRATEGIES:END", 1)[0]
    except IndexError as exc:
        raise ValueError("the README has no STRATEGIES:START/END section") from exc
    entries: list[SeedEntry] = []
    asset_class = ""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("## "):
            asset_class = line[3:].strip()
            continue
        match = _ROW.match(line)
        if match:
            entries.append(
                SeedEntry(
                    title=match["title"].replace("\\|", "|"),
                    link=match["link"],
                    asset_class=asset_class,
                )
            )
    return entries

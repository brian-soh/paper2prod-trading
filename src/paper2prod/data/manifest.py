"""The manifest: what a catalog holds, where it came from, and a fingerprint of its contents.

Each catalog folder has a ``manifest.json`` beside its Parquet files. It records every load
(source, dataset, schema, symbols, date range, records, cost), whether the catalog is
synthetic, and a ``snapshot_id``: a hash of the catalog's data files. Backtest runs record the
snapshot_id (M3), so every result can be traced to the exact data it used.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from paper2prod.config import Money

MANIFEST_FILE = "manifest.json"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GeneratorInfo(_Model):
    model: str
    seed: int
    effect: str
    start_price: str


class Entry(_Model):
    source: Literal["synthetic", "databento", "ibkr"]
    dataset: str
    schema_: str = Field(alias="schema")
    symbols: list[str]
    start: date
    end: date
    records: int
    dropped: int = 0  # records skipped because the source gave no valid price
    cost_usd: Money | None = None
    raw_files: list[str] = Field(default_factory=list)
    loaded_at: datetime

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Manifest(_Model):
    version: int = 1
    synthetic: bool
    generator: GeneratorInfo | None = None
    entries: list[Entry] = Field(default_factory=list)
    snapshot_id: str = ""
    updated_at: datetime | None = None

    def coverage(self) -> tuple[date, date] | None:
        """First and last day of data across every entry."""
        if not self.entries:
            return None
        return min(e.start for e in self.entries), max(e.end for e in self.entries)

    def total_cost(self) -> Money:
        from decimal import Decimal

        return sum((e.cost_usd or Decimal(0) for e in self.entries), Decimal(0))

    def overlaps(self, schema: str, symbol: str, start: date, end: date) -> Entry | None:
        for e in self.entries:
            if e.schema_ == schema and symbol in e.symbols and start <= e.end and e.start <= end:
                return e
        return None


def manifest_path(catalog: Path) -> Path:
    return Path(catalog) / MANIFEST_FILE


def load_manifest(catalog: Path) -> Manifest | None:
    path = manifest_path(catalog)
    if not path.is_file():
        return None
    return Manifest.model_validate_json(path.read_text(encoding="utf-8"))


def save_manifest(catalog: Path, manifest: Manifest) -> Manifest:
    catalog = Path(catalog)
    manifest = manifest.model_copy(
        update={
            "snapshot_id": compute_snapshot_id(catalog),
            "updated_at": datetime.now(UTC).replace(microsecond=0),
        }
    )
    data = json.dumps(manifest.model_dump(mode="json", by_alias=True), indent=2) + "\n"
    catalog.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=catalog, prefix=".manifest.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
    os.replace(tmp, manifest_path(catalog))
    return manifest


def compute_snapshot_id(catalog: Path) -> str:
    """Hash of every data file in the catalog (path and contents), excluding the manifest."""
    catalog = Path(catalog)
    digest = hashlib.sha256()
    files = sorted(
        p
        for p in catalog.rglob("*")
        if p.is_file() and p.name != MANIFEST_FILE and not p.name.startswith(".")
    )
    for path in files:
        digest.update(path.relative_to(catalog).as_posix().encode())
        digest.update(b"\0")
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()[:16]}"

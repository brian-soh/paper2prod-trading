"""Databento downloads: estimate first, download only after you confirm, load into the catalog.

The flow is always:

1. ``estimate``: ask Databento what each file would cost. Nothing is downloaded.
2. ``download``: only after you confirm. One file per (symbol, schema). Files already in
   ``data/raw/`` are reused and cost nothing, so rebuilding a catalog never pays twice.
3. ``load``: convert the files with NautilusTrader's Databento loader into the Parquet catalog
   and record the load, with its cost, in the catalog's manifest.

The API key is read from the environment (``DATABENTO_API_KEY``) or a ``.env`` file. It is
never written anywhere by this code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal
from pathlib import Path
from typing import Any, Protocol

from paper2prod.data.manifest import Entry, Manifest, load_manifest, save_manifest

API_KEY_ENV = "DATABENTO_API_KEY"
CENT = Decimal("0.01")
UNDEF_RAW = 2**62  # far above any real price at any precision


class DataError(Exception):
    """A data request was refused or failed."""


class HistoricalClient(Protocol):
    """The parts of ``databento.Historical`` this module uses (so tests can fake it)."""

    metadata: Any
    timeseries: Any


@dataclass(frozen=True)
class Request:
    dataset: str
    symbols: tuple[str, ...]
    schemas: tuple[str, ...]
    start: date
    end: date  # inclusive

    @property
    def end_exclusive(self) -> date:
        return self.end + timedelta(days=1)


@dataclass(frozen=True)
class FilePlan:
    symbol: str
    schema: str
    path: Path
    cost: Decimal  # zero when the file is already downloaded
    cached: bool


# --- API key and client ------------------------------------------------------------------------


def read_api_key(env_file: Path = Path(".env")) -> str:
    key = os.environ.get(API_KEY_ENV, "").strip()
    if not key and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() == API_KEY_ENV:
                key = value.strip().strip('"').strip("'")
    if not key:
        raise DataError(
            f"No Databento API key. Put {API_KEY_ENV}=... in .env (gitignored) or your environment."
        )
    return key


def make_client(key: str) -> HistoricalClient:
    import databento

    return databento.Historical(key)


# --- estimate ----------------------------------------------------------------------------------


def to_money(value: float) -> Decimal:
    """Databento returns costs as floats; round *up* to the cent so estimates never understate."""
    return Decimal(repr(value)).quantize(CENT, rounding=ROUND_UP)


def available_range(client: HistoricalClient, dataset: str) -> dict[str, tuple[date, date]]:
    """Per-schema (first, last) dates Databento has for the dataset."""
    info = client.metadata.get_dataset_range(dataset=dataset)
    out: dict[str, tuple[date, date]] = {}
    for schema, rng in (info.get("schema") or {}).items():
        out[schema] = (_to_date(rng["start"]), _to_date(rng["end"]))
    if not out and "start" in info:
        whole = (_to_date(info["start"]), _to_date(info["end"]))
        out = {"*": whole}
    return out


def _to_date(value: str) -> date:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).date()


def raw_path(raw_dir: Path, req: Request, symbol: str, schema: str) -> Path:
    name = f"{symbol}_{schema}_{req.start.isoformat()}_{req.end.isoformat()}.dbn.zst"
    return Path(raw_dir) / req.dataset / name


def plan(client: HistoricalClient, req: Request, raw_dir: Path) -> list[FilePlan]:
    """Check the request against what Databento has, then price each file still to download."""
    ranges = available_range(client, req.dataset)
    plans = []
    for schema in req.schemas:
        have = ranges.get(schema) or ranges.get("*")
        if have is None:
            raise DataError(f"{req.dataset} has no {schema} data")
        if req.start < have[0]:
            raise DataError(
                f"{req.dataset} {schema} starts on {have[0]}; the request starts on {req.start}"
            )
        last_full_day = have[1] - timedelta(days=1)  # the range end is exclusive
        if req.end > last_full_day:
            raise DataError(
                f"{req.dataset} {schema} is available through {last_full_day}; "
                f"the request ends on {req.end}"
            )
        for symbol in req.symbols:
            path = raw_path(raw_dir, req, symbol, schema)
            if path.is_file():
                plans.append(FilePlan(symbol, schema, path, Decimal(0), cached=True))
                continue
            cost = client.metadata.get_cost(
                dataset=req.dataset,
                symbols=[symbol],
                schema=schema,
                start=req.start.isoformat(),
                end=req.end_exclusive.isoformat(),
            )
            plans.append(FilePlan(symbol, schema, path, to_money(cost), cached=False))
    return plans


def total(plans: list[FilePlan]) -> Decimal:
    return sum((p.cost for p in plans), Decimal(0))


# --- download and load -------------------------------------------------------------------------


def download(client: HistoricalClient, req: Request, plans: list[FilePlan]) -> None:
    """Download every file not already on disk. Call only after the user has confirmed."""
    for p in plans:
        if p.cached:
            continue
        p.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.path.with_suffix(p.path.suffix + ".part")
        client.timeseries.get_range(
            dataset=req.dataset,
            symbols=[p.symbol],
            schema=p.schema,
            start=req.start.isoformat(),
            end=req.end_exclusive.isoformat(),
            path=str(tmp),
        )
        tmp.replace(p.path)


def venue_for(dataset: str) -> str:
    """XNAS.ITCH -> XNAS: the venue part of a Databento dataset name."""
    return dataset.split(".", 1)[0]


def _undefined(price) -> bool:
    # Databento marks a missing price with a sentinel; Nautilus loads it as precision 0 with
    # an out-of-range raw value, and refuses to write it to the catalog.
    return price.precision == 0 and price.raw >= UNDEF_RAW


def drop_undefined(data: list) -> tuple[list, int]:
    """Drop bars and quotes that carry an undefined price. Returns (kept, dropped count)."""
    kept = []
    for item in data:
        prices = (
            (item.open, item.high, item.low, item.close)
            if hasattr(item, "open")
            else (item.bid_price, item.ask_price)
            if hasattr(item, "bid_price")
            else ()
        )
        if not any(_undefined(p) for p in prices):
            kept.append(item)
    return kept, len(data) - len(kept)


def load(req: Request, plans: list[FilePlan], catalog_path: Path, loader=None) -> Manifest:
    """Load downloaded files into the catalog and record them in its manifest."""
    from paper2prod.data.catalog import instrument_id, make_equity, open_catalog

    existing = load_manifest(catalog_path)
    if existing is None and any(
        (Path(catalog_path) / "data" / kind).exists() for kind in ("bar", "quote_tick")
    ):
        raise DataError(
            f"{catalog_path} holds bars or quotes but no manifest (an earlier load stopped "
            "partway); delete the catalog folder and load again from data/raw (free)"
        )
    manifest = existing or Manifest(synthetic=False)
    if manifest.synthetic:
        raise DataError(f"{catalog_path} is a synthetic catalog; real data can't be mixed into it")
    for p in plans:
        clash = manifest.overlaps(p.schema, p.symbol, req.start, req.end)
        if clash is not None:
            raise DataError(
                f"{p.symbol} {p.schema} {clash.start}..{clash.end} is already in {catalog_path}; "
                "delete the catalog folder to rebuild it from data/raw (free)"
            )

    if loader is None:
        from nautilus_trader.adapters.databento.loaders import DatabentoDataLoader

        loader = DatabentoDataLoader()
    venue = venue_for(req.dataset)
    # Read and clean every file before writing anything, so a bad file can't leave a
    # half-loaded catalog with no manifest.
    loaded = []
    for p in plans:
        data = loader.from_dbn_file(
            path=p.path, instrument_id=instrument_id(p.symbol, venue), price_precision=2
        )
        kept, dropped = drop_undefined(data)
        loaded.append((p, kept, dropped))

    catalog = open_catalog(catalog_path)
    catalog.write_data([make_equity(s, venue) for s in req.symbols])

    now = datetime.now(UTC).replace(microsecond=0)
    entries = list(manifest.entries)
    for p, data, dropped in loaded:
        if data:
            catalog.write_data(data)
        entries.append(
            Entry(
                source="databento",
                dataset=req.dataset,
                schema=p.schema,
                symbols=[p.symbol],
                start=req.start,
                end=req.end,
                records=len(data),
                dropped=dropped,
                cost_usd=p.cost,
                raw_files=[p.path.as_posix()],
                loaded_at=now,
            )
        )
    return save_manifest(catalog_path, manifest.model_copy(update={"entries": entries}))

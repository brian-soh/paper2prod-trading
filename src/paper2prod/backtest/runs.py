"""The runs log: every backtest run, kept in SQLite (``research.db_path``).

Every run is recorded, failed ones too, because the deflated Sharpe (M5) counts every variant
tried, not only the one reported. A run is written as ``running`` before the engine starts and
updated when it ends, so a crash still leaves a trace.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

SCHEMA_VERSION = 5

# Mirrors data/promotions.jsonl (the source of truth), for quick reads. From v4.
PROMOTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS promotions (
    seq            INTEGER PRIMARY KEY,
    id             TEXT NOT NULL UNIQUE,
    at             TEXT NOT NULL,
    kind           TEXT NOT NULL,           -- promote | revoke
    strategy       TEXT NOT NULL,
    paper_id       TEXT,
    gate           INTEGER NOT NULL,
    from_stage     TEXT NOT NULL,
    to_stage       TEXT NOT NULL,
    validation_id  TEXT,
    record         TEXT NOT NULL,           -- the JSONL line, as written
    hash           TEXT NOT NULL            -- sha256 of that line
);
CREATE INDEX IF NOT EXISTS promotions_by_strategy ON promotions(strategy, seq);
"""

VALIDATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS validations (
    id                TEXT PRIMARY KEY,
    strategy          TEXT NOT NULL,
    paper_id          TEXT,
    demo              INTEGER NOT NULL,
    synthetic         INTEGER NOT NULL,
    quick             INTEGER NOT NULL,
    gate_eligible     INTEGER NOT NULL,
    status            TEXT NOT NULL,           -- running | ok | failed
    created_at        TEXT NOT NULL,
    finished_at       TEXT,
    data_kind         TEXT NOT NULL,
    start             TEXT,
    end               TEXT,
    gates_version     TEXT NOT NULL,
    n_permutations    INTEGER NOT NULL,
    permutations_done INTEGER NOT NULL DEFAULT 0,
    chosen_params     TEXT,                    -- JSON
    run_ids           TEXT NOT NULL DEFAULT '[]', -- JSON: the logged runs it made
    result            TEXT,                    -- JSON: every test's result
    error             TEXT
);
CREATE INDEX IF NOT EXISTS validations_by_strategy ON validations(strategy, created_at);
"""

# The columns v5 added to runs (forex): kept apart so older layouts can be rebuilt in tests.
V5_COLUMNS = """    asset_class      TEXT NOT NULL DEFAULT 'equity', -- equity | fx (from v5)
    currency         TEXT NOT NULL DEFAULT 'USD',    -- what starting_cash and metrics are in
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    id          TEXT PRIMARY KEY,
    paper_id    TEXT,
    demo        INTEGER NOT NULL,
    folder      TEXT NOT NULL,
    first_run   TEXT NOT NULL,
    last_run    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id               TEXT PRIMARY KEY,
    strategy         TEXT NOT NULL REFERENCES strategies(id),
    symbol           TEXT,                    -- from v2; null on older runs
{v5}    paper_id         TEXT,
    demo             INTEGER NOT NULL,
    status           TEXT NOT NULL,           -- running | ok | failed
    created_at       TEXT NOT NULL,
    finished_at      TEXT,
    data_kind        TEXT NOT NULL,           -- real | synthetic
    synthetic        INTEGER NOT NULL,
    catalog          TEXT NOT NULL,
    snapshot_id      TEXT NOT NULL,
    start            TEXT NOT NULL,
    end              TEXT NOT NULL,
    cost_level       TEXT NOT NULL,           -- none | 1x | 2x
    commission_plan  TEXT,                    -- fixed | tiered | null at cost level none
    costs_hash       TEXT,
    bars_only        INTEGER NOT NULL,
    replication_mode INTEGER NOT NULL DEFAULT 0, -- research-only: the paper's own version
    starting_cash    TEXT NOT NULL,
    params           TEXT NOT NULL,           -- JSON
    git_commit       TEXT,
    git_dirty        INTEGER NOT NULL,
    git_diff_hash    TEXT,
    code_hash        TEXT NOT NULL,
    strategy_commit  TEXT,
    strategy_dirty   INTEGER NOT NULL,
    nautilus_version TEXT NOT NULL,
    p2p_version      TEXT NOT NULL,
    metrics          TEXT,                    -- JSON
    warnings         TEXT NOT NULL DEFAULT '[]',
    error            TEXT
);
CREATE INDEX IF NOT EXISTS runs_by_strategy ON runs(strategy, created_at);
CREATE INDEX IF NOT EXISTS runs_by_paper ON runs(paper_id, created_at);
""".replace("{v5}", V5_COLUMNS)
SCHEMA += VALIDATIONS_SCHEMA + PROMOTIONS_SCHEMA

# Each step takes the log from version N to N + 1.
MIGRATIONS = {
    1: "ALTER TABLE runs ADD COLUMN symbol TEXT;",
    2: "ALTER TABLE runs ADD COLUMN paper_mode INTEGER NOT NULL DEFAULT 0;\n" + VALIDATIONS_SCHEMA,
    3: "ALTER TABLE runs RENAME COLUMN paper_mode TO replication_mode;\n" + PROMOTIONS_SCHEMA,
    4: (
        "ALTER TABLE runs ADD COLUMN asset_class TEXT NOT NULL DEFAULT 'equity';\n"
        "ALTER TABLE runs ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD';"
    ),
}


class Run(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    strategy: str
    symbol: str | None = None
    asset_class: str = "equity"
    currency: str = "USD"
    paper_id: str | None
    demo: bool
    status: str
    created_at: datetime
    finished_at: datetime | None = None
    data_kind: str
    synthetic: bool
    catalog: str
    snapshot_id: str
    start: str
    end: str
    cost_level: str
    commission_plan: str | None
    costs_hash: str | None
    bars_only: bool
    replication_mode: bool = False
    starting_cash: str
    params: dict[str, Any]
    git_commit: str | None
    git_dirty: bool
    git_diff_hash: str | None
    code_hash: str
    strategy_commit: str | None
    strategy_dirty: bool
    nautilus_version: str
    p2p_version: str
    metrics: dict[str, Any] | None = None
    warnings: list[str] = []
    error: str | None = None


_JSON = {"params", "metrics", "warnings"}
_BOOL = {"demo", "synthetic", "bars_only", "replication_mode", "git_dirty", "strategy_dirty"}


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


class RunStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                con.executescript(SCHEMA)
                con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                version = SCHEMA_VERSION
            while 0 < version < SCHEMA_VERSION:
                con.executescript(MIGRATIONS[version])
                version += 1
                con.execute(f"PRAGMA user_version = {version}")
                con.commit()
            if version != SCHEMA_VERSION:
                raise RuntimeError(f"{self.path} has schema v{version}; expected v{SCHEMA_VERSION}")
            yield con
            con.commit()
        finally:
            con.close()

    def start(self, run: Run, folder: Path) -> None:
        row = run.model_dump()
        with self._db() as con:
            con.execute(
                """INSERT INTO strategies (id, paper_id, demo, folder, first_run, last_run)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET paper_id=excluded.paper_id,
                     demo=excluded.demo, folder=excluded.folder, last_run=excluded.last_run""",
                (
                    run.strategy,
                    run.paper_id,
                    int(run.demo),
                    str(folder),
                    run.created_at.isoformat(),
                    run.created_at.isoformat(),
                ),
            )
            cols = list(row)
            values = [self._encode(k, row[k]) for k in cols]
            con.execute(
                f"INSERT INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                values,
            )

    def finish(
        self,
        run_id: str,
        *,
        status: str,
        metrics: dict | None = None,
        warnings: list[str] | None = None,
        error: str | None = None,
    ) -> None:
        with self._db() as con:
            con.execute(
                "UPDATE runs SET status=?, finished_at=?, metrics=?, warnings=?, error=? "
                "WHERE id=?",
                (
                    status,
                    _now().isoformat(),
                    json.dumps(metrics) if metrics is not None else None,
                    json.dumps(warnings or []),
                    error,
                    run_id,
                ),
            )

    @staticmethod
    def _encode(key: str, value: Any) -> Any:
        if key in _JSON:
            return json.dumps(value)
        if key in _BOOL:
            return int(value)
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    @staticmethod
    def _decode(row: sqlite3.Row) -> Run:
        data = dict(row)
        for k in _JSON:
            if data.get(k) is not None:
                data[k] = json.loads(data[k])
        for k in _BOOL:
            data[k] = bool(data[k])
        return Run.model_validate(data)

    def get(self, run_id: str) -> Run | None:
        if not self.path.exists():
            return None
        with self._db() as con:
            row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._decode(row) if row else None

    def list(
        self,
        *,
        strategy: str | None = None,
        paper_id: str | None = None,
        limit: int | None = None,
    ) -> list[Run]:
        if not self.path.exists():
            return []
        sql, args = "SELECT * FROM runs", []
        where = []
        if strategy:
            where.append("strategy=?")
            args.append(strategy)
        if paper_id:
            where.append("paper_id=?")
            args.append(paper_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self._db() as con:
            return [self._decode(r) for r in con.execute(sql, args).fetchall()]

    def count(self, *, strategy: str | None = None, paper_id: str | None = None) -> int:
        return len(self.list(strategy=strategy, paper_id=paper_id))

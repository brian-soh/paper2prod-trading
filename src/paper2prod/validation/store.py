"""Validations, kept in the runs log's SQLite file beside the runs they made."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from paper2prod.backtest.runs import RunStore

_JSON = {"chosen_params", "run_ids", "result"}
_BOOL = {"demo", "synthetic", "quick", "gate_eligible"}


class Validation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    strategy: str
    paper_id: str | None
    demo: bool
    synthetic: bool
    quick: bool
    gate_eligible: bool
    status: str  # running | ok | failed
    created_at: datetime
    finished_at: datetime | None = None
    data_kind: str
    start: str | None = None
    end: str | None = None
    gates_version: str
    n_permutations: int
    permutations_done: int = 0
    chosen_params: dict[str, Any] | None = None
    run_ids: list[str] = []
    result: dict[str, Any] | None = None
    error: str | None = None


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class ValidationStore:
    def __init__(self, runs: RunStore) -> None:
        self.runs = runs

    def start(self, v: Validation) -> None:
        row = v.model_dump()
        cols = list(row)
        with self.runs._db() as con:
            con.execute(
                f"INSERT INTO validations ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                [self._encode(k, row[k]) for k in cols],
            )

    def update(self, validation_id: str, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        values = [self._encode(k, v) for k, v in fields.items()]
        with self.runs._db() as con:
            con.execute(f"UPDATE validations SET {sets} WHERE id=?", [*values, validation_id])

    def finish(self, validation_id: str, *, status: str, **fields: Any) -> None:
        self.update(validation_id, status=status, finished_at=_now(), **fields)

    def get(self, validation_id: str) -> Validation | None:
        if not self.runs.path.exists():
            return None
        with self.runs._db() as con:
            row = con.execute("SELECT * FROM validations WHERE id=?", (validation_id,)).fetchone()
        return self._decode(row) if row else None

    def list(self, *, strategy: str | None = None, limit: int = 200) -> list[Validation]:
        if not self.runs.path.exists():
            return []
        sql, args = "SELECT * FROM validations", []
        if strategy:
            sql, args = sql + " WHERE strategy=?", [strategy]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        with self.runs._db() as con:
            rows = con.execute(sql, [*args, limit]).fetchall()
        return [self._decode(r) for r in rows]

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
    def _decode(row) -> Validation:
        data = dict(row)
        for k in _JSON:
            if data.get(k) is not None:
                data[k] = json.loads(data[k])
        for k in _BOOL:
            data[k] = bool(data[k])
        return Validation.model_validate(data)

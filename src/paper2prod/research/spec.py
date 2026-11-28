"""The strategy spec: the five fields that connect a paper to its code.

Each field holds your text, the citations it rests on and any deviation from the paper.
A citation is ``{page, quote}``: the page number plus the exact sentence copied from the paper.
Storing the quote lets a future PDF.js viewer turn citations into highlights.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


@dataclass(frozen=True)
class FieldDef:
    key: str
    label: str
    help: str


# Labels and help text follow the Paper mockup.
FIELD_DEFS: tuple[FieldDef, ...] = (
    FieldDef(
        "universe_data",
        "Universe and data",
        "Instruments and the bars or ticks the signal needs",
    ),
    FieldDef(
        "signal_entry_exit",
        "Signal, entry and exit",
        "Rules exactly as the paper states them, then our version",
    ),
    FieldDef(
        "holding_flatten",
        "Holding period and flatten time",
        "When positions open and when they must be closed",
    ),
    FieldDef(
        "costs",
        "Costs the paper assumed",
        "What the paper charged per trade, and what we charge",
    ),
    FieldDef(
        "sample_results",
        "Sample period and results to replicate",
        "The headline numbers the Replication test compares against",
    ),
)
FIELD_KEYS = tuple(f.key for f in FIELD_DEFS)


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int = Field(ge=1, le=100_000)
    quote: str = ""


class SpecField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = ""
    citations: list[Citation] = Field(default_factory=list)
    deviation: str = ""

    @property
    def filled(self) -> bool:
        return bool(self.value.strip())


class Replication(BaseModel):
    """The number the Replication test compares against, taken from the paper and cited.

    ``sharpe`` is the paper's annualised Sharpe ratio for the strategy being replicated, over
    the paper's sample period (paper.yaml ``sample``). ``costs`` is whether that Sharpe is
    before costs (``none``, as most papers report it) or after them (``1x``): the replication
    run uses the same, so the two are compared like with like. ``explanation`` records a known
    reason our result can differ (data, period); with one, a gap scores Partial, not Fail.
    """

    model_config = ConfigDict(extra="forbid")

    sharpe: float | None = Field(default=None, ge=-20, le=20)
    costs: Literal["none", "1x"] = "none"
    citations: list[Citation] = Field(default_factory=list)
    explanation: str = ""

    @property
    def set(self) -> bool:
        return self.sharpe is not None


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paper_id: str
    demo: bool = False
    fields: dict[str, SpecField] = Field(default_factory=dict)
    replication: Replication = Field(default_factory=Replication)

    @model_validator(mode="after")
    def _all_fields_present(self) -> Spec:
        unknown = set(self.fields) - set(FIELD_KEYS)
        if unknown:
            raise ValueError(f"unknown spec fields: {sorted(unknown)}")
        for key in FIELD_KEYS:
            self.fields.setdefault(key, SpecField())
        # Keep the file in the spec's own order.
        self.fields = {key: self.fields[key] for key in FIELD_KEYS}
        return self

    @property
    def filled_count(self) -> int:
        return sum(1 for f in self.fields.values() if f.filled)

    @classmethod
    def empty(cls, paper_id: str) -> Spec:
        return cls(paper_id=paper_id)

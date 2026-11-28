"""Read and write the paper library on disk.

Layout, one folder per paper::

    <library>/<paper-id>/paper.yaml   metadata, status, history, stale marks
    <library>/<paper-id>/spec.yaml    the five spec fields
    <library>/<paper-id>/notes.md     your notes
    <library>/<paper-id>/paper.pdf    optional

Files are the source of truth. Every write is atomic (temp file, then rename), so a crash
can't leave a half-written file behind.
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from paper2prod.research.ids import InvalidPaperId, make_id, validate_id
from paper2prod.research.spec import Spec

Status = Literal[
    "to_read", "reading", "spec_written", "backtested", "paper_trading", "live", "rejected"
]
STATUSES: tuple[str, ...] = (
    "to_read",
    "reading",
    "spec_written",
    "backtested",
    "paper_trading",
    "live",
    "rejected",
)
STATUS_LABELS: dict[str, str] = {
    "to_read": "To read",
    "reading": "Reading",
    "spec_written": "Spec written",
    "backtested": "Backtested",
    "paper_trading": "Paper trading",
    "live": "Live",
    "rejected": "Rejected",
}
# Statuses you set by hand. The rest are set by later milestones (backtests, promotions).
USER_STATUSES: frozenset[str] = frozenset({"to_read", "reading", "spec_written"})
SYSTEM_STATUSES: frozenset[str] = frozenset({"backtested", "paper_trading", "live"})

HoldingBucket = Literal["intraday", "overnight", "multi_day", "unknown"]
HOLDING_LABELS = {
    "intraday": "Intraday",
    "overnight": "Overnight",
    "multi_day": "Multi-day",
    "unknown": "Not set",
}
LongOnly = Literal["yes", "no", "unknown"]
LONG_ONLY_LABELS = {"yes": "Yes", "no": "No", "unknown": "Not set"}

_DATEISH = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
PAPER_FILE, SPEC_FILE, NOTES_FILE, PDF_FILE = "paper.yaml", "spec.yaml", "notes.md", "paper.pdf"


class LibraryError(Exception):
    """A library operation was refused or a file is invalid."""


class PaperNotFound(LibraryError):
    pass


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _clean_dateish(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _DATEISH.fullmatch(text):
        raise ValueError(f"{text!r} must look like YYYY, YYYY-MM or YYYY-MM-DD")
    return text


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class HistoryEntry(_Model):
    at: datetime
    from_status: Status | None = Field(default=None, alias="from")
    to: Status
    reason: str | None = None


class StaleMark(_Model):
    at: datetime
    field: Literal["published", "sample"]
    old: str | None = None
    new: str | None = None


class Holding(_Model):
    bucket: HoldingBucket = "unknown"
    note: str = ""


class Sample(_Model):
    start: str | None = None
    end: str | None = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def _check(cls, v: Any) -> str | None:
        return _clean_dateish(v)

    def display(self) -> str:
        if not self.start and not self.end:
            return ""
        return f"{self.start or '?'}\u2013{self.end or '?'}"


class Source(_Model):
    list: str | None = None
    url: str | None = None


class PaperMeta(_Model):
    """The fields you enter or edit. Everything else is managed by the store."""

    title: str = Field(min_length=1, max_length=500)
    authors: list[str] = Field(default_factory=list)
    venue: str = ""
    published: str | None = None
    link: str | None = None
    asset_class: str = ""
    universe: str = ""
    holding: Holding = Field(default_factory=Holding)
    long_only: LongOnly = "unknown"
    sample: Sample = Field(default_factory=Sample)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("a title is required")
        return v

    @field_validator("authors", mode="before")
    @classmethod
    def _clean_authors(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = v.split(";")
        return [a.strip() for a in v if str(a).strip()]

    @field_validator("published", mode="before")
    @classmethod
    def _clean_published(cls, v: Any) -> str | None:
        return _clean_dateish(v)

    @field_validator("link", mode="before")
    @classmethod
    def _clean_link(cls, v: Any) -> str | None:
        if v is None or not str(v).strip():
            return None
        v = str(v).strip()
        if not v.startswith(("http://", "https://")):
            raise ValueError("the link must start with http:// or https://")
        return v


class Paper(PaperMeta):
    id: str
    source: Source | None = None
    status: Status = "to_read"
    history: list[HistoryEntry] = Field(default_factory=list)
    stale_marks: list[StaleMark] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        return validate_id(v)

    # --- display helpers used by the templates ---
    @property
    def authors_display(self) -> str:
        a = self.authors
        if not a:
            return ""
        return a[0] if len(a) == 1 else f"{', '.join(a[:-1])} & {a[-1]}"

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def latest_rejection(self) -> HistoryEntry | None:
        for entry in reversed(self.history):
            if entry.to == "rejected":
                return entry
        return None


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _dump_yaml(model: BaseModel) -> bytes:
    data = model.model_dump(mode="json", by_alias=True)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode("utf-8")


class PaperStore:
    """All reads and writes of one library folder."""

    def __init__(self, root: Path, *, max_pdf_bytes: int = 100 * 1024 * 1024) -> None:
        self.root = Path(root).expanduser().resolve()
        self.max_pdf_bytes = max_pdf_bytes

    # --- paths ---------------------------------------------------------------------------

    def folder(self, paper_id: str) -> Path:
        try:
            validate_id(paper_id)
        except InvalidPaperId as exc:
            raise PaperNotFound(str(exc)) from exc
        path = (self.root / paper_id).resolve()
        if path.parent != self.root:
            raise PaperNotFound(f"{paper_id!r} is outside the library")
        return path

    def file(self, paper_id: str, name: str) -> Path:
        return self.folder(paper_id) / name

    def ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            p.name for p in self.root.iterdir() if p.is_dir() and (p / PAPER_FILE).is_file()
        )

    def _folder_names(self) -> list[str]:
        """Every folder in the library, papers or not: a new paper's ID must avoid them all."""
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir())

    # --- papers --------------------------------------------------------------------------

    def get(self, paper_id: str) -> Paper:
        path = self.file(paper_id, PAPER_FILE)
        if not path.is_file():
            raise PaperNotFound(f"no paper {paper_id!r} in {self.root}")
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            paper = Paper.model_validate(data)
        except (yaml.YAMLError, ValidationError) as exc:
            raise LibraryError(f"{path} is invalid:\n{exc}") from exc
        if paper.id != paper_id:
            # Saves go to the folder named by the id, so a copied or renamed folder would
            # otherwise edit the paper it was copied from.
            raise LibraryError(
                f"{path} says its id is {paper.id!r}, but its folder is {paper_id!r}. A paper's "
                "folder is named after its id: rename the folder back, or set id (and "
                "spec.yaml's paper_id) to match the folder."
            )
        return paper

    def all(self) -> tuple[list[Paper], list[str]]:
        """All papers, newest change first, plus error messages for unreadable ones."""
        papers, errors = [], []
        for paper_id in self.ids():
            try:
                papers.append(self.get(paper_id))
            except LibraryError as exc:
                errors.append(str(exc))
        papers.sort(key=lambda p: p.updated_at, reverse=True)
        return papers, errors

    def _save(self, paper: Paper) -> Paper:
        _atomic_write(self.file(paper.id, PAPER_FILE), _dump_yaml(paper))
        return paper

    def create(
        self, meta: PaperMeta, *, source: Source | None = None, reason: str = "Added"
    ) -> Paper:
        now = _now()
        paper_id = make_id(
            authors=meta.authors,
            published=meta.published,
            title=meta.title,
            taken=self._folder_names(),
        )
        paper = Paper(
            **meta.model_dump(),
            id=paper_id,
            source=source,
            status="to_read",
            history=[HistoryEntry(at=now, from_status=None, to="to_read", reason=reason)],
            created_at=now,
            updated_at=now,
        )
        folder = self.folder(paper_id)
        folder.mkdir(parents=True, exist_ok=False)
        self._save(paper)
        self.save_spec(Spec.empty(paper_id))
        _atomic_write(folder / NOTES_FILE, b"")
        return paper

    def update_meta(self, paper_id: str, meta: PaperMeta) -> Paper:
        """Save edited metadata. Changing a publication date or sample period that was
        already set adds a stale mark, because reports made before used the old value."""
        paper = self.get(paper_id)
        now = _now()
        marks = list(paper.stale_marks)
        old_sample, new_sample = paper.sample.display(), meta.sample.display()
        if paper.published and paper.published != meta.published:
            marks.append(
                StaleMark(at=now, field="published", old=paper.published, new=meta.published)
            )
        if old_sample and old_sample != new_sample:
            marks.append(StaleMark(at=now, field="sample", old=old_sample, new=new_sample or None))
        updated = paper.model_copy(update={**dict(meta), "stale_marks": marks, "updated_at": now})
        return self._save(Paper.model_validate(updated.model_dump()))

    # --- status --------------------------------------------------------------------------

    def _transition(self, paper: Paper, to: str, reason: str | None) -> Paper:
        now = _now()
        entry = HistoryEntry(at=now, from_status=paper.status, to=to, reason=reason or None)
        updated = paper.model_copy(
            update={"status": to, "history": [*paper.history, entry], "updated_at": now}
        )
        return self._save(updated)

    def set_status(self, paper_id: str, to: str) -> Paper:
        paper = self.get(paper_id)
        if to not in USER_STATUSES:
            raise LibraryError(f"{STATUS_LABELS.get(to, to)!r} is set by the platform, not by hand")
        if paper.status == "rejected":
            raise LibraryError("this paper is rejected: reopen it first")
        if paper.status in SYSTEM_STATUSES:
            raise LibraryError(
                f"this paper is {paper.status_label}: the platform manages its status now"
            )
        if paper.status == to:
            return paper
        if to == "spec_written":
            from paper2prod.research.validate import check_paper

            check = check_paper(self, paper_id)
            if not check.ok:
                problems = "; ".join(f"{i.label}: {i.message}" for i in check.errors)
                raise LibraryError(f"the spec check found {check.summary()}: {problems}")
        return self._transition(paper, to, None)

    def mark_backtested(self, paper_id: str, run_id: str) -> Paper | None:
        """Set by the platform after a strategy's first completed run on real data.

        Only moves papers still in a hand-set status; a rejected paper, or one already
        Backtested or further along, is left alone. Returns the paper if it moved.
        """
        paper = self.get(paper_id)
        if paper.status not in USER_STATUSES:
            return None
        return self._transition(paper, "backtested", f"first completed run on real data: {run_id}")

    def mark_status(self, paper_id: str, to: str, reason: str) -> Paper:
        """Set by the platform: a promotion moves a paper to Paper trading, a revoke moves it
        back to Backtested. Never a hand-set or rejected status."""
        if to not in SYSTEM_STATUSES:
            raise LibraryError(f"{to!r} isn't a status the platform sets")
        paper = self.get(paper_id)
        if paper.status == "rejected":
            raise LibraryError("this paper is rejected")
        if paper.status == to:
            return paper
        return self._transition(paper, to, reason)

    def reject(self, paper_id: str, reason: str) -> Paper:
        paper = self.get(paper_id)
        reason = (reason or "").strip()
        if not reason:
            raise LibraryError("rejecting a paper needs a reason")
        if paper.status == "rejected":
            raise LibraryError("this paper is already rejected")
        return self._transition(paper, "rejected", reason)

    def reopen(self, paper_id: str, reason: str | None = None) -> Paper:
        paper = self.get(paper_id)
        if paper.status != "rejected":
            raise LibraryError("only a rejected paper can be reopened")
        return self._transition(paper, "reading", (reason or "").strip() or None)

    # --- spec, notes, PDF ----------------------------------------------------------------

    def get_spec(self, paper_id: str) -> Spec:
        path = self.file(paper_id, SPEC_FILE)
        if not path.is_file():
            return Spec.empty(paper_id)
        try:
            spec = Spec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
        except (yaml.YAMLError, ValidationError) as exc:
            raise LibraryError(f"{path} is invalid:\n{exc}") from exc
        if spec.paper_id != paper_id:
            raise LibraryError(
                f"{path} says its paper_id is {spec.paper_id!r}, but its folder is {paper_id!r}; "
                "set paper_id to match the folder."
            )
        return spec

    def save_spec(self, spec: Spec) -> Spec:
        self.folder(spec.paper_id)  # validates the id
        _atomic_write(self.file(spec.paper_id, SPEC_FILE), _dump_yaml(spec))
        self._touch(spec.paper_id)
        return spec

    def get_notes(self, paper_id: str) -> str:
        path = self.file(paper_id, NOTES_FILE)
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def save_notes(self, paper_id: str, text: str) -> None:
        self.get(paper_id)
        _atomic_write(self.file(paper_id, NOTES_FILE), text.replace("\r\n", "\n").encode("utf-8"))
        self._touch(paper_id)

    def pdf_path(self, paper_id: str) -> Path | None:
        path = self.file(paper_id, PDF_FILE)
        return path if path.is_file() else None

    def save_pdf(self, paper_id: str, data: bytes) -> None:
        self.get(paper_id)
        if len(data) > self.max_pdf_bytes:
            raise LibraryError(
                f"the PDF is {len(data) / 1e6:.1f} MB; the limit is "
                f"{self.max_pdf_bytes / 1e6:.0f} MB (research.max_pdf_mb)"
            )
        if not data.startswith(b"%PDF-"):
            raise LibraryError("that file isn't a PDF")
        _atomic_write(self.file(paper_id, PDF_FILE), data)
        self._touch(paper_id)

    def _touch(self, paper_id: str) -> None:
        paper = self.get(paper_id)
        self._save(paper.model_copy(update={"updated_at": _now()}))

    # --- imports -------------------------------------------------------------------------

    def links(self) -> set[str]:
        papers, _ = self.all()
        return {p.link for p in papers if p.link}

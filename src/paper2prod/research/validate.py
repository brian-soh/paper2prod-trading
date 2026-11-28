"""The spec check: is a spec complete, and does every quote really appear in the paper?

A spec passes when it has no errors. Setting a paper to **Spec written** and creating a
strategy file from the template both need a pass. Warnings are shown but never block.

Errors (for a spec without ``demo: true``):

- a field is empty, or a filled field has no citation;
- a citation has no quote, or a page past the PDF's last page;
- a quote isn't on its cited page (the message names the page it is on, if any);
- there's no ``paper.pdf`` (or it can't be read), so the quotes can't be checked.

Quotes are matched on the PDF's extracted text after normalizing both sides: Unicode NFKC (a
one-character "fi" ligature becomes two letters), curly quotes and dashes made plain, and
whitespace and hyphens ignored, because PDF text breaks lines, and splits words at line ends,
wherever the layout put them. Nothing else is loosened: case, words and punctuation must match.

A demo spec (``demo: true``) is an example: missing citations and a missing PDF are warnings.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from paper2prod.research.spec import FIELD_DEFS, Spec

MIN_QUOTE_WORDS = 5
_LABELS = {f.key: f.label for f in FIELD_DEFS} | {"replication": "Replication target"}
# Curly quotes become straight ones, dashes and hyphens become "-", soft hyphens go.
_SINGLE_QUOTES = (0x2018, 0x2019, 0x201A, 0x201B)
_DOUBLE_QUOTES = (0x201C, 0x201D, 0x201E)
_DASHES = (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2212)
_PLAIN = {
    **dict.fromkeys(_SINGLE_QUOTES, "'"),
    **dict.fromkeys(_DOUBLE_QUOTES, '"'),
    **dict.fromkeys(_DASHES, "-"),
    0x00AD: None,  # soft hyphen
}
_IGNORED = re.compile(r"[\s\-]+")


@dataclass(frozen=True)
class Issue:
    field: str | None  # a spec field key, or None for the paper as a whole
    message: str

    @property
    def label(self) -> str:
        return _LABELS.get(self.field, "Paper") if self.field else "Paper"


@dataclass
class SpecCheck:
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        warnings = _count(len(self.warnings), "warning")
        if self.ok:
            return "No errors" + (f", {warnings}" if self.warnings else "")
        errors = _count(len(self.errors), "error")
        return errors + (f", {warnings}" if self.warnings else "")


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def normalize(text: str) -> str:
    """The form quotes are compared in: NFKC, plain quotes and dashes, no whitespace/hyphens."""
    return _IGNORED.sub("", unicodedata.normalize("NFKC", text).translate(_PLAIN))


class PdfError(Exception):
    """The PDF can't be read."""


_cache: dict[str, list[str]] = {}
_CACHE_MAX = 16


def pdf_pages(path: Path) -> list[str]:
    """Each page's text, normalized for matching. Cached by the file's sha256."""
    data = Path(path).read_bytes()
    key = hashlib.sha256(data).hexdigest()
    if key in _cache:
        return _cache[key]
    from io import BytesIO

    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise PdfError("the PDF is encrypted")
        pages = [normalize(p.extract_text() or "") for p in reader.pages]
    except PyPdfError as exc:
        raise PdfError(str(exc)) from exc
    if len(_cache) >= _CACHE_MAX:
        _cache.pop(next(iter(_cache)))
    _cache[key] = pages
    return pages


def check_spec(spec: Spec, paper=None, pdf_path: Path | None = None) -> SpecCheck:
    """Check a spec. ``paper`` is its ``Paper`` (or None); ``pdf_path`` its PDF, if any."""
    out = SpecCheck()
    # demo: true relaxes the citation and PDF rules for the specs shipped in examples/, which
    # are checked from a file with no paper. For a paper in the library it relaxes nothing:
    # the strategy created from that spec is an ordinary, promotable one.
    demo = spec.demo and paper is None
    if spec.demo and paper is not None:
        out.warnings.append(
            Issue(
                None, "demo: true is ignored for a paper in the library; remove it from spec.yaml"
            )
        )
    soft = out.warnings if demo else out.errors

    pages: list[str] | None = None
    has_quotes = any(c.quote.strip() for f in spec.fields.values() for c in f.citations)
    if pdf_path is not None and Path(pdf_path).exists():
        try:
            pages = pdf_pages(pdf_path)
        except PdfError as exc:
            out.errors.append(
                Issue(None, f"paper.pdf can't be read ({exc}), so quotes can't be checked")
            )
    elif has_quotes or not demo:
        soft.append(Issue(None, "no paper.pdf: add the PDF so each quote can be checked"))
    if pages is not None and not any(pages):
        out.errors.append(
            Issue(None, "paper.pdf has no text layer (a scanned PDF?), so quotes can't be checked")
        )
        pages = None

    for fd in FIELD_DEFS:
        f = spec.fields[fd.key]
        if not f.filled:
            out.errors.append(Issue(fd.key, "empty"))
            continue
        if not f.citations:
            soft.append(
                Issue(fd.key, "no citation: add the page and the exact sentence it rests on")
            )
        for c in f.citations:
            _check_citation(out, pages, fd.key, c)

    rep = spec.replication
    if not rep.set:
        out.warnings.append(
            Issue("replication", "no replication target: the Replication test will be Partial")
        )
    elif not rep.citations:
        soft.append(
            Issue("replication", "the paper's Sharpe has no citation: add its page and sentence")
        )
    for c in rep.citations:
        _check_citation(out, pages, "replication", c)

    if paper is not None:
        if not paper.published:
            out.warnings.append(
                Issue(None, "no publication date: the post-publication test (M5) needs it")
            )
        if not (paper.sample.start and paper.sample.end):
            out.warnings.append(Issue(None, "no sample period: the replication test (M5) needs it"))
    return out


def _check_citation(out: SpecCheck, pages: list[str] | None, key: str, c) -> None:
    where = f"p. {c.page}"
    quote = c.quote.strip()
    # Matching ignores whitespace and hyphens, so a quote made only of those has nothing left
    # to look for (and an empty string would be "found" on every page).
    if not quote or not normalize(quote):
        out.errors.append(Issue(key, f"{where}: the quote is empty"))
        return
    if len(quote.split()) < MIN_QUOTE_WORDS:
        out.warnings.append(Issue(key, f"{where}: a short quote; copy the whole sentence"))
    if pages is None:
        return
    if c.page > len(pages):
        out.errors.append(Issue(key, f"{where}: the PDF has only {len(pages)} pages"))
        return
    needle = normalize(quote)
    if needle in pages[c.page - 1]:
        return
    found = [i + 1 for i, text in enumerate(pages) if needle in text]
    hint = f"; it is on page {found[0]}" if found else ""
    out.errors.append(
        Issue(key, f"{where}: the quote isn't on that page{hint}: \u201c{_short(quote)}\u201d")
    )


def _short(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[: n - 1] + "\u2026"


def check_paper(store, paper_id: str) -> SpecCheck:
    """Check the spec of a paper in the library."""
    paper = store.get(paper_id)
    return check_spec(store.get_spec(paper_id), paper, store.pdf_path(paper_id))

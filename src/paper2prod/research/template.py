"""Create a strategy folder from a paper's spec: a fill-in template, never trading logic.

``render_strategy`` copies the spec's five fields (text, citations, deviations) into comments
at the top of ``strategy.py``, adds an empty strategy class for you to write, and writes a
matching ``strategy.yaml``. The same inputs always give the same bytes. Spec text only ever
lands in ``#`` comments, one line at a time, so nothing in it can change the Python.

``create_strategy`` writes those files to ``research.strategies_path/<id>/``. It refuses when
the spec check finds errors, and it never overwrites a folder that exists.
"""

from __future__ import annotations

import keyword
import re
import textwrap
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from paper2prod.backtest.strategies import ID_RE
from paper2prod.research.spec import FIELD_DEFS, Spec

TEMPLATES = Path(__file__).resolve().parent / "templates"
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
WIDTH = 92
_CONTROL = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f\\u2028\\u2029]")


class TemplateError(Exception):
    """The strategy can't be created: a bad ID or symbol, a failing spec, or an existing folder."""


def class_name(strategy_id: str) -> str:
    name = "".join(part[:1].upper() + part[1:] for part in strategy_id.split("-") if part)
    if not name[:1].isalpha() or keyword.iskeyword(name):
        return f"S{name}"
    return name


def _lines(text: str, width: int = WIDTH) -> list[str]:
    """Text as comment-safe lines: no control characters, wrapped, paragraphs kept."""
    out: list[str] = []
    for para in _CONTROL.sub(" ", text.replace("\r\n", "\n")).split("\n"):
        wrapped = textwrap.wrap(para, width, break_long_words=True, break_on_hyphens=False)
        out.extend(wrapped or [""])
    while out and not out[-1]:
        out.pop()
    return out


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(TEMPLATES),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,  # it renders Python comments, not HTML
    )


def check_names(strategy_id: str, symbol: str) -> tuple[str, str]:
    strategy_id = (strategy_id or "").strip()
    symbol = (symbol or "").strip().upper()
    if not ID_RE.fullmatch(strategy_id):
        raise TemplateError(
            "strategy ID: lowercase letters, digits and dashes, starting with a letter or digit"
        )
    if not SYMBOL_RE.fullmatch(symbol):
        raise TemplateError("symbol: a ticker such as SPY (letters, digits and dots)")
    return strategy_id, symbol


def render_strategy(spec: Spec, paper=None, *, strategy_id: str, symbol: str) -> dict[str, str]:
    """The files of a new strategy folder, as {filename: text}."""
    strategy_id, symbol = check_names(strategy_id, symbol)
    cls = class_name(strategy_id)
    fields = []
    for fd in FIELD_DEFS:
        f = spec.fields[fd.key]
        fields.append(
            {
                "label": fd.label,
                "value": _lines(f.value) or ["(empty)"],
                "citations": [
                    {"page": c.page, "quote_lines": _lines(f'"{c.quote.strip()}"', WIDTH - 8)}
                    for c in f.citations
                ],
                "deviation": _lines(f.deviation),
            }
        )
    if paper is not None:
        parts = (paper.authors_display, f"\u201c{paper.title}\u201d", paper.published or "")
        title_line = ", ".join(p for p in parts if p)
    else:
        title_line = "(paper not in the library)"
    py = (
        _env()
        .get_template("strategy.py.j2")
        .render(
            strategy_id=strategy_id,
            paper_id=spec.paper_id,
            title_line=_lines(title_line, 200)[0] if title_line else "",
            fields=fields,
            class_name=cls,
        )
    )
    definition = {
        "id": strategy_id,
        "paper_id": spec.paper_id,
        "demo": False,
        "entry": f"strategy:{cls}",
        "config": f"strategy:{cls}Config",
        "symbol": symbol,
        "params": {},
    }
    yml = (
        f"# Created from the spec of paper {spec.paper_id}. Add your params with their defaults.\n"
        + yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    )
    return {"strategy.py": py, "strategy.yaml": yml}


def create_strategy(
    store,
    paper_id: str,
    root: Path,
    *,
    strategy_id: str,
    symbol: str,
    other_roots: list[Path] | tuple[Path, ...] = (),
) -> Path:
    """Write a new strategy folder for a library paper. Returns the folder.

    ``other_roots`` are the other folders strategies are found in (``examples/``): an ID already
    used there is refused, because the new strategy would be found first and take its place.
    """
    from paper2prod.backtest.strategies import discover
    from paper2prod.research.validate import check_paper

    strategy_id, symbol = check_names(strategy_id, symbol)
    existing, _problems = discover([Path(r) for r in other_roots])
    if strategy_id in existing:
        raise TemplateError(
            f"{strategy_id} is already a strategy ({existing[strategy_id].folder}); "
            "choose another ID. Nothing was written"
        )
    check = check_paper(store, paper_id)
    if not check.ok:
        raise TemplateError(
            f"the spec check found {check.summary()}; fix them before creating the strategy"
        )
    folder = Path(root) / strategy_id
    if folder.exists():
        raise TemplateError(f"{folder} already exists; nothing was written")
    files = render_strategy(
        store.get_spec(paper_id), store.get(paper_id), strategy_id=strategy_id, symbol=symbol
    )
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder

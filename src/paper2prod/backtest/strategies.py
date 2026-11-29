"""Find and load strategies: one folder each, holding ``strategy.yaml`` beside the code.

Folders are searched in ``research.strategies_path`` (your own, gitignored) and ``examples/``.
``strategy.yaml``::

    id: gao2018-long            # unique; lowercase letters, digits and dashes
    paper_id: gao2018           # the library paper it replicates (optional)
    demo: false                 # true for demo strategies, which can never be promoted
    entry: strategy:GaoLong     # <python file in this folder>:<Paper2ProdStrategy subclass>
    config: strategy:GaoConfig  # <python file>:<Paper2ProdConfig subclass>
    symbol: SPY
    params:                     # defaults; override per run with --param name=value
      lookback: 30
    search:                     # optional: values the Gate 1 fit tries (every one counts)
      lookback: [20, 30, 60]
    paper_version:              # optional: the paper's own rules, for the Replication test
      params: {long_only: false}  # research only (shorts allowed); never tradable
    benchmark_window:           # optional: the report's buy-and-hold window (else inferred)
      start: close-30
      end: close-6
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

STRATEGY_FILE = "strategy.yaml"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:[A-Za-z_][A-Za-z0-9_]*$")


class StrategyLoadError(Exception):
    pass


MAX_SEARCH_VARIANTS = 50


class PaperVersion(BaseModel):
    """The paper's own version: param overrides run in research-only replication mode."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    params: dict[str, Any] = Field(default_factory=dict)
    note: str = ""


WINDOW_EDGE_RE = re.compile(r"^(open|close)([+-])(\d{1,3})$")


class BenchmarkWindow(BaseModel):
    """When buy-and-hold is held each session, for the report: 'open+30' or 'close-30'."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: str = Field(pattern=WINDOW_EDGE_RE.pattern)
    end: str = Field(pattern=WINDOW_EDGE_RE.pattern)


class FxWindow(BaseModel):
    """When a forex strategy may trade each forex day: HH:MM on the market's clock
    (``forex.timezone``). Entries from ``start``; flat by ``end``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class StrategyDef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=ID_RE.pattern)
    # equity: a US stock or ETF under the cash-account rules. fx: a spot forex pair under the
    # forex rules (paper only); ``symbol`` is then a pair such as EUR/USD and ``window`` is
    # required.
    asset_class: Literal["equity", "fx"] = "equity"
    window: FxWindow | None = None
    paper_id: str | None = None
    demo: bool = False
    entry: str = Field(pattern=ENTRY_RE.pattern)
    config: str = Field(pattern=ENTRY_RE.pattern)
    symbol: str = "SPY"
    params: dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    # The fit's search grid: param -> values to try. Every combination is a variant that the
    # deflated Sharpe counts, so keep it small.
    search: dict[str, list[Any]] = Field(default_factory=dict)
    paper_version: PaperVersion | None = None
    # The report's buy-and-hold line holds over this window each session. Inferred from the
    # strategy's own fills when not set.
    benchmark_window: BenchmarkWindow | None = None

    @model_validator(mode="after")
    def _check_asset_class(self) -> StrategyDef:
        if self.asset_class == "fx":
            from paper2prod.fx.pairs import is_pair

            if not is_pair(self.symbol):
                raise ValueError("asset_class fx: symbol must be a pair such as EUR/USD")
            if self.window is None:
                raise ValueError("asset_class fx: set window: {start: HH:MM, end: HH:MM}")
            if self.window.start == self.window.end:
                raise ValueError("window: start and end are the same")
            if self.paper_version is not None or self.benchmark_window is not None:
                raise ValueError("paper_version and benchmark_window are for stocks only")
        elif self.window is not None:
            raise ValueError("window is for asset_class fx only")
        return self

    @model_validator(mode="after")
    def _check_search(self) -> StrategyDef:
        for name, values in self.search.items():
            if name not in self.params:
                raise ValueError(f"search.{name}: add {name} to params with its default first")
            if not values:
                raise ValueError(f"search.{name}: list at least one value")
            if len(set(map(repr, values))) != len(values):
                raise ValueError(f"search.{name}: values repeat")
        n = 1
        for values in self.search.values():
            n *= len(values)
        if n > MAX_SEARCH_VARIANTS:
            raise ValueError(
                f"search: {n} combinations; keep it to {MAX_SEARCH_VARIANTS} or fewer "
                "(each one is a variant the deflated Sharpe counts, and costs a run per shuffle)"
            )
        return self

    def variants(self) -> list[dict[str, Any]]:
        """Every param set the fit tries: the defaults with each search combination."""
        from itertools import product

        names = list(self.search)
        combos = product(*(self.search[n] for n in names)) if names else [()]
        return [{**self.params, **dict(zip(names, combo, strict=True))} for combo in combos]


@dataclass(frozen=True)
class Found:
    definition: StrategyDef
    folder: Path

    @property
    def id(self) -> str:
        return self.definition.id


def _read(folder: Path) -> StrategyDef:
    path = folder / STRATEGY_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return StrategyDef.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise StrategyLoadError(f"{path} is invalid: {exc}") from exc


def discover(roots: list[Path]) -> tuple[dict[str, Found], list[str]]:
    """Every strategy under ``roots``, by ID, plus a list of problems found."""
    found: dict[str, Found] = {}
    problems: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for yml in sorted(root.glob(f"*/{STRATEGY_FILE}")):
            try:
                d = _read(yml.parent)
            except StrategyLoadError as exc:
                problems.append(str(exc))
                continue
            if d.id in found:
                problems.append(
                    f"strategy id {d.id!r} is used twice: {found[d.id].folder} and {yml.parent}"
                )
                continue
            found[d.id] = Found(d, yml.parent)
    return found, problems


def _package(folder: Path, strategy_id: str) -> str:
    """Register the strategy folder as its own package, so its files can import each other.

    ``strategy.py`` can then write ``from .helper import x`` for a ``helper.py`` beside it.
    Each strategy has its own package, so two strategies can each have a ``helper.py``.
    """
    import types

    root = "p2p_strategies"
    if root not in sys.modules:
        pkg = types.ModuleType(root)
        pkg.__path__ = []
        sys.modules[root] = pkg
    name = f"{root}.{strategy_id.replace('-', '_')}"
    pkg = sys.modules.get(name)
    if pkg is None:
        pkg = types.ModuleType(name)
        pkg.__package__ = name
        sys.modules[name] = pkg
    pkg.__path__ = [str(folder)]
    return name


def _import(folder: Path, ref: str, strategy_id: str):
    file_stem, name = ref.split(":")
    path = folder / f"{file_stem}.py"
    if not path.is_file():
        raise StrategyLoadError(f"{path} not found (from {ref!r} in {folder / STRATEGY_FILE})")
    package = _package(folder, strategy_id)
    mod_name = f"{package}.{file_stem}"
    module = sys.modules.get(mod_name)
    if module is None:
        spec = importlib.util.spec_from_file_location(mod_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            del sys.modules[mod_name]
            raise StrategyLoadError(f"importing {path} failed: {exc}") from exc
    try:
        return getattr(module, name)
    except AttributeError as exc:
        raise StrategyLoadError(f"{path} has no {name!r}") from exc


def load_classes(found: Found):
    from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy

    d = found.definition
    if d.asset_class == "fx":
        from paper2prod.fx.strategy import Paper2ProdFxConfig, Paper2ProdFxStrategy

        strategy_cls = _import(found.folder, d.entry, d.id)
        config_cls = _import(found.folder, d.config, d.id)
        if not (isinstance(strategy_cls, type) and issubclass(strategy_cls, Paper2ProdFxStrategy)):
            raise StrategyLoadError(
                f"{d.entry} must subclass paper2prod.fx.strategy.Paper2ProdFxStrategy"
            )
        if not (isinstance(config_cls, type) and issubclass(config_cls, Paper2ProdFxConfig)):
            raise StrategyLoadError(
                f"{d.config} must subclass paper2prod.fx.strategy.Paper2ProdFxConfig"
            )
        return strategy_cls, config_cls
    strategy_cls = _import(found.folder, d.entry, d.id)
    config_cls = _import(found.folder, d.config, d.id)
    if not (isinstance(strategy_cls, type) and issubclass(strategy_cls, Paper2ProdStrategy)):
        raise StrategyLoadError(f"{d.entry} must subclass paper2prod.strategy.Paper2ProdStrategy")
    if not (isinstance(config_cls, type) and issubclass(config_cls, Paper2ProdConfig)):
        raise StrategyLoadError(f"{d.config} must subclass paper2prod.strategy.Paper2ProdConfig")
    return strategy_cls, config_cls


def parse_params(pairs: list[str]) -> dict[str, Any]:
    """``["lookback=30", "name=x"]`` -> ``{"lookback": 30, "name": "x"}`` (values read as YAML)."""
    out: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            raise StrategyLoadError(f"--param {pair!r}: write it as name=value")
        try:
            out[key] = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise StrategyLoadError(f"--param {pair!r}: {exc}") from exc
    return out


def code_hash(folder: Path) -> str:
    """Hash of every file in the strategy folder, so a run pins exactly what it ran.

    Every file counts, not only Python and YAML: a strategy can read thresholds or weights from
    a data file beside its code, and changing that changes what it does. Only bytecode caches
    and Finder's ``.DS_Store`` are left out.
    """
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if (
            path.is_file()
            and path.suffix != ".pyc"
            and path.name != ".DS_Store"
            and "__pycache__" not in path.parts
        ):
            digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
            digest.update(path.read_bytes() + b"\0")
    return f"sha256:{digest.hexdigest()[:16]}"


@dataclass(frozen=True)
class GitState:
    commit: str | None
    dirty: bool
    diff_hash: str | None


def git_state(path: Path) -> GitState:
    """The commit of the git repo holding ``path``, and whether it has uncommitted changes."""

    def git(*args: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    if commit is None:
        return GitState(None, False, None)
    diff = (git("diff", "HEAD") or "") + (git("status", "--porcelain") or "")
    dirty = bool(diff.strip())
    diff_hash = f"sha256:{hashlib.sha256(diff.encode()).hexdigest()[:16]}" if dirty else None
    return GitState(commit.strip(), dirty, diff_hash)


# The files a run's behaviour depends on, besides the strategy folder (which code_hash covers).
PLATFORM_PATHS = ("src", "pyproject.toml", "uv.lock")


def _git(path: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def platform_uncommitted(base: Path) -> list[str]:
    """Platform files with uncommitted changes (empty when clean, or with no git)."""
    out = _git(base, "status", "--porcelain", "--", *PLATFORM_PATHS) or ""
    return [line[3:] for line in out.splitlines() if line.strip()]


def platform_changed_since(base: Path, commit: str) -> list[str] | None:
    """Platform files committed since ``commit``; None if the commit isn't in this repo."""
    out = _git(base, "diff", "--name-only", commit, "HEAD", "--", *PLATFORM_PATHS)
    return None if out is None else out.split()

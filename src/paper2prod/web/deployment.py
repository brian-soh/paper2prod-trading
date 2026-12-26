"""What would run on the paper account at the next node start, and why.

Read from the promotions log, the config files and the files the two paper nodes leave on this
computer. This page starts, stops and changes nothing: every command it names is one you run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from typing import Any

from paper2prod.config import ConfigError, config_dir, load_costs, load_gates, load_risk
from paper2prod.monitor.data import masked
from paper2prod.web import path as paths
from paper2prod.web.workspace import EQUITY, FX, NodeFiles, Workspace


@dataclass
class NodeView:
    """One node: what its files say, plus the answers that need git (filled in later)."""

    node: NodeFiles
    running: bool = False
    last: tuple[str, dict[str, Any]] | None = None  # the newest finished session
    checks: dict[str, Any] | None = None  # the checks saved before the last start
    failed: list[str] = field(default_factory=list)
    recon: Any = None
    blocking: Any = None
    problems: list[str] = field(default_factory=list)
    halted: str = ""  # why a session started now would open nothing
    next: dict[str, Any] = field(default_factory=dict)


@dataclass
class Row:
    """One promoted strategy on its node."""

    item: Any  # None when its folder is gone
    id: str
    node: NodeFiles
    symbol: str
    refused: list[str]
    blocked: str  # why it opens nothing though it runs: paused or auto-paused
    depth: Decimal | None
    line: Decimal | None
    needed: str
    drift: list[str]


def running_view(node: NodeFiles) -> NodeView:
    """Only whether the node runs now: all the page needs before the slower part loads."""
    from paper2prod.node.state import node_running

    v = NodeView(node)
    try:
        v.running = node_running(node.dirs)
    except Exception:
        v.problems.append("its heartbeat file can't be read")
    return v


def node_view(node: NodeFiles, settings) -> NodeView:
    """What one node's files say. A file that can't be read is named, never guessed at."""
    from paper2prod.node.reconcile import blocking, latest
    from paper2prod.node.state import read_json

    v = running_view(node)
    if node.problem:
        v.problems.append(node.problem)
    v.last = next(iter(node.sessions.items()), None)
    try:
        v.recon, v.blocking = latest(node.dirs), blocking(node.dirs)
    except Exception:
        v.problems.append("its reconciliation files can't be read")
    try:
        v.halted = starts_halted(node, settings, datetime.now(UTC))
    except Exception:
        v.problems.append("its book or the kill script's marker can't be read")
    files = sorted(node.dirs.checks(datetime.now(UTC).date()).parent.glob("*.json"))
    if files:
        try:
            saved = read_json(files[-1])
            rows = [{**c, "detail": masked(c.get("detail"))} for c in saved.get("checks")]
            blocks = [c for c in rows if c.get("blocking", True)]
            v.checks = {
                "session": saved.get("session"),
                "data": saved.get("data"),
                "rows": rows,
                "passed": sum(1 for c in blocks if c.get("ok")),
                "of": len(blocks),
            }
            v.failed = [str(c.get("name")) for c in blocks if not c.get("ok")]
        except Exception:
            v.problems.append(f"{files[-1].name}, its saved checks, can't be read")
    return v


def starts_halted(node: NodeFiles, settings, now: datetime) -> str:
    """What would make the node start with its entries halted, by the node's own rules: a forex
    book that isn't flat, and a kill that fired in the session it would run."""
    from paper2prod import kill

    root, why = node.dirs.root, []
    if node.kind == FX:
        from paper2prod.fx.calendar import FxCalendar
        from paper2prod.fx.node import book_path
        from paper2prod.node.state import read_json

        last = next(iter(node.sessions.values()), {}).get("mode")
        held = read_json(book_path(node.dirs, "orders" if last == "orders" else "shadow")) or {}
        if pairs := sorted(p for p, units in (held.get("positions") or {}).items() if int(units)):
            why.append(f"its book still holds {', '.join(pairs)}")
        try:
            fx = FxCalendar.from_settings(settings)
        except ConfigError:  # its hours aren't set: it can't start, which the page says already
            return "; ".join(why)
        day = fx.next_session(now)
        since = fx.open_close(fx.previous_session(day))[1]
        until = fx.open_close(day)[1]
        # The kill is for the whole account, so one in the stock node's folder counts as well.
        fired = [at for at in map(kill.fired_at, (root, root.parent / "paper")) if at]
        killed = any(since < at <= until for at in fired)
    else:
        from paper2prod.calendar import TradingCalendar

        cal = TradingCalendar.from_settings(settings)
        day = cal.to_exchange(now).date()
        while not cal.is_session(day) or now >= cal.open_close(day)[1]:
            day += timedelta(days=1)
        at = kill.fired_at(root)
        killed = at is not None and cal.to_exchange(at).date() == day
    if killed:
        why.append(f"the kill script fired during the {day} session")
    return "; ".join(why)


def catalogs(ws: Workspace) -> list[dict[str, Any]]:
    """What each data catalog holds, as ``p2p data info`` prints it."""
    from paper2prod.data.manifest import load_manifest

    fx = ws.settings.forex
    out = []
    for title, path, make in (
        ("Stocks, real", ws.paths.catalog("real"), "uv run p2p data estimate"),
        ("Stocks, synthetic", ws.paths.catalog("synthetic"), "uv run p2p data synth"),
        ("Forex, real", ws.paths.resolve(fx.catalog_path), "uv run p2p data fx-fetch"),
        (
            "Forex, synthetic",
            ws.paths.resolve(fx.synthetic_catalog_path),
            "uv run p2p data fx-synth",
        ),
    ):
        row = {"title": title, "path": str(path), "make": make, "manifest": None, "problem": ""}
        try:
            row["manifest"] = load_manifest(path)
        except (OSError, ValueError) as exc:
            row["problem"] = f"its manifest can't be read ({type(exc).__name__})"
        out.append(row)
    return out


def gateway(ws: Workspace) -> dict[str, Any]:
    """The pinned IB Gateway and the port in use, from files only: nothing is asked of either."""
    from paper2prod import gateway as gw
    from paper2prod.config import TWS_PAPER_PORT

    paper = ws.settings.ibkr.paper
    out = {"at": f"{paper.host}:{paper.port}", "tws": paper.port == TWS_PAPER_PORT, "pins": ""}
    try:
        lock = gw.read_lock(ws.app.base_dir)
        if not gw.unpinned(lock):
            out["pins"] = (
                f"IB Gateway {lock['IBG_VERSION']} ({lock['IBG_CHANNEL']}), "
                f"IBC {lock['IBC_VERSION']}"
            )
    except Exception:
        pass
    return out


def rows(ws: Workspace, views: dict[str, NodeView]) -> list[Row]:
    """Every promoted strategy, with the node's own answer to "can it run?"."""
    from paper2prod.node.autopause import band_of, load_curves

    curves: dict[str, dict] = {}
    for kind, v in views.items():
        mode = (v.last[1].get("mode") if v.last else None) or "shadow"
        try:
            curves[kind] = load_curves(v.node.dirs.drawdown(mode))
        except Exception:
            curves[kind] = {}
            v.problems.append("its drawdown file can't be read")
    out = []
    for sid, prom in sorted(ws.active.items()):
        node = ws.node_of(sid)
        item, state = ws.items.get(sid), node.state
        paused = (
            "Auto-paused: it opens nothing"
            if state and sid in (state.autopaused or {})
            else "Paused by hand: it opens nothing"
            if state and sid in (state.paused or {})
            else ""
        )
        curve = curves[node.kind].get(sid)
        today = paths.config_today(ws, sid, prom) or {}
        drift = [
            f"{label.lower()} was {then} when you promoted it, and is {now} now"
            for label, now, then, same in today.get("rows", [])
            if not same
        ]
        answers = views[node.kind].next.get("refused", {})
        refused = answers.get(sid) or answers.get("*") or []
        needed = "Put its folder back, or revoke it"
        if item is not None:
            paper = ws.paper_by_id.get(item.paper_id)
            needed = paths.need_on_paper(ws, sid, item, paper, node).title
        if refused and item is not None:
            needed = "Fix the reason, or validate again, revoke and promote again"
        out.append(
            Row(
                item=item,
                id=sid,
                node=node,
                symbol=item.symbol if item else str((prom.get("setup") or {}).get("pair") or "?"),
                refused=refused,
                blocked=paused,
                depth=curve.depth() if curve is not None else None,
                line=band_of(prom),
                needed=needed,
                drift=drift,
            )
        )
    return out


def limits(ws: Workspace) -> dict[str, Any]:
    """The limits each node would use, as ``p2p risk show`` lists them."""
    try:
        risk = load_risk()
    except ConfigError as exc:
        return {"problem": str(exc)}
    if risk is None:
        return {
            "problem": "config/risk.yaml doesn't exist yet: copy config/risk.example.yaml and "
            "set your own values. Paper2Prod never picks them."
        }

    def table(model, skip=()) -> list[tuple[str, str]]:
        return [
            (n.replace("_", " "), _amount(n, getattr(model, n)))
            for n in type(model).model_fields
            if n not in skip
        ]

    stock = [("sizing capital", _amount("sizing_capital", risk.account.sizing_capital))]
    return {
        "problem": None,
        EQUITY: stock + table(risk.limits),
        FX: table(risk.forex, ("strategies",)),
        "shares": sorted(
            (k, _amount("cash_share", s.cash_share)) for k, s in risk.strategies.items()
        ),
        "fx_sizes": sorted(
            (k, _amount("max_notional", s.max_notional)) for k, s in risk.forex.strategies.items()
        ),
        "missing": risk.missing(list(risk.strategies)),
        "fx_missing": risk.forex.missing(list(risk.forex.strategies)),
        "currency": ws.settings.base_currency,
    }


def _amount(name: str, v) -> str:
    if v is None:
        return "not set"
    if name.endswith(("_share", "_pct")):
        return f"{Decimal(v) * 100:.4f}".rstrip("0").rstrip(".") + "%"
    return f"{v:,.2f}" if isinstance(v, Decimal) and name != "max_leverage" else f"{v:,}"


def uses_fx(ws: Workspace) -> bool:
    """Whether this project trades forex: its node has run, or a pair is promoted."""
    return any(n.kind == FX and n.exists for n in ws.nodes.values()) or any(
        ws.node_of(s).kind == FX for s in ws.active
    )


def config_files(ws: Workspace) -> list[tuple[str, str, str]]:
    """Each config file's state: what ``p2p config check`` says, and what still needs a value."""
    from paper2prod.costs import CommissionModel, CostsError

    out = [("settings.yaml", "ok", "Read when this app started")]
    try:
        costs = load_costs()
        CommissionModel(costs)
        out.append(("costs.yaml", "ok", "Complete for stocks"))
        if unset := costs.forex.missing():
            text = f"Not set: {', '.join(unset)}. The forex node won't start without them"
            out.append(("costs.yaml, forex", "warn" if uses_fx(ws) else "info", text))
        else:
            out.append(("costs.yaml, forex", "ok", "Complete"))
    except (ConfigError, CostsError) as exc:
        out.append(("costs.yaml", "warn", str(exc)))
    try:
        out.append(("gates.yaml", "ok", f"Rules v{load_gates().version}"))
    except ConfigError as exc:
        out.append(("gates.yaml", "bad", str(exc)))
    try:
        risk = load_risk()
        if risk is None:
            out.append(("risk.yaml", "warn", "Not created yet. Needed to promote"))
        else:
            unset = risk.missing(list(risk.strategies))
            text = f"Not set: {', '.join(unset)}" if unset else "Every stock limit is set"
            out.append(("risk.yaml", "warn" if unset else "ok", text))
    except ConfigError as exc:
        out.append(("risk.yaml", "bad", str(exc)))
    s = ws.settings
    for name, unset in (("Node", s.node.missing()), ("Monitor", s.monitor.missing())):
        if unset:
            out.append((name, "warn", f"Won't start until set: {', '.join(unset)}"))
    if unset := s.alerts.missing():
        out.append(("Phone alerts", "warn", f"Won't start until set: {', '.join(unset)}"))
    return out


@cache
def commands() -> list[tuple[str, list[tuple[str, str, str]]]]:
    """Every ``p2p`` command, read from the command line itself so the list can't go out of date."""
    import typer

    from paper2prod.cli import app

    groups: dict[str, list[tuple[str, str, str]]] = {}

    def walk(cmd, words: list[str]) -> None:
        children = getattr(cmd, "commands", None)
        if children is not None:
            for name, child in children.items():
                walk(child, [*words, name])
            return
        shown = [
            p.opts[0] if p.param_type_name == "option" else f"<{p.name.replace('_', '-')}>"
            for p in cmd.params
            if p.name != "help"
        ]
        text = " ".join((cmd.help or "").split("\n\n")[0].split())
        group = words[0] if len(words) > 1 else ""
        line = "uv run p2p " + " ".join(words)
        args = [a for a in shown if a.startswith("<")]
        options = ", ".join(a for a in shown if not a.startswith("<"))
        groups.setdefault(group, []).append((" ".join([line, *args]), text, options))

    walk(typer.main.get_command(app), [])
    titles = {
        "": "Apps, reports and the kill script",
        "config": "Config",
        "data": "Data",
        "spec": "Specs and strategies",
        "strategy": "Specs and strategies",
        "backtest": "Backtests",
        "validate": "Validation",
        "risk": "Risk limits",
        "gateway": "IB Gateway",
        "node": "Paper nodes",
        "alerts": "Phone alerts",
    }
    out: dict[str, list[tuple[str, str, str]]] = {}
    for key, title in titles.items():
        out.setdefault(title, []).extend(groups.pop(key, []))
    for key, rest in groups.items():  # a group added later still shows
        out.setdefault(key.capitalize(), []).extend(rest)
    return [(t, r) for t, r in out.items() if r]


def page(ws: Workspace) -> dict[str, Any]:
    """What needs no git: the page as it first loads."""
    return {
        "nodes": [running_view(n) for n in ws.nodes.values()],
        "alerts_unset": ws.settings.alerts.missing(),
        "limits": limits(ws),
        "config_files": config_files(ws),
        "config_folder": str(config_dir().resolve()),
        "commands": commands(),
        "log_problem": ws.log_problem,
        "any_files": any(n.exists for n in ws.nodes.values()),
        "has_fx": uses_fx(ws),
        "catalogs": catalogs(ws),
        "gateway": gateway(ws),
        "read_at": datetime.now(UTC),
    }


def next_run(ws: Workspace) -> dict[str, Any]:
    """The part that asks git: each node's next mode, and which strategies it would run."""
    views = {k: node_view(n, ws.settings) for k, n in ws.nodes.items()}
    for v in views.values():
        v.next = paths.next_session(ws, v.node)
    return {"views": views, "rows": rows(ws, views), "need": ws.need, "log_problem": ws.log_problem}

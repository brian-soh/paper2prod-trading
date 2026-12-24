"""IB Gateway for the IBKR paper account: the container, the connection check, an order test.

Everything here is **paper only**. The settings refuse any port but the two paper ones (4002 for
IB Gateway, 7497 for Trader Workstation) and any host but this machine; the order test also
refuses unless IBKR itself reports only paper accounts (DU...).

- ``versions.lock`` (docker/ib-gateway/) pins what the image is built from: the base image
  digest, IB Gateway's version and installer sha256, IBC's version and zip sha256. ``pin``
  writes it, one confirmed step at a time; the build refuses anything that doesn't match.
- The container is driven through ``docker compose`` with the lock's values in its environment.
  The paper login stays in ``.env`` (gitignored); it never passes through this module.
- ``check`` and ``order_test`` talk to the gateway through IBKR's own API (``ibapi``) with a
  short-lived client ID of their own, so they never collide with the trading node (phase 2).
"""

from __future__ import annotations

import hashlib
import os
import queue
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

LOCK_KEYS = ("BASE_IMAGE", "IBG_CHANNEL", "IBG_VERSION", "IBG_SHA256", "IBC_VERSION", "IBC_SHA256")
PINNED_KEYS = ("BASE_IMAGE", "IBG_VERSION", "IBG_SHA256", "IBC_SHA256")
SERVICE = "ib-gateway-paper"
IBG_URL = (
    "https://download2.interactivebrokers.com/installers/ibgateway/{channel}-standalone/"
    "ibgateway-{channel}-standalone-linux-x64.sh"
)
IBC_URL = "https://github.com/IbcAlpha/IBC/releases/download/{v}/IBCLinux-{v}.zip"
SUMMARY_TAGS = "NetLiquidation,TotalCashValue,SettledCash,AvailableFunds,AccountType"
MARKET_DATA_TYPES = {1: "real-time", 2: "frozen", 3: "delayed", 4: "delayed frozen"}


class GatewayError(Exception):
    """The gateway can't do what was asked; the message says why."""


class ClientIdInUse(GatewayError):
    """Another connection already holds this IBKR client ID (IBKR error 326)."""


class NotSubscribed(GatewayError):
    """IBKR refused because the account has no market data subscription for this."""


# IBKR codes meaning "no subscription for this data" (delayed data may follow some of them).
SUBSCRIPTION_CODES = {354, 2188, 10089, 10167, 10168, 10197}


def needs_subscription(code: int, text: str) -> bool:
    lowered = text.lower()
    return code in SUBSCRIPTION_CODES or (
        code == 162 and ("permission" in lowered or "subscription" in lowered)
    )


# --- versions.lock ----------------------------------------------------------------------------


def lock_path(base: Path) -> Path:
    return base / "docker" / "ib-gateway" / "versions.lock"


def read_lock(base: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    path = lock_path(base)
    if not path.exists():
        raise GatewayError(f"{path} is missing")
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_lock(base: Path, values: dict[str, str]) -> None:
    path = lock_path(base)
    header = (
        [ln for ln in path.read_text().splitlines() if ln.startswith("#")] if path.exists() else []
    )
    body = [f"{k}={values.get(k, '')}" for k in LOCK_KEYS]
    path.write_text("\n".join([*header, *body]) + "\n")


def unpinned(lock: dict[str, str]) -> list[str]:
    return [k for k in PINNED_KEYS if not lock.get(k)]


def ibg_version_number(text: str) -> str:
    """'10.37' or '10.37.1g' -> '1037': the form IBC uses for Gateway's install folder."""
    parts = text.strip().split(".")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1][:2].isdigit():
        raise GatewayError(f"{text!r} doesn't look like an IB Gateway version such as 10.37")
    return parts[0] + parts[1][:2]


# --- docker compose ---------------------------------------------------------------------------


def restart_time_for_ibc(hhmm: str | None) -> str:
    """'23:45' -> '11:45 PM', the format IBC's AutoRestartTime takes."""
    if not hhmm:
        return ""
    h, m = (int(x) for x in hhmm.split(":"))
    return f"{(h % 12) or 12:02d}:{m:02d} {'AM' if h < 12 else 'PM'}"


def compose_env(base: Path, settings) -> dict[str, str]:
    lock = read_lock(base)
    missing = unpinned(lock)
    if missing:
        raise GatewayError(
            f"docker/ib-gateway/versions.lock isn't pinned ({', '.join(missing)}): "
            "run `uv run p2p gateway pin` first"
        )
    env = {**os.environ, **{k: lock.get(k, "") for k in LOCK_KEYS}}
    env["IBC_RESTART_TIME"] = restart_time_for_ibc(settings.ibkr.paper.restart_time)
    env["TZ"] = settings.display_timezone
    return env


def compose(base: Path, settings, *args: str, capture: bool = False) -> subprocess.CompletedProcess:
    if not (base / "docker-compose.yml").exists():
        raise GatewayError(f"{base / 'docker-compose.yml'} is missing")
    try:
        return subprocess.run(
            ["docker", "compose", *args],
            cwd=base,
            env=compose_env(base, settings),
            capture_output=capture,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GatewayError("docker isn't installed or isn't on PATH") from exc


def env_file_ready(base: Path) -> list[str]:
    """Which of the login's variables .env is missing (their values are never read out)."""
    path = base / ".env"
    if not path.exists():
        return ["TWS_USERID_PAPER", "TWS_PASSWORD_PAPER"]
    have = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            have[k.strip()] = bool(v.strip())
    return [k for k in ("TWS_USERID_PAPER", "TWS_PASSWORD_PAPER") if not have.get(k)]


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --- pinning ----------------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, dest: Path, say=print) -> Path:
    import urllib.request

    dest.parent.mkdir(parents=True, exist_ok=True)
    say(f"Downloading {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "paper2prod-gateway-pin"})
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
    return dest


def resolve_base_image(tag: str = "debian:bookworm-slim") -> str:
    """The image's current digest, for pinning: 'debian:bookworm-slim@sha256:...'."""
    out = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", tag, "--format", "{{json .Manifest.Digest}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    digest = out.stdout.strip().strip('"')
    if out.returncode != 0 or not digest.startswith("sha256:"):
        raise GatewayError(
            f"couldn't resolve {tag}'s digest (is Docker Desktop running?): {out.stderr.strip()}"
        )
    return f"{tag}@{digest}"


# --- the IBKR session --------------------------------------------------------------------------


class Session(Protocol):
    """What check and order_test need from a connection; the tests supply a fake."""

    def accounts(self) -> list[str]: ...
    def account_summary(self) -> list[tuple[str, str, str, str]]: ...
    def positions(self) -> list[tuple[str, str, Decimal, float]]: ...
    def open_orders(self) -> list[dict[str, Any]]: ...
    def contract(self, symbol: str) -> dict[str, Any]: ...
    def bars(self, symbol: str, end: datetime | None = None) -> list[dict[str, Any]]: ...
    def market_data(self, symbol: str) -> tuple[str, float | None]: ...
    def place_limit_buy(
        self, symbol: str, shares: int, price: float, account: str | None = None
    ) -> int: ...
    def wait_status(self, order_id: int, statuses: set[str], timeout: float) -> str | None: ...
    def order_messages(self, order_id: int) -> list[str]: ...
    def cancel(self, order_id: int) -> None: ...
    def global_cancel(self) -> None: ...
    def close(self) -> None: ...


class KillSession(Protocol):
    """What the kill script needs: cancel everything, see what is held, close it."""

    def accounts(self) -> list[str]: ...
    def global_cancel(self) -> None: ...
    def open_orders(self) -> list[dict[str, Any]]: ...
    def positions_detail(self) -> list[dict[str, Any]]: ...
    def place_market(
        self, con_id: int, action: str, shares: int, account: str, ref: str
    ) -> int: ...
    def cancel(self, order_id: int) -> None: ...
    def order_progress(self, order_id: int) -> dict[str, Any]: ...
    def wait_status(self, order_id: int, statuses: set[str], timeout: float) -> str | None: ...
    def order_messages(self, order_id: int) -> list[str]: ...
    def close(self) -> None: ...


class NodeSession(Session, Protocol):
    """What the trading node's checks and reconciliation need on top of ``Session``."""

    def server_time(self) -> datetime: ...
    def executions(self) -> list[dict[str, Any]]: ...


def _stock(symbol: str):
    from ibapi.contract import Contract

    c = Contract()
    c.symbol, c.secType, c.exchange, c.currency = symbol, "STK", "SMART", "USD"
    if symbol in ("SPY",):
        c.primaryExchange = "ARCA"
    return c


def _fx(base: str, quote: str):
    """A spot currency pair on IBKR's forex venue: EUR/USD is symbol EUR, currency USD."""
    from ibapi.contract import Contract

    c = Contract()
    c.symbol, c.secType, c.exchange, c.currency = base, "CASH", "IDEALPRO", quote
    return c


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def require_paper(host: str, port: int) -> None:
    """Refuse anything but the local paper gateway. Every IBKR connection goes through this:
    the check session, and the trading node before it builds anything."""
    from paper2prod.config import PAPER_PORTS

    if port not in PAPER_PORTS:
        allowed = " and ".join(map(str, PAPER_PORTS))
        raise GatewayError(f"only the paper ports {allowed} are allowed, not {port}")
    if host not in LOCAL_HOSTS:
        raise GatewayError(
            f"the gateway is only reached on this machine ({', '.join(LOCAL_HOSTS)}), not {host}"
        )
    env = os.environ.get("P2P_ENV", "paper").strip().lower() or "paper"
    if env != "paper":
        # Live trading needs three keys and isn't built: an environment asking for anything
        # other than paper is refused outright rather than quietly treated as paper.
        raise GatewayError(
            f"P2P_ENV is {env!r}: only 'paper' is supported, live trading isn't built yet"
        )


def require_paper_account(accounts: list[str], expected: str | None) -> str:
    """The one paper account to trade: typed in config, and reported back by IBKR."""
    if not expected:
        raise GatewayError(
            "set ibkr.paper.account_id (your DU... paper account) in config/settings.yaml: "
            "the node never trades whichever account the gateway happens to be logged in to"
        )
    if not is_paper_account(expected):
        raise GatewayError(f"{expected} isn't a paper account ID (they start with DU)")
    if not accounts or not all(is_paper_account(a) for a in accounts):
        raise GatewayError(
            "the gateway isn't logged in to a paper-only login: "
            f"it reports {', '.join(accounts) or 'no account'}"
        )
    if expected not in accounts:
        raise GatewayError(
            f"ibkr.paper.account_id is {expected}, but the gateway reports {', '.join(accounts)}"
        )
    return expected


def ib_session(host: str, port: int, client_id: int, timeout: float = 15.0) -> Session:
    """A synchronous IBKR API session on its own client ID (paper port only)."""
    from paper2prod.config import TWS_PAPER_PORT

    require_paper(host, port)
    if not port_open(host, port):
        how = (
            "sign in to Trader Workstation's paper login and turn on its API (File > Global "
            "Configuration > API > Settings > Enable ActiveX and Socket Clients)"
            if port == TWS_PAPER_PORT
            else "start the gateway with `uv run p2p gateway up` and wait for its login "
            "(`uv run p2p gateway status`)"
        )
        raise GatewayError(f"nothing answers on {host}:{port}: {how}")
    from ibapi.client import EClient
    from ibapi.order import Order
    from ibapi.order_cancel import OrderCancel
    from ibapi.wrapper import EWrapper

    class _Ib(EWrapper, EClient):
        def __init__(self) -> None:
            EWrapper.__init__(self)
            EClient.__init__(self, self)
            self.q: dict[int, queue.Queue] = {}
            self.errors: list[tuple[int, int, str]] = []
            self.next_id: int | None = None
            self.ready = threading.Event()
            self.account_list: list[str] = []
            self.status: dict[int, str] = {}
            self.status_changed = threading.Condition()
            self.fees: dict[str, tuple[Decimal, str]] = {}  # execution ID -> commission, currency
            self.position_details: list[dict[str, Any]] = []
            self.progress: dict[int, dict[str, Any]] = {}  # order ID -> filled, remaining, price

        def _put(self, key: int, item) -> None:
            self.q.setdefault(key, queue.Queue()).put(item)

        def nextValidId(self, orderId: int) -> None:
            self.next_id = orderId
            self.ready.set()

        def managedAccounts(self, accountsList: str) -> None:
            self.account_list = [a for a in accountsList.split(",") if a]

        def error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson=""):
            # 2104/2106/2158 and friends are "farm connected" notices, not errors.
            if errorCode in (2104, 2106, 2107, 2108, 2158, 2119):
                return
            self.errors.append((reqId, errorCode, errorString))
            if reqId is not None and reqId >= 0:
                self._put(reqId, ("error", errorCode, errorString))

        def accountSummary(self, reqId, account, tag, value, currency):
            self._put(reqId, ("row", (account, tag, value, currency)))

        def accountSummaryEnd(self, reqId):
            self._put(reqId, ("end",))

        def position(self, account, contract, position, avgCost):
            # ``positions()`` is what the stock node's checks and reconciliation read, by
            # symbol. IBKR reports a forex pair as a position named by its first currency
            # ("EUR"): not a stock, and the forex node's business, so it is left out of those
            # rows. ``positions_detail()`` below still carries every row, forex included.
            if contract.secType != "CASH":
                self._put(-10, ("row", (account, contract.symbol, position, avgCost)))
            self.position_details.append(
                {
                    "account": account,
                    "symbol": contract.symbol,
                    "sec_type": contract.secType,
                    "currency": contract.currency,
                    "con_id": contract.conId,
                    "shares": Decimal(str(position)),
                }
            )

        def positionEnd(self):
            self._put(-10, ("end",))

        def openOrder(self, orderId, contract, order, orderState):
            self._put(
                -11,
                (
                    "row",
                    {
                        "id": orderId,
                        "symbol": contract.symbol,
                        "sec_type": contract.secType,
                        "currency": contract.currency,
                        "con_id": contract.conId,
                        "action": order.action,
                        "qty": order.totalQuantity,
                        "type": order.orderType,
                        "limit": order.lmtPrice,
                        "status": orderState.status,
                    },
                ),
            )

        def openOrderEnd(self):
            self._put(-11, ("end",))

        def contractDetails(self, reqId, contractDetails):
            c = contractDetails.contract
            self._put(
                reqId,
                (
                    "row",
                    {
                        "symbol": c.symbol,
                        "con_id": c.conId,
                        "exchange": c.exchange,
                        "primary_exchange": c.primaryExchange,
                        "currency": c.currency,
                        "name": contractDetails.longName,
                        "min_tick": contractDetails.minTick,
                        "sec_type": c.secType,
                        "local_symbol": c.localSymbol,
                        "min_size": str(getattr(contractDetails, "minSize", "")),
                        "size_increment": str(getattr(contractDetails, "sizeIncrement", "")),
                        "trading_hours": contractDetails.tradingHours,
                        "time_zone": contractDetails.timeZoneId,
                    },
                ),
            )

        def contractDetailsEnd(self, reqId):
            self._put(reqId, ("end",))

        def historicalData(self, reqId, bar):
            self._put(
                reqId,
                (
                    "row",
                    {
                        "time": bar.date,
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                    },
                ),
            )

        def historicalDataEnd(self, reqId, start, end):
            self._put(reqId, ("end",))

        def marketDataType(self, reqId, marketDataType):
            self._put(reqId, ("type", marketDataType))

        def tickPrice(self, reqId, tickType, price, attrib):
            # last, close, and their delayed forms
            if tickType in (4, 9, 68, 75) and price > 0:
                self._put(reqId, ("price", tickType, price))
            # bid and ask, and their delayed forms: what a currency pair has in place of a last
            elif tickType in (1, 2, 66, 67) and price > 0:
                self._put(reqId, ("quote", "bid" if tickType in (1, 66) else "ask", price))

        def headTimestamp(self, reqId, headTimestamp):
            self._put(reqId, ("row", headTimestamp))
            self._put(reqId, ("end",))

        def currentTime(self, time_: int) -> None:
            self._put(-12, ("row", time_))
            self._put(-12, ("end",))

        def execDetails(self, reqId, contract, execution):
            self._put(
                reqId,
                (
                    "row",
                    {
                        "exec_id": execution.execId,
                        "order_ref": execution.orderRef,
                        "account": execution.acctNumber,
                        "symbol": contract.symbol,
                        "sec_type": contract.secType,
                        "currency": contract.currency,
                        "con_id": contract.conId,
                        "side": "buy" if execution.side == "BOT" else "sell",
                        "shares": Decimal(str(execution.shares)),
                        "price": Decimal(str(execution.price)),
                        "time": execution.time,
                    },
                ),
            )

        def execDetailsEnd(self, reqId):
            self._put(reqId, ("end",))

        def commissionAndFeesReport(self, commissionAndFeesReport):
            r = commissionAndFeesReport
            self.fees[r.execId] = (Decimal(str(r.commissionAndFees)), r.currency)

        def orderStatus(self, orderId, status, *rest):
            # rest: filled, remaining, avgFillPrice, permId, parentId, lastFillPrice, clientId…
            # Order IDs are per client: a status for another client's order with the same
            # number (IBKR sends them after reqAllOpenOrders) must not be taken for ours.
            if len(rest) >= 7 and rest[6] != client_id:
                return
            with self.status_changed:
                self.status[orderId] = status
                if len(rest) >= 3:  # filled, remaining, average fill price
                    self.progress[orderId] = {
                        "status": status,
                        "filled": Decimal(str(rest[0])),
                        "remaining": Decimal(str(rest[1])),
                        "price": Decimal(str(rest[2])),
                    }
                self.status_changed.notify_all()

    class _Session:
        def __init__(self) -> None:
            self.ib = _Ib()
            self.req = 100
            self.ib.connect(host, port, client_id)
            self.thread = threading.Thread(target=self.ib.run, daemon=True)
            self.thread.start()
            deadline = time.monotonic() + timeout
            while not self.ib.ready.wait(0.1) and time.monotonic() < deadline:
                if any(code == 326 for _rid, code, _text in self.ib.errors):
                    break  # refused outright: no need to wait out the timeout
            if not self.ib.ready.is_set():
                self.close()
                if any(code == 326 for _rid, code, _text in self.ib.errors):
                    raise ClientIdInUse(
                        f"IBKR client ID {client_id} is already connected: another p2p command "
                        "(a check, a kill, or the node) is still holding it"
                    )
                hint = (
                    "is the gateway up and logged in? (`uv run p2p gateway status`)"
                    if not port_open(host, port)
                    else "the port answers but IBKR didn't: still logging in, or the API is off"
                )
                raise GatewayError(f"no answer from IB Gateway on {host}:{port}: {hint}")

        def _rid(self) -> int:
            self.req += 1
            return self.req

        def _collect(self, key: int, what: str, wait: float = timeout) -> list:
            q = self.ib.q.setdefault(key, queue.Queue())
            rows, deadline = [], time.monotonic() + wait
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise GatewayError(f"IBKR didn't finish sending {what} within {wait:.0f}s")
                try:
                    item = q.get(timeout=left)
                except queue.Empty:
                    continue
                if item[0] == "end":
                    return rows
                if item[0] == "error":
                    cls = NotSubscribed if needs_subscription(item[1], item[2]) else GatewayError
                    raise cls(f"IBKR {item[1]} on {what}: {item[2]}")
                rows.append(item[1])

        def accounts(self) -> list[str]:
            # managedAccounts arrives right after the handshake; give it a moment, not forever.
            deadline = time.monotonic() + 3
            while not self.ib.account_list and time.monotonic() < deadline:
                time.sleep(0.1)
            return list(self.ib.account_list)

        def account_summary(self):
            rid = self._rid()
            self.ib.reqAccountSummary(rid, "All", SUMMARY_TAGS + ",$LEDGER:ALL")
            try:
                return self._collect(rid, "the account summary")
            finally:
                self.ib.cancelAccountSummary(rid)

        def positions(self):
            self.ib.reqPositions()
            try:
                return self._collect(-10, "positions")
            finally:
                self.ib.cancelPositions()

        def open_orders(self):
            # IBKR also sends an open-order row, unasked, each time this client places an order
            # or one changes. Those describe the order as it was then, not as it is now: drop
            # them, so the answer holds only what IBKR sends back to this request.
            waiting = self.ib.q.setdefault(-11, queue.Queue())
            while True:
                try:
                    waiting.get_nowait()
                except queue.Empty:
                    break
            self.ib.reqAllOpenOrders()
            return self._collect(-11, "open orders")

        def positions_detail(self) -> list[dict[str, Any]]:
            """Positions with their security type and currency (``positions`` has neither)."""
            self.ib.position_details = []
            self.positions()
            return list(self.ib.position_details)

        def place_market(
            self, con_id: int, action: str, shares: int, account: str, ref: str
        ) -> int:
            """A market order for a whole number of shares in one named account, for the exact
            contract IBKR reported the position in (its contract ID), so it can never land in a
            different listing of the same symbol. Used by the kill script to close a position,
            and by nothing else."""
            if action not in ("BUY", "SELL") or shares <= 0 or not account or not con_id:
                raise GatewayError(
                    "a closing order needs BUY or SELL, shares above 0, an account, a contract ID"
                )
            from ibapi.contract import Contract

            contract = Contract()
            contract.conId, contract.exchange = int(con_id), "SMART"
            with self.ib.status_changed:
                asked = self.ib.next_id
            self.ib.reqIds(1)
            time.sleep(0.3)
            oid = max(self.ib.next_id or 0, asked or 0)
            with self.ib.status_changed:  # nothing stale may be read as this order's status
                self.ib.status.pop(oid, None)
                self.ib.progress.pop(oid, None)
            order = Order()
            order.action, order.orderType, order.totalQuantity = action, "MKT", shares
            order.tif, order.transmit, order.orderRef, order.account = "DAY", True, ref, account
            self.ib.placeOrder(oid, contract, order)
            self.ib.next_id = oid + 1
            return oid

        def place_fx_market(
            self, con_id: int, action: str, units: int, account: str, ref: str
        ) -> int:
            """A market order for a whole number of units of a spot forex pair, in the exact
            contract IBKR reported the position in, on its forex venue. Used by the kill
            script's forex rule to close a position, and by nothing else."""
            if action not in ("BUY", "SELL") or units <= 0 or not account or not con_id:
                raise GatewayError(
                    "a closing order needs BUY or SELL, units above 0, an account, a contract ID"
                )
            from ibapi.contract import Contract

            contract = Contract()
            contract.conId, contract.exchange = int(con_id), "IDEALPRO"
            with self.ib.status_changed:
                asked = self.ib.next_id
            self.ib.reqIds(1)
            time.sleep(0.3)
            oid = max(self.ib.next_id or 0, asked or 0)
            with self.ib.status_changed:  # nothing stale may be read as this order's status
                self.ib.status.pop(oid, None)
                self.ib.progress.pop(oid, None)
            order = Order()
            order.action, order.orderType, order.totalQuantity = action, "MKT", units
            order.tif, order.transmit, order.orderRef, order.account = "DAY", True, ref, account
            self.ib.placeOrder(oid, contract, order)
            self.ib.next_id = oid + 1
            return oid

        def order_progress(self, order_id: int) -> dict[str, Any]:
            return dict(self.ib.progress.get(order_id) or {"status": self.ib.status.get(order_id)})

        # --- forex (spot pairs on IDEALPRO). The stock methods above are not changed. ----------

        def fx_contract(self, base: str, quote: str) -> dict[str, Any]:
            rid = self._rid()
            self.ib.reqContractDetails(rid, _fx(base, quote))
            rows = self._collect(rid, f"{base}/{quote}'s contract")
            if not rows:
                raise GatewayError(f"IBKR found no contract for {base}/{quote}")
            return rows[0]

        def fx_quote(self, base: str, quote: str, wait: float = 8.0) -> dict[str, Any]:
            """The pair's bid and ask now, and whether IBKR calls them real-time or delayed."""
            rid = self._rid()
            self.ib.reqMarketDataType(3)  # real-time when available, delayed otherwise
            self.ib.reqMktData(rid, _fx(base, quote), "", False, False, [])
            out: dict[str, Any] = {"kind": "none", "bid": None, "ask": None}
            q = self.ib.q.setdefault(rid, queue.Queue())
            deadline = time.monotonic() + wait
            try:
                while time.monotonic() < deadline:
                    try:
                        item = q.get(timeout=0.5)
                    except queue.Empty:
                        if out["bid"] and out["ask"]:
                            break
                        continue
                    if item[0] == "type":
                        out["kind"] = MARKET_DATA_TYPES.get(item[1], str(item[1]))
                    elif item[0] == "quote":
                        out[item[1]] = Decimal(str(item[2]))
                    elif item[0] == "error" and not needs_subscription(item[1], item[2]):
                        out["kind"] = f"none (IBKR {item[1]}: {item[2]})"
                        break
                    elif item[0] == "error":
                        out["note"] = f"IBKR {item[1]}: {item[2]}"
            finally:
                self.ib.cancelMktData(rid)
            return out

        def fx_bars(
            self,
            base: str,
            quote: str,
            *,
            what: str = "MIDPOINT",
            end: datetime | None = None,
            duration: str = "1 D",
            bar: str = "1 min",
            wait: float = 120.0,
        ) -> list[dict[str, Any]]:
            """Historical bars for a pair. ``what`` is MIDPOINT, BID or ASK: a currency pair has
            no trades feed. All hours are asked for; there is no "regular session" in forex."""
            if what not in ("MIDPOINT", "BID", "ASK", "BID_ASK"):
                raise GatewayError(f"forex bars are MIDPOINT, BID, ASK or BID_ASK, not {what}")
            rid = self._rid()
            end_text = end.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S") if end else ""
            self.ib.reqHistoricalData(
                rid, _fx(base, quote), end_text, duration, bar, what, 0, 2, False, []
            )
            return self._collect(rid, f"{base}/{quote}'s {bar} {what} bars", wait=wait)

        def fx_head(self, base: str, quote: str, what: str = "MIDPOINT") -> str | None:
            """The earliest moment IBKR has this kind of data for the pair."""
            rid = self._rid()
            self.ib.reqHeadTimeStamp(rid, _fx(base, quote), what, 0, 1)
            try:
                rows = self._collect(rid, f"{base}/{quote}'s earliest {what} data", wait=30)
            finally:
                self.ib.cancelHeadTimeStamp(rid)
            return str(rows[0]) if rows else None

        def place_fx_limit(
            self, base: str, quote: str, action: str, units: int, price: Decimal, account: str
        ) -> int:
            """One limit order in a pair, for the forex order test and nothing else. The price
            is the caller's far-from-market price; nothing here chooses it."""
            if action not in ("BUY", "SELL") or units <= 0 or not account:
                raise GatewayError(
                    "a forex test order needs BUY or SELL, units above 0, an account"
                )
            self.ib.reqIds(1)
            time.sleep(0.3)
            oid = self.ib.next_id
            with self.ib.status_changed:
                self.ib.status.pop(oid, None)
                self.ib.progress.pop(oid, None)
            order = Order()
            order.action, order.orderType, order.totalQuantity = action, "LMT", units
            order.lmtPrice, order.tif, order.transmit = float(price), "DAY", True
            order.orderRef, order.account = "paper2prod-fx-order-test", account
            self.ib.placeOrder(oid, _fx(base, quote), order)
            self.ib.next_id = oid + 1
            return oid

        def contract(self, symbol: str) -> dict[str, Any]:
            rid = self._rid()
            self.ib.reqContractDetails(rid, _stock(symbol))
            rows = self._collect(rid, f"{symbol}'s contract")
            if not rows:
                raise GatewayError(f"IBKR found no contract for {symbol}")
            return rows[0]

        def bars(self, symbol: str, end: datetime | None = None) -> list[dict[str, Any]]:
            rid = self._rid()
            # A fixed end time (UTC) asks for settled history; "" means up to the second,
            # which IBKR's API puts behind an extra subscription.
            end_text = end.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S") if end else ""
            self.ib.reqHistoricalData(
                rid, _stock(symbol), end_text, "1 D", "1 min", "TRADES", 1, 1, False, []
            )
            return self._collect(rid, f"{symbol}'s 1-minute bars", wait=max(timeout, 60))

        def market_data(self, symbol: str) -> tuple[str, float | None]:
            rid = self._rid()
            self.ib.reqMarketDataType(3)  # real-time when subscribed, delayed otherwise
            self.ib.reqMktData(rid, _stock(symbol), "", False, False, [])
            kind, price, not_subscribed = "none", None, False
            q = self.ib.q.setdefault(rid, queue.Queue())
            deadline = time.monotonic() + 8
            try:
                while time.monotonic() < deadline:
                    try:
                        item = q.get(timeout=0.5)
                    except queue.Empty:
                        if price is not None and kind != "none":
                            break
                        continue
                    if item[0] == "type":
                        kind = MARKET_DATA_TYPES.get(item[1], str(item[1]))
                    elif item[0] == "price" and (price is None or item[1] in (4, 68)):
                        price = item[2]
                    elif item[0] == "error":
                        if needs_subscription(item[1], item[2]):
                            not_subscribed = True  # delayed data usually follows
                            continue
                        kind = f"none (IBKR {item[1]}: {item[2]})"
                        break
            finally:
                self.ib.cancelMktData(rid)
            if kind == "none" and not_subscribed:
                kind = "none: not subscribed"
            return kind, price

        def place_limit_buy(
            self, symbol: str, shares: int, price: float, account: str | None = None
        ) -> int:
            self.ib.reqIds(1)
            time.sleep(0.3)
            oid = self.ib.next_id
            order = Order()
            order.action, order.orderType, order.totalQuantity = "BUY", "LMT", shares
            order.lmtPrice, order.tif, order.transmit = round(price, 2), "DAY", True
            order.orderRef = "paper2prod-order-test"
            if account:
                order.account = account  # never whichever account IBKR would default to
            self.ib.placeOrder(oid, _stock(symbol), order)
            self.ib.next_id = oid + 1
            return oid

        def wait_status(self, order_id: int, statuses: set[str], timeout: float) -> str | None:
            deadline = time.monotonic() + timeout
            with self.ib.status_changed:
                while time.monotonic() < deadline:
                    st = self.ib.status.get(order_id)
                    if st in statuses:
                        return st
                    self.ib.status_changed.wait(timeout=max(0.1, deadline - time.monotonic()))
            return self.ib.status.get(order_id)

        def order_messages(self, order_id: int) -> list[str]:
            return [f"IBKR {code}: {text}" for rid, code, text in self.ib.errors if rid == order_id]

        def cancel(self, order_id: int) -> None:
            self.ib.cancelOrder(order_id, OrderCancel())

        def global_cancel(self) -> None:
            self.ib.reqGlobalCancel(OrderCancel())

        def server_time(self) -> datetime:
            self.ib.reqCurrentTime()
            rows = self._collect(-12, "the server time")
            return datetime.fromtimestamp(rows[0], tz=UTC)

        def executions(self) -> list[dict[str, Any]]:
            """Today's executions placed on this client ID, each with its commission."""
            from ibapi.execution import ExecutionFilter

            rid = self._rid()
            self.ib.reqExecutions(rid, ExecutionFilter())
            rows = self._collect(rid, "today's executions")
            deadline = time.monotonic() + 5  # commission reports follow the executions
            while time.monotonic() < deadline and any(
                r["exec_id"] not in self.ib.fees for r in rows
            ):
                time.sleep(0.1)
            for r in rows:
                fee = self.ib.fees.get(r["exec_id"])
                r["commission"], r["commission_currency"] = fee if fee else (None, None)
            return rows

        def close(self) -> None:
            if self.ib.isConnected():
                self.ib.disconnect()

    return _Session()


# --- the connection check ------------------------------------------------------------------------


@dataclass
class CheckReport:
    accounts: list[str]
    account_ok: bool | None  # None when settings name no account
    paper_only: bool
    summary: dict[str, dict[str, str]] = field(default_factory=dict)  # currency -> tag -> value
    positions: list[tuple[str, str, Decimal, float]] = field(default_factory=list)
    open_orders: list[dict[str, Any]] = field(default_factory=list)
    contract: dict[str, Any] | None = None
    bars: list[dict[str, Any]] = field(default_factory=list)
    data_type: str = "none"
    last_price: float | None = None
    problems: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)  # what needs a data subscription
    notes: list[str] = field(default_factory=list)


def is_paper_account(account: str) -> bool:
    return account.startswith("DU")


def run_check(
    session: Session,
    *,
    symbol: str = "SPY",
    expected_account: str | None = None,
    bars_end: datetime | None = None,
) -> CheckReport:
    """What the paper gateway can do now. Missing data subscriptions are listed, not failures."""
    accounts = session.accounts()
    rep = CheckReport(
        accounts=accounts,
        account_ok=None if expected_account is None else expected_account in accounts,
        paper_only=bool(accounts) and all(is_paper_account(a) for a in accounts),
    )
    if not rep.paper_only:
        rep.problems.append(
            f"IBKR reports non-paper accounts ({', '.join(accounts) or 'none'}): "
            "this must be the paper login"
        )
    if rep.account_ok is False:
        rep.problems.append(f"account {expected_account} from settings isn't among {accounts}")

    def bars() -> None:
        try:
            rep.bars = session.bars(symbol, bars_end)
        except NotSubscribed:
            rep.waiting.append("IBKR historical bars")

    for step, fn in (
        ("account summary", lambda: _summary(session, rep)),
        ("positions", lambda: setattr(rep, "positions", session.positions())),
        ("open orders", lambda: setattr(rep, "open_orders", session.open_orders())),
        ("contract", lambda: setattr(rep, "contract", session.contract(symbol))),
        ("bars", bars),
        ("market data", lambda: _md(session, rep, symbol)),
    ):
        try:
            fn()
        except GatewayError as exc:
            rep.problems.append(f"{step}: {exc}")
    if rep.data_type != "real-time":
        rep.waiting.insert(0, "real-time quotes")
    return rep


def _summary(session: Session, rep: CheckReport) -> None:
    for _account, tag, value, currency in session.account_summary():
        rep.summary.setdefault(currency or "-", {})[tag] = value
    if not any("SettledCash" in tags for tags in rep.summary.values()):
        rep.notes.append(
            "IBKR reports no settled cash: every paper account runs on Reg T margin. The risk "
            "layer (M9) keeps its own settled-cash ledger, so the cash-account rules still hold."
        )


def _md(session: Session, rep: CheckReport, symbol: str) -> None:
    rep.data_type, rep.last_price = session.market_data(symbol)


# --- the order test ------------------------------------------------------------------------------


@dataclass
class OrderTestReport:
    order_id: int | None = None
    price: float | None = None
    acknowledged: str | None = None
    cancelled: str | None = None
    steps: list[str] = field(default_factory=list)
    ok: bool = False


# IBKR order statuses: still working, cancelled, or over for any reason (Inactive = rejected).
WORKING = {"Submitted", "PreSubmitted"}
CANCELLED = {"Cancelled", "ApiCancelled"}
FINISHED = CANCELLED | {"Filled", "Inactive"}


def run_order_test(
    session: Session,
    *,
    symbol: str = "SPY",
    expected_account: str | None = None,
    timeout: float = 20.0,
    bars_end: datetime | None = None,
) -> OrderTestReport:
    """Place one 1-share limit buy at half the last price (it can't fill), then cancel it."""
    rep = OrderTestReport()
    accounts = session.accounts()
    if not accounts or not all(is_paper_account(a) for a in accounts):
        raise GatewayError(
            f"refused: IBKR reports {', '.join(accounts) or 'no accounts'}, not only paper "
            "accounts (DU...). The order test runs on the paper login only."
        )
    if expected_account is not None and expected_account not in accounts:
        raise GatewayError(f"refused: account {expected_account} isn't among {accounts}")
    _kind, last = session.market_data(symbol)
    if not last:
        try:
            bars = session.bars(symbol, bars_end)
        except NotSubscribed:
            bars = []
        last = bars[-1]["close"] if bars else None
    if not last:
        raise GatewayError(
            f"needs a {symbol} price to place its far-away limit, and IBKR sent none: run it "
            "when delayed data is available (usually during or near market hours)"
        )
    rep.price = round(last / 2, 2)
    account = expected_account or (accounts[0] if len(accounts) == 1 else None)
    rep.order_id = session.place_limit_buy(symbol, 1, rep.price, account)
    rep.steps.append(
        f"placed order {rep.order_id}: BUY 1 {symbol} LMT {rep.price:.2f} (last {last:.2f})"
    )
    # An order that is no longer working has nothing to cancel. Cancelling it would "fail", and
    # the global-cancel backstop would then hit every other open order on the account.
    over = False
    try:
        rep.acknowledged = session.wait_status(rep.order_id, WORKING | FINISHED, timeout)
        rep.steps.append(f"IBKR status: {rep.acknowledged or 'no answer'}")
        rep.steps.extend(session.order_messages(rep.order_id))
        if rep.acknowledged == "Filled":
            over = True
            rep.steps.append(
                "it filled, which a half-price limit shouldn't: the account now holds 1 "
                f"{symbol} share. Nothing was cancelled; sell it yourself in TWS or IBKR Mobile"
            )
        elif rep.acknowledged in FINISHED:
            over = True
            rep.steps.append("IBKR rejected the order: nothing is working, nothing to cancel")
    finally:
        if not over:
            session.cancel(rep.order_id)
            rep.cancelled = session.wait_status(rep.order_id, CANCELLED, timeout)
            rep.steps.append(f"cancel: {rep.cancelled or 'no answer'}")
            if rep.cancelled not in CANCELLED:
                session.global_cancel()
                rep.steps.append("sent a global cancel as a backstop")
    rep.ok = rep.acknowledged in ("Submitted", "PreSubmitted") and rep.cancelled in (
        "Cancelled",
        "ApiCancelled",
    )
    return rep

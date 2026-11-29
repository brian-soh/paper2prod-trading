"""Build the NautilusTrader node's configuration for one paper session.

Two shapes, and the difference is the safety property of shadow mode:

- **shadow**: IBKR supplies market data only. Orders go to NautilusTrader's sandbox, a simulated
  exchange inside this process. **No IBKR execution client is configured**, so nothing in the
  node can send an order to IBKR (and the order gate on the connection drops everything anyway).
- **orders**: the IBKR execution client is configured for the one paper account named in
  ``settings.yaml``, behind the order gate.

There is no live shape. ``require_paper`` is called before anything is built.
"""

from __future__ import annotations

from typing import Any, Literal

from paper2prod import gateway as gw
from paper2prod.config import RiskConfig, Settings
from paper2prod.node.state import NodeDirs

Mode = Literal["shadow", "orders"]
IB = "IB"
TRADER_ID = "P2P-PAPER"


def node_config(
    settings: Settings,
    risk: RiskConfig,
    *,
    mode: Mode,
    data: str,
    account: str,
    venues: dict[str, str],
    contracts: dict[str, dict[str, Any]],
    dirs: NodeDirs,
):
    """A ``TradingNodeConfig``. ``venues`` maps each traded symbol to the venue its backtests
    used; ``contracts`` holds IBKR's contract details per symbol (from the pre-open checks)."""
    from ibapi.common import MarketDataTypeEnum
    from nautilus_trader.adapters.interactive_brokers.common import IBContract
    from nautilus_trader.adapters.interactive_brokers.config import (
        InteractiveBrokersDataClientConfig,
        InteractiveBrokersExecClientConfig,
        InteractiveBrokersInstrumentProviderConfig,
        SymbologyMethod,
    )
    from nautilus_trader.adapters.sandbox.config import SandboxExecutionClientConfig
    from nautilus_trader.config import (
        LiveExecEngineConfig,
        LiveRiskEngineConfig,
        LoggingConfig,
        RoutingConfig,
        StreamingConfig,
        TradingNodeConfig,
    )
    from nautilus_trader.model.identifiers import InstrumentId

    if mode not in ("shadow", "orders"):
        raise gw.GatewayError(f"unknown node mode {mode!r}")
    paper = settings.ibkr.paper
    gw.require_paper(paper.host, paper.port)
    gw.require_paper_account([account], paper.account_id)
    if mode == "orders" and data != "real-time":
        raise gw.GatewayError("paper orders need real-time data; delayed data is shadow only")

    provider = InteractiveBrokersInstrumentProviderConfig(
        symbology_method=SymbologyMethod.IB_SIMPLIFIED,
        load_contracts=frozenset(
            IBContract(
                secType="STK",
                symbol=symbol,
                exchange="SMART",
                primaryExchange=contracts.get(symbol, {}).get("primary_exchange") or "",
                currency="USD",
            )
            for symbol in sorted(venues)
        ),
        # The backtests' instrument IDs (e.g. SPY.XNAS), so strategy code is identical.
        symbol_to_mic_venue=dict(venues),
    )
    data_client = InteractiveBrokersDataClientConfig(
        ibg_host=paper.host,
        ibg_port=paper.port,
        ibg_client_id=paper.client_ids.node,
        use_regular_trading_hours=True,
        market_data_type=(
            MarketDataTypeEnum.REALTIME if data == "real-time" else MarketDataTypeEnum.DELAYED
        ),
        instrument_provider=provider,
        routing=RoutingConfig(default=True),
    )
    capital = risk.account.sizing_capital
    if mode == "orders":
        exec_clients: dict[str, Any] = {
            IB: InteractiveBrokersExecClientConfig(
                ibg_host=paper.host,
                ibg_port=paper.port,
                ibg_client_id=paper.client_ids.node,
                account_id=account,
                instrument_provider=provider,
                routing=RoutingConfig(default=True),
            )
        }
    else:
        exec_clients = {
            venue: SandboxExecutionClientConfig(
                venue=venue,
                starting_balances=[f"{capital} USD"],
                base_currency="USD",
                oms_type="NETTING",
                account_type="CASH",
            )
            for venue in sorted(set(venues.values()))
        }
    return TradingNodeConfig(
        trader_id=TRADER_ID,
        logging=LoggingConfig(
            log_level="INFO", log_level_file="INFO", log_directory=str(dirs.logs)
        ),
        data_clients={IB: data_client},
        exec_clients=exec_clients,
        exec_engine=LiveExecEngineConfig(
            reconciliation=mode == "orders",
            # Only this node's own instruments. The account is shared with the forex node,
            # whose orders and positions are not this node's to adopt at start-up.
            reconciliation_instrument_ids=[
                InstrumentId.from_str(f"{symbol}.{venue}")
                for symbol, venue in sorted(venues.items())
            ],
        ),
        # NautilusTrader's risk engine runs with its defaults here. The backtests' rate and
        # size caps (risk.nautilus_backstop) are left off on purpose: they apply to sells too,
        # so they could deny the flatten and strand a position, and the size cap does nothing
        # on a margin account, which every IBKR paper account is. The order gate is the node's
        # backstop: it bounds every buy by its approval and lets every covered sell through.
        risk_engine=LiveRiskEngineConfig(),
        # Every bar and quote the node received, so Gate 2 can re-run the backtest on them.
        streaming=StreamingConfig(catalog_path=str(dirs.bars)),
    )


def has_ibkr_execution(config) -> bool:
    """Whether this configuration could send an order to IBKR at all."""
    from nautilus_trader.adapters.interactive_brokers.config import (
        InteractiveBrokersExecClientConfig,
    )

    return any(
        isinstance(c, InteractiveBrokersExecClientConfig) for c in config.exec_clients.values()
    )

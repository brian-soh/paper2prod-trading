"""Build the NautilusTrader configuration for one forex paper session.

Two shapes, as for the stock node, and the difference is the safety property of shadow mode:

- **shadow**: IBKR supplies quotes only. Orders go to NautilusTrader's sandbox, a simulated
  exchange inside this process with a margin account in the base currency. **No IBKR execution
  client is configured**, so nothing in the node can send an order to IBKR (and the forex order
  gate on the connection drops everything anyway).
- **orders**: the IBKR execution client for the one paper account named in ``settings.yaml``,
  behind the forex order gate.

There is no live shape. The forex node uses its own client ID, and its start-up reconciliation
is limited to its own instruments: the stock node's orders and positions on the same account
are not its business.
"""

from __future__ import annotations

from typing import Any, Literal

from paper2prod import gateway as gw
from paper2prod.config import ForexRisk, Settings
from paper2prod.fx.data import fx_instrument_id
from paper2prod.fx.pairs import VENUE, Pair
from paper2prod.node.state import NodeDirs

Mode = Literal["shadow", "orders"]
IB = "IB"
TRADER_ID = "P2P-PAPERFX"


def fx_node_config(
    settings: Settings,
    risk: ForexRisk,
    *,
    mode: Mode,
    data: str,
    account: str,
    pairs: list[Pair],
    rate_pairs: list[Pair],
    dirs: NodeDirs,
):
    """A ``TradingNodeConfig``. ``pairs`` are traded; ``rate_pairs`` also include the pairs
    that convert them to the base currency (quotes only)."""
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

    if mode not in ("shadow", "orders"):
        raise gw.GatewayError(f"unknown node mode {mode!r}")
    paper = settings.ibkr.paper
    gw.require_paper(paper.host, paper.port)
    gw.require_paper_account([account], paper.account_id)
    if mode == "orders" and data != "real-time":
        raise gw.GatewayError("paper orders need real-time data; delayed data is shadow only")

    everything = list(dict.fromkeys([*pairs, *rate_pairs]))
    provider = InteractiveBrokersInstrumentProviderConfig(
        symbology_method=SymbologyMethod.IB_SIMPLIFIED,  # EUR/USD.IDEALPRO, as the backtests
        load_contracts=frozenset(
            IBContract(secType="CASH", symbol=p.base, currency=p.quote, exchange=VENUE)
            for p in everything
        ),
    )
    data_client = InteractiveBrokersDataClientConfig(
        ibg_host=paper.host,
        ibg_port=paper.port,
        ibg_client_id=paper.client_ids.fx_node,
        use_regular_trading_hours=False,  # forex trades around the clock
        market_data_type=(
            MarketDataTypeEnum.REALTIME if data == "real-time" else MarketDataTypeEnum.DELAYED
        ),
        instrument_provider=provider,
        routing=RoutingConfig(default=True),
    )
    base = settings.base_currency
    if mode == "orders":
        exec_clients: dict[str, Any] = {
            IB: InteractiveBrokersExecClientConfig(
                ibg_host=paper.host,
                ibg_port=paper.port,
                ibg_client_id=paper.client_ids.fx_node,
                account_id=account,
                instrument_provider=provider,
                routing=RoutingConfig(default=True),
            )
        }
    else:
        currencies = sorted({c for p in everything for c in p.currencies} - {base})
        exec_clients = {
            VENUE: SandboxExecutionClientConfig(
                venue=VENUE,
                # A balance in every currency a fill can touch (zero but for the base
                # currency): NautilusTrader drops a fill's balance update when a loss lands
                # in a currency the account has no balance in.
                starting_balances=[
                    f"{risk.sizing_capital} {base}",
                    *(f"0 {c}" for c in currencies),
                ],
                base_currency=None,
                oms_type="NETTING",
                account_type="MARGIN",
                bar_execution=False,
                trade_execution=False,
            )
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
            # Only this node's pairs: the account's stock orders and positions belong to the
            # stock node, and are left out of this node's view of the account.
            reconciliation_instrument_ids=[fx_instrument_id(p) for p in pairs],
            filter_unclaimed_external_orders=True,
        ),
        # NautilusTrader's own risk engine at its defaults, as for stocks: the forex order
        # gate is the backstop, bounding every entry by its approval and every exit by the
        # position.
        risk_engine=LiveRiskEngineConfig(),
        streaming=StreamingConfig(catalog_path=str(dirs.bars)),
    )

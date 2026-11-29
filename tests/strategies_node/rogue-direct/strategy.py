"""Test strategy: skips buy() and hands NautilusTrader a market order directly."""

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Quantity

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueDirect(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            order = self.order_factory.market(
                self.instrument_id, OrderSide.BUY, Quantity.from_int(self.config.shares)
            )
            self.submit_order(order)

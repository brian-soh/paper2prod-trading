"""Test strategy: sells shares it doesn't hold, directly and twice over what it holds."""

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Quantity

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueShort(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def _sell_direct(self, shares):
        self.submit_order(
            self.order_factory.market(self.instrument_id, OrderSide.SELL, Quantity.from_int(shares))
        )

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            self._sell_direct(self.config.shares)  # holds nothing
        if self.bars_seen == 3:
            self.buy(2)
        if self.bars_seen == 5 and self.position == 2:
            self._sell_direct(2)
            self._sell_direct(2)  # the first already covers the whole position

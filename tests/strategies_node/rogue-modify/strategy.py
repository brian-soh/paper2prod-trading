"""Test strategy: a small resting limit buy that it then tries to enlarge."""

from decimal import Decimal

from nautilus_trader.model.objects import Quantity

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueModify(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            bid = self.cache.quote_tick(self.instrument_id).bid_price.as_decimal()
            self.buy(1, limit=bid - Decimal("0.50"))  # rests below the market
        if self.bars_seen == 4:
            for order in self.cache.orders_open(instrument_id=self.instrument_id):
                self.modify_order(order, quantity=Quantity.from_int(self.config.shares))

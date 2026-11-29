"""Test strategy: a limit buy approved below the market, then re-priced far above it."""

from decimal import Decimal

from nautilus_trader.model.objects import Price

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 2


class RogueReprice(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        quote = self.cache.quote_tick(self.instrument_id)
        if self.bars_seen == 2:
            self.buy(self.config.shares, limit=quote.bid_price.as_decimal() - Decimal("0.50"))
        if self.bars_seen == 4:
            for order in self.cache.orders_open(instrument_id=self.instrument_id):
                high = quote.ask_price.as_decimal() * 2
                self.modify_order(order, price=Price(high, self.instrument.price_precision))

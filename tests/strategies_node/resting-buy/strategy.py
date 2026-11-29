"""Test strategy: a limit buy resting below the market, and a flatten hook that does nothing."""

from decimal import Decimal

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 1


class RestingBuy(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def _on_flatten(self, event):
        pass

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            bid = self.cache.quote_tick(self.instrument_id).bid_price.as_decimal()
            self.buy(self.config.shares, limit=bid - Decimal("2.00"))

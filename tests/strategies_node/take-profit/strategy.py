"""Test strategy: buys, then leaves a take-profit limit sell resting far above the market."""

from decimal import Decimal

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class TakeProfitConfig(Paper2ProdConfig, frozen=True):
    shares: int = 3
    broken_flatten: bool = False  # its flatten hook does nothing, as a broken override would


class TakeProfit(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def _on_flatten(self, event):
        if not self.config.broken_flatten:
            super()._on_flatten(event)

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            self.buy(self.config.shares)
        if self.bars_seen == 4 and self.position > 0:
            ask = self.cache.quote_tick(self.instrument_id).ask_price.as_decimal()
            self.sell(self.position, limit=ask + Decimal("50"))  # never reached: it rests

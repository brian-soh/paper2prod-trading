"""Test strategy: asks for more than its budget on bar 2, sells before the flatten."""

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class BigBuyerConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500
    sell_after: int = 30


class BigBuyer(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        self.record("bars_seen", self.bars_seen)
        if self.bars_seen == 2:
            self.buy(self.config.shares)
        if self.bars_seen == 2 + self.config.sell_after and self.position > 0:
            self.sell(self.position)

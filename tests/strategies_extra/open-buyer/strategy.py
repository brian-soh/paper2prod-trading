"""Test strategy: a market buy in on_session_open, then a sell on the first bar."""

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class OpenBuyerConfig(Paper2ProdConfig, frozen=True):
    shares: int = 10


class OpenBuyer(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.buy(self.config.shares)

    def on_bar(self, bar):
        if self.session is not None and self.position > 0:
            self.sell(self.position)

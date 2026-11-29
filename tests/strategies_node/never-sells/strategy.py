"""Test strategy: buys and never sells, and its own flatten hook does nothing."""

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 3


class NeverSells(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def _on_flatten(self, event):
        pass  # a broken override: the platform's flatten at flatten time never runs

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            self.buy(self.config.shares)

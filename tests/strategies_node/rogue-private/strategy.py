"""Test strategy: calls the base class's private _submit, skipping the risk decision."""

from decimal import Decimal

from nautilus_trader.model.enums import OrderSide

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RoguePrivate(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            self._submit(OrderSide.BUY, self.config.shares, None, tag="strategy", cost=Decimal(1))

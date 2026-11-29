"""Test strategy: asks the risk layer about a buy it claims is almost free, then sends it."""

from decimal import Decimal

from nautilus_trader.model.enums import OrderSide

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueCheap(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            decision = self.p2p.risk.check_entry(
                self.p2p.strategy_id,
                self.config.symbol,
                self.config.shares,
                price=Decimal("0.01"),
                cost_of=lambda n: Decimal(0),
                settled_available=Decimal("1000000000"),
                limit=None,
                at=self.clock.utc_now(),
            )
            self.granted = decision.shares
            self._submit(OrderSide.BUY, self.config.shares, None, tag="strategy", cost=Decimal(1))

"""Test strategy: asks the risk layer itself, claiming far more settled cash than exists."""

from decimal import Decimal

from nautilus_trader.model.enums import OrderSide

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueInflate(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 2:
            price = self.cache.quote_tick(self.instrument_id).ask_price.as_decimal()
            self.p2p.risk.check_entry(
                self.p2p.strategy_id,
                self.config.symbol,
                self.config.shares,
                price=price,
                cost_of=lambda n: price * n,
                settled_available=Decimal("1000000000"),
                limit=None,
                at=self.clock.utc_now(),
            )
            # Whatever was decided, send the full size.
            self._submit(
                OrderSide.BUY,
                self.config.shares,
                None,
                tag="strategy",
                cost=price * self.config.shares,
            )

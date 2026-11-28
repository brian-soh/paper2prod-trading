"""Test strategy: two marketable limit buys on the first bar, then hold to the flatten."""

from decimal import Decimal

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class DoubleBuyerConfig(Paper2ProdConfig, frozen=True):
    shares: int = 3


class DoubleBuyer(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        if self.bars_seen == 1:
            ask = self.cache.quote_tick(self.instrument_id).ask_price.as_decimal()
            for _ in range(2):  # the second goes out while the first is still working
                self.buy(self.config.shares, limit=ask + Decimal("0.05"))

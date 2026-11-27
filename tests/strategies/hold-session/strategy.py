"""Test strategy: buy after the open, sell N minutes later. Exercises the runner and guards."""

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class HoldSessionConfig(Paper2ProdConfig, frozen=True):
    shares: int = 10  # 0 means "as many as settled cash allows"
    buy_after_minutes: int = 1
    sell_after_minutes: int = 30  # 0 means "hold, and let the platform flatten"
    sells_per_session: int = 1  # >1 tries extra sells, to exercise the long-only guard
    limit_offset: str | None = None  # buy with a limit this far below the ask


class HoldSession(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.minutes = 0
        self.closes_sum = 0.0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.minutes += 1
        self.closes_sum += float(bar.close)
        # Signals for the chart: one in its own panel, one drawn over the price.
        self.record("minutes_open", self.minutes)
        self.record("avg_close", self.closes_sum / self.minutes, on_price=True)
        cfg = self.config
        if self.minutes == cfg.buy_after_minutes:
            shares = cfg.shares or self.affordable_shares()
            if not shares:
                return
            if cfg.limit_offset is None:
                self.buy(shares)
            else:
                from decimal import Decimal

                quote = self.cache.quote_tick(self.instrument_id)
                self.buy(shares, limit=quote.ask_price.as_decimal() - Decimal(cfg.limit_offset))
        if (
            cfg.sell_after_minutes
            and self.minutes == cfg.buy_after_minutes + cfg.sell_after_minutes
        ):
            if self.position > 0:
                self.sell(self.position)
            for _ in range(cfg.sells_per_session - 1):
                self.sell(1)  # more than is held: the long-only guard must block it

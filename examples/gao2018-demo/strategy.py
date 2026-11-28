"""DEMO: market intraday momentum, long only, as a worked example of Paper2Prod.

The idea (Gao, Han, Li and Zhou, 2018): the market's return from the previous close to the
end of the first half hour predicts the return over the last half hour. This demo buys at the
start of the last half hour when that first return is positive, and sells just before the
platform's flatten time. It stays flat otherwise (the paper's short side is left out: the
account is cash and long only). See spec.yaml for each choice and how it departs from the paper.

It runs on synthetic bars (``uv run p2p data synth --effect 0.5`` plants this very effect), so
its results say the code works, not that the market behaves this way. ``demo: true`` means it
can never be promoted.
"""

from datetime import timedelta

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class GaoDemoConfig(Paper2ProdConfig, frozen=True):
    signal_minutes: int = 30
    entry_minutes_before_close: int = 30
    threshold: float = 0.0
    # The paper's own version also sells short when the signal is negative. That runs only in
    # research-only replication mode, for the Replication test; the tradable demo stays long only.
    long_only: bool = True


class GaoDemo(Paper2ProdStrategy):
    def on_ready(self):
        self.last_close = None  # the most recent bar's close, carried across sessions

    def on_session_open(self, session):
        self.prev_close = self.last_close  # None on the first session: no signal that day
        self.signal = None
        self.entered = False
        self.exited = False

    def on_bar(self, bar):
        close = float(bar.close)
        self.last_close = close
        if self.session is None:
            return
        cfg = self.config
        now = self.clock.utc_now()

        # 1. The signal: return from the previous close to open + signal_minutes.
        signal_at = self.session_open + timedelta(minutes=cfg.signal_minutes)
        if self.signal is None and self.prev_close and now >= signal_at:
            self.signal = close / self.prev_close - 1
            self.record("first_half_hour_ret", self.signal)

        # 2. Entry: at close - entry_minutes_before_close, in the signal's direction.
        entry_at = self.session_close - timedelta(minutes=cfg.entry_minutes_before_close)
        if not self.entered and self.signal is not None and now >= entry_at and self.position == 0:
            self.entered = True
            if self.signal > cfg.threshold:
                shares = self.affordable_shares()
                if shares:
                    self.buy(shares)
            elif self.signal < -cfg.threshold and not cfg.long_only and self.replication_mode:
                shares = self.affordable_shares()  # short about as much as it would buy
                if shares:
                    self.sell(shares)

        # 3. Exit: the bar before flatten time, so the platform never has to flatten for us.
        if not self.exited and self.position != 0 and now >= self.flatten_at - timedelta(minutes=1):
            self.exited = True
            if self.position > 0:
                self.sell(self.position)
            else:
                self.buy(-self.position)

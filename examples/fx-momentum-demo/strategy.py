"""DEMO forex strategy: follow the pair's move over one hour, long or short.

This shows how a forex strategy is written on Paper2Prod. It is not a strategy from any paper
and not a recommendation. The synthetic forex generator can plant exactly this pattern
(``p2p data fx-synth --effect 3``), so the demo shows a strategy that passes validation on data
with the edge and fails on data without it. ``demo: true`` means it can never be promoted.
"""

from __future__ import annotations

from paper2prod.fx.strategy import Paper2ProdFxConfig, Paper2ProdFxStrategy


class FxMomentumDemoConfig(Paper2ProdFxConfig, frozen=True):
    units: int = 100_000
    anchor_minutes: int = 480
    lead_minutes: int = 60
    hold_minutes: int = 180
    threshold: float = 0.0


class FxMomentumDemo(Paper2ProdFxStrategy):
    def on_session_open(self, session) -> None:
        self.anchor_price = None
        self.traded = False

    def on_minute(self, bid, ask) -> None:
        cfg = self.config
        minute = int((bid.ts_event / 1e9 - self.session_open.timestamp()) // 60)
        mid = (float(bid.close) + float(ask.close)) / 2

        if minute == cfg.anchor_minutes:
            self.anchor_price = mid
        elif minute == cfg.anchor_minutes + cfg.lead_minutes and self.anchor_price:
            move = mid / self.anchor_price - 1
            self.record("lead_move", move)
            if not self.traded and self.position == 0:
                if move > cfg.threshold:
                    self.traded = self.buy(cfg.units)
                elif move < -cfg.threshold:
                    self.traded = self.sell(cfg.units)
        elif minute >= cfg.anchor_minutes + cfg.lead_minutes + cfg.hold_minutes:
            if self.position != 0:
                self.flatten()

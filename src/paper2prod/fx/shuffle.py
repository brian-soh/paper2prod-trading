"""Shuffled forex quote histories for the permutation tests.

The same idea as ``paper2prod.validation.shuffle``, on quotes instead of bars. A shuffle keeps
everything about the pair's prices except their order in time:

- Within each forex day, the minutes are reordered. A minute's shape moves with it: where its
  quotes sit relative to its first one, and each quote's spread. The small steps between one
  minute's last quote and the next minute's first are reordered separately.
- The gaps between one forex day's last quote and the next day's first are reordered across
  days. The first day keeps its first price, so the shuffled path starts where the real one did.
- Timestamps stay where they were, so the forex day, the window and flatten time are unchanged.

Only the strategy's own pair is shuffled. The pairs used to convert results into the account's
base currency are left as they were: they aren't what is being tested.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from paper2prod.fx.backtest import FxMarketData

MINUTE_NS = 60 * 1_000_000_000


@dataclass
class FxPrepared:
    data: FxMarketData  # the other pairs' quotes are kept; the strategy pair's are dropped
    ts: np.ndarray
    mid: np.ndarray  # log mid of every quote
    spread: np.ndarray  # ask - bid, in price steps
    bid_size: float
    ask_size: float
    days: list[list[tuple[int, int]]]  # per forex day, each minute's [start, end) quote index
    tick: float
    precision: int


def prepare_fx(data: FxMarketData, session_opens_ns: np.ndarray) -> FxPrepared:
    quotes = data.quotes[data.pair.symbol]
    instrument = data.instruments[data.pair.symbol]
    n = len(quotes)
    ts = np.fromiter((q.ts_event for q in quotes), dtype=np.int64, count=n)
    bid = np.array([float(q.bid_price) for q in quotes])
    ask = np.array([float(q.ask_price) for q in quotes])
    tick = float(instrument.price_increment)
    day = np.searchsorted(session_opens_ns, ts, side="right") - 1
    minute = ts // MINUTE_NS
    days: list[list[tuple[int, int]]] = []
    start = 0
    for i in range(1, n + 1):
        if i == n or minute[i] != minute[start] or day[i] != day[start]:
            if not days or day[start] != day[days[-1][0][0]]:
                days.append([])
            days[-1].append((start, i))
            start = i
    kept = {s: q for s, q in data.quotes.items() if s != data.pair.symbol}
    return FxPrepared(
        data=FxMarketData(data.pair, data.venue, data.instruments, kept),
        ts=ts,
        mid=np.log((bid + ask) / 2),
        spread=np.maximum(0, np.round((ask - bid) / tick)),
        bid_size=float(quotes[0].bid_size),
        ask_size=float(quotes[0].ask_size),
        days=days,
        tick=tick,
        precision=instrument.price_precision,
    )


def permute_fx(p: FxPrepared, seed: int) -> FxMarketData:
    """One shuffled history of the strategy's pair, with the same timestamps."""
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    rng = np.random.Generator(np.random.PCG64(seed))
    n = len(p.ts)
    out_mid = np.empty(n)
    out_spread = np.empty(n)

    # The gap into each day (from the previous day's last quote), reordered across days.
    firsts = [d[0][0] for d in p.days]
    overnight = np.array([0.0] + [p.mid[s] - p.mid[s - 1] for s in firsts[1:]])
    overnight[1:] = rng.permutation(overnight[1:])

    prev = p.mid[0]
    for k, minutes in enumerate(p.days):
        # Each minute's shape (its quotes relative to its first) and the steps between minutes.
        shapes = [(p.mid[s:e] - p.mid[s], p.spread[s:e]) for s, e in minutes]
        steps = np.array(
            [p.mid[s] - p.mid[minutes[i - 1][1] - 1] for i, (s, _e) in enumerate(minutes) if i]
        )
        order = rng.permutation(len(minutes))
        steps = rng.permutation(steps) if len(steps) else steps
        level = p.mid[0] if k == 0 else prev + overnight[k]
        for i, (s, e) in enumerate(minutes):
            if i:
                level = prev + steps[i - 1]
            shape, spread = shapes[order[i]]
            m = e - s
            if len(shape) != m:  # a minute with fewer quotes: stretch the shape over the slot
                idx = np.minimum(len(shape) - 1, (np.arange(m) * len(shape)) // m)
                shape, spread = shape[idx], spread[idx]
            out_mid[s:e] = level + shape
            out_spread[s:e] = spread
            prev = out_mid[e - 1]

    half = out_spread * p.tick / 2
    mid = np.exp(out_mid)
    bid = np.maximum(p.tick, np.round((mid - half) / p.tick) * p.tick)
    ask = bid + out_spread * p.tick
    iid = p.data.instruments[p.data.pair.symbol].id
    bsz, asz = Quantity(p.bid_size, 0), Quantity(p.ask_size, 0)
    prec = p.precision
    quotes = [
        QuoteTick(
            iid, Price(bid[i], prec), Price(ask[i], prec), bsz, asz, int(p.ts[i]), int(p.ts[i])
        )
        for i in range(n)
    ]
    return FxMarketData(
        p.data.pair, p.data.venue, p.data.instruments, {**p.data.quotes, p.data.pair.symbol: quotes}
    )

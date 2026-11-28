"""Shuffled price histories for the permutation tests.

A shuffle keeps everything about the prices except their order in time, which is what any
real edge would depend on:

- Within each session, the 1-minute bars are reordered. A bar's shape moves with it: its high,
  low and close relative to its open, its volume, and its quote (bid offset from the close,
  spread and sizes). The small gaps between one bar's close and the next bar's open are
  reordered separately.
- The overnight gaps (one session's close to the next one's first open) are reordered across
  sessions. The first session keeps its first open, so the shuffled path starts at the same
  price.
- A quote stamped exactly at a session's open (real 1-minute quote data has one) stays at the
  open, at the same offset from that session's shuffled first price.
- Timestamps stay where they were: the session still opens at the open and closes at the close,
  so session times, early closes and flatten times are unchanged.

So each session's total move, volatility and the spread paid are preserved in distribution,
while any link between time of day (or the previous session) and returns is broken. A strategy
whose edge is real should beat most shuffles; one fitted to noise shouldn't.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from paper2prod.backtest.runner import MarketData


@dataclass
class Prepared:
    """A loaded history broken into the pieces a shuffle reorders."""

    data: MarketData  # instrument and venue only: the bar and quote objects are dropped
    bar_type: object
    ts: np.ndarray
    sessions: list[tuple[int, int]]  # [start, end) bar index per session, in order
    first_open: float
    gap: np.ndarray  # log(open / previous close), per bar (overnight for each session's first)
    rel: np.ndarray  # columns: log(high/open), log(low/open), log(close/open)
    volume: np.ndarray
    quote: np.ndarray | None  # columns: bid - close (ticks), ask - bid (ticks), bid size, ask size
    # A quote stamped exactly at a session's open (real bbo-1m data has one), per session:
    # its ts, bid - first open (ticks), ask - bid (ticks), bid size, ask size. NaN ts if none.
    open_quote: np.ndarray | None
    tick: float
    precision: int
    volume_precision: int


def prepare(data: MarketData, session_opens_ns: np.ndarray) -> Prepared:
    """Split the bars into per-session pieces. ``session_opens_ns``: each session's open."""
    bars = data.bars
    ts = np.fromiter((b.ts_event for b in bars), dtype=np.int64, count=len(bars))
    o = np.array([float(b.open) for b in bars])
    h = np.array([float(b.high) for b in bars])
    lo = np.array([float(b.low) for b in bars])
    c = np.array([float(b.close) for b in bars])
    vol = np.array([float(b.volume) for b in bars])
    tick = float(data.instrument.price_increment)

    # Bars are stamped at their close, so a session's bars are those after its open.
    sid = np.searchsorted(session_opens_ns, ts, side="left") - 1
    sessions, start = [], 0
    for i in range(1, len(ts) + 1):
        if i == len(ts) or sid[i] != sid[start]:
            sessions.append((start, i))
            start = i

    prev_close = np.concatenate(([o[0]], c[:-1]))
    gap = np.log(o / prev_close)
    rel = np.column_stack((np.log(h / o), np.log(lo / o), np.log(c / o)))

    quote = open_quote = None
    if data.quotes:
        q_ts = np.fromiter(
            (q.ts_event for q in data.quotes), dtype=np.int64, count=len(data.quotes)
        )
        bid = np.array([float(q.bid_price) for q in data.quotes])
        ask = np.array([float(q.ask_price) for q in data.quotes])
        bsz = np.array([float(q.bid_size) for q in data.quotes])
        asz = np.array([float(q.ask_size) for q in data.quotes])
        j = np.searchsorted(q_ts, ts, side="right") - 1  # the quote in force at each bar's close
        has = j >= 0
        j = np.clip(j, 0, len(q_ts) - 1)
        quote = np.column_stack(
            (
                np.where(has, np.round((bid[j] - c) / tick), 0),
                np.where(has, np.maximum(1, np.round((ask[j] - bid[j]) / tick)), 1),
                np.where(has, bsz[j], 100),
                np.where(has, asz[j], 100),
            )
        )
        open_quote = np.full((len(sessions), 5), np.nan)
        for k, (s, _e) in enumerate(sessions):
            open_ts = session_opens_ns[sid[s]]
            i = int(np.searchsorted(q_ts, open_ts, side="left"))
            if i < len(q_ts) and q_ts[i] == open_ts:
                open_quote[k] = (
                    open_ts,
                    np.round((bid[i] - o[s]) / tick),
                    max(1, np.round((ask[i] - bid[i]) / tick)),
                    bsz[i],
                    asz[i],
                )
    return Prepared(
        data=MarketData(data.instrument, data.venue, [], []),
        bar_type=bars[0].bar_type,
        ts=ts,
        sessions=sessions,
        first_open=float(o[0]),
        gap=gap,
        rel=rel,
        volume=vol,
        quote=quote,
        open_quote=open_quote,
        tick=tick,
        precision=data.instrument.price_precision,
        volume_precision=bars[0].volume.precision,
    )


def permute(p: Prepared, seed: int) -> MarketData:
    """One shuffled history, as a new ``MarketData`` with the same timestamps."""
    from nautilus_trader.model.data import Bar, QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    rng = np.random.Generator(np.random.PCG64(seed))
    n = len(p.ts)
    starts = np.array([s for s, _ in p.sessions])
    overnight = p.gap[starts].copy()
    overnight[1:] = rng.permutation(overnight[1:])

    log_o = np.empty(n)
    rel = np.empty_like(p.rel)
    vol = np.empty(n)
    quote = np.empty_like(p.quote) if p.quote is not None else None
    prev_c = np.log(p.first_open)
    for k, (s, e) in enumerate(p.sessions):
        order = s + rng.permutation(e - s)
        rel[s:e] = p.rel[order]
        vol[s:e] = p.volume[order]
        if quote is not None:
            quote[s:e] = p.quote[order]
        intra = p.gap[s + 1 : e][rng.permutation(e - s - 1)] if e - s > 1 else np.empty(0)
        o0 = np.log(p.first_open) if k == 0 else prev_c + overnight[k]
        rc = rel[s:e, 2]
        log_o[s:e] = (
            o0
            + np.concatenate(([0.0], np.cumsum(intra)))
            + np.concatenate(([0.0], np.cumsum(rc)[:-1]))
        )
        prev_c = log_o[e - 1] + rc[-1]

    def to_tick(x: np.ndarray) -> np.ndarray:
        return np.maximum(p.tick, np.round(x / p.tick) * p.tick)

    o = to_tick(np.exp(log_o))
    c = to_tick(np.exp(log_o + rel[:, 2]))
    h = np.maximum(to_tick(np.exp(log_o + rel[:, 0])), np.maximum(o, c))
    lo = np.minimum(to_tick(np.exp(log_o + rel[:, 1])), np.minimum(o, c))

    data = p.data
    bt = p.bar_type
    prec, vprec = p.precision, p.volume_precision
    bars = [
        Bar(
            bt,
            Price(o[i], prec),
            Price(h[i], prec),
            Price(lo[i], prec),
            Price(c[i], prec),
            Quantity(vol[i], vprec),
            int(p.ts[i]),
            int(p.ts[i]),
        )
        for i in range(n)
    ]
    quotes = []
    if quote is not None:
        iid = data.instrument.id
        bid = np.maximum(p.tick, c + quote[:, 0] * p.tick)
        ask = bid + quote[:, 1] * p.tick
        quotes = [
            QuoteTick(
                iid,
                Price(bid[i], prec),
                Price(ask[i], prec),
                Quantity(quote[i, 2], 0),
                Quantity(quote[i, 3], 0),
                int(p.ts[i]),
                int(p.ts[i]),
            )
            for i in range(n)
        ]
        if p.open_quote is not None:
            # Keep each session's opening quote where it was, at the same offset from the
            # (shuffled) first open, so an order at the open is priced as in the real run.
            for (s, _e), (ts, off, spread, bsz, asz) in zip(p.sessions, p.open_quote, strict=True):
                if np.isnan(ts):
                    continue
                open_bid = max(p.tick, o[s] + off * p.tick)
                quotes.append(
                    QuoteTick(
                        iid,
                        Price(open_bid, prec),
                        Price(open_bid + spread * p.tick, prec),
                        Quantity(bsz, 0),
                        Quantity(asz, 0),
                        int(ts),
                        int(ts),
                    )
                )
            quotes.sort(key=lambda q: q.ts_event)
    return MarketData(data.instrument, data.venue, bars, quotes)

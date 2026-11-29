"""Converting between currencies at the platform's own latest mid quotes.

A EUR/USD result is in US dollars; an account whose base currency is something else needs a
second pair to measure it. ``Rates`` answers "what is one unit of A worth in B" from the newest
quote of each pair it was given, going through other pairs when no single pair links the two.
It reads quotes through a lookup, so a backtest and the live node use the same code on the
same cache. It never guesses: with no route, or no quote yet, it raises ``NoRate``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from decimal import Decimal

from paper2prod.fx.pairs import Pair

ONE = Decimal(1)
Lookup = Callable[[Pair], "tuple[Decimal, Decimal] | None"]  # pair -> (bid, ask)


class NoRate(Exception):
    """There is no way to convert between two currencies with the pairs and quotes at hand."""


def route(frm: str, to: str, pairs: Iterable[Pair]) -> list[tuple[Pair, bool]] | None:
    """The shortest chain of pairs from one currency to another: each step is a pair and
    whether it is used upside down. None when the pairs don't connect the two."""
    if frm == to:
        return []
    pairs = list(pairs)
    seen, queue = {frm}, deque([(frm, [])])
    while queue:
        ccy, path = queue.popleft()
        for p in pairs:
            if p.base == ccy:
                nxt, step = p.quote, (p, False)
            elif p.quote == ccy:
                nxt, step = p.base, (p, True)
            else:
                continue
            if nxt in seen:
                continue
            if nxt == to:
                return [*path, step]
            seen.add(nxt)
            queue.append((nxt, [*path, step]))
    return None


def conversion_pairs(needs: Iterable[tuple[str, str]], available: Iterable[Pair]) -> list[Pair]:
    """The pairs needed to make every (from, to) conversion, from those available."""
    available = list(available)
    chosen: list[Pair] = []
    for frm, to in needs:
        steps = route(frm, to, available)
        if steps is None:
            names = ", ".join(p.symbol for p in available) or "none"
            raise NoRate(
                f"nothing converts {frm} to {to}: add a pair that links them to forex.pairs "
                f"and load its data (pairs at hand: {names})"
            )
        chosen.extend(p for p, _ in steps if p not in chosen)
    return chosen


class Rates:
    def __init__(self, pairs: Iterable[Pair], lookup: Lookup) -> None:
        self.pairs = list(pairs)
        self._lookup = lookup

    def mid(self, pair: Pair) -> Decimal:
        quote = self._lookup(pair)
        if quote is None or quote[0] <= 0 or quote[1] < quote[0]:
            raise NoRate(f"no {pair} quote yet")
        return (quote[0] + quote[1]) / 2

    def rate(self, frm: str, to: str) -> Decimal:
        """What one unit of ``frm`` is worth in ``to``, at the newest mids."""
        steps = route(frm, to, self.pairs)
        if steps is None:
            raise NoRate(f"nothing converts {frm} to {to}")
        out = ONE
        for pair, upside_down in steps:
            mid = self.mid(pair)
            out = out / mid if upside_down else out * mid
        return out

    def convert(self, amount: Decimal, frm: str, to: str) -> Decimal:
        return amount if frm == to else amount * self.rate(frm, to)

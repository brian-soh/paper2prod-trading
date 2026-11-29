"""Spot forex: a second asset class beside stocks. Paper account only.

Nothing in this package changes a stock rule. Stocks keep their cash-account rules
(``paper2prod.strategy``, ``paper2prod.risk``, ``paper2prod.settlement``); forex has its own
strategy base class, risk layer, book and calendar here. See ``guide/forex.md``.
"""

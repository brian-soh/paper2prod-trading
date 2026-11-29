"""The monitor web app: PnL, positions, orders and the kill switch, on desktop and phone.

It is its own process. It reads the files the node, the kill script and the alerter leave
behind, and it acts only by dropping commands in the node's inbox or starting the kill script.
Everything it can do reduces risk, apart from the two logged actions that lift a block (resume
an auto-paused strategy; clear a reconciliation mismatch). See ``guide/monitor.md``.
"""

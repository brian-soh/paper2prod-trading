# The trading node (IBKR paper)

`uv run p2p node run` runs one exchange session of your promoted strategies on the IBKR
**paper** account, then reconciles against IBKR and exits. It cannot trade a live account:
there is no live setting, port 4001 is refused, and `P2P_ENV` set to anything but `paper`
stops it before it connects.

It starts in **shadow mode**, which sends nothing to IBKR.

## Before the first run

Set these in your own `config/settings.yaml`. The node refuses to start while any is unset;
Paper2Prod never picks them for you.

| Setting | What it is |
|---|---|
| `ibkr.paper.account_id` | Your paper account ID (`DU…`). The node trades only this account, and only if IBKR reports it back. |
| `node.shadow_sessions_required` | Clean shadow sessions a strategy needs, at its promoted code and on real-time data, before it may send paper orders. |
| `node.max_clock_drift_seconds` | Largest gap allowed between this machine's clock and IBKR's (quoted string, e.g. `"2"`). |
| `node.flatten_grace_seconds` | Seconds after flatten time before the node itself sells whatever a strategy still holds. Must be shorter than `flatten_minutes_before_close`. |
| `node.paper.orders` | `false` (the default) is shadow mode. `true` lets strategies that finished their shadow sessions send paper orders. |

`config/risk.yaml` and `config/costs.yaml` must be complete too (see [risk.md](risk.md)), and
the gateway must be up (see [gateway.md](gateway.md)).

## What runs

Only a strategy that is **promoted, unchanged and not a demo**. At every start the node checks,
with no flag to override any of it:

- the promotions log verifies and lists the strategy as promoted to paper trading (a revoked
  strategy isn't listed);
- the strategy's folder hashes to the promotion's code hash, and `src/`, `pyproject.toml` and
  `uv.lock` are committed and unchanged since the pinned commit;
- it isn't `demo: true`, and wasn't validated on synthetic data;
- `risk.yaml` holds its cash share;
- no other runnable strategy trades the same symbol (one strategy per symbol for now).

Parameters come from the promotion record, not from a later edit. Any change to the platform
code makes a promotion stale: validate and promote again (see [promotion.md](promotion.md)).

## Shadow mode and paper orders

| | Shadow | Paper orders |
|---|---|---|
| Market data | IBKR, real-time or delayed | IBKR, real-time only |
| Orders go to | a simulated exchange inside the node | the IBKR paper account |
| IBKR execution client | not configured at all | configured for your `DU…` account |
| Ledger and drawdown | their own files | the paper ledger |
| Counts toward Gate 2 | never | yes |

Shadow fills are simulated with no commission, and are stamped `simulated` in the log. A shadow
session on delayed data is stamped `delayed` and doesn't count toward
`shadow_sessions_required`. Asking for paper orders on delayed data fails the pre-open checks:
it is never quietly turned into a shadow session.

A session is one mode for every strategy. If `node.paper.orders` is true but one strategy
hasn't finished its shadow sessions, the whole session runs in shadow and says why.

## The order gate

The risk layer decides; the gate enforces, at the last step before an order leaves:

- a **buy** passes only if the risk layer approved that very order, for at least that many
  shares, as that kind of order (market, or limit at no more than the approved price). A
  blocked buy has no approval; a shrunk buy is approved at the shrunk size; a later change to
  a larger size or a higher limit is dropped;
- a **sell** passes only if it, plus the sells already working, fits the position held: no
  short sales, whatever the paper account's margin would allow;
- only single stock orders, market or limit, for the configured account: no order lists,
  brackets, emulated orders or execution algorithms.

It sits in front of NautilusTrader's execution engine, and again around the one call every
IBKR order goes through. In shadow mode the second one drops everything. A dropped order is
logged as `gate_denied` with a critical alert, and the session is no longer "clean".

In the node the risk layer doesn't take a strategy's word for the numbers: a buy is judged at
no less than the last price the platform saw (or at its limit), at no less than price times
shares, and against the shared ledger's settled cash.

Two limits of this, so you know where the boundary is:

- The gate protects against code that skips the risk layer (a direct `submit_order`, a
  modified order, an order list). A strategy runs in the same process and can reach the risk
  layer and the gate as Python objects; code that deliberately rewrites them isn't stopped.
  You write your strategies, so the gate is built to catch mistakes, not sabotage.
- NautilusTrader's own order-rate and order-size caps, which backtests with `--with-risk`
  use, are **off** in the node. They apply to sells too, so they could deny a flatten, and the
  size cap does nothing on a margin account, which every IBKR paper account is.

## A session

1. **Pre-open checks** (`p2p node check` runs them on their own; they read only):
   gateway logged in to your paper account, today is a session, market data type, positions
   match our records and none is in a traded symbol, settled cash loads, clock in sync, no
   uncleared reconciliation mismatch. One failure and nothing starts. The kill-script self-test
   is listed but not built until M11.
2. **Trading.** The heartbeat (`data/node/paper/heartbeat.json`) is written every second by the
   node's own event loop, so a hung node stops beating.
3. **Flatten.** Strategies flatten at flatten time. `flatten_grace_seconds` later, anything
   still held is cancelled and sold by the node, and the session is marked not clean.
4. **Close and reconcile.** Positions always; in paper-orders mode also every fill and the
   day's cash change against IBKR's executions. IBKR's absolute paper cash is shown but not
   compared: a paper account's balance is whatever IBKR seeded it with, on margin, so it can't
   equal a ledger seeded from your sizing capital. A mismatch, or a reconciliation that
   couldn't run, **blocks the next session** until you clear it:
   `uv run p2p node reconcile --clear --note "what you found"`.

If the node is restarted during a session, or run a second time on a day whose session
already ran, it comes back with **new entries halted for the rest of the day**. Exits and the
flatten still run, and a second run can't turn a session that wasn't clean into a clean one.

From `flatten_grace_seconds` after flatten time until the close, the node checks every second
and keeps cancelling and selling until each strategy is flat with nothing working.

## Commands

All of them reduce risk, except lifting a block you (or the drawdown band) set earlier.

| Command | Effect |
|---|---|
| `p2p node halt` | No new entries for the rest of the session. |
| `p2p node pause <id>` | No new entries for one strategy, until you unpause it. |
| `p2p node cancel-all` | Cancel every working order (running node only). |
| `p2p node flatten-all` | Halt, cancel, and sell every position at market (running node only). |
| `p2p node resume <id> --confirm <id> --note "…"` | Lift an **auto-pause**. The band is then measured from today. |
| `p2p node unpause <id> --confirm <id> --note "…"` | Lift a manual pause. Only between sessions. |
| `p2p node status`, `p2p node events`, `p2p node reconcile` | Read-only. |

There is no command to change a limit, a size, the mode or the account: those are config.
A command acts on the session it was typed in; one left queued from another day is refused.

**Auto-pause.** Each strategy's result is tracked across sessions against the drawdown band from
its validation (the promotion's `auto_pause_drawdown`). Past the band, its new entries stop and
the pause stays until you resume it.

## The event log

`data/node/paper/events/<session>.jsonl`: one JSON object per line, each naming the hash of the
line before it. `p2p node events` verifies the chain before printing.

```json
{"seq": 12, "ts": "…", "session": "2026-11-30", "env": "paper", "mode": "shadow",
 "data": "real-time", "kind": "risk", "strategy": "my-strategy",
 "payload": {"action": "shrink", "requested": 10, "allowed": 4, "rule": "settled cash",
             "settled_available": "2400.00", "cost": "2396.40"}, "prev": "sha256:…"}
```

Kinds: `node`, `refused`, `check`, `gateway`, `data`, `signal`, `risk`, `order`, `gate_denied`,
`fill`, `position`, `flatten`, `command`, `ack`, `autopause`, `reconcile`, `alert`. Every entry
decision is a `risk` event, allows included, with the settled cash it was judged against.

If the log can't be written, new entries stop: the node never trades unlogged.

# Forex

Paper2Prod can backtest and paper-trade **spot forex**, long and short, beside stocks. Forex is
**paper only**: a live forex account needs a margin account with your broker's leveraged forex
permission, and that is not built.

Forex has its own rules, its own settings and its own code (`src/paper2prod/fx/`). The stock
rules (settled cash, long only, cash account) are untouched, and no forex setting can loosen
one.

## What is different from stocks

| | Stocks | Forex |
|---|---|---|
| Account rules | Cash account: settled cash, long only | Margin: long and short |
| Quantity | Whole shares | Whole units of the pair's first currency |
| Session | The exchange's day | A forex day, from your settings |
| Data | Trades and quotes | Quotes only: there is no trade feed and no volume |
| Result currency | US dollars | Your account's `base_currency` |
| Costs | Per share | A fraction of trade value, with a minimum, plus an odd-lot penalty |

## Settings to fill in

All of these ship blank. Forex commands name any that are still unset.

### `config/settings.yaml`, under `forex:`

| Setting | What it is |
|---|---|
| `pairs` | The pairs the platform may use, e.g. `[EUR/USD, USD/CAD]` |
| `timezone` | The clock the times below are on. New York by convention; it follows daylight saving |
| `week_open`, `week_close` | When the trading week opens and closes, e.g. `"Sun 17:15"`, `"Fri 17:00"` |
| `daily_break_start`, `daily_break_end` | The daily break, `HH:MM` |
| `roll_time` | When one forex day rolls into the next, `HH:MM` |
| `holidays` | Dates whose forex day does not trade |
| `flatten_lead_minutes` | Minutes before the day's close by which every position must be flat |
| `starting_cash` | What a forex backtest starts with, **in `base_currency`** |
| `margin_rate` | The share of a position's value your broker holds as margin, e.g. `"0.05"` |

Take the hours from your broker. `uv run p2p gateway fx-check --pair EUR/USD` prints the hours
IBKR publishes for the pair.

A forex day is named by the date it **closes** on. With the week opening Sunday 17:15 and a
daily break at 17:00, Monday's forex day runs from Sunday 17:15 to Monday 17:00 New York time.

### `config/costs.yaml`, under `forex:`

| Setting | What it is |
|---|---|
| `currency` | The currency the next two amounts are written in |
| `commission_rate` | Commission as a fraction of trade value |
| `min_per_order` | The per-order minimum, in `currency` |
| `odd_lot_below` | Trade value, in `currency`, under which an order is an odd lot |
| `odd_lot_penalty_bps` | How much worse an odd lot fills, in basis points of its value |

## Why the base currency matters

A EUR/USD trade makes or loses US dollars. If your account's base currency is something else,
the platform measures every forex result, loss limit and exposure in **your base currency**, at
its own latest mid quotes. To do that it needs a pair linking the two: with a Canadian-dollar
account, trading EUR/USD needs USD/CAD in `forex.pairs` and in the data. A backtest refuses to
start without it.

### Leftover balances

Spot forex exchanges two currencies, so a closed EUR/USD round trip leaves its profit or loss as
a **US-dollar balance**. The platform calls a book **flat** when every pair's position is zero,
and calls what is left in other currencies the **residue**. The residue is reported on every
run and counted in the result at the latest rates. The platform never converts it for you.

## The forex rules a strategy runs under

A forex strategy extends `Paper2ProdFxStrategy` and sets `asset_class: fx` in its
`strategy.yaml`. See `examples/fx-momentum-demo/`.

- **Entries and exits.** An order that makes the position bigger, long or short, is an entry.
  One that makes it smaller is an exit. An exit can never be larger than the position, so one
  order can never turn a long into a short: close first, then enter the other way.
- **The window.** `strategy.yaml` declares when the strategy may trade each forex day:
  `window: {start: "02:00", end: "06:00"}`, on the market's clock. Entries are allowed from the
  start; the platform flattens at the end.
- **Flat well before the close.** Positions are never carried through the roll. The platform
  flattens at the window's end or `flatten_lead_minutes` before the day's close, whichever is
  first.
- **Margin.** An entry is blocked when the position would need more margin than the account's
  equity.

### Why the flatten lead should be generous

In the last minutes before the daily close, liquidity thins and spreads widen sharply; right
after it, positions are rolled and financing is charged. A market order sent a minute or two
before the close can fill far from the price a backtest assumed, or not at all before the
break. Set `flatten_lead_minutes` so the closing order is sent while the market is still
normal: think tens of minutes, not one or two.

## The forex risk layer

`config/risk.yaml` has a `forex:` section, separate from the stock limits and changing none of
them. **Every amount in it is in your account's base currency**, whatever pair is traded. All of
it ships blank; a forex promotion, forex paper trading and `--with-risk` backtests refuse until
each value is set. `uv run p2p risk show --forex` prints it.

| Setting | What it limits |
|---|---|
| `sizing_capital` | The fixed capital the forex limits are sized from |
| `max_daily_loss` | Halts new forex entries for the rest of the forex day once this much is lost |
| `max_leverage` | Every forex position's value together, as a multiple of `sizing_capital` |
| `max_pair_notional` | One pair's position value, across strategies |
| `max_currency_exposure` | The account's net balance in any one foreign currency, long or short |
| `max_orders_per_minute` | Entries are blocked once this many orders went out in a minute |
| `price_band_pct` | A limit price further than this from the mid is blocked |
| `max_quote_age_seconds` | An entry is blocked when the pair's quote, or the quote of a pair that converts it, is older |
| `strategies.<id>.max_notional` | The largest position value that strategy may hold |

The layer can only **block** an entry or **shrink** it. It never blocks an exit, so a limit can
never strand a position.

Two things to know:

- **Leftover balances count.** Currency exposure is read from the balances, so US dollars left
  from earlier EUR/USD trades are US-dollar exposure.
- **Exposure is net, and an exit can raise it.** Two positions can offset each other in one
  currency. Closing one of them removes the offset, and the layer still lets that exit through.
  New entries are then held back until the exposure is back inside the limit.

When a currency can't be converted to your base currency (no quote yet for the pair that links
them), nothing can be measured, so entries are blocked until it can.

## The forex node

Forex paper trading runs in its **own node**, a separate process from the stock node: its own
IBKR client ID (`ibkr.paper.client_ids.fx_node`), its own folder (`data/node/paper-fx/`), its
own event log, heartbeat, state and command inbox. A fault in one node can't stall the other.

Every `p2p node` command reaches the forex node with `--asset fx` before the command:

```sh
uv run p2p node --asset fx check     # read-only: which strategies may run, and the checks
uv run p2p node --asset fx run       # one forex day's session, then reconcile and exit
uv run p2p node --asset fx status
uv run p2p node --asset fx halt --note "..."
```

It runs **promoted forex strategies only**, at their pinned code, never a demo. The stock node
never loads a forex strategy and the forex node never loads a stock one.

### Shadow first, and its own orders switch

A session is a **shadow** session (orders go to a simulated exchange inside the process and
nothing is sent to IBKR) unless `forex.paper_orders` is `true` *and* every strategy has finished
`node.shadow_sessions_required` clean shadow sessions at its promoted code. `forex.paper_orders`
is separate from `node.paper.orders`: turning stock paper orders on never turns forex ones on.

### The gateway's daily restart

IB Gateway restarts once a day (`ibkr.paper.restart_time`). That moment falls inside every forex
day, and the node does not trade through it. So:

- a strategy whose window contains the restart is refused;
- a session that would still be running at the restart does not start: start the forex node
  after it.

If a position is still open when a restart is a minute away, the node stops and raises a
critical alert rather than run through it.

### Before a session starts

`p2p node --asset fx check` runs these, read-only. One blocking failure and nothing starts.

- The gateway is up, on the paper account, and the clock agrees with IBKR's.
- The forex day has a window left, and no gateway restart falls inside the session.
- Quotes arrive for each traded pair and each pair that converts it (real-time for paper
  orders; delayed is shadow only).
- **The forex book is flat.**
- **IBKR has no forex order left open in a traded pair** (one left by an earlier run would
  fill with nothing watching it: cancel it with `uv run p2p kill --cancel-only`).
- **IBKR's pair position agrees with the book.** In shadow mode a difference is a note. With
  paper orders on it blocks: the trading engine takes IBKR's figure as its starting position
  when it connects, and the node will not start from a figure its own book doesn't record.
- The kill script's self-test passes, and no earlier reconciliation mismatch is uncleared.

While a session runs, the node sells only what its own book records. A position that only IBKR
reports is never treated as the node's to close; the disagreement halts entries and raises a
critical alert.

### The order gate

Every order passes the forex order gate before it can leave the process:

- only a spot pair the node trades, as a plain market or limit order, sent once (a changed or
  re-sent order is dropped);
- an order that reduces the position is an exit, and passes only up to the position: it can
  never flip a long into a short;
- any other order is an entry, and passes only if the forex risk layer approved that very order,
  in that direction, for at least that many units.

### What "flat" means, and reconciliation

The node keeps its own forex book, built from the fills it sees. **Flat** means every pair's
position on that book is zero. A session that ends with a position on the book blocks the next
one until you have looked into it.

After each session the node reconciles: the book is flat, and (with paper orders on) every order
and each currency's cash change match IBKR's executions. **Executions and cash movements are the
record.** IBKR's pair-style forex position is shown beside them as a cross-check only: it is a
bookmark kept apart from the cash balances, it depends on an account setting, and it can be
edited by hand. IBKR's cash balances are shown but not compared, because the account is shared
with the stock node.

## The kill script and forex

`uv run p2p kill` is for the whole paper account. Its global cancel removes every open order,
forex included, and either node stops when it sees the kill's marker.

Closing forex positions follows its own rule, beside the stock one. The kill script may be
running because the node is dead, so it has two figures for each pair and trusts neither alone:

- the forex node's **book** (built from the fills the node saw, but possibly missing its last
  one), and
- IBKR's **pair position** (a bookmark that depends on an account setting and can be edited by
  hand).

A pair is closed only where **both agree on the direction**, for the **smaller** of the two
sizes, in the very contract IBKR reported. That can only reduce what is held. Where they
disagree, or only one shows a position, nothing is sent and the report lists the pair as left
for you to close in IBKR.

Closing a pair does not bring the account back to your base currency: the trades' result stays
as a balance in the pair's quote currency. The report lists the account's cash balances and
converts nothing.

**After a kill closes a forex pair**, the forex node's book still records the position: the
node never saw that fill. The next forex session will not start on a book that isn't flat, and
the kill report says so. Check the account in IBKR, then set the book flat with a typed note:

```sh
uv run p2p node --asset fx reconcile --clear --note "closed by the kill script"
```

That sets each pair's tally to zero, keeps the balances as they are, and keeps the note. Use the
same command after closing a forex position yourself in IBKR.

A forex position IBKR shows in a contract the forex node doesn't trade is never touched. The
report always lists it, and with `--all` it counts as left.

The stock rule is unchanged and never sees a forex position.

## Alerts and the monitor

- **Alerts.** `p2p alerts run` also reads the forex node's event log and watches its heartbeat
  while its session is open. Every forex alert says FOREX, and its amounts are in your base
  currency. A forex day that ends with a position still on the book is a critical alert.
- **Monitor.** `/paper` shows the forex node under the same PAPER band: whether it is live, its
  result, equity and leverage, each currency's balance and exposure, what is left in other
  currencies, its strategies, positions and orders. **Halt** and the kill sheet's **cancel** and
  **flatten** go to both nodes when both are up; a pause goes to the node that runs the
  strategy. The out-of-band kill covers the account.

## Data

```sh
uv run p2p data fx-synth --start 2024-01-01 --end 2024-06-28      # synthetic, free, no keys
uv run p2p data fx-fetch --pair EUR/USD --start 2024-01-01 --end 2024-06-28   # IBKR history
```

`fx-fetch` downloads 1-minute bid and ask history from the paper gateway. It shows how many
requests it will make and how long that takes at IBKR's request limit, and asks first.

The catalog holds **quotes**. The 1-minute bid and ask bars a strategy sees are built from them
inside the platform, the same way in a backtest and live. Historical quotes are four per minute
(the minute's open, its two extremes and its close), so what a strategy does *inside* a minute
is an approximation.

## Backtests

```sh
uv run p2p backtest run fx-momentum-demo --data synthetic --costs 1x
```

The three cost levels mean the same as for stocks. At `1x` every order pays the commission with
its minimum, and an order under `odd_lot_below` also pays the odd-lot penalty. A paper account's
simulated fills do not show the odd-lot effect, so the model charges it. `2x` doubles both,
adds another half spread on every fill and slips market orders one price step.

## Known limits

- Paper fills are simulated by the broker. Paper trading tests signals and plumbing, not fill
  quality.
- Carrying a position overnight, and so financing, is out of scope.
- Live forex is not built.

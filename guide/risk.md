# The risk layer

Every order a strategy places goes through two layers of checks before it can reach IBKR:

1. **The cash-account guards** in `Paper2ProdStrategy` (always on, in backtests too): long
   only, buys within settled cash (T+2, then T+1 from May 2024), session hours, flat by flatten
   time. See [strategies.md](strategies.md#the-guards).
2. **The risk layer** (paper and live trading, and backtests with `--with-risk`): account-wide
   limits from your `config/risk.yaml`, shared by every strategy.

The risk layer answers each buy with **allow**, **shrink to N shares**, or **block, with the
reason**. It never raises a quantity and never places an order. **Exits always go through**,
so a limit can never strand a position. NautilusTrader's own risk engine runs underneath as an
independent backstop, with an order-rate cap and a per-order size cap from the same file.

| Rule | From `risk.yaml` | Effect |
|---|---|---|
| Strategy budget | `cash_share × sizing_capital` | shrinks a buy so the strategy's position stays within it |
| Position share | `max_position_share × sizing_capital` | shrinks a buy so one symbol stays within it, across strategies |
| Settled cash | the ledger | shrinks a buy to the settled cash available |
| Open positions | `max_open_positions` | blocks a buy into a symbol not already held |
| Order rate | `max_orders_per_minute` | blocks entries (exits count toward the rate, but go through) |
| Daily loss | `max_daily_loss` | halts new entries for the rest of the session: realized plus open, after costs |
| Price band | `price_band_pct` | blocks a limit price that far from the last trade or midpoint |
| Stale quote | `max_quote_age_seconds` | blocks a market order when the latest quote is older |
| Halt / pause | the monitor (M12) | blocks entries, account-wide or for one strategy |

A buy counts toward the budget, the position share and the open positions from the moment it
is allowed, so a second buy sent while the first is still working can't use the same room.

Every value is yours: `config/risk.example.yaml` ships blank, and nothing here picks a number.
`uv run p2p risk show` prints your limits and anything still unset; paper trading won't start
until they're all set.

## Settled cash in paper trading

IBKR paper accounts run on Reg T margin and report no settled cash, so Paper2Prod's own
ledger is the source of truth: it starts from your `sizing_capital` (not the paper account's
large simulated balance) and applies the settlement lag to every sale. The paper node (M10,
not built yet) will save it at each session's close and reload it at the next open; the
functions for that exist and are tested, but nothing calls them yet. Paper trading will then
behave like your real cash account. For live trading it will be seeded from IBKR's own settled cash and cross-checked.

## Trying your limits in a backtest

```bash
uv run p2p backtest run <strategy-id> --data synthetic --with-risk
```

The run is labelled *RISK LAYER ON* with a hash of your `risk.yaml`, its page shows how many
buys were shrunk or blocked and why, and `risk_events.json` in the run's folder lists each one.
Plain backtests and Gate 1 validations don't apply the risk layer, so they stay sized from
`backtest.starting_cash` and comparable with each other.

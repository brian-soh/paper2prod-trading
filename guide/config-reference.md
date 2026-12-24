# Configuration reference

Copy the examples, then edit your copies (they're gitignored):

```bash
cp config/settings.example.yaml config/settings.yaml
cp config/costs.example.yaml config/costs.yaml
uv run p2p config check
```

`P2P_CONFIG_DIR` points the commands at a different config folder.

`config/risk.yaml` is optional until you promote a strategy: copy `config/risk.example.yaml`
(see [risk.yaml](#riskyaml)). `config/gates.yaml` is the exception: it ships with the repo, holding the proposed gate rules
(see [gates.yaml](#gatesyaml) below).

## settings.yaml

| Key | Default | Meaning |
|---|---|---|
| `display_timezone` | required | IANA timezone for showing times, e.g. `America/Vancouver`. Session times always come from the exchange calendar |
| `base_currency` | required | Your IBKR account's base currency, e.g. `CAD` |
| `account_type` | `cash` | Only `cash` is implemented. `margin` is rejected until it's built |
| `flatten_minutes_before_close` | `5` | Minutes before the session's close (from the calendar) when intraday positions are flattened. 1–60 |
| `ibkr.manual_username` | `null` | Your second IBKR username, for IBKR Mobile as the last-resort kill path. Never the bot's username |
| `data.catalog_path` | `data/catalog` | Catalog of real market data (Databento) |
| `data.synthetic_catalog_path` | `data/catalog-synthetic` | Catalog of generated bars, kept apart from real data |
| `data.raw_path` | `data/raw` | Downloaded Databento files, reused so a rebuild never pays twice |
| `data.dataset` | `XNAS.ITCH` | Databento dataset. See [setup.md](setup.md#which-dataset) |
| `data.symbols` | `[SPY]` | Symbols to download |
| `data.schemas` | `[ohlcv-1m, bbo-1m]` | 1-minute bars for signals; 1-minute best bid/offer for costs |
| `data.history_start` | `"2018-05-01"` | First day to download or generate |
| `data.exchange_calendar` | `XNYS` | Exchange calendar for sessions, early closes and flatten time |
| `research.library_path` | `library` | Your paper library, one folder per paper. See [research-library.md](research-library.md) |
| `research.seeds_path` | `seeds` | Folder of seed lists for Import from list |
| `research.max_pdf_mb` | `100` | Largest PDF the research app accepts |
| `research.strategies_path` | `strategies` | Your own strategies, one folder each (gitignored). See [strategies.md](strategies.md) |
| `research.db_path` | `data/paper2prod.db` | SQLite runs log; each run's files go in `runs/<run-id>/` beside it |
| `backtest.starting_cash` | required to backtest | Cash a backtest starts with, in USD, as a quoted string. Use the amount you'll trade with: per-order minimums weigh far more on small accounts |

Unknown keys are refused, so a typo fails `p2p config check` rather than being silently ignored.

### ibkr.paper (settings.yaml)

The IBKR paper account, reached through IB Gateway (see [gateway.md](gateway.md)). The login
itself lives in `.env`, never in settings.

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Only this machine is accepted |
| `port` | `4002` | `4002` for IB Gateway or `7497` for Trader Workstation's paper login; nothing else is accepted |
| `client_ids` | `{node: 1, kill: 2, check: 9}` | One IBKR client ID per connection, all different |
| `account_id` | `null` | Your paper account ID (`DU...`); checked against what IBKR reports |
| `restart_time` | `null` | IBC's daily Gateway restart, `HH:MM` in `display_timezone` |

An `ibkr.live` block is refused until live trading is built (phase 3).

### node (settings.yaml)

The trading node, paper account only. See [node.md](node.md).

| Key | Default | Meaning |
|---|---|---|
| `node.paper.orders` | `false` | `false`: shadow mode, nothing is sent to IBKR. `true`: strategies that finished their shadow sessions send paper orders. |
| `node.shadow_sessions_required` | none | Clean shadow sessions on real-time data needed before paper orders. Yours to set. |
| `node.max_clock_drift_seconds` | none | Largest clock gap to IBKR allowed at the pre-open check, as a quoted string. Yours to set. |
| `node.flatten_grace_seconds` | none | Seconds after flatten time before the node sells what is still held. Yours to set. |

The node refuses to start while any of the last three is unset. A `node.live` or top-level
`live` section is rejected.

### alerts (settings.yaml)

Phone alerts through ntfy. See [alerts.md](alerts.md). The server and topic are secrets in
`.env` (`NTFY_SERVER`, `NTFY_TOPIC`, optional `NTFY_TOKEN`), not settings.

| Key | Default | Meaning |
|---|---|---|
| `alerts.heartbeat_critical_seconds` | none | Seconds of silence from the node, during an open session, before "heartbeat lost". Yours to set. |
| `alerts.critical_repeat_seconds` | none | Seconds between repeats of a critical alert until it is acknowledged. Yours to set. |
| `alerts.max_messages_per_day` | none | Optional. Your ntfy server's daily message limit; near it only critical alerts are sent. |

### monitor (settings.yaml)

The monitor web app. See [monitor.md](monitor.md).

| Key | Default | Meaning |
|---|---|---|
| `monitor.hostname` | `null` | This machine's tailnet name (`….ts.net`), for phone access through `tailscale serve`. `null`: this machine's browser only. |
| `monitor.port` | `8100` | Port on 127.0.0.1 for this machine's browser. The monitor never listens on a network interface. |
| `monitor.serve_port` | `8101` | A second port on 127.0.0.1, only for `tailscale serve`. Every request on it needs an allowed Tailscale user. |
| `monitor.allowed_users` | `[]` | Tailscale logins allowed in from the tailnet. Required with `hostname`. |
| `monitor.heartbeat_stale_seconds` | none | Seconds without a heartbeat before the numbers are greyed out as stale. Yours to set. |

## costs.yaml

Backtests apply this file at cost levels `1x` and `2x` (level `none` doesn't need it). Write money and rates as **quoted strings** (`"0.005"`): YAML reads bare decimals as floats, and the loader refuses floats so money is never rounded. Take every value from IBKR's commission page for your account; the code has no defaults, and a run names any value it still needs.

| Key | Meaning |
|---|---|
| `schedule` | `fixed` or `tiered`: your IBKR pricing plan |
| `currency` | Commission currency, `USD` |
| `fixed.per_share`, `fixed.min_per_order` | Required for Fixed |
| `fixed.max_pct_of_trade` | Optional cap, as a fraction of trade value |
| `tiered.tiers[]` | `{up_to_shares_per_month, per_share}` in increasing order; the last tier's bound is `null` |
| `tiered.min_per_order`, `tiered.max_pct_of_trade` | Minimum (required) and cap (optional) for Tiered |
| `tiered.pass_through_per_share` | Exchange and clearing fees per share, added after the cap |
| `sell_fees.sec_fee_rate`, `sell_fees.finra_taf_per_share`, `sell_fees.finra_taf_max_per_trade` | Regulatory fees on sales, each rounded up to the cent. Optional |

How they combine:

- **Fixed:** `min(max(per_share × shares, min_per_order), max_pct_of_trade × trade value)`. The cap applies last.
- **Tiered:** the rate is the tier your month-to-date shares (within the run) are in *before* the order; the same minimum and cap, then `pass_through_per_share × shares` on top.
- Minimums and caps are **per order**: an order that fills in pieces pays one minimum.
- Commission is rounded to the cent, half up.

Check both formulas against your own IBKR page before relying on a result.

### Cost levels

`p2p backtest run --costs` takes:

| Level | Commission and fees | Spread on market orders |
|---|---|---|
| `none` | none | filled at the midpoint (the half spread is credited back) |
| `1x` | as configured | filled at the bid or ask |
| `2x` | doubled | twice the spread, plus one tick of slippage |

Limit orders fill only when the quote crosses them, at the limit, and pay no spread.

## gates.yaml

The pass rules for Gates 1, 2 and 3, versioned. It ships as **v0.4, proposed values**: edit it
to set your own, and change `version` when you do, because every validation records the
version it was scored with. `uv run p2p config check` validates it.

| Key | Default | Used by |
|---|---|---|
| `gate1.replication.sharpe_band` | `0.25` | Replication: pass within this fraction of the paper's Sharpe |
| `gate1.permutation.n_permutations` | `1000` | Shuffles for a validation that can count toward Gate 1 |
| `gate1.permutation.quick_permutations` | `100` | Shuffles with `--quick` (never counts) |
| `gate1.permutation.p_max` | `0.05` | Both permutation tests pass when p is below this |
| `gate1.walk_forward.train_months` / `test_months` / `step_months` | `24` / `6` / `6` | Walk-forward windows, on calendar months |
| `gate1.walk_forward.min_positive_share` | `0.5` | Pass needs more than this share of windows positive |
| `gate1.post_publication.min_total_return` | `0.0` | Post-publication |
| `gate1.cost_stress.min_total_return` | `0.0` | Cost stress (at `2x`) |
| `gate1.deflated_sharpe.min` | `0.95` | Deflated Sharpe |
| `gate1.trade_reshuffle.n_reshuffles` / `band` / `auto_pause_percentile` | `1000` / `[5, 95]` / `95` | Drawdown band and the auto-pause line |

`gate2` and `gate3` hold the paper-trading and live rules from the plan; they're read from
phase 2. See [validation.md](validation.md) for what each test does.

## risk.yaml

Your risk values, gitignored. `config/risk.example.yaml` ships **blank on purpose**: no number
in it is a default or a suggestion, and Paper2Prod never fills one in for you. Money is a quoted
string (`"1200"`); shares are fractions (`"0.5"` for 50%).

| Key | Needed for | Meaning |
|---|---|---|
| `account.sizing_capital` | Gate 1 promotion | The fixed capital strategies are sized from: a setting you choose, not the account's net liquidation value |
| `strategies.<id>.cash_share` | Gate 1 promotion | The share of settled cash this strategy may use; all promoted strategies together at most 1 |
| `limits.max_daily_loss` | Paper and live trading (phase 2), `--with-risk` | Halt new entries for the day once this much is lost |
| `limits.max_open_positions` | Phase 2 | Open positions across all strategies |
| `limits.max_position_share` | Phase 2 | Largest position as a share of sizing capital |
| `limits.max_orders_per_minute` | Phase 2, `--with-risk` | Order rate cap |
| `limits.price_band_pct` | Phase 2, `--with-risk` | Block limit prices this far (a fraction) from the last trade or midpoint |
| `limits.max_quote_age_seconds` | Phase 2, `--with-risk` | Block market orders when the latest quote is older |

The risk layer can only block or shrink orders. See [risk.md](risk.md) and [promotion.md](promotion.md).

# Configuration reference

Copy the examples, then edit your copies (they're gitignored):

```bash
cp config/settings.example.yaml config/settings.yaml
cp config/costs.example.yaml config/costs.yaml
uv run p2p config check
```

`P2P_CONFIG_DIR` points the commands at a different config folder.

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

Unknown keys are refused, so a typo fails `p2p config check` rather than being silently ignored.

## costs.yaml

This file is structure only until milestone M3, when backtests start applying it. Write money and rates as **quoted strings** (`"0.005"`): YAML reads bare decimals as floats, and the loader refuses floats so money is never rounded.

| Key | Meaning |
|---|---|
| `schedule` | `fixed` or `tiered`: your IBKR pricing plan |
| `currency` | Commission currency, `USD` |
| `fixed.per_share`, `fixed.min_per_order`, `fixed.max_pct_of_trade` | IBKR Fixed pricing |
| `tiered.tiers[]`, `tiered.min_per_order`, `tiered.max_pct_of_trade` | IBKR Tiered pricing |

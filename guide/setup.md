# Setup: market data

Everything in the research pipeline can run on **synthetic data** first: free, no account, no keys. Real data comes from [Databento](https://databento.com), and nothing is ever downloaded until you've seen the cost and said yes.

## 1. Synthetic data (free)

```bash
uv run p2p data synth --seed 42                 # 1-minute SPY bars + quotes, 2018-05-01 to the last session
uv run p2p data synth --seed 42 --effect 0.5    # same, with a planted last-half-hour momentum edge
uv run p2p data info --synthetic --verify
```

The generator is a seeded random walk that runs only inside real exchange sessions (holidays and early closes from the XNYS calendar). It has U-shaped intraday volatility and volume, plus 1–2 cent quotes. The same seed always gives the same data and the same snapshot ID.

`--effect` plants a known edge: the first half hour's return carries into the last half hour. At `0` there is no edge, so validation should reject any strategy on it.

It lives in `data/catalog-synthetic/`, apart from real data, and its manifest says `synthetic: true`. **It is not market data.** It never counts as coverage for a paper, every report built on it will be stamped SYNTHETIC, and `promote` will refuse such reports.

## 2. Databento (real data)

1. Create an account at [databento.com](https://databento.com). New accounts come with free credit (US$125 when this was written). Check your portal for the current amount.
2. Copy your API key into `.env` at the repo root. It's gitignored, so it is never committed:

   ```bash
   cp .env.example .env
   # then edit .env:  DATABENTO_API_KEY=db-...
   ```

3. **Check the cost first.** This downloads nothing:

   ```bash
   uv run p2p data estimate
   ```

   It checks the request against the dataset's real date range and prices each file (one per symbol and schema). The defaults come from `data:` in `config/settings.yaml`: SPY, `ohlcv-1m` + `bbo-1m`, from 2018-05-01 to the last completed session, on `XNAS.ITCH`.

4. **Download** once you're happy with the price:

   ```bash
   uv run p2p data fetch                    # shows the estimate, then asks y/N
   uv run p2p data fetch --max-cost 20      # also refuses if the estimate is above US$20
   uv run p2p data info
   ```

   Downloaded files are kept in `data/raw/`. If you delete `data/catalog/` and fetch again, the files already downloaded are reused for free.

### Which dataset

| Dataset | What it is | History |
|---|---|---|
| `XNAS.ITCH` (default) | Nasdaq TotalView: Nasdaq's own trades and book | 1-minute data from 2018-05-01 |
| `EQUS.MINI` | Databento's consolidated US equities feed | Starts later (2023 at launch) |

`XNAS.ITCH` gives the longest history, but it's one venue's prints and quotes, not the consolidated tape. For SPY the bars track the consolidated ones closely. Spreads from Nasdaq's book can be a little wider than the national best bid and offer, which makes cost estimates slightly conservative. `estimate` always shows each dataset's actual range, so you can compare before choosing.

### Papers older than the data

The catalog starts in 2018. A paper whose sample ended before then can't be replicated on its own period. The Library shows this in its **data overlap** column:

- **Full:** the sample is inside the catalog.
- **Partial:** the sample overlaps the catalog in part.
- **None in catalog · post-pub only:** only the period after publication can be tested.

# Gate 1 validation

`p2p validate` runs the eight tests that separate a real edge from luck and overfitting. Their
pass rules live in [`config/gates.yaml`](../config/gates.yaml), which has a version number;
every validation records the version it used. Only you pass a gate: the tests inform that
decision, and nothing here promotes a strategy.

```bash
uv run p2p validate run gao2018-long                    # real data, 1,000 shuffles
uv run p2p validate run gao2018-long --quick            # 100 shuffles, for iterating
uv run p2p validate run gao2018-demo --data synthetic   # the demo, on synthetic data
uv run p2p validate list
uv run p2p validate show <validation-id>
uv run p2p validate run --resume <validation-id>        # carry on after an interruption
```

A validation on synthetic data, of a demo strategy, or with `--quick` is scored like any other
but can never count toward Gate 1.

## What it runs

1. **The fit.** Every combination in the strategy's `search` grid (or just its defaults) runs
   over the whole period at 1x costs. These are ordinary backtests, logged in the runs log. The
   variant with the best Sharpe after costs is the chosen one.
2. **The chosen variant again** at no costs and at 2x costs, and **the paper's own version**
   (`paper_version` in `strategy.yaml`) over the paper's sample period. Also logged.
3. **The shuffles.** The prices are shuffled N times and the fit and walk-forward are repeated
   on each, across your CPU cores. Shuffled runs are not logged as runs: they're not variants
   you tried.

On 10 cores, 100 shuffles of 3 years of 1-minute data take about 2 minutes per variant, so a
full 1,000-shuffle validation of 8 years takes the better part of an hour per variant. Keep the
`search` grid small: every combination multiplies the time, and the deflated Sharpe counts it.

## The tests

| Test | How | Pass rule (gates.yaml v0.4, proposed) |
| --- | --- | --- |
| Replication | The paper's own version, in research-only *replication mode* (shorts allowed), over the part of the paper's sample period the data covers, at the cost level the paper's Sharpe was quoted at (the spec's target says before or after costs), compared with the spec's **Replication target** | Sharpe within 25% of the paper's, over the paper's whole sample; Partial when the data covers only part of the sample, or when a gap is explained in the spec. It runs the strategy's default `params` with `paper_version` on top, never the fitted variant |
| In-sample permutation | The fit's best Sharpe on the real prices against the fit's best on each shuffle | p < 0.05 |
| Walk-forward | Rolling windows of 24 months of training and 6 of testing, every 6 months: the variant best over each training window is traded over the next test window | Positive after costs overall, and in more than half the windows |
| Walk-forward permutation | The walk-forward's out-of-sample Sharpe against the same on each shuffle | p < 0.05 |
| Post-publication | The sessions after the paper's publication date (`published` in paper.yaml; a year means after that year), for the variant that was best *before* that date, so the choice never sees the sessions it is tested on | Positive after costs; Partial when there is no data before publication to choose on |
| Cost stress | The chosen variant at 2x commission and spread, with one tick of slippage | Positive after costs |
| Deflated Sharpe | Bailey and López de Prado (2014): the chance the Sharpe beats the best of N noise variants, allowing for skew and fat tails. N is every version of the strategy's code and params ever run on the same kind of data (so editing `strategy.py` and re-running is a new trial); it is a floor, since it only knows the runs in your log | Above 0.95; Partial when several variants were tried but fewer than two have a Sharpe to deflate by |
| Trade reshuffle | The sessions it traded, reordered 1,000 times: the spread of the max drawdown | Info only: its 95th percentile becomes the auto-pause line |

A p-value is `(1 + shuffles at least as good) / (N + 1)`, so 1,000 shuffles can show 0.001 at
best and 100 can show 0.01.

### How prices are shuffled

Within each session the 1-minute bars are reordered, each carrying its shape (high, low and
close relative to its open), its volume and its quote (spread and sizes). The overnight gaps
are reordered across sessions. Timestamps stay put, so session times and flatten times are
unchanged. Each session's moves are preserved; any link between time of day and returns is
broken, and so is any link to the overnight gap. A real intraday edge should beat almost every
shuffle.

What the shuffle can't test: each session keeps its own open-to-close move, on its own date.
A strategy that decides from earlier sessions and then holds for most of the day sees nearly
the same history in every shuffle, so its p-value comes out near 1 whether or not the edge is
real. Read the permutation tests as tests of *intraday timing*, and lean on the walk-forward
and post-publication tests for a signal that works across days.

### Replication mode

The paper's own version often shorts, and the trading account can't. Replication mode is a
research-only simulation for the Replication test: a margin account with no settlement, where
`sell` can open a short and the platform's flatten closes it. It is never tradable, never moves
a paper's status, and every run in it is marked REPLICATION MODE. A strategy opts in by naming its
`paper_version` params in `strategy.yaml` and checking `self.replication_mode` before it shorts (see
[examples/gao2018-demo](../examples/gao2018-demo/strategy.py)).

## The report

Every finished validation writes its Gate 1 report: `data/reports/<validation-id>.html`, one
self-contained file (CSS, fonts and charts inline, no scripts, nothing fetched), so it opens the
same anywhere and can be archived or shared as is. `uv run p2p report <validation-id>`
re-writes it. The research app shows the same report under **Reports**, with a crosshair on the
growth chart.

It holds the verdict and the scorecard; growth of $1 for the long-only strategy after costs,
the paper's own version (over the part of its sample the data covers) and buy-and-hold over
the strategy's own intraday window, before costs; the permutation histogram; walk-forward
Sharpe per window; the cost table (none, 1x, 2x); the drawdown band; every variant tried, with
the deflated Sharpe; and the deviations from the paper, copied from the spec. Reports on
synthetic data, demos and `--quick` validations are stamped and say they can't count toward
Gate 1.

The buy-and-hold window is inferred from the strategy's fills (the typical entry and exit,
measured from the open or the close, whichever is nearer). Set `benchmark_window` in
`strategy.yaml` to fix it, e.g. `{start: close-30, end: close-6}`.

## Where results go

- The validation's row, with every test's result, in the runs log (`research.db_path`).
- `data/validations/<id>/`: `result.json`, `real.json` (the real-data results), `perms.jsonl`
  (one line per shuffle, written as each finishes, which is what `--resume` reads) and
  `returns.parquet` (the chosen variant's daily returns). The report is built from these.

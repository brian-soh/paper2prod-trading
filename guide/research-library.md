# The research library

The research app keeps your papers as plain files: one folder per paper. Nothing is hidden in a database, so you can read, diff, back up and move everything with ordinary tools.

Start the app with:

```bash
uv run p2p app            # http://127.0.0.1:8000 (the Pipeline), opens your browser
uv run p2p app --port 8010 --no-open
```

It only listens on `127.0.0.1`, so other machines can't reach it. It refuses requests whose `Host` isn't `127.0.0.1` or `localhost`, and form posts that don't come from its own pages.

## Where it lives

`config/settings.yaml`:

```yaml
research:
  library_path: library     # default; gitignored
  seeds_path: seeds
  max_pdf_mb: 100
```

`library/` is gitignored, so your notes never land in this public repo. To back it up, point `library_path` at a folder that is backed up. That could be a separate **private** git repo, or a synced folder. Relative paths are resolved from the folder you run `p2p` in.

## One folder per paper

```
library/gao2018/
  paper.yaml   metadata, status and its history, stale-report marks
  spec.yaml    the five spec fields
  notes.md     your notes
  paper.pdf    the PDF, if you added one
```

**The paper ID** (`gao2018`) is the first author's surname plus the year. A second paper with the same author and year gets `gao2018b`, and a paper without authors gets a slug of its title. The ID never changes after the paper is created, because folder names and strategy IDs use it.

### paper.yaml

| Field | Meaning |
|---|---|
| `title`, `authors`, `venue`, `link` | Bibliographic details |
| `published` | `YYYY` or `YYYY-MM-DD`. Marks where the post-publication test starts |
| `asset_class`, `universe` | What the paper trades |
| `holding` | `bucket` (`intraday`, `overnight`, `multi_day`, `unknown`) and a free-text `note` |
| `long_only` | Whether a long-only version exists: `yes`, `no`, `unknown` |
| `sample` | The paper's own sample period, `start` and `end` |
| `source` | The seed list a paper was imported from, if any |
| `status` | `to_read`, `reading`, `spec_written`, `backtested`, `paper_trading`, `live`, `rejected` |
| `history` | Append-only list of status changes with `at`, `from`, `to`, `reason` |
| `stale_marks` | Added when a set publication date or sample period changes. Reports made before the mark used the old value |

You set To read, Reading and Spec written by hand. **Rejecting needs a reason**, and every reason stays in `history`. A rejected paper can be reopened, and it goes back to Reading. Backtested, Paper trading and Live are set by the platform in later milestones, never by hand.

### spec.yaml

The spec has five fields:

- `universe_data`
- `signal_entry_exit`
- `holding_flatten`
- `costs`
- `sample_results`

Each field holds:

```yaml
value: Buy at 15:30 ET only when the signal is positive; otherwise flat.
citations:
  - page: 9
    quote: The exact sentence, copied from the paper.
deviation: long only, because the cash account can't short.
```

A citation is a page number plus the exact sentence it rests on. In the app, the quote shows under its field, and clicking **p. 9** jumps the PDF viewer to that page. Storing the quote means a future PDF.js viewer can highlight it. Deviations will be copied into every report for the strategy.

### The spec check

The paper's page shows a **Spec check** above the spec; `uv run p2p spec check <paper-id>` runs the same check. Errors:

- a field is empty, or has text but no citation;
- a citation's quote is empty, or its page is past the PDF's last page;
- a quote isn't on its cited page (it names the page it is on, if any);
- there's no `paper.pdf`, or it has no text layer (a scanned PDF), so quotes can't be checked.

Quotes are matched on the PDF's text with ligatures, curly quotes, dashes, line breaks and hyphens at line ends smoothed out. Case, words and punctuation must match, so copy the sentence rather than retyping it.

Warnings (shown, never blocking): a quote under five words, and a paper with no publication date or sample period, which the Gate 1 tests will need.

Setting a paper to **Spec written**, and **Create strategy file from template**, both need a spec with no errors. The template (`uv run p2p strategy new <paper-id> --symbol SPY`) writes `strategies/<id>/strategy.py` and `strategy.yaml`: the spec copied in as comments and an empty strategy class for you to write. It never writes trading logic and never overwrites a folder.

**Replication target.** Below the five fields, the spec holds the number the Replication test compares against: the paper's annualised Sharpe ratio over its sample period (the `sample` in paper.yaml), with its citation like any field, plus an optional explanation of why our result may differ (data, period, costs). With an explanation, a gap scores Partial instead of Fail. Without a target the spec still passes the check (with a warning), and Replication is Partial.

```yaml
replication:
  sharpe: 1.25
  costs: none          # the paper's Sharpe is before costs (most are); 1x if after
  citations:
    - page: 12
      quote: The exact sentence that states it.
  explanation: ""
```

A spec with `demo: true` (like `examples/gao2018-demo/spec.yaml`) is an example: missing citations and a missing PDF are only warnings.

## Seed lists

`seeds/*.yaml` are lists you can pick papers from (**Import from list**). Each entry has a title, a link and an asset class:

```yaml
name: Intraday
source: https://where-this-list-came-from
retrieved: 2026-11-27
entries:
  - title: Market Intraday Momentum
    link: https://doi.org/...
    asset_class: Equities
```

- `awesome-systematic-trading.yaml` holds the 84 strategies listed on the [Awesome Systematic Trading](https://github.com/paperswithbacktest/awesome-systematic-trading) README at a pinned commit. To rebuild it, run `uv run python scripts/build_seed_ast.py`.
- `intraday.yaml` is yours to fill.

Importing copies only the title, link and asset class. You fill in authors, dates, the sample period, the holding period and long-only status from the paper itself. No performance figures are ever imported. Importing the same entry twice does nothing.

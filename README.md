# Paper2Prod

**From quant research paper to production trade — built with Claude Code, one gated step at a time.**

> ⚠️ Work in progress, and not investment advice. Nothing here is a recommendation to trade.
> Use paper trading first, and you are responsible for your broker's and your tax authority's rules.
> See [DISCLAIMER.md](DISCLAIMER.md).

## Why this exists

This project has two goals.

1. **To learn quantitative finance by doing it.** Reading papers about intraday return
   predictability is one thing. Turning one into a spec, coding it and finding out whether its
   edge survives costs, out-of-sample data and the years after publication teaches a lot more.
   Paper2Prod is the workbench I wanted for that: research papers go in, honest validation
   reports come out, and only the strategies that survive move on to paper and then live trading.

2. **To test what Claude Code can do as an engineering partner on a real, high-stakes project.**
   This isn't a toy. It touches market data, statistics, broker APIs, cash-account settlement rules
   and a kill switch, and getting it wrong costs real money. I want to see how far a careful
   human–AI workflow can take one person from an idea to working software.

## How I'm building it with Claude Code

- **Plan first.** Before any code, Claude Code and I wrote a full design together: architecture,
  constraints from IBKR's rules, the validation tests, risk controls and UI mockups.
- **Small milestones, each one approved by me.** Claude proposes a design for each milestone. I
  approve or change it, Claude implements only that milestone, and then I review it before the
  next one starts.
- **Rules Claude can't override.** [`CLAUDE.md`](CLAUDE.md) holds the project's non-negotiables.
  The risk layer can only block or shrink trades. Only a human passes a gate. Money is `Decimal`.
  Live trading is never the default.
- **I write the strategies.** Claude builds the platform. Turning papers into trading strategies
  is my part, apart from one clearly labelled demo in `examples/`.
- **No AI inside the product.** Claude helps build the tool, but the tool itself makes no LLM
  calls and gives no "AI insights". Every research judgement is mine.

## What it does

paper → spec → strategy code → backtest → **Gate 1** → paper trading → **Gate 2** → small live → **Gate 3** → scale up

**Working today** (the research half, on your laptop):

- **Paper library and specs.** Each paper is a folder of plain files. Its spec has five fields,
  each citing the page and exact sentence it rests on. A spec check confirms every quote really
  is on its page of the PDF before you can mark the spec written or start coding.
- **Strategies.** A template turns a finished spec into a strategy folder for you to fill in.
  Strategies subclass one base class, which enforces the cash-account rules: long only, settled
  cash only (T+2, then T+1 from May 2024), session hours from the exchange calendar, and flat by
  flatten time.
- **Backtests** on [NautilusTrader](https://nautilustrader.io) with IBKR's Fixed or Tiered
  commissions and their per-order minimums, fills against the 1-minute bid and ask, and cost
  levels of none, 1× and 2×. Every run is logged with its code commit, parameters and data
  snapshot, and each session can be charted with its buys, sells and the strategy's signals.
- **Gate 1 validation.** Eight tests: replication of the paper's own version, in-sample and
  walk-forward permutation tests on shuffled prices, walk-forward, post-publication, cost stress
  at 2×, a deflated Sharpe that counts every variant tried, and a trade reshuffle that sets the
  drawdown band. Pass rules live in a versioned `config/gates.yaml`.
- **The Gate 1 report**: one self-contained HTML file per validation (no network, no scripts),
  with the scorecard, growth of $1 against the paper's version and buy-and-hold, the
  permutation and walk-forward charts, the cost table, the drawdown band, every variant tried
  and the deviations from the paper. Also in the app's Reports tab.
- **The Pipeline**, the research app's home page: every paper and strategy by stage, with the
  gates between them.

- **Gate 1 promotion**: your decision, typed and noted. Every test that didn't pass is
  acknowledged one by one, stale code and unset risk values are refused, and each decision is
  pinned to its commit in a hash-chained, append-only log.

**Built, but not yet run through a real paper trading session** (the node only runs promoted
strategies, and none has passed Gate 1 yet):

- **IB Gateway** for the IBKR paper account, in a Docker image built from this repo, with a
  connection check and a safe order test ([guide/gateway.md](guide/gateway.md)).
- **The trading node** on the paper account, behind a risk layer that can only block or shrink.
  It starts in shadow mode, which sends nothing to IBKR ([guide/node.md](guide/node.md)).
- **The kill script and phone alerts**, each its own process, so they still work when the node
  doesn't ([guide/kill.md](guide/kill.md), [guide/alerts.md](guide/alerts.md)).
- **The monitor**, a web app for desktop and phone that can stop trading but can't place an
  order or raise a limit ([guide/monitor.md](guide/monitor.md)).
- **Spot forex**, long and short, on the paper account only, with its own rules and its own node
  ([guide/forex.md](guide/forex.md)).

**Still to come:** the move to an always-on machine, Gate 2, and live trading.

Scope: Interactive Brokers only, intraday. US stocks and ETFs, long only, in a cash account; and
spot forex, long and short, on the paper account only. It's built to be forked and configured:
your timezone, currency, account and limits all live in config.

## Status

| Milestone | State |
|---|---|
| M0 Repo skeleton: CLI, config loader, design tokens | ✅ done |
| M2-UI Research app: paper library, paper and spec, notes, import from seed lists | ✅ done |
| M1 Data layer: exchange calendar, synthetic data, Databento catalog | ✅ done |
| M3 Cost model, backtest runner, runs log | ✅ done |
| M3.1 Backtest charts: fills and recorded signals per session | ✅ done |
| M4 Demo strategy (Gao et al. 2018, synthetic data), spec check, strategy template | ✅ done |
| M5a Gate 1 validation: the eight tests, `p2p validate`, `gates.yaml` v0.4 | ✅ done |
| M5b Pipeline (home page) and validation page | ✅ done |
| M6 Gate 1 report: one self-contained HTML file per validation, and the Reports tab | ✅ done |
| M7 Promotion: the Gate 1 review, `p2p promote`, the append-only promotions log | ✅ done |
| M8 IB Gateway for the paper account: our own image, `p2p gateway check` and `order-test` | ✅ done |
| M9 Risk layer: account limits that only block or shrink, the paper ledger, `--with-risk` | ✅ done |
| M10 Trading node on the paper account: shadow mode first, order gate, reconciliation | ✅ built, no real session yet |
| M11 Kill script and phone alerts through ntfy | ✅ built, no real session yet |
| M12 Monitor web app, on desktop and phone | ✅ built, no real session yet |
| F0–F6 Spot forex, paper account only: data, backtests, Gate 1, risk layer, node, kill and monitor | ✅ built, no real session yet |
| M13 Always-on machine | planned |
| M14 Gate 2 | planned |
| Live trading | phase 3 |

## Quickstart

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12. Steps 1 and 2 need no API key and cost
nothing: they run on seeded synthetic data.

### 1. Install and configure

```bash
git clone https://github.com/Brian-Soh/paper2prod-trading.git
cd paper2prod-trading
uv sync
cp config/settings.example.yaml config/settings.yaml   # your timezone, currency, starting cash
cp config/costs.example.yaml config/costs.yaml         # your IBKR commission plan
uv run p2p config check                                # also checks the shipped gates.yaml
```

Then make two edits before step 2, or its first backtest will refuse to run (`config check`
lists both):

- in `config/settings.yaml`, set `backtest.starting_cash`, e.g. `starting_cash: "25000"`;
- in `config/costs.yaml`, fill in your plan's numbers from your IBKR commission page (cost
  levels 1× and 2× need them), or add `--costs none` to the commands in step 2 for now.

Both files are gitignored. See [guide/config-reference.md](guide/config-reference.md).

### 2. Try the demo end to end

The demo is a long-only take on market intraday momentum (Gao et al., 2018). It's marked
`demo: true`, so it can never be promoted. See [examples/gao2018-demo](examples/gao2018-demo).

```bash
uv run p2p data synth --effect 0.5                     # synthetic SPY with the effect planted
uv run p2p backtest run gao2018-demo --data synthetic  # one backtest, logged
uv run p2p validate run gao2018-demo --data synthetic --quick   # the eight Gate 1 tests
uv run p2p app                                         # http://127.0.0.1:8000
```

The quick validation takes about six minutes over the full synthetic history. Two of the eight
tests, Replication and Post-publication, show as *Partial* here: they need the paper in your
library (its sample period and publication date), and the demo ships without one.

The validation writes its Gate 1 report to `data/reports/<validation-id>.html`, a single file
that opens anywhere. The app opens on the Pipeline: the demo's card leads to the same report
(also under **Reports**), and **Runs** has each backtest's chart. Rebuild the data with `--effect 0` to watch the same strategy fail:
with no edge planted, the permutation tests can't tell it from noise.

### 3. From your own paper to a validated strategy

1. **Add the paper** in the app (Library → Add paper, or Import from list), with its PDF.
2. **Write the spec** on the paper's page: five fields, each citing the page and exact sentence,
   plus the paper's Sharpe as the replication target.
3. **Check it, then create the strategy folder:**

   ```bash
   uv run p2p spec check <paper-id>                    # every field cited, every quote in the PDF
   uv run p2p strategy new <paper-id> --symbol SPY     # strategies/<paper-id>/, never overwrites
   ```

4. **Write the signal** in `strategies/<paper-id>/strategy.py` ([guide/strategies.md](guide/strategies.md)).
5. **Backtest and validate** on real data. Downloads need a Databento API key; see
   [guide/setup.md](guide/setup.md).

   ```bash
   uv run p2p data estimate                            # the Databento cost; downloads nothing
   uv run p2p data fetch                               # asks before spending anything
   uv run p2p backtest run <strategy-id> --data real
   uv run p2p validate run <strategy-id>               # 1,000 shuffles; see guide/validation.md
   uv run p2p report <validation-id>                   # re-write its report file
   ```

6. **Decide at Gate 1.** Read the report, set your own risk values in `config/risk.yaml`
   (copied from `risk.example.yaml`, which ships blank), then promote in the app (the report's
   **Open Gate 1 review**) or with `uv run p2p promote <strategy-id>`. See
   [guide/promotion.md](guide/promotion.md).

Your library, strategies, data and runs stay in gitignored folders (`library/`, `strategies/`,
`data/`), so a fork never publishes them.

### Guides

- [guide/setup.md](guide/setup.md): market data, synthetic and from Databento
- [guide/config-reference.md](guide/config-reference.md): `settings.yaml`, `costs.yaml`, `gates.yaml`, `risk.yaml`
- [guide/research-library.md](guide/research-library.md): papers, specs, citations and the spec check
- [guide/strategies.md](guide/strategies.md): writing a strategy, the guards, signals on the chart
- [guide/validation.md](guide/validation.md): the eight Gate 1 tests, how prices are shuffled, and the report
- [guide/promotion.md](guide/promotion.md): Gate 1 promotion, what it refuses and what it records
- [guide/gateway.md](guide/gateway.md): IB Gateway for the IBKR paper account (Phase 2)
- [guide/risk.md](guide/risk.md): the risk layer, its limits and the paper settled-cash ledger
- [guide/node.md](guide/node.md): the trading node on the paper account: shadow mode, the order gate, checks and reconciliation
- [guide/kill.md](guide/kill.md): the kill script: cancel every order and close the node's positions without the node
- [guide/alerts.md](guide/alerts.md): phone alerts through ntfy, and acknowledging them
- [guide/monitor.md](guide/monitor.md): the monitor web app, on this machine and on your phone through Tailscale
- [guide/forex.md](guide/forex.md): spot forex on the paper account: settings, rules, risk limits and its own node

Run the tests with `uv run pytest`.

## License

Apache-2.0. Built on [NautilusTrader](https://nautilustrader.io) (LGPL-3.0).

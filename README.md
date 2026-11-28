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

## What it does (the target)

paper → spec → strategy code → backtest → **Gate 1** → paper trading → **Gate 2** → small live → **Gate 3** → scale up

- **Research:** a paper library, strategy specs that cite the paper, and backtests on
  [NautilusTrader](https://nautilustrader.io) with a realistic IBKR cost model, commission
  minimums included.
- **Gate 1 validation:** replication, in-sample and walk-forward permutation tests, a
  post-publication test, cost stress at 2×, a deflated Sharpe that counts every variant tried, and
  trade reshuffles. All of it goes into one self-contained HTML report.
- **Trading:** the same strategy code runs on IBKR paper and then live through IB Gateway, behind a
  risk layer that enforces cash-account settlement rules, plus a three-layer kill switch and a
  phone-first monitor.

Scope: Interactive Brokers, US stocks and ETFs, long only, intraday. It's built to be forked
and configured: your timezone, currency, account and limits all live in config.

## Status

| Milestone | State |
|---|---|
| M0 Repo skeleton | ✅ done |
| Research app: paper library, paper + spec, notes, import | ✅ done |
| M1 Data layer (calendar, synthetic data, Databento catalog) | ✅ done |
| M2 Spec + paper library | planned |
| M3 Cost model + backtest runner | ✅ done |
| M3.1 Backtest charts (fills and recorded signals per session) | ✅ done |
| M4 Demo strategy (Gao et al. 2018, synthetic data), spec check, strategy template | ✅ done |
| M5a Gate 1 validation: the eight tests, `p2p validate`, gates.yaml v0.4 | ✅ done |
| M5b Pipeline screen (home page) and validation page | ✅ done |
| M6 Gate 1 report | planned |
| M7 Promotion CLI | planned |
| Paper trading, monitor, live | later |

## Quickstart

Needs [uv](https://docs.astral.sh/uv/). Nothing here needs API keys yet.

```bash
git clone https://github.com/Brian-Soh/paper2prod-trading.git
cd paper2prod-trading
uv sync
cp config/settings.example.yaml config/settings.yaml   # then edit for your setup
cp config/costs.example.yaml config/costs.yaml
uv run p2p config check
uv run p2p app          # the research app at http://127.0.0.1:8000 (opens on the Pipeline)
```

The research app keeps your paper library as plain files in `library/` (gitignored): one folder
per paper with its metadata, spec, notes and PDF. See [guide/research-library.md](guide/research-library.md)
and [guide/config-reference.md](guide/config-reference.md).

Market data, free and with no keys first:

```bash
uv run p2p data synth --seed 42          # synthetic 1-minute SPY bars, 2018 to today
uv run p2p data info --synthetic
uv run p2p data estimate                 # real data: shows the Databento cost, downloads nothing
```

Backtests, with IBKR costs from `config/costs.yaml` and `backtest.starting_cash` from settings:

```bash
uv run p2p backtest strategies                          # what's in strategies/ and examples/
uv run p2p backtest run <strategy-id> --data synthetic  # or --data real; --costs none|1x|2x
uv run p2p backtest runs                                # every run, failed ones too
```

See [guide/strategies.md](guide/strategies.md) for writing one.

Try the demo, a long-only take on market intraday momentum (Gao et al., 2018) that runs on
synthetic data and can never be promoted (see [examples/gao2018-demo](examples/gao2018-demo)):

```bash
uv run p2p data synth --effect 0.5                     # synthetic SPY with the effect planted
uv run p2p backtest run gao2018-demo --data synthetic  # then open it in the app: Runs
```

Gate 1 validation: the eight tests, with pass rules from `config/gates.yaml` (see
[guide/validation.md](guide/validation.md)):

```bash
uv run p2p validate run gao2018-demo --data synthetic --quick   # the demo: never counts
uv run p2p validate show <validation-id>
```

From your own paper to a strategy file: fill in the spec in the app, check it, then create the
strategy folder from the template (or use the button on the paper's page):

```bash
uv run p2p spec check <paper-id>                       # every field cited, every quote in the PDF
uv run p2p strategy new <paper-id> --symbol SPY        # strategies/<paper-id>/, never overwrites
```

See [guide/setup.md](guide/setup.md). Run the tests with `uv run pytest`.

## License

Apache-2.0. Built on [NautilusTrader](https://nautilustrader.io) (LGPL-3.0).

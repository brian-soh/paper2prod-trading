# Writing a strategy

You write each strategy yourself, from the paper's spec. Paper2Prod runs it on the catalog with
IBKR costs and records every run.

## Starting from the template

Once a paper's spec passes the spec check (see [research-library.md](research-library.md#the-spec-check)),
create its folder from the template, on the paper's page or with:

```bash
uv run p2p strategy new gao2018 --symbol SPY --id gao2018-long
```

You get `strategy.yaml` and a `strategy.py` with the spec copied in as comments and an empty
`on_bar` for your signal. [examples/gao2018-demo](../examples/gao2018-demo) is a finished one.

## Where strategies live

One folder per strategy, holding `strategy.yaml` and the Python code:

```
strategies/                 # research.strategies_path: yours, gitignored
  gao2018-long/
    strategy.yaml
    strategy.py
examples/                   # the repo's demo strategies (demo: true)
```

`strategies/` is gitignored so your strategies stay out of the public repo. Point
`research.strategies_path` at a private repo to version them: every run records that repo's
commit and a hash of the strategy folder's files, whether it's a repo or not.

## strategy.yaml

```yaml
id: gao2018-long            # unique; lowercase letters, digits and dashes
paper_id: gao2018           # the library paper it replicates (optional)
demo: false                 # demo strategies can never be promoted
entry: strategy:GaoLong     # <python file in this folder>:<class>
config: strategy:GaoConfig  # <python file>:<config class>
symbol: SPY
params:                     # defaults; override per run with --param name=value
  lookback: 30
search:                     # optional: what the Gate 1 fit tries (at most 50 combinations)
  lookback: [20, 30, 60]
paper_version:              # optional: the paper's own rules, for the Replication test
  params: {long_only: false}
benchmark_window:           # optional: the report's buy-and-hold window (else inferred)
  start: close-30
  end: close-6
```

`search` lists values for params already in `params`. Validation runs every combination and
keeps the best, and the deflated Sharpe counts each one, so try only what the paper gives you
reason to. `paper_version` overrides params for a run in research-only *replication mode*, where
`sell` may open a short; check `self.replication_mode` before shorting. See [validation.md](validation.md).

## The code

Subclass `Paper2ProdStrategy` and `Paper2ProdConfig`. Take signals in `on_bar`, and place orders
only through `buy`, `sell` and `flatten`:

```python
from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class GaoConfig(Paper2ProdConfig, frozen=True):
    lookback: int = 30


class GaoLong(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.minutes = 0

    def on_bar(self, bar):
        if self.session is None:
            return
        self.minutes += 1
        if self.position == 0 and ...:  # your signal
            self.buy(self.affordable_shares())
```

What the base class gives you:

| | |
|---|---|
| `self.session` | Today's session date, or `None` outside one |
| `self.position` | Shares held |
| `self.available_cash` | Settled cash not reserved by working buys |
| `self.affordable_shares(limit=None)` | Most shares a buy could take now, fees included |
| `buy(shares, limit=None)`, `sell(shares, limit=None)` | Market, or limit (a day order). Return `False` when a guard blocks the order |
| `flatten()` | Cancel working orders and sell everything at market |
| `on_ready()`, `on_session_open(session)` | Hooks for setup |
| `self.session_open`, `self.session_close`, `self.flatten_at` | Today's open, close and flatten time (UTC datetimes) from the exchange calendar, early closes included; `None` outside a session |
| `record(name, value, on_price=False)` | Log a signal's value for the run's chart (see below) |

A strategy can be more than one file: put `helper.py` beside `strategy.py` and import it with
a relative import, `from .helper import ...`. Every file in the folder is part of the code hash a
run records, data files included.

Don't assign to names NautilusTrader's `Strategy` already uses (`self.log`, `self.clock`,
`self.cache`, `self.portfolio`, `self.id`): they are read-only, and the error is not obvious.

Override `on_ready` rather than `on_start`. If you do override `on_start` or `handle_event`, call
the base class's version first.

## The guards

They can only block or flatten, never add an order:

- **Long only:** a sell can't exceed the shares held, minus sells already working.
- **Settled cash:** a buy can't cost more than settled cash. Sale proceeds settle T+2 for trades
  before 2024-05-28 and T+1 from then on, counted in exchange sessions on which banks are open:
  Columbus Day and Veterans Day are trading days, but nothing settles on them.
- **Hours:** buys from the open to flatten time, sells until the close, from the exchange
  calendar.
- **Today's price:** a market order waits for a quote stamped at or after today's open. In
  `on_session_open` the newest quote can still be yesterday's close, so a market order there is
  blocked ("no price yet"); place it on the first bar, or use a limit.
- **Flatten time:** working orders are cancelled and any position is sold at market. Each one is
  counted in the run, because a strategy should flatten itself.

## Signals on the chart

Call `record` wherever you compute a signal, and the run's chart shows it under the price, on
the same time axis as the buys and sells:

```python
def on_bar(self, bar):
    z = self.zscore(bar)
    self.record("zscore", z)  # its own panel under the price
    self.record("vwap", self.vwap, on_price=True)  # drawn over the price line
    if self.position == 0 and z > self.config.entry:
        self.buy(self.affordable_shares())
```

- It logs the value at the current time. It only writes to the log: it can't place, change or
  block an order.
- Names start with a letter, use letters, digits, `_`, `.` or `-`, and are at most 40
  characters. A signal stays where you first put it: on the price or in its own panel.
- `None` (or NaN) leaves a gap in the line.
- Values are saved to `data/runs/<run-id>/signals.parquet` (`ts`, `name`, `value`, `on_price`).
  Paper trading will use the same log to check that signals match the backtest (Gate 2).

The chart is on the run's page in the research app (`uv run p2p app`, then **Runs**). It
shows one session at a time: the 1-minute close, a ▲ at each buy fill and a ▼ at each sell,
the flatten time, and each signal. Below it are that session's fills and the run's daily
equity; click a day to open it. Prices come from the catalog the run used. If that catalog has
changed since, the chart says so.

## Fills

Signals come from 1-minute bars; orders fill against the 1-minute quotes. An order placed on a
bar fills at the quote stamped at that bar's close: buys at the ask, sells at the bid. Shares
beyond the size shown at the ask fill one tick worse, however many there are: fine at a small
account's size, but it understates the cost of an order much larger than the quote. There is
no delay between the bar's close and the fill, so a result that depends on trading that exact
quote will look better here than live. See
[config-reference.md](config-reference.md#cost-levels) for what each cost level charges.

## Running

```bash
uv run p2p backtest run gao2018-long --data synthetic --costs 1x
uv run p2p backtest run gao2018-long --data real --param lookback=60
uv run p2p backtest runs --strategy gao2018-long
uv run p2p backtest show <run-id>
```

Runs on synthetic data are marked SYNTHETIC everywhere. A strategy's first completed run on
real data moves its paper to **Backtested**. Every run is kept, failed ones too, because
Gate 1's deflated Sharpe counts every variant you tried.

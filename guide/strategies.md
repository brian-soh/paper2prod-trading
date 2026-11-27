# Writing a strategy

You write each strategy yourself, from the paper's spec. Paper2Prod runs it on the catalog with
IBKR costs and records every run.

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
```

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
        if self.position == 0 and ...:      # your signal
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

Override `on_ready` rather than `on_start`. If you do override `on_start` or `handle_event`, call
the base class's version first.

## The guards

They can only block or flatten, never add an order:

- **Long only:** a sell can't exceed the shares held, minus sells already working.
- **Settled cash:** a buy can't cost more than settled cash. Sale proceeds settle T+2 for trades
  before 2024-05-28 and T+1 from then on, counted in exchange sessions. (Banks close on a couple
  of days the exchange opens, so cash can come back one day early on those days.)
- **Hours:** buys from the open to flatten time, sells until the close, from the exchange
  calendar.
- **Flatten time:** working orders are cancelled and any position is sold at market. Each one is
  counted in the run, because a strategy should flatten itself.

## Fills

Signals come from 1-minute bars; orders fill against the 1-minute quotes. An order placed on a
bar fills at the quote stamped at that bar's close: buys at the ask, sells at the bid. Shares
beyond the size shown at the ask fill one tick worse. See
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

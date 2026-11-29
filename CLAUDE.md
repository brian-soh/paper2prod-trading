# Paper2Prod

Open-source (Apache-2.0), fork-and-configure intraday trading platform on NautilusTrader: research papers → specs → backtests → gated paper trading → automated IBKR live trading in a cash account. Scope: IBKR only. US stocks and ETFs, long only, under cash-account rules; and spot forex, long and short, under margin rules, on the paper account only.

## Read before working
`docs/` is local only (gitignored), so clones of the public repo won't have it.
- `docs/plan.md`: the project plan: decisions, constraints, Gate 1/2/3 rules, risk controls, milestones and roadmap.
- `docs/ui-spec.md`: what to build for the UI, the build order, design tokens and data contracts.
- `docs/ui/mockups/*.dc.html`: the screen mockups. Read them for layout and copy. Their numbers are sample data.
- `guide/`: public docs for cloners (research library format, config reference).

## How we work
- Milestone by milestone. Propose the design, wait for the user's approval, build only that milestone, then stop for review. Don't start the next milestone unasked.
- Don't commit or push until the user has reviewed the milestone.
- Tooling: `uv run pytest`, `uv run ruff check`, `uv run ruff format`. Python 3.12; NautilusTrader is pinned to 1.230.0.

## Rules that override everything else
- No AI features in the product.
- The risk layer and the monitor can only block, shrink, pause, cancel or flatten. Nothing in the monitor raises risk.
- Only the user passes a gate. Every promotion is typed, confirmed, noted and logged.
- Stocks, cash account: buys use settled cash only, per currency. No short sales. `account_type: margin` stays rejected until margin is built.
- Forex is paper only. Its rules live in their own `forex:` config sections and in `src/paper2prod/fx/`; nothing a forex setting does can loosen a stock rule, and `strategy.py`, `risk.py` and `settlement.py` are the stock rules. Live forex needs a margin account with IBKR's Leveraged Forex permission, and is not built.
- PAPER and LIVE are visually distinct on every screen. Live is never the default. Live needs all three keys: a Gate 2 promotion, `P2P_ENV=live`, and `live.enabled: true` with the account ID typed in config.
- Money is `Decimal`. Session times come from an exchange calendar, never hard-coded.
- Personal values (timezone, currency, account, usernames, limits, capital) come from config, never from code.
- Never commit: `docs/`, `local/`, `library/`, `data/`, `.env`, `config/settings.yaml`/`costs.yaml`/`risk.yaml`, real market data or paper PDFs. Check `git status` before every commit; the repo is public.
- IBKR credentials live in environment secrets, never in the repo.
- Don't implement any paper's strategy outside `examples/`; the user writes those. Demo strategies (`demo: true`) and reports on synthetic data can never be promoted.
- `config/risk.yaml` ships blank. Ask before choosing values the plan leaves open: risk limits, sizing capital, cash shares, alert channel, monitor login.
- Seed lists are built from their actual source, never from memory. Import only titles, links and asset classes, never performance figures.

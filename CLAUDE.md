# Paper2Prod

Personal intraday trading system on NautilusTrader: research papers → specs → backtests → gated paper trading → automated IBKR live trading in a cash account.

## Read before working
`docs/` is local only (gitignored), so clones of the public repo won't have it.
- `docs/plan.md` — the project plan: decisions, constraints, the Gate 1 tests, risk controls and roadmap.
- `docs/ui-spec.md` — what to build for the UI, the build order by phase, design tokens and data contracts.
- `docs/ui/mockups/*.dc.html` — the screen mockups. Read them for layout and copy. Their numbers are sample data.

## Rules that override everything else
- No AI features in the product.
- The risk layer and the monitor can only block, shrink, pause, cancel or flatten. Nothing in the monitor raises risk.
- Only the user passes a gate. Every promotion is typed, confirmed, noted and logged.
- Cash account: buys use settled cash only, per currency. No short sales.
- PAPER and LIVE are visually distinct on every screen. Live is never the default.
- Money is `Decimal`. Session times come from an exchange calendar, never hard-coded.
- IBKR credentials live in environment secrets, never in the repo.
- Ask before choosing values the plan leaves open: Gate 2/3 rules, risk limits, sizing capital, frontend stack.

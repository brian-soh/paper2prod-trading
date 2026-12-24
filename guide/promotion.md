# Gate 1: promoting a strategy

Promotion is your decision to move a strategy from **Backtest** to **paper trading** on your
IBKR paper account (real-time data, simulated fills, no real money). Only you pass a gate:
nothing in Paper2Prod promotes anything by itself.

A promotion records your decision, and pins exactly what the paper node will run. Promoting
starts nothing by itself: you start the node, and it begins in shadow mode (see
[node.md](node.md)).

## Before you can promote

- A **finished validation** that can count toward Gate 1: real data, not a demo, not `--quick`,
  and the strategy's latest one (a `--quick` run made after the full one counts as the latest,
  so the full one has to be run again). See [validation.md](validation.md). Its scorecard in the runs log must also
  match the `result.json` the validation wrote in `data/validations/<id>/`, so keep that folder.
- **Unchanged code.** The strategy folder must hash the same as when it was validated, and the
  platform code a run uses (`src/`, `pyproject.toml`, `uv.lock`) must be committed and unchanged
  since the validation's commit. Commits that touch only docs don't count. Change the code, and
  you validate again.
- **Your risk values** in `config/risk.yaml`: `account.sizing_capital` and the strategy's
  `cash_share`, and cash shares totalling at most 100% across promoted strategies. The file
  ships blank; see [config-reference.md](config-reference.md#riskyaml).

## Promoting

In the app, open the strategy's report and choose **Open Gate 1 review**, or run:

```bash
uv run p2p promote <strategy-id>            # asks for each step
uv run p2p promotions                       # every promotion and revoke, and a history check
uv run p2p promote <strategy-id> --revoke --note "why"
```

The review shows the evidence from the report and the paper trading setup. To promote you:

1. tick an acknowledgement for **every test that didn't pass** (each partial and each fail,
   in its own words);
2. write a note saying why;
3. type the strategy ID.

The Promote button stays disabled until all three are done, and the server checks them again.

## What gets recorded

One line in `data/promotions.jsonl` (append-only, gitignored), mirrored in the runs log:
the time, the gate and stages, the strategy and paper, the validation, the report file and its
sha256, the pinned git commit and strategy code hash, the gate rules version, each result you
acknowledged, your note, and the setup (sizing capital, cash share, auto-pause drawdown).

Each line carries the sha256 of the line before it, and the runs log keeps the hash of every
line as it was appended. If a line is edited, removed, reordered or added by hand, or the file
is deleted, the two no longer agree: `p2p promotions` says so, nothing counts as promoted and
nothing more can be promoted or revoked until both are restored from the same backup. So back
up `data/promotions.jsonl` and the runs database (`research.db_path`) together.

The paper moves to **Paper trading** in the library, and the strategy to the Paper trading
column of the Pipeline. Revoking needs only a note: it lowers risk, so it never needs the full
review. It moves both back.

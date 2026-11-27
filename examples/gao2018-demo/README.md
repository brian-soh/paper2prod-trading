# gao2018-demo (DEMO)

A worked example of Paper2Prod: a long-only version of the market intraday momentum idea,
run on synthetic data. `demo: true`, so it can never be promoted.

Paper: Lei Gao, Yufeng Han, Sophia Zhengzi Li and Guofu Zhou, "Market intraday momentum",
*Journal of Financial Economics* 129(2), 394–414 (2018),
[doi:10.1016/j.jfineco.2018.05.009](https://doi.org/10.1016/j.jfineco.2018.05.009).

```bash
uv run p2p data synth --effect 0.5                        # synthetic SPY with the effect planted
uv run p2p backtest run gao2018-demo --data synthetic
uv run p2p data synth --effect 0                          # no effect planted
uv run p2p backtest run gao2018-demo --data synthetic
uv run p2p spec check --file examples/gao2018-demo/spec.yaml
```

With the effect planted, the demo should make money. With none, it has no edge, yet a single
run can still look good or bad by luck: on our checks, six seeds of a year each ranged from
about -7% to +8%. Telling the two apart is the job of the Gate 1 tests (M5), not of one
backtest.

Open the runs in the research app (`uv run p2p app`, then **Runs**) to see each buy and sell,
and the `first_half_hour_ret` signal, on the chart.

- `strategy.py`: the code, using only the base class's `buy`, `sell`, `record` and the
  session times (`session_open`, `session_close`, `flatten_at`).
- `spec.yaml`: the spec, in our own words, with no citations or figures from the paper. Your
  own specs cite the page and exact sentence for each field.

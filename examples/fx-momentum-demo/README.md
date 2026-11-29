# fx-momentum-demo

A worked example of a **forex** strategy. It is a demo: it runs on synthetic data and can never
be promoted. See `guide/forex.md` for the forex rules and settings.

```sh
uv run p2p data fx-synth --start 2024-01-01 --end 2024-06-28 --effect 3
uv run p2p backtest run fx-momentum-demo --data synthetic --costs none
```

Forex needs its `forex:` values set in `config/settings.yaml` first (the commands name any
that are missing), and `costs.yaml`'s `forex:` section for cost levels `1x` and `2x`.

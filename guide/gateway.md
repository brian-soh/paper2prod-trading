# IB Gateway for the IBKR paper account

Phase 2 trades promoted strategies on your **IBKR paper account**: real-time data, simulated
fills, no real money. Everything talks to IBKR through IB Gateway, which runs in a Docker
container built from this repo, never from a third-party image, and is signed in by IBC.

The commands here only connect, check and run the order test. Trading is the node's job: see
[node.md](node.md).

## What you need

- **An IBKR paper account login.** In IBKR's Client Portal: Settings → Paper Trading Account.
  It has its own username and password, separate from your live login.
- **A second IBKR username** for IBKR Mobile (`ibkr.manual_username` in settings), the kill
  switch's last resort. Never sign in to IBKR Mobile with the paper or bot username: IBKR allows
  one session per username, so it would knock IB Gateway off.
- **Real-time data**, for trading but not for this check: IBKR requires US$500 in equity for
  real-time data. Subscribe as a non-professional and share the subscription with the paper
  account (Settings → Paper Trading Account → share real-time market data). Until then,
  `check` reports *delayed* data.
- **Docker Desktop**, running. On Apple Silicon, turn on *Use Rosetta for x86_64/amd64
  emulation* (Settings → General): IBKR ships Gateway for Linux x86-64 only.

## Setup

```bash
cp -n .env.example .env            # or, if you have one, add TWS_USERID_PAPER and
                                   # TWS_PASSWORD_PAPER to it; then type your paper login
uv run p2p gateway pin             # downloads the installer and IBC, shows sha256s, asks first
uv run p2p gateway build           # builds the image; checksums must match versions.lock
uv run p2p gateway up              # starts it on 127.0.0.1:4002
uv run p2p gateway status          # wait until 127.0.0.1:4002 answers (1-2 minutes)
uv run p2p gateway check           # account, settled cash, positions, SPY, a day of bars
uv run p2p gateway order-test      # one 1-share limit buy at half the price, then cancelled
```

`.env` is gitignored. The login goes from it into the container's environment, and from there
into IBC's config file in memory (`/tmp`, a tmpfs). It is never in the image, the repo or a log.

Set `ibkr.paper.restart_time` in `settings.yaml` (HH:MM in your `display_timezone`): IBC restarts
Gateway at that time each day, as IBKR requires. `ibkr.paper.account_id` (your `DU...` paper
account ID) is optional; when set, `check` and `order-test` confirm IBKR reports that account.

## Using Trader Workstation instead

The platform can also connect through Trader Workstation (TWS) on this machine, signed in to your
paper account, with no container:

1. In TWS: File → Global Configuration → API → Settings. Tick *Enable ActiveX and Socket
   Clients* and set *Socket port* to 7497. Leave *Read-Only API* ticked for the checks; orders and
   the kill switch need it unticked.
2. In `config/settings.yaml`, set `ibkr.paper.port: 7497`.

Use one or the other: IBKR allows one session per username, so signing in to IB Gateway with the
same username disconnects TWS. TWS also needs you to sign in yourself, where IBC signs in to
Gateway for you.

## Pinning

IBKR's *stable* Gateway installer keeps the same URL across versions, so the image pins what it
was built from in `docker/ib-gateway/versions.lock`: the base image's digest, Gateway's version
and installer sha256, and IBC's version and zip sha256. `p2p gateway pin` writes it after you
confirm each value (you read the version off IBKR's download page). When IBKR updates the
stable installer, the build fails on the checksum until you pin again, so nothing changes
under you unseen. The lock holds versions and checksums only, so it's committed.

## Safety

- The API is published on **127.0.0.1:4002 only**, never your network.
- Settings refuse any host but this machine, any port but `4002` and `7497` (Trader
  Workstation, above), and any `ibkr.live` block (live trading is phase 3).
- `order-test` refuses unless IBKR reports only paper accounts (IDs starting `DU`), asks first,
  prices the order at half the last price so it can't fill, cancels it, and sends a global
  cancel if the cancel isn't confirmed.
- Every line of output is labelled PAPER.

## Troubleshooting

- `uv run p2p gateway logs` shows IBC's log, including the login steps (never the password).
- *Nothing answers on 127.0.0.1:4002*: the container isn't up yet, or is still logging in.
- *Existing session detected*: someone signed in with the same username elsewhere (TWS, the
  Client Portal or Mobile). Use the second username for those.
- *Delayed data*: expected until real-time data is subscribed and shared with paper.

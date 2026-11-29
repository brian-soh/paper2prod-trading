# The monitor

`uv run p2p monitor` is a small web app for watching the paper node and stopping it: today's
result, settled cash, positions, orders, events, a halt button and the kill switch. One page
works on a desktop and on a phone.

It is its own process. It reads the files the node, the kill script and the alerter write, and
never touches the trading process. If the monitor crashes or is slow, trading is unaffected.

## Start it

1. In `config/settings.yaml`:
   ```yaml
   monitor:
     hostname: null                # this machine's tailnet name, for phone access (below)
     port: 8100                    # for this machine's own browser
     serve_port: 8101              # only for `tailscale serve`
     allowed_users: []             # the Tailscale logins allowed in from the tailnet
     heartbeat_stale_seconds: …    # yours to choose; the monitor refuses to start while unset
   ```
2. `uv run p2p monitor`, from the project folder, then open `http://127.0.0.1:8100/paper` on
   this machine.

## Reach it from your phone

The monitor listens on `127.0.0.1` only. [Tailscale Serve](https://tailscale.com/kb/1312/serve)
publishes it over HTTPS inside your own tailnet.

1. Install Tailscale on this machine and your phone, signed in to the same tailnet, with
   HTTPS certificates enabled for the tailnet.
2. Set `monitor.hostname` to this machine's full tailnet name (it ends in `.ts.net`) and
   `monitor.allowed_users` to your Tailscale login, e.g. `[you@example.com]`.
3. Restart the monitor, then `tailscale serve --bg 8101` (the **serve port**, not 8100), and
   open `https://<that name>/paper` on the phone. `tailscale serve status` shows it;
   `tailscale serve reset` turns it off.

**There is no login yet. Being an allowed user on your tailnet is the key.** Anyone holding one
of your unlocked devices, signed in as you, can press every button. All but two of those
buttons only reduce risk; see below.

How the two ports differ:

- **Port 8100** is for this machine only. It refuses anything that arrived through a proxy, so
  it can't be published by mistake.
- **Port 8101** exists only for `tailscale serve`. Every request on it must carry the
  signed-in Tailscale user that Serve adds, and that user must be in `allowed_users`. Other
  people in your tailnet, devices you have shared with, and tagged devices are refused.

Do **not** use Tailscale Funnel, which publishes to the public internet. A Funnel request
carries no Tailscale user, so the serve port refuses all of them.

## What it can do

| Button | What happens | Confirmation |
|---|---|---|
| Halt new entries | The node stops opening positions for the session | none |
| Pause (a strategy) | That strategy stops opening positions | none |
| Kill switch: halt and cancel | Halt, and cancel every working order | hold 2 seconds |
| Kill switch: halt, cancel and close all | The node flattens everything | hold 2 seconds |
| Kill switch: out-of-band kill | Starts the kill script (see [kill.md](kill.md)) as its own process | hold 2 seconds |
| Acknowledge alerts | Stops critical alerts repeating | none |
| Resume (an auto-paused strategy) | Lifts the auto-pause | the strategy ID typed out, and a note |
| Clear a reconciliation mismatch | Lets the next session start | a note |

The last two are the only actions that lift a block. Everything else can only stop things.
There is no way to enter an order, change a limit or a size, switch between shadow and paper
orders, promote a strategy, lift a halt or lift a manual pause: those are config and the
command line on this machine.

Every action is written to `data/monitor/actions.jsonl` with the Tailscale user, and the same
name is on the command in the node's event log.

The node answers each command within a second or two; the page shows "Waiting for the node…"
until it does. If the node isn't answering, the node buttons say so at once and queue nothing:
use the out-of-band kill, which is never disabled. A cancel, flatten or resume that the node
only gets to read more than a minute late is refused, so a node that was stuck can't act on
an old instruction; a halt or pause is honoured however late.

**The kill sheet.** Hold the button for two seconds, or press it twice within five seconds
(for a screen reader or switch, which can't hold). After an out-of-band kill the sheet shows
"waiting for its report", then that kill's own step-by-step report. If no report appears
within a minute it says so, shows what the kill script printed, and tells you to assume it did
not finish. An older kill's report is always labelled as an earlier one.

## Reading the screen

- **The band at the top** is violet and says PAPER on every page, with the masked account,
  the gateway port and your sizing capital. A shadow session adds "SHADOW: nothing is sent to
  IBKR". There is no live page.
- **Old numbers never look live.** The page always shows when its numbers were taken. If the
  node's heartbeat is older than `heartbeat_stale_seconds`, or the node is beating but its
  figures have stopped updating, the page says so, dims every number and labels it "as of". A
  node that is starting up or shutting down gets five minutes before it counts as silent. If
  the monitor itself stops answering, the page notices and dims too. After the close it shows
  the last session's summary. If the last session never closed (the node died), a red banner
  says so and tells you to check IBKR.
- **"No data" is not zero.** A missing or unreadable file is shown as missing.
- **Signal match and average slippage** on a strategy card read "from Gate 2" until Gate 2 is
  built.

`/ops` shows the last pre-open checks, the last reconciliation, the kill layers, your risk
limits (read-only, from `risk.yaml`), the alerter's status, and whether the session's event
log passes its integrity check.

# Phone alerts (ntfy)

`uv run p2p alerts run` is a separate process that watches the trading node from outside and
sends alerts to your phone through [ntfy](https://ntfy.sh). Run it beside the node. Because it
is its own process, it can tell you when the node has died.

## Set up

1. Install the ntfy app and subscribe to a topic with a long random name. On the public
   server, **anyone who knows the topic can read your alerts**, so treat it like a password.
2. In `.env` (never in the repo):
   ```
   NTFY_SERVER=https://ntfy.sh      # or your own server
   NTFY_TOPIC=<your topic>
   NTFY_TOKEN=                      # only if your server needs one
   NTFY_ACK_TOKEN=                  # only if posting to <topic>-ack needs a token (see below)
   ```
3. In `config/settings.yaml`, both yours to choose (the alerter refuses to start while unset):
   ```yaml
   alerts:
     heartbeat_critical_seconds: …   # silence from the node, during a session, before an alert
     critical_repeat_seconds: …      # how often a critical alert repeats until acknowledged
     max_messages_per_day: null      # optional: your server's daily limit (ntfy.sh: 250)
   ```
4. `uv run p2p alerts test` sends one alert of each level.

## What is sent

| Level | Sent for | How |
|---|---|---|
| Critical | Heartbeat lost, gateway down, kill fired, reconciliation mismatch, daily loss halt, failed pre-open checks, an order the gate dropped, not flat after flatten time, a node error | Highest priority; repeats until acknowledged |
| Warning | A risk block, an auto-pause, delayed data | Normal |
| Info | Fills, the daily result | Silent |

Messages name the strategy, symbol, shares, price and result. They never carry your account
ID: every message is filtered for anything shaped like one before it leaves the machine.

## Acknowledging a critical alert

Each critical alert has an **Acknowledge** button. Tapping it posts the alert's ID to a second
topic (`<your topic>-ack`), which the alerter reads, and the repeats stop. From the laptop,
`uv run p2p alerts ack` acknowledges every open alert.

"Heartbeat lost" and "gateway down" also stop by themselves when the node or the gateway
comes back. Each outage is its own alert, so acknowledging an old one never silences a new one.

**What someone who knows your topic can do.** On a server without access control they can
read your alerts, and silence one critical alert at a time by posting its ID to the ack
topic. They cannot silence everything with one post (only `p2p alerts ack` on this machine
can), and they cannot reach the node, the kill script or your account. Use a long random
topic, or your own server with access control.

**Tokens.** `NTFY_TOKEN` is used to send and to read acknowledgements, and is never put inside
a notification. If your server needs a token for the Acknowledge button too, create one that
can only write to `<topic>-ack` and set it as `NTFY_ACK_TOKEN`: that one travels inside each
critical notification, so it must not be able to do anything else.

## Things to know

- The first time it runs, the alerter doesn't replay old events. After that it remembers where
  it was, so a restart sends nothing twice.
- If ntfy can't be reached, alerts wait and are sent when it can. The node and the kill script
  never wait for ntfy.
- If the alerter itself isn't running, nothing is sent. `uv run p2p alerts status` shows its
  last pass and what is unacknowledged.
- The public ntfy.sh server limits messages per day; every repeat counts. A short repeat
  interval can use the allowance up during a long outage. Set `max_messages_per_day` and,
  near the limit, info and warning alerts stop so that critical ones still get through.
- Critical alerts are sent first. More than three info or warning alerts of one kind at once
  (a strategy blocked in a loop, a burst of fills) go out as a single message with a count.
- While the node is starting up or shutting down nothing ticks; the alerter allows five
  minutes for that before calling the heartbeat lost.
- If no node is started at all on a trading day, nothing raises an alert yet. Scheduled starts
  and their supervision arrive with the always-on machine (M13).
- The kill script sends "kill fired" itself as well, in case the alerter is down.

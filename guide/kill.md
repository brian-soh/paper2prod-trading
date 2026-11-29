# The kill script

`uv run p2p kill` is the second kill layer: it cancels every order in the IBKR **paper**
account and closes the trading node's positions, without needing the node.

| Layer | Use it when | How |
|---|---|---|
| 1. The node | the node is healthy | `p2p node halt`, `p2p node flatten-all` |
| 2. The kill script | the node is frozen, crashed or looping | `p2p kill` |
| 3. IBKR Mobile | the gateway, the machine or the network is down | by hand, with your second username (`ibkr.manual_username`); the bot's username would disconnect the gateway |

## Why it still works when the node doesn't

- It is its own process with its own IBKR client ID (`ibkr.paper.client_ids.kill`).
- It loads neither the node nor NautilusTrader, and it doesn't read the node's state.
- It reads one small file the node writes at every start: the symbols the node trades, each
  with the IBKR contract ID of the listing it trades (`data/node/paper/kill-symbols.json`).

## What it does

1. Leaves a marker for the node (see below). If the marker can't be written, the kill goes on
   and says so.
2. Connects. If the gateway is logged in to paper accounts only, it sends the **global cancel**
   at once: every open order, whichever client placed it. A wrong or missing account ID in
   your settings doesn't hold the cancel back; it only stops the closing. If the gateway
   reports any live account, nothing is sent at all.
3. Waits for the open orders to clear.
4. Closes each stock position **in a contract the node trades**, in whatever currency, with a
   market order opposite to the position and exactly its size (a short is bought back). The
   order names the exact contract IBKR reported the position in, never one built from the
   symbol's name. Just before each order it reads the open orders and the position again.
5. Waits for the fills. A closing order that didn't fill is cancelled, not left to fill later.
6. Reads the positions once more and prints each step. Anything still held, or a position
   that changed sign, is listed as left. The report is saved under `data/node/paper/kills/`;
   `p2p kill --last` shows it.

It can only cancel orders and reduce positions.

**The marker and the node.** The node reads the marker on every order.

- After a kill that closes positions, the node sends **no orders at all** for the rest of the
  day, sells and its own flatten included. The kill script is doing the closing, and the node
  doesn't see those fills, so a sell of its own could sell the same shares twice.
- After `--cancel-only`, the node only stops buying, and still flattens what it holds.
- A node started later the same day comes up halted.

**One race it can't rule out.** If a node is still running, an order of its own can reach IBKR
in the instant between the kill's last check and its closing order. The final position read
catches the result and the kill reports INCOMPLETE; close what is left in IBKR.

| Option | Effect |
|---|---|
| `--cancel-only` | Cancel every order; close nothing. |
| `--all` | Close every stock position in the paper account, not only the node's symbols. |
| `--yes` | Don't ask for confirmation. |
| `--self-test` | Only check that the kill script can connect. |
| `--last` | Show the last kill's report. |

## What it leaves alone, and says so

- A position in a symbol that still has an open order after the cancel: a second sell beside a
  working one could take the account short.
- A position that changed between the kill's reads: something else is still trading it.
- The same symbol in a different listing from the one the node trades (another currency or
  exchange): that isn't the node's position. If the node's contract isn't on record and the
  symbol is held in more than one listing, none is closed.
- Positions that aren't stocks, fractional positions, and anything in another account.
- Positions outside the node's symbols, unless you pass `--all`.
- If the node's symbol list can't be read, it cancels everything, closes nothing, and tells
  you to run `p2p kill --all`.

Run it from the project folder. From anywhere else it still cancels, but it can't find the
node's files, and it warns that a running node has not been told to stop.

If an earlier kill or check is hung and still holds the kill's client ID, it connects on a
spare one.

Outside market hours the closing orders are placed but won't fill; the report lists them as
left. A kill that didn't finish everything exits with an error and says "INCOMPLETE".

## The self-test

Before every session the node runs the kill script's self-test on the kill client ID: it
confirms the account and reads the open orders and positions. It reads only; it sends no
cancel and no order. If it fails, the node doesn't start. `p2p kill --self-test` runs it on
its own.

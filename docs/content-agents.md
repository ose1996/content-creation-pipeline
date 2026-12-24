# Content agents: the punch card

A second system beside the current pipeline. Agents pick, edit and review clips; Ose approves; a private Postgres
database decides what may happen next. It does not touch the current pipeline, its data, Notion or Metricool.

Built so far: **phase 1**, the punch card, and **phase 2**, the listener that starts agents. There are no real agents,
no Telegram and no posting yet.

## Set up

Needs [Postgres.app](https://postgresapp.com) with PostgreSQL 18 in `/Applications` (2.9.7 runs on macOS 12; the app
itself does not need to be opened), and Python 3.15.

```sh
uv venv --python 3.15 .venv && uv pip install --python .venv/bin/python -r cards/requirements.txt
bin/cards setup
bin/cards listener start
bin/cards doctor
```

`setup` creates `~/.content-agents` (owner-only): the database, one password per role, and logs. The database listens
on a private socket there, not on the network. The listener starts at login and starts the database.

After pulling a new version: `cards listener stop`, `cards setup`, `cards listener start`.

## Use

| Command | Does |
|---|---|
| `cards status`, `cards show 12`, `cards legend` | What every card is waiting for; one card's history; the seven steps |
| `cards brief brief.txt` | Shows what it understood, then saves after you confirm |
| `cards add video.mov` | Receives a video |
| `cards approve 12`, `hold`, `drop 12 "why"`, `undo 12` | Your decisions. `--version 2` refuses if the card has moved on |
| `cards redo 12 "what is wrong" --scope copy` | Sends it back. Scope is `edit` (default), `copy` or `both` |
| `cards resolve 12 "feeling"` | Answers a question or unsticks a card |
| `cards retry 3` | Gives source 3 back to the Producer after it failed twice |
| `cards listener start`, `stop`, `status`, `log -f` | The background listener. `stop` lasts until you start it again |
| `cards doctor` | Checks the machine |

The agents' commands (`job`, `pick`, `done`, `punch`, `ask`, `decide`) do nothing without a run token.

## How the rules are kept

`cards/migrations/0001_punch_card.sql` holds the tables and every rule. No login can write to a table; each may only
call its own functions, which lock the card, check the rules, and write the punch and its event together. Who is
acting comes from the run token or the database login, never from the caller. Punches, reversals, events and briefs
can't be edited or deleted.

Where the brief left room, this is what was built:

- **A copy or both redo reopens step 2.** Copy is part of step 2's proof, so the Producer punches it again with the new
  copy. The moment stays the same, and for `copy` the finished video carries forward.
- **A third redo from the checks or the Critic isn't recorded as a redo.** The card becomes stuck with the Producer,
  who drops it, replaces it, or sends it on. Sending is recorded as `sent_anyway`, not as a Critic pass.
- **Two extra events:** `copy.revised` (new copy is in; the Editor or the checks are next) and `card.stuck` (waiting for
  the Producer or the system).
- **A card is pinned to the brief its Producer run was started with,** which is the brief that Producer read.
- **You can drop a card at any step,** also a stuck one. Undoing that puts it back as it was.
- **Posting is off in the database itself** (`settings.posting_enabled`). While it is off, no post can be started.

## The listener

`cards/listener.py` has no AI in it. The database is the queue: each event waits there until it is dealt with, and a
notification only wakes the listener, which also looks on start, after a reconnect and every 30 seconds.

- **What to start comes from the card as it is now,** not from the event. Only a card's newest event counts, so an old or
  repeated event finds nothing to do. Claiming an event and starting its run is one database transaction.
- **A run succeeded if the card no longer needs that agent,** also if the agent crashed after punching.
- **Otherwise it is tried once more** with a new token. After a second failure the card waits for you, with the reason.
  `cards resolve` lets it try again. A failed source shows in `cards status` and uses `cards retry`.
- **At the time limit** the agent and everything it started are ended.
- **Stopping the listener, or it dying, doesn't count against an agent.** Its work goes back in the queue. After six
  starts for one event it goes to you, so nothing loops forever.
- **A Producer that finds nothing says so** with `cards done "why"`, so it isn't taken for a failed run.
- **The Mac stays awake** while a run is going.

Roles are switched on in `~/.content-agents/agents.json`, which `cards/launcher.py` describes. Events for a role that is
off wait until it is on. `max_runs` is how many agents may work at once (1 if it isn't set; Ose chose 3 on 2026-12-24).
A card still has one agent at a time. Renders stay one at a time whatever the limit; phase 4 builds that queue.
Restart the listener after a change. Logs are in `~/.content-agents/logs`: `listener.log`
(rotated) and one file per run (the newest 300 are kept).

## Tests

```sh
.venv/bin/python -m unittest tests.test_cards tests.test_listener
```

They create and delete their own server in a temporary folder.

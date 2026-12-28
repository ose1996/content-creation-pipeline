# Content agents: the punch card

A second system beside the older pipeline. Agents pick, edit and review clips; the admin approves; a private Postgres
database decides what may happen next. It only reads from Drive and Metricool and never touches the older pipeline's data or Notion.

Built so far: the punch card, the listener, and **the groundwork**: the Editor, the automatic checks, the Critic, the second
look, the footage library, the library of lines, the shelf, pauses, daily results, backup and tidying after an upload. **Not built:** the
Producer (its prompt is a draft), Telegram and the Publisher. Posting is off in the database itself.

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

After pulling a new version: `cards backup`, `cards listener stop`, `cards setup`, `cards listener start`.

Editing also needs the renderer (`npm ci` in `render/`), whisper.cpp with its `small.en` model (`CARDS_STUDIO` points at the
folder that has `tools/`), a full ffmpeg (`CARDS_FFMPEG`, `bin/ffmpeg` in the data folder, or on the path), and rclone for Drive.
On a Mac with Xcode's command line tools, `cards setup` also builds a small extra check that asks the Mac's own player whether a clip
plays; nothing needs it (ADR-0011). `doctor` says what is missing.

What belongs to one creator is not in this repo. `~/.content-agents/profile.json` holds the name, which skill and rule files
each agent reads, the allowed hashtags, the Drive folders and the Metricool brand; `cards/creator/profile.py` describes it.
Its `pack` names the creator pack (ADR-0009): their video types, footage kinds, what clips open on, the topics that may only come
from certain footage, what a comparison shows and measures, and notes for each agent. `cards/creator/pack.py` describes it, and
`packs/example` (a made-up baker) is used when the profile names none.

## Use

| Command | Does |
|---|---|
| `cards status`, `cards show 12`, `cards legend` | What every card is waiting for; one card's history; the seven steps |
| `cards brief brief.txt` | Shows what it understood, then saves after you confirm |
| `cards add video.mov` | Receives a video |
| `cards approve 12`, `hold`, `drop 12 "why"`, `undo 12` | Your decisions. `--version 2` refuses if the card has moved on |
| `cards redo 12 "what is wrong" --scope copy` | Sends it back to the Editor. Scope is `edit` (default) or `copy`, which keeps the video as it is |
| `cards resolve 12 "feeling"` | Answers a question or unsticks a card |
| `cards rule "never end on a question"` | Tells the Strategist something that holds for every clip, kept word for word |
| `cards proposals`, `cards proposal 3`, `cards proposal 3 yes "why"` | The Strategist's skill changes; one with its trial; your answer (`yes`, `no`, `rollback`) |
| `cards retry 3` | Gives source 3 back to the Producer after it failed twice |
| `cards listener start`, `stop`, `status`, `log -f` | The background listener. `stop` lasts until you start it again |
| `cards shelf`, `bring-back 4 "why"` | What was set aside and why; make it after all |
| `cards footage bake`, `tag`, `lines "rye"` | The footage library; add to it; search everything that was said |
| `cards filmed 9 2026-12-06` | Your word for the day some footage was filmed, if the camera didn't write it down |
| `cards model critic claude-opus-5-6` | Shows or changes the model a role uses. Nothing else ever changes it |
| `cards resume` | Try again now, after a pause |
| `cards send 12` | Schedules a clip that was approved while posting was off |
| `cards backup`, `cards chore fetch` | Back up now; run one of the listener's jobs now |
| `cards doctor` | Checks the machine |

The agents' commands (`job`, `pick`, `done`, `punch`, `ask`, `decide`) do nothing without a run token.

## How the rules are kept

The tables are in `cards/db/migrations/` and every rule is a function in `cards/db/functions/`, one file per subject (ADR-0012);
the logins are listed in `cards/db/logins.json` (ADR-0008). No login can write to a table; each may only
call its own functions, which lock the card, check the rules, and write the punch and its event together. Who is
acting comes from the run token or the database login, never from the caller. Punches, reversals, events and briefs
can't be edited or deleted.

Where the brief left room, this is what was built:

- **The Editor writes the copy, after the edit.** It is part of step 3's proof, so every redo reopens step 3. For `copy` the
  finished video carries forward unchanged.
- **The Critic only advises.** It can say it would send a clip back, and why, but the clip always goes on to the admin. If it fails
  twice the clip goes on without a note and says so. The `verdicts` view keeps its view next to the admin's.
- **A third redo from the checks isn't recorded as a redo.** The card becomes stuck with the Producer, who drops it, replaces
  it once, or sends it on. Sending is recorded as `sent_anyway`.
- **A redo has to change something:** the video, the copy or the edit plan. The plan counts because the checks read it too: a set
  listed by mistake can be fixed without changing a frame. The Editor's hand-in tool says so while it is still working.
- **No moment twice.** A pick or shelf item that overlaps one already taken from that video is refused, so a Producer that
  starts again after a crash can't double its work.
- **The shelf.** What fits the direction but isn't good enough is set aside with a reason and gets one second look, a pass of the Producer (ADR-0010). A ready
  clip nobody answers for 3 days goes there too. `bring-back` puts it back where it was.
- **Two extra events:** `copy.revised` (new copy is in; the Editor or the checks are next) and `card.stuck` (waiting for
  the Producer or the system).
- **A card is pinned to the brief its Producer run was started with,** which is the brief that Producer read.
- **You can drop a card at any step,** also a stuck one. Undoing that puts it back as it was.
- **Posting is off in the database itself** (`settings.posting_enabled`). While it is off, no post can be started.

## The listener

`cards/runtime/listener.py` has no AI in it. The database is the queue: each event waits there until it is dealt with, and a
notification only wakes the listener, which also looks on start, after a reconnect and every 30 seconds.

- **What to start comes from the card as it is now,** not from the event. Only a card's newest event counts, so an old or
  repeated event finds nothing to do. Claiming an event and starting its run is one database transaction.
- **A run succeeded if the card no longer needs that agent,** also if the agent crashed after punching.
- **When the database turns an agent's work down on purpose,** trying again would get the same answer. The card stops at once
  with the database's reason, owned by the system, instead of counting as a crash.
- **Otherwise it is tried once more** with a new token. After a second failure the card waits for you, with the reason.
  `cards resolve` lets it try again. A failed source shows in `cards status` and uses `cards retry`.
- **At the time limit** the agent and everything it started are ended.
- **What isn't an agent's fault is a pause, not a failure:** a usage limit, an outage, being signed out, a model that isn't
  available, a full disk. The work goes back, one run tries again later, and the admin is told once. No other model steps in.
- **At most 40 AI runs a day** (`settings.daily_runs`). The admin is told once when it is reached.
- **Time the Mac was asleep is given back** to the run.
- **Dropping or shelving a clip ends its agent.**
- **Leftovers are swept.** Every process a run starts carries a tag in its environment (`cards/runtime/procs.py`). They are stopped
  when the run ends, when the listener starts and every few minutes. Only tagged ones, or children seen under a tagged one,
  are ever stopped. One of Apple's own programs that detaches within the two seconds between looks can be missed.
- **Stopping the listener, or it dying, doesn't count against an agent.** Its work goes back in the queue. After six
  starts for one event it goes to you, so nothing loops forever.
- **A Producer that finds nothing says so** with `cards done "why"`, so it isn't taken for a failed run.
- **The Mac stays awake** while a run is going.

Roles are switched on in `~/.content-agents/agents.json`, which `cards/runtime/launcher.py` describes. Events for a role that is
off wait until it is on. `max_runs` is how many agents may work at once (1 if it isn't set).
`"passes": ["second_look"]` on the Producer switches on only its second look, which is built while the rest of the Producer is not.
A card still has one agent at a time. Renders stay one at a time whatever the limit, sharing the older pipeline's lock. A dead
render's lock is cleared only if the note left with it proves it was ours. No Editor starts under 16 GB free, no render under 15.
Restart the listener after a change. Logs are in `~/.content-agents/logs`: `listener.log`
(rotated) and one file per run (the newest 300 are kept).

## The agents

`cards/agents/agent.py` runs one job: it writes what the agent may use to a folder, starts Claude Code with only that role's tools and
no shell, database login or other connection, then checks the result and punches. `agents/*.md` are the prompts. The model
asked for must be the one that answered. Each run records its model, skill versions, cost and turns.

Every model call, from an agent or from a job (`label`, `results`), adds a row to the append-only `inference` table: role, run or source,
the model asked for and the one that answered, input, output and cache tokens, cost, turns, how it ended (a pause too) and where its
whole conversation is kept. An agent's row is tied to its run by the token, so it can't be written for another. `cards usage --by role`
(or `day`, `card`, `model`; `--days 30`) adds them up.

The Producer (`agents/producer.md`, tools in `cards/agents/producer_tools.py`) can work on a video in passes (ADR-0016): picture saves
what is seen, words saves every moment that could be a clip, match gives each one footage from the same day (from the same video, or from
the library), and the review, its main run, makes each moment a card, sets it aside or drops it. Switch them on by name in `agents.json`:
`"producer": {"seconds": 3600, "passes": ["picture", "words", "match", "review", "second_look"]}`. Without `passes` it is the main run
and the second look.

The Editor works from saved word times and frames. Its drafts and finished clips are new files; a finished file never changes,
and the original is read-only. The checks (`cards/media/clip.py`) are code: sound, black or frozen picture, format, captions, the hash,
hashtags, cuts inside a sentence, actions shown whole, the opener's length and fade, that title and subheader stay on until that
fade is done (their face may lead for a moment; they then come in with the opener), and restricted topics.

On a clip whose voice is from a live, when the plan holds a viewer's
`question`, the subheader is a fixed line saying so; without one that line is refused. The text is in the profile (`live`); without it nothing changes.

A comparison (the pack's `comparison` type) makes one point with four pictures: they talk to the camera, then an older shot of the
pack's kind, the newer one, and both beside each other (`beside` on the last shot), all under their voice. They play as video on black
(`_page` in `cards/media/clip.py`) and are filmed at least the pack's number of days apart. The older one may be a photo: a video that
doesn't move, with `photo` in its details, and it always gets a slow, slight zoom and drift (`ZOOM` in `cards/media/clip.py`), here and
in any other clip. Above each stands the day it was filmed and the measurements known for that day. Title and subheader leave when the
first compared shot comes. The day is the camera's own, never the file's general one, which can be the day of an export. If the camera
wrote none, drafts are refused and the Editor asks; `cards filmed 9 2026-12-06` saves the admin's answer for everything in that video.
Footage of a kind whose day matters has no date at all until then, so it is never taken for recent. `cards measured 30 rise=9` saves
measurements, by the names in the pack, for all footage of that kind and day. Without the needed ones for that very day only the date
shows. Days and measurements in titles and captions must match them.

The first 15 seconds are planned before the first draft (`opening.json`). The check `opening` refuses more than 1 second before the first
word, 2 seconds of silence made by a cut, or 3.5 seconds of their own pause, unless an action is shown whole. The
Critic judges those seconds before it can see the rest, and `cards show` prints that as advice.

A restricted topic is only talked about in a voiceover or over footage of the kinds the pack names. The database refuses clips of a
type with that topic from anywhere else, and drafts refuse such lines as a voice. Code knows a topic by its word list, so it can miss
an unusual word. When the topic asks for it, the Editor lists every fact said or shown; `cards show` prints them for the admin to confirm.

## Telegram

A bot (`cards/interfaces/telegram.py`, plain code) sends each clip that is ready, and anything that waits for the admin, as soon as it happens.

- Setup: make a bot with @BotFather, then `cards telegram setup` asks for its token without showing it and keeps it in
  `secrets.json`. It prints a code; sending `/start <code>` to the bot connects that account, the only one it obeys. Running setup
  again disconnects it. Then `cards telegram start` (also `stop`, `status`, `log`).
- A clip is uploaded through rclone to the Drive folder in `profile.json` (`"telegram": {"clips_folder": "..."}`), checked by size and
  hash, and sent as a link anyone who has it can open, with Approve, Redo and Drop. Each version is its own file; nothing there is
  changed or deleted. A clip that can't be uploaded or sent is tried three times, then becomes an alert.
- Approve records the approval only; posting is a separate switch. Without `posting.json` or a planned post time the bot asks for one. Redo asks what to
  change (the video, only the words or both) and what is wrong; drop asks why. The words go on exactly as typed, as the admin's.
- When a video has been reviewed, a summary comes: the clips being made, what was set aside and what would rescue it, and the footage kept.
  What the Producer wants to know about something on the shelf comes as its own message: Answer gives it a second look with your words,
  No leaves it (ADR-0023). `cards telegram review 39` sends a summary again.
- A question or a stuck card comes with a link to the clip and what is wrong in plain words. It can be answered by replying to it, which sends the card on, or dropped. Work that stopped for everyone
  (signed out, the daily limit) is one message.
- Each button works once: the database records the answer together with the decision. Messages wait in the database (`messages`)
  until they are sent, so nothing is lost while the Mac is off. It only hears of what happens after it was connected;
  `cards telegram send 9` sends a clip that was already waiting.
- Anything typed that answers no message is kept for the Strategist as a rule. A proposed skill change comes with its old and new
  wording, how each clip did before and after, links to both, and Yes / No; a reply to it goes to the Strategist.

## The Publisher (ADR-0018)

While posting is off it only makes dry runs. Switch it on with the role `publisher` in `agents.json` (`{"seconds": 1800}`). After an approval it builds
what each platform would be given, checks it, and sends that as a message; `cards show 12` prints it too.

Post times are in `posting.json` in the private folder (`cards/creator/slots.py`). With it, Approve takes the next free time and says which
clips go out just before and after; "Another time" asks for one. After every 40 clips that have been up for a week, the Strategist looks at how
times and days did and may propose a change to that file. `daily` keeps a place a day for one footage kind, and `same_lesson_days` holds a clip
whose lesson was posted lately (ADR-0019).

While posting is on (`posting_enabled` in `settings`, which only the admin changes), an approval is scheduled in Metricool: per platform a draft, a
comparison with what was approved, then the time (ADR-0020). Clips approved while it was off are never sent by themselves; `cards send 12` does.
Sign in once with `cards metricool connect` (ADR-0030). `cards retry-post 12` sends a clip's failed platforms again after looking in the planner.
The `results` job sees the posts live and closes the card.

## How the system learns (ADR-0015)

The admin's words with a redo or a drop, rules and replies are kept as said. The Strategist (`agents/strategist.md`, tools in
`cards/agents/strategist_tools.py`) reads them with the clips and the skills and proposes the smallest change to one private skill or the
pack's notes, or no change. `cards/agents/trial.py` tries it in a copy of the system that is deleted afterwards: the clips behind the words
get the same words again, and a few approved clips are edited again, up to `settings.proposal_usd` dollars. Only the admin's yes writes
it; the old version stays under `versions/` beside the skill, and a rise in redos offers a rollback. Switch it on with the roles
`strategist` and `trial` in `agents.json` (the trial needs hours: `"trial": {"seconds": 30000}`).

## Which platform a clip is made for (ADR-0021)

Every clip is posted on every platform, each with its own copy. Before the Editor starts, the Strategist's `platform` pass (`agents/platform.md`)
chooses the one platform the clip is made for and how the edit should suit it. The platform strategy is a private skill: list it in
`profile.json` under `skills` for `platform` and for `editor`. Switch it on by itself with `"strategist": {"seconds": 600, "passes": ["platform"]}`;
`"skills"` is the pass that learns from the admin's words. Without it, or after two failed tries, a clip is made as before.

## Jobs without an agent

Switched on under `chores` in `agents.json`, in seconds between runs. Three failures in a row and the admin is told.
`tidy` has no schedule: switch it on with `"tidy": true`, and an upload to Drive or a decision about a clip starts it (ADR-0022).

| Job | Does |
|---|---|
| `fetch` | Lists the Drive folders, brings in new videos once they are fully uploaded, checks their hash, transcribes and adds them. A photo in a B-roll folder (JPG, HEIC, PNG) comes in as a 10 s video that doesn't move. Never writes to Drive |
| `label` | Looks at each new B-roll video or photo once and adds every stretch worth using to the library, with its kind (from the pack) and times (`agents/labeler.md`, Sonnet). Five per run. What it can't tell becomes a question in `cards status`; `cards label 41 "..."` answers it |
| `results` | Reads each post's numbers from Metricool, with plain code |
| `backup` | Database and private files, the newest 14 kept, on this Mac. The password file is left out |
| `tidy` | Deletes a finished clip and its rough cuts from this Mac once Drive has the identical file, and a live once every clip from it is decided. Never footage of a kind the pack keeps, and nothing in Drive. Logged in `logs/tidy.log`. Conversations of clips closed and labels made 14 days ago are compressed, never deleted |

Restore: `CARDS_HOME=/new/empty/folder CARDS_PORT=5555 cards restore <backup folder>`, look at it, then move it into place.

## Tests

```sh
for t in cards listener groundwork upkeep clip; do .venv/bin/python -m unittest tests.test_$t & done; wait
```

Each creates and deletes its own server in a temporary folder. Claude, Drive and Metricool are replaced by stand-ins.

GitHub runs the same tests on every pull request that touches the system (`.github/workflows/content-agents-tests.yml`), on a Mac
with Homebrew's PostgreSQL 18 (`CARDS_PG_BIN` says where it is) and ffmpeg (`CARDS_FFMPEG`). The tests that render need the
renderer and skip themselves there, so run those locally.

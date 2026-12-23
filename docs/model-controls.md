# Manual model controls

The owner can choose the model for a few engine tasks. It is manual only: nothing compares, ranks, alternates or
schedules models, probes a model, or makes an extra call. A comparison comes only from the history of ordinary runs in
the usage log. A choice applies to the task's next natural run; saving it starts nothing and moves no due time.

Every eligible task's ordinary caller resolves the choice (below). Fixed tasks never do, and with the flag off every
call is made as before.

## Switch

`dashboard.model_settings_enabled` in the pipeline's `pipeline.json`, read by `model_policy.enabled(cfg)`; a settings or
status page uses the same one. `dashboard.enabled` (the status board) is a separate switch, and a
`model_settings_enabled` at the root is ignored.

```json
"dashboard": {"enabled": false, "model_settings_enabled": false}
```

| Value | Eligible tasks |
| --- | --- |
| no `dashboard` or no flag, or `false` (default) | as before; the store isn't read |
| `dashboard` not an object, or the flag not `true` or `false` | held |
| `true`, store missing, invalid, not private or locked | held |
| `true`, nothing chosen | Claude Code's default (no `--model`); the planner read keeps `routine_planner.model` |
| `true`, a model chosen | that exact model, for that task only |

A hold stops only the task that has it. Turning settings on is not the owner's sign-in: whoever may change them is a
separate check, made by the page that saves. The store is protected by the operating system's user account and file
permissions, the same boundary as the rest of the pipeline's data; any program running as that user can change it.

## Tasks

Eligible: `verified-planner-read` (usage label `planner-read`), `pending-edit-direction` (usage label
`edit-direction`), `footage-look`, `cut-plan`, `broll-tag-refine`, `live-scan`, `live-sets`, `live-find`. Every other
engine model call is listed in `model_policy.TASKS` as fixed, with the reason; fixed and unknown keys can't be saved.
`edit-direction` is the fixed, standalone form of the director. `verified-planner-read` isn't the fixed
`legacy-planner-read` that a release makes. Transcription, Drive/rclone, the Notion API, the renderer and the status
page use no model.

`tests/test_model_policy.py` (`Inventory`) reads the syntax tree of `engine/` and fails on a model reference or a caller
of the director, draft or cut planner that isn't listed there with its task. It checks shell and render files for a
direct CLI launch by text only.

### Complexity and suggested model

Every listed task carries display labels (`model_policy.advice`): a complexity (Low, Medium or High), whether it is
control-sensitive and fixed (approvals, approved text, release or safety depend on its exact output), a short reason or
guidance, and for a selectable task one suggested exact model ID. They are fixed guidance, not measured quality, cost or
savings. They are never saved, hashed or recorded and they route nothing: a saved choice, its revision and what a run
uses are the same with or without them. A fixed task has guidance only, never a selector. Authorization uses no model,
and neither do the deterministic steps above. A new task without labels fails `Inventory`.

| Selectable task | Complexity | Suggested |
| --- | --- | --- |
| `verified-planner-read` | Low | `claude-sonnet-5-6` (verified baseline; Haiku 4.5 also has verified planner reads) |
| `pending-edit-direction`, `footage-look`, `cut-plan`, `broll-tag-refine` | Medium | `claude-sonnet-5-6` |
| `live-scan`, `live-sets`, `live-find` | High | `claude-sonnet-5-6` |

Both pages show the suggestion, the choice (or default) and the **last recorded actual** model separately. The actual
comes only from usage rows attributed to this profile and task, ordered by their time in UTC. A planner read counts only
with a valid receipt that verified it and agrees with its row; a missing, malformed, mismatched, ambiguous, unreadable or
unfinished one proves nothing. Any other call counts by the model its main assistant reported, held or not. When a later
attempt proves no model, or an attempt's time can't be read, the page says the latest is unavailable beside the last
trustworthy one. With attempts but no trustworthy record it says unavailable, and with no attempts "not recorded". It is
never inferred from the choice or the default.

An inactive selectable task also shows its configured choice or default. The owner's page says when the installed CLI's
catalog can't be shown to list it or the suggestion; the status page asks no CLI and says availability isn't checked.

### Active and inactive

`model_policy.inactive(cfg, task)` reads only the profile. An inactive task can't be saved (or retried), and a choice
saved for it earlier is kept but neither applies nor holds anything. `snapshot` gives each eligible task `active` and
`inactive_reason`; a page disables inactive and fixed controls.

| Task | Active when |
| --- | --- |
| `pending-edit-direction` | `inbox_lane` is `talking_head` |
| `footage-look`, `cut-plan` | `inbox_lane` is anything else |
| `broll-tag-refine` | `broll` is configured and `DRIVE_ROOT` is set |
| `live-scan`, `live-sets`, `live-find` | `live` and `drive.lives` are configured |
| `verified-planner-read` | `routine_planner.verified_read` is `true` |

### Callers

| Task | Resolved | Pinned launches | A hold |
| --- | --- | --- | --- |
| `pending-edit-direction` | `script.new_scripts`, once per take with 8 words or more, before the brief | `new_scripts` → `clean_take` → `autoedit.plan_draft` → `autoedit.direct`, each taking an optional `pin` | the take stays unscripted (no draft, no outbox entry, no rules title); other takes go on |
| `cut-plan`, `footage-look` | `cuts.plan_cuts`, both before any call or file; no look choice when `look.json` exists | `talking_head_look` and the plan call | as above; `cuts.py` run by hand exits 75 |
| `broll-tag-refine` | `broll.tag`, before the download | the tagging look and `refine` | no try, backoff or give-up; the clip stays counted as pending |
| `live-scan`, `live-sets`, `live-find` | `live.stage_pin`, once per stage run, only when an answer isn't cached | the stage's question and the repair of its unreadable answer | no try or failure; the live waits at that step; review decisions go on |

No other caller of `clean_take`, `plan_draft` or `direct` passes a pin: manual drafts, `script.py show`, new versions
of a script and the cut planner's own draft stay on the default, as do the brief match, payoff check, locker-room check
and every live step after discovery. All pinned work ends before a recorded approval: its result is a Pending script, a
B-roll tag to check or a proposed live moment, and an approved version renders from the stored plan.

A held B-roll choice doesn't change `broll.pending`: scripts wait for the clip in every lane, as for any clip not yet
tagged, and each tagging run prints why it is held.

A held talking-head take still counts as waiting for `watch.sh`, which runs the script step again each pass (no model
call) and, with desktop notifications, repeats "nothing to edit" until the choice changes.

## Models

Exact IDs only: `claude-sonnet-5-6`, `claude-opus-5-6`, `claude-haiku-4-5-20251001`. All three accept text and images
and use tools, per Anthropic's model pages under `platform.claude.com/docs/en/models/` (`sonnet-5-6`, `opus-5-6`,
`haiku-4-5`, each `/overview`). That isn't proof this account may use one. What has been seen:

- Sonnet 5.6: observed on the verified planner read (2026-12-22); not yet on another task.
- Opus 5.6: seen in engineering sessions only.
- Haiku 4.5: observed on the verified planner read (2026-12-22).
- Haiku 5.5: not one of the approved selectable models.

The CLI's version comes from its versioned install path, else `claude --version` once per process (no model request).
Only versions in `model_policy.CLI_CATALOG` (2.1.353 and 2.1.357) take an explicit model; after an update, explicit choices are held
until the new version is added. A default (no model) isn't affected.

## For callers

```python
import model_policy
pin = model_policy.resolve(cfg, "cut-plan", CLAUDE)            # once per logical operation
out = publish.run_claude(prompt, pin=pin)                      # the same pin for every retry
# an existing caller: model_policy.choose(...) is None when off or inactive, and the call is then made as before
# the planner: model_policy.resolve(cfg, model_policy.PLANNER, CLAUDE, baseline=section.get("model"))
```

- `resolve` and every launch can raise `model_policy.ModelPolicyHold(task, reason, model, revision, recorded)`. It is
  not a `RuntimeError`. A caller catches it to stop that task, and doesn't retry or fall back.
- `ValueError` means the task's model can't be chosen, or a baseline was given for a task other than the planner.
- A `Pin` is frozen (`task`, `label`, `pipeline`, `model`, `selection_revision`, `store`, `source`, `active`). Only the
  object `resolve` returned is accepted. Nothing inherits it: a nested call needs its own.
- A launch made some other way (the strict planner read) uses `check(pin, executable)` before it, verifies the model
  itself and calls `record_hold(pin, reason)` with a reason in `model_policy.HOLDS`. It must not launch a verified read
  when `pin.model` is `None`.
- A launch made some other way that needs the marker calls `token = claim(pin, timeout)` right before it (`None`:
  nothing to mark) and `settle(pin, token)` once the outcome is known and recorded, or `settle(pin, token, hold=reason)`.
  `claim` raises `ModelPolicyHold`; `settle` raises `StoreError` and then the marker stays. A missing, wrong or already
  settled token returns `False` and saves no hold. Never settle an unknown
  outcome or in a `finally`. The verified planner read does this itself (below).
- `claude_cli(cmd, prompt, timeout)` and `run_claude(...)` without a pin are unchanged.

With a model, the call adds `--model` and runs as `--output-format stream-json --verbose`; tools, timeout and the other
flags are as before. A command that already has `--model` or `--fallback-model` is held. There is no fallback model.

## Holds

An exit-0 answer is used only when the whole stream is readable, it ends in its one result with `subtype: "success"`,
`is_error: false` and the answer's text, and every main assistant message names exactly the chosen model. A reported
error with exit 0 becomes an ordinary failure (exit 1, no text) and saves no hold, unless it is a refusal or another
model answered. A missing or other `subtype` or `is_error` is `receipt_unverified`. Each is one row in the log. Helper models in `modelUsage` are recorded and prove nothing. These are saved as holds for the task, model and
selection revision, and the answer is discarded: `model_unavailable`, `access_denied`, `receipt_mismatch`,
`receipt_unverified`. If the hold can't be saved, the answer is still discarded. Other failures (timeout, sign-in, usage
limit, nonzero exit) behave as before.

### The in-flight marker

A launch with an explicit model (policy on) first commits a marker for its task, model and selection revision, with its
own token, start time and timeout. In the same write transaction the selection must still be the one the `Pin` was
made from and have no hold and no marker; otherwise nothing launches (`selection_changed`, the hold's reason,
`in_progress` or `uncertain`). So one call per task runs at a time, and a choice saved between two calls of one
operation stops the second. A default (no model) or a policy that is off has no marker.

| Outcome, after its usage row | Marker |
| --- | --- |
| Verified answer, or a terminal error (`is_error: true`, an `error_` subtype), from a CLI that exited | removed |
| The executable couldn't be started | removed |
| A hold reason, also from a failed exit or a timeout's partial output | removed in the transaction that saves the hold |
| Missing, torn or contradictory terminal result (also `success` with `is_error: true`, as an API error may be) | stays |
| Timeout, CLI ended by a signal, interruption, crash, any other launch error, failed hold write | stays |
| Removing it fails after a verified answer | stays; the answer is kept and stderr says so |

Nothing removes a marker by age: after its call's timeout it is only labelled `uncertain` instead of `in_progress`.
The owner's retry or new choice gives a new revision, which the old marker doesn't block; a late outcome of the old
call removes only its own token and holds only its own revision. A claim takes a timeout above 0 and at most
`MAX_TIMEOUT_S` (3600 s). A stored marker that isn't well formed makes the whole store invalid: everything holds, and
nothing removes it. A timeout keeps the marker because the CLI's child
processes aren't proven gone, so a timed-out task waits for a retry.

A held task makes no further launch until the owner changes its selection, or retries it
(`save(..., retry=True)`), which gives the same selection a new revision. With the policy off there is no store: a
mismatch is raised but not remembered.

## Store

`workspace/<name>/data/model-settings/policy.sqlite3`: folder `0700`, file and journal `0600`, rollback journal.

- `initialize(cfg)` creates it during an authorized setup. An existing store is validated, never overwritten or reset.
  Nothing else creates it.
- `save(cfg, task, model, expected_revision, retry=False)` returns the task's new revision. `expected_revision` is the
  task's revision as the owner saw it (`0` if never set); otherwise `StaleRevision(current)` and nothing changes.
  Revisions are numbered across the store, so no two changes share one.
- `snapshot(cfg, executable=None)` returns every task with its selection, baseline, revision, hold, marker (model,
  reason, message, `age_s`) and access labels.
- Schema 2 adds the `inflight` table. A schema 1 store is read as it is, with no markers; the first committed write
  (`save`, a hold or a claim) adds the table. Any other or newer schema holds.
- Changes are kept in an `audit` table that triggers make append-only; holds are append-only too.
- A crash in the middle of a write can leave a journal that a read-only open can't recover: eligible tasks are then
  held until a `save` opens the store for writing.

## The owner's page

`engine/model_controls.py` is the owner's local dashboard: the status overview, the approval pages and the model
choices, in tabs. It serves one profile on `127.0.0.1:8765` only and launches nothing. For models it reads and writes
this store through `snapshot`, `save` and, at setup, `initialize`.

```
engine/install-model-controls.sh <pipeline>              # stores, launchd service, readiness check
engine/install-model-controls.sh <pipeline> --uninstall  # removes that service only; password and choices stay
```

The installer runs `$ROOT/.venv/bin/python`, adds only `com.contentstudio.<pipeline>.model-controls`, leaves the watcher
alone and doesn't turn the switch on. A port that something else holds is reported and left alone. One profile's
service can use the port at a time.

The status page shows "Model settings" only when `model_settings_enabled` is `true` and `dashboard.enabled` isn't
`false`: each active task's recorded choice, hold or running call, when that was written, and a link. A malformed switch
shows a fixed warning and no store is read. It reads the store only; it makes no call, starts no process and doesn't check that the service runs ("configured"). While
B-roll tagging is held it repeats the last "scripts wait" count in `watch.log`, marked stale after 10 minutes, or says
unknown.

### Password

The link opens `open.html` in `~/Library/Application Support/ContentStudio/ModelControls/<pipeline>/` (folders
`0700`, files `0600`, outside the repository and any synced folder). Before a password exists it leads to
`bootstrap.html`, whose one link carries a setup token after `#`. The token lasts 10 minutes, is replaced every 5, is
held in memory as a hash (a restart ends it) and is never printed or logged. The owner chooses a password of 12 to 128
characters in the browser. Agents don't open these files or choose passwords; that is a working rule, not something the
code can enforce.

The password is stored as scrypt (`n=2**14`, `r=8`, `p=5`, random salt) in `auth.sqlite3`; a Python that can't run
exactly that doesn't serve. Setup opens only on that
store's explicit uninitialized marker, written by the installer or a reset. A missing, damaged or non-private store is
never taken as "not set up": the page refuses, and the service doesn't start. Running the installer again is an
authorized setup, so it recreates a store that was deleted.

**Forgotten password:** `.venv/bin/python engine/model_controls.py reset <pipeline>`. It removes the password, ends
every session and setup link and opens setup again from the status link. It waits for a choice the service is in the
middle of saving (the two files are ordered, not one transaction). It does not reset a missing or damaged store; remove a
damaged `auth.sqlite3` yourself and run the installer.

### Signing in without a password

`"dashboard": {"owner_auth_mode": "local-link"}`. A missing setting or `"password"` is the password mode above; any
other value, `null`, or a `dashboard` entry that isn't an object is refused. The service takes the mode when it starts.
If the profile then says otherwise or can't be read, every session and link ends and every route refuses until a
restart, even if the profile is put back. Password setup and sign-in ask again after the password hash.

**The tradeoff.** There is no password, so **any program running as your macOS user can read the link, sign in and
decide**: Codex, Claude workers, headless engine calls and the Watcher included. They could approve their own requests.
A recorded decision shows that a session opened by the link made it, not that you did. Agents must never read
`bootstrap.html`, pair, or submit a decision or a setting to the live service; synthetic test fixtures are the only
exception. That is a rule for them, not something the code can enforce.

**Opening it.** The same status link opens `open.html`, which goes to `bootstrap.html` (0600, in the 0700 folder), which
goes to `/pair#<token>`. The page takes the token out of the address at once and posts it; you land signed in. The token
is only ever in that one file and in the service's memory as a keyed hash: not in the status page, a query string, a
log or an error page. It is bound to this purpose, mode, profile, service run and sign-in store state, lasts 10
minutes, is replaced every 5, after each use and after sleep, and works once. If the file can't be replaced, or is a
link, no token works. Stopping the service removes the file; one left behind is useless to the next run. A used or
expired link says so: open it from the status page again. Just after the Mac wakes, allow a few seconds.

Pairing needs this origin, this host and a signed form. Wrong tokens are counted against the attempt limit only after
those pass, and the limit never refuses a right one. Sessions, idle and absolute expiry, CSRF and the signed decision
forms are as in the password mode; a decision still needs its own Approve or Decline button. `/login` and `/setup`
answer 404 (and `/pair` does in the password mode).

**The sign-in store is left alone.** No password is created, changed or removed. It can be uninitialized or hold a
password, which works again on return to the password mode. A password being set, or a `reset`, ends link sessions.

**Remaining gap.** The mode is read again inside the write transaction, after the slow checks: before a decision's
receipt is written, and last before a model setting (or an unchanged one) is committed. The profile is a file edited
outside the service's lock, so an edit between that read and the commit isn't seen.

**Rolling back** is switching the mode back to `password` (and restarting this service) with the current code. Keep the
databases: earlier code may refuse newer records.

Changing the mode takes the profile setting and a restart of this service
(`engine/install-model-controls.sh <pipeline>`), not of the watcher.

### What it protects, and what it doesn't

It stops other web pages and other sites in the browser: exact `Host` and `Origin`, no CORS, signed one-use form
nonces, a CSRF token per session, `HttpOnly` `SameSite=Lax` cookie, a strict content security policy, no changes by
`GET`, small form-encoded bodies only, and 10 sign-in or setup attempts per 5 minutes. Sessions end after 60 idle
minutes, 8 hours, sign-out, a reset or a restart.

The sign-in store must use SQLite's `delete` rollback journal; one switched to WAL is refused, not converted. The
folders above the store must be real folders that no other account can change, the log and an existing launchd file
must be private files of this user's, and the installer leaves alone a launchd file whose label or command isn't this
service's.

- It doesn't stop a program running as the same macOS user: it can edit either store, run `reset` or read the local
  files. Agents and the watcher run as that user. The audit tables are append-only, not tamper proof.
- It is plain HTTP on the loopback address, so the cookie isn't `Secure`. Cookies aren't isolated by port: another
  service on `127.0.0.1` that the same browser visits receives it.
- While the service is stopped, whatever else listens on port 8765 could imitate its sign-in page.
- Another local account can reach the port, and can use up the attempt limit.

### What the page shows

Selectable tasks that are active in the profile, each with its chosen model, default or planner baseline, any hold or
running call, Save, and Retry when something is held. Inactive and fixed tasks are listed without controls, each with its
labels. A suggested model the installed CLI's catalog doesn't list is shown as unavailable; nothing is substituted. The
status page shows the same labels from static data and local records, with fixed and inactive tasks collapsed. A save is
refused unless the switch is `true`, the task is active, the model is one of the three and the installed CLI's catalog
lists it (the planner's baseline too when nothing is chosen, and the choice again on Retry), and the task's revision is
still the one the page showed. The planner's budget is shown, not editable.

History covers this profile only: usage rows that name the pipeline, and planner reads joined to its receipts by action
ID. Rows that name no pipeline are counted apart. Each row counts once; a planner read is "ok" only with a well-formed
verified receipt that agrees with it: the requested and main model, exactly that one model in the usage breakdown and
the selection revision, wherever the row reports them. A missing, unreadable, malformed or disagreeing receipt leaves it
unknown, and a
receipt that several rows claim is joined to none of them. Nothing is ranked, and these are ordinary runs, not a controlled comparison.

**Skill approvals.** With `dashboard.owner_approvals_enabled` on, the same service, password and session also serve
`/approvals` (its tab) and `POST /decide`, the owner's approval of a discovered skill for private offline evaluation
(docs/owner-decisions.md). It is a separate switch and a separate store; model choices are unaffected. Off, those two
answer 404 and nothing links to them. A change to this code needs the model settings service restarted
(`engine/install-model-controls.sh <pipeline>`); the watcher is not involved.

**Engineering approvals.** With `dashboard.engineering_approvals_enabled` on, a separate switch and store, the same
service also serves `/engineering` and `POST /decide-engineering`: the owner's approval to start one exact reviewed plan,
or for one local fast-forward to one exact reviewed commit (docs/owner-decisions.md). Opening that page reads the plan
files and, read-only, the running checkout's Git state. Nothing is executed. Off, both answer 404.

### The dashboard's tabs

Signing in lands on **Overview**. One header and tab strip is shared by every page; each tab is a plain link in the same
window, and one session covers them all.

| Tab | Path | Shown when |
| --- | --- | --- |
| Overview | `/` | always |
| Engineering approvals | `/engineering` | `engineering_approvals_enabled` |
| Skill approvals | `/approvals` | `owner_approvals_enabled` |
| Models | `/models` | `model_settings_enabled` isn't `false` (the path still answers, and says it is off) |

These are the only pages; there are no query strings. An approval tab's number is what its store records as pending now
(`?` when that can't be read, never zero); the page itself does the live checks and can show a request as held.

**Overview** is the status page's own view (`status.html`) inside that header. It holds no decision form. Its data is
what the watcher last wrote to `status-data.js`, which the service reads as data and never runs: one
`showStatus({...})` statement in this user's own file, 2 MB at most; anything else is "unavailable". The page asks
`GET /overview.json` for it every 30 seconds with the session cookie. That request never extends the 60 idle minutes, so
an unattended tab signs out and says to open the Desktop shortcut again. In the reply the approval counts are read now,
and every link to an owner page is a tab path, never a local file. It makes no service call and starts no process. Only
the overview's policy allows a request (`connect-src 'self'`); scripts and styles run by nonce.

`status.html` still opens as a file, unchanged in use, and is the fallback when the service is stopped. The service keeps
the status code it started with, so a change to `engine/status.py`'s page also needs this service restarted.

## The verified planner read

`engine/routine_planner.py` applies the choice only when `routine_planner.verified_read` is `true`
(`docs/task-model-choice.md`). The ordinary planner read and a release's reads never do.

- With the flag off the profile's `model` is read as before: no store, no version check.
- With it on, `model` is still required and must be an allowed ID. A saved choice replaces it from the next due run.
- A hold of the settings (flag, store, model, CLI version, saved hold) is printed, launches nothing and claims no
  receipt. Sync keeps its snapshot, reports the planner as unread and makes no ordinary read. The due stamp works as
  before, so the hold doesn't start or repeat a run.
- The model is fixed when resolved: a choice saved during a read applies to the next one.
- Order of one launch: preflight (a hold here claims no receipt and no marker), the action's receipt as `started`
  (an action with no ID or with a receipt touches no marker), the marker with the read's 300 s timeout, then the launch.
  If the marker is refused (a choice changed, a hold or another call's marker since preflight), that receipt is closed
  `unknown` with the refusal's reason and no `latency_ms`: no CLI, no ordinary read and no usage row; it is counted as a
  failed read, not as an attempt. The same action is never read again, also after the owner changes the selection.
- After the launch: a model problem saves its hold and removes the marker in one transaction, then closes the receipt.
  Anything else closes the receipt, then removes the marker if the launch is known to be over (below).
- Receipts and markers are two SQLite files, so no step spans both. A stop between the receipt and the marker leaves a
  `started` receipt and no call; a stop between the marker and the launch leaves both, and the marker blocks the task
  though nothing ran. A receipt or hold that can't be saved leaves the marker. A marker that can't be removed after a
  saved, verified receipt leaves the answer in use and blocks the next run.
- The marker is removed only when the CLI exited with status 0 and a whole stream whose one result, its last event, is a
  success (`is_error: false`) or an error (`is_error: true`, an `error_` subtype).
  The strict read keeps no exit status, so **any nonzero exit leaves the marker**, an error result such as a budget stop
  included, and so do a timeout, an interruption and a missing, torn or contradictory result. So does
  `cli_unavailable`, unlike a launch through `common.claude_cli`: the strict read reports any `OSError` of the launch that
  way, one after the CLI started included, so it doesn't prove that no model ran. The next due runs then launch nothing
  (`in_progress`, after 300 s `uncertain`) until the owner retries or changes the choice.
- "planner reads (model)" counts attempts: each call of the strict read, however it ends. It doesn't show that a model
  ran or that anything was spent. A held preflight or a refused receipt or marker isn't counted.
- Holds saved after a launch: `model_unavailable` or `access_denied` when the CLI's events show it (HTTP status 404 or
  403, `model_not_found`, or its own wording in a failed result); `receipt_mismatch` when another model is named, a
  helper in `modelUsage` included (this read accepts one model only); `receipt_unverified` when the model check fails
  with no other model named. The answer is discarded even if the hold can't be saved.
- Timeouts, network or API errors, budget stops and scope or answer failures save no hold: the receipt is `unknown`,
  and the next due run launches again only if the marker was removed (above). This read keeps no stderr, so a refusal
  reported only there is one of these.

**Evidence to show.** A receipt in `planner-read-receipts.sqlite3` has `action`, `requested_model`, `actual_model`,
`status`, `reason`, `latency_ms`, `estimated_cost_usd` and `selection_revision` (`null` with the policy off and on
receipts from before it). An older file gets the column at its next claim; its rows stay. `action` is the usage log
row's `job_id` under task `planner-read`, so history is read per pipeline by joining the two. This read's usage rows
don't carry the pin fields below. A `verified` receipt says what the last read used, not that the snapshot is current:
show the snapshot's own age beside it.

## What the log says

A launch through `common.claude_cli` with a pin adds `pipeline`, `policy_task`, `selection_revision`, `main_model` and `policy_hold` to its row in
`claude-usage.jsonl`, and names `task`. No prompt or reply is kept. Older rows lack these fields and are read as before.
`requested_model` is what was asked for; `main_model` and `actual_models` are what was reported; `main_model` is unknown
for a default call. A history view shows `main_model` apart from the helper models in `actual_models`. `cost_usd` is Claude Code's **estimate**, never a charge. `learning_metrics` takes `--pipeline`.

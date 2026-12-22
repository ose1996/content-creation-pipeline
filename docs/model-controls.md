# Manual model controls

The owner can choose the model for a few engine tasks. It is manual only: nothing compares, ranks, alternates or
schedules models, probes a model, or makes an extra call. A comparison comes only from the history of ordinary runs in
the usage log. A choice applies to the task's next natural run; saving it starts nothing and moves no due time.

**Only the verified planner read resolves a choice so far** (below). For every other task, turning the flag on changes
no call.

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

Eligible: `verified-planner-read` (usage label `planner-read`), `footage-look`, `cut-plan`, `broll-tag-refine`,
`live-scan`, `live-sets`, `live-find`. Every other engine model call is listed in `model_policy.TASKS` as fixed, with
the reason; fixed and unknown keys can't be saved. `verified-planner-read` isn't the fixed `legacy-planner-read` that a
release makes. Transcription, Drive/rclone, the Notion API, the renderer and the status page use no model. The list was
written from the call sites by hand; no test yet proves that every call is in it.

## Models

Exact IDs only: `claude-sonnet-5-6`, `claude-opus-5-6`, `claude-haiku-4-5-20251001`. All three accept text and images
and use tools, per Anthropic's model pages under `platform.claude.com/docs/en/models/` (`sonnet-5-6`, `opus-5-6`,
`haiku-4-5`, each `/overview`). That isn't proof this account may use one. What has been seen:

- Sonnet 5.6: observed on the verified planner read (2026-12-22); not yet on another task.
- Opus 5.6: seen in engineering sessions only.
- Haiku 4.5: listed by the installed Claude Code, never observed.
- Haiku 5.5: not in the installed catalog, so not offered.

The CLI's version comes from its versioned install path, else `claude --version` once per process (no model request).
Only versions in `model_policy.CLI_CATALOG` (2.1.353) take an explicit model; after an update, explicit choices are held
until the new version is added. A default (no model) isn't affected.

## For callers

```python
import model_policy
pin = model_policy.resolve(cfg, "cut-plan", CLAUDE)            # once per logical operation
out = publish.run_claude(prompt, pin=pin)                      # the same pin for every retry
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
- `snapshot(cfg, executable=None)` returns every task with its selection, baseline, revision, hold and access labels.
- Changes are kept in an `audit` table that triggers make append-only; holds are append-only too.
- A crash in the middle of a write can leave a journal that a read-only open can't recover: eligible tasks are then
  held until a `save` opens the store for writing.

## The verified planner read

`engine/routine_planner.py` applies the choice only when `routine_planner.verified_read` is `true`
(`docs/task-model-choice.md`). The ordinary planner read and a release's reads never do.

- With the flag off the profile's `model` is read as before: no store, no version check.
- With it on, `model` is still required and must be an allowed ID. A saved choice replaces it from the next due run.
- A hold of the settings (flag, store, model, CLI version, saved hold) is printed, launches nothing and claims no
  receipt. Sync keeps its snapshot, reports the planner as unread and makes no ordinary read. The due stamp works as
  before, so the hold doesn't start or repeat a run.
- The model is fixed when resolved: a choice saved during a read applies to the next one.
- Holds saved after a launch: `model_unavailable` or `access_denied` when the CLI's events show it (HTTP status 404 or
  403, `model_not_found`, or its own wording in a failed result); `receipt_mismatch` when another model is named, a
  helper in `modelUsage` included (this read accepts one model only); `receipt_unverified` when the model check fails
  with no other model named. The answer is discarded even if the hold can't be saved.
- Timeouts, network or API errors, budget stops and scope or answer failures save no hold: the receipt is `unknown` and
  the next due run launches again. This read keeps no stderr, so a refusal reported only there is one of these.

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

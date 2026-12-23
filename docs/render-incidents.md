# Held and stalled renders

Off unless a profile's `pipeline.json` turns it on:

```json
"render_diagnosis": {"enabled": false, "retries": false}
```

`enabled` records incidents and shows them on the status board. `retries` separately allows one delayed local read. Only `true` turns either on. The key must be in the pipeline's own `pipeline.json` (not only a preset): `watch.sh` looks for it there.

Turning it off stops every write and hides the incidents. Playback holds work the same either way.

## What is recorded

`workspace/<name>/data/render-incidents.db`, owner-only: pipeline, post, version, a digest of what the plan renders, failure class, first and last seen, how often, coverage counts and timing, a digest of the post's record and approval, the handoff and the outcome. No messages, logs, media or prompts.

| Class | From | Next actor |
| --- | --- | --- |
| coverage | the failure's `qa_code` | Engineering |
| exclusion | the failure's `qa_code` | the reviewer |
| unknown | any other playback hold | technical queue |
| stalled | an owned render's frame count unchanged for two 5-minute intervals | technical queue |
| permission | a `PermissionError`, or `hold_code` | the creator |
| budget | `hold_code` | the creator |
| conflict | the card check's instruction conflict, or `hold_code` | the reviewer |

The class never comes from an error message, and no failed check's message is reported: `script.py` writes fixed words for the `qa_code` ("QA failed: …") plus the four numbers, to the note, the card, the Production log and `watch.log`. The same goes for a refused reuse of a finished edit. These fixed words apply with diagnosis off too. The check's own details stay in the render evidence on this Mac.

The class never comes from an error message. A coverage failure carries `qa_facts` with `expected_samples`, `decoded_samples`, `expected_s` and `decoded_s`; any that are missing are listed as not supplied.

## When a render counts as stalled

While `script.py` renders, `data/render-owner.json` names the pipeline, post, version, plan, process and its start time, this run, and the render lock. A stall needs all of them to match the progress record of that same run. `script.py` writes it only when `watch.sh` started it under a lock that run had just made itself (`RENDER_LOCK_BINDING`: the lock's device, inode and time). A lock the watcher found held or took over as stale gives no ownership, and neither does a script started by hand. Anything else is unknown: renders started elsewhere (voiceovers included), a missing or older record, another process or lock. Only the frame and encoding stages count progress. Time asleep doesn't count.

## What it does

Each incident gets one local read of the post's record, claimed before it runs: a pass that dies during it has spent it. A stall is recorded from the render's own ownership record, without reading production first. If that read fails for a passing reason (a busy file or database), one retry may run at least 5 minutes later: at most one per cycle, three per pipeline per rolling day, and never twice for the same post, version and plan. The delay runs from the moment the read failed. A retry counts for a day, from when it ended (or from when an unfinished one is next seen), on both the wall clock and the time since boot. It is claimed before it runs, so a run that stops partway has spent it. Right before any read, including each of the record and the approval queue while a retry is being checked, the switches and that `pipeline.json` are checked again. No retry is scheduled while retries are off, a pass that finds them off drops any that is waiting, and any change to `pipeline.json` after one was scheduled drops it. The switches are read again from `pipeline.json` before each read and write, and right before a transaction is committed: turning diagnosis off mid-pass writes nothing more.

A retry rests on what was recorded when the incident was first seen: the post's record and approval, and the run. For a stall the record and approval are those from when its render started. A repeat that finds any of it changed ends the retry, even if it later changes back. It also doesn't run when ownership can't be verified: an unreadable ownership record, a process that can't be identified (`ps` refused included), a lock that isn't the recorded run's own, or a lock that no record explains.

One pass runs at a time per pipeline (`data/render-incidents.lock`, held with `flock`, never removed); a second one does nothing. A render's own ownership record is neither written nor removed once diagnosis is off.

It never renders, restarts, removes a lock, calls a service or model, or sends a message.

An incident closes only when `script.py` reports a render that just passed its checks: the same post, version and rendered plan, from the incident's own run or one started after it was recorded, with evidence bound to the file's exact bytes. The pass must have been stamped during that run, strictly after both its start and the incident. A pass carried over for identical bytes, or a reused render, keeps its old stamp and closes nothing. Neither does a rendered status, a file on disk or a later version.

A handoff is the listed row. It stays "not acknowledged" until someone runs:

```
python3 engine/render_incidents.py <pipeline> list
python3 engine/render_incidents.py <pipeline> ack <id>
```

Acknowledging closes nothing.

## Not covered

- Voiceover renders are not recorded or called stalled; their holds show on the voiceover rows as before.
- No check gives a `budget` reason yet.
- Ordinary render retries and the voiceover's own retry are outside this cap.
- An incident whose version is replaced by a later one stays listed.
- So does one whose only later pass is a reused render or identical bytes.

## Turning back

Set `enabled` to false. Older code ignores the database. A database of another version is left untouched and reads as unavailable, with no retry.

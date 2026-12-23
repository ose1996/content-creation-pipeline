# Held and stalled renders

Off unless a profile's `pipeline.json` turns it on:

```json
"render_diagnosis": {"enabled": false, "retries": false}
```

`enabled` records incidents and shows them on the status board. `retries` separately allows one delayed local read. Only `true` turns either on. The key must be in the pipeline's own `pipeline.json` (not only a preset): `watch.sh` looks for it there.

Turning it off stops every write and hides the incidents. Playback holds work the same either way.

## What is recorded

`workspace/<name>/data/render-incidents.db`, owner-only: pipeline, post, version, plan digest, failure class, first and last seen, how often, counts when the check gives them, the handoff and the outcome. No messages, logs, media or prompts.

| Class | From | Next actor |
| --- | --- | --- |
| coverage | the failure's `qa_code` | Engineering |
| exclusion | the failure's `qa_code` | the reviewer |
| unknown | any other playback hold | technical queue |
| stalled | a frame count unchanged for two 5-minute intervals | technical queue |

The class never comes from an error message. A stall needs the render lock, a live render process, a progress record newer than the lock and a post of this pipeline. Only the frame and encoding stages count progress; starting and checking are unknown, never stalled. Time asleep doesn't count.

## What it does

Each incident gets one local read of the post's record. If that read fails for a passing reason (a busy file or database), one retry may run at least 5 minutes later: at most one per cycle, three per pipeline per rolling day, and never twice for the same post, version and plan. It is claimed before it runs, so a run that stops partway has spent it.

It never renders, restarts, removes a lock, calls a service or model, or sends a message. An incident closes only when that version or a later one is recorded as rendered and its file is there.

A handoff is the listed row. It stays "not acknowledged" until someone runs:

```
python3 engine/render_incidents.py <pipeline> list
python3 engine/render_incidents.py <pipeline> ack <id>
```

Acknowledging closes nothing.

## Not covered

- Voiceover renders are not recorded; their holds show on the voiceover rows as before.
- Counts appear only if the check attaches `qa_facts`; none does yet.
- A post removed or replaced without ever rendering stays listed.

## Turning back

Set `enabled` to false. Older code ignores the database. A database of another version is left untouched and reads as unavailable, with no retry.

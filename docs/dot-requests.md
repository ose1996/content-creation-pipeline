# Dot requests, the board and alerts

Three switches, all off by default: `dot_requests.enabled`, `dashboard.enabled`, `alerts.enabled`. With all three off the watcher behaves as before. Turning any of them on for a real pipeline, installing the health monitor, and any pilot need the creator's separate approval of the live systems, destination, identity, storage cap and cleanup.

## Ask for something

A row in the Production log, For = Production, with these lines in Entry or Details:

```
Dot request: playback
Source: L2
Interval: 00:27:12-00:28:25
```

| Request | Fields | Answer on the same row |
| --- | --- | --- |
| `facts` | `Source:` or `Ref:` | recorded script, publish, take and recording state |
| `references` | `Source:`, optional `Candidate:` | candidate IDs, intervals, rows and cards |
| `reconsider` | `Source:`, `Candidate:` | original bank reason, overlaps, prior use, evidence gaps, and where to set Keep or Rework |
| `playback` | `Source:`, `Interval:` | one private excerpt, at most 120 s, never shortened |

Add or correct a field in Reply and it is read again as a new revision (Reply overrides Details; production's lines start `— production` and are ignored). After playing an excerpt, write `Playback confirmed` on its own line in Reply. A delivered excerpt stays unconfirmed until then.

The first word is the profile's reviewer name (`people.reviewer`), so another profile writes its own reviewer's name.

Only these fields are read. Other text is never interpreted and a request row never reaches a model. Asking to publish, schedule, approve, share, release, delete or bank is refused and handed to the creator. Reconsideration changes nothing and revives nothing.

## Set up

```json
"dot_requests": {
 "enabled": true,
 "since": "2027-01-01T00:00:00+00:00",
 "opt_in_rows": [],
 "channel": {"log_database": "<the Production log database ID>"},
 "operations": ["facts", "references", "reconsider", "playback"],
 "sources": {"src_…": {"sha256": "<SHA-256 of the recording>", "aliases": ["L2"]}},
 "playback": {
  "enabled": true,
  "destination": {"adapter": "local-test", "path": "/absolute/resolved/folder", "pin": "<random text>", "expires": ""},
  "max_bytes": 500000000
 }
}
```

- Before any work and before any delivery or write, retries included, the row is read again: it must be in the pinned channel, Open, still carry the request line, be new or opted in, and be addressed to production (or to whoever production last handed it to). Removing the line withdraws the request; anything else holds it. A request row that doesn't qualify is left alone: it is never passed to the older model-based responder or to the live-highlight prompts.
- The channel is the pinned log database; it must match `notion.log_open_view`, and each row's parent is checked. Dot shares the creator's Notion account, so a row can't prove who wrote it. That is why the operations are this narrow.
- Only rows created on or after `since`, or listed in `opt_in_rows`, are processed. At rollout, `python3 -B engine/dot_requests.py <pipeline> inventory` lists the existing open rows locally and changes none. `… baseline` counts the rows posted before `baseline_before` (default `since`) by their final decision (banked by the reviewer or by production, carded, undecided), duplicate banked ranges apart, and newer discoveries separately. It acts on none. A row closed by an explicit Bank is never pointed to Keep or Rework.
- `local-test` is the only delivery adapter: a folder you own with mode 0700, holding a file `.dot-destination` whose content is `pin`, outside Drive and iCloud. There is no link, upload or sharing route. Any other adapter is reported as "no approved private delivery route".
- The excerpt keeps the recording's own audio, is checked for length and sync, and is made under the render lock (a render in progress just delays it). `broll.locker_room_exclusion` applies to it; that check is a model call.
- Storage: `max_bytes` caps both `workspace/<name>/data/dot-playback/` and the destination. A delivery never deletes to make room.

## Cleanup

```json
"cleanup": {"enabled": false, "retention_days": 14, "max_bytes_per_run": 0}
```

`data/dot-cleanup.json` records every file and folder this handler creates, one by one, with its identity. Only one that still matches its entry can be removed, and a folder only when it is empty. There is no recursive deletion: anything unrecorded inside a scratch folder stays, keeps its folder, and is counted as "holds unknown files".

- Always (even with `enabled` false): recorded scratch files and empty scratch folders (`data/dot-scratch/`) and interrupted writes it can prove it made. After a crash, temporary files a library made unrecorded (the locker-room check's frame sheets) stay for a person.
- An excerpt is "committed" once both the clip and its receipt are stored. Before that, an unchanged half is an interrupted write and is redone. After that, a missing or changed partner never makes it one: delivery stops with "interrupted", and the file is kept while any request that waits on it is open. Clip and receipt are removed only together, both passing every check below; one left alone is checked the same way.
- Only when `enabled` is true, up to `max_bytes_per_run`: excerpts and delivered copies whose requests are all finished for `retention_days`, unchanged, unlinked and unshared.
- Never: anything unrecorded or ambiguous, originals, files in use by an open or unconfirmed request, or anything remote. Low disk doesn't change what is eligible.

`watch.sh` runs it at most hourly, only when no render, writer or request run holds its lock; it never removes another's lock. The status page shows the last run. `python3 -B engine/dot_cleanup.py <pipeline> inventory` and `dry-run` only read. Turning deletion on for a real pipeline needs its own authorization of that exact scope.

## Delivery adapter for a pilot (design, not built)

`local-test` stays the only registered adapter, so any other name is refused. A restricted remote adapter, for example one pinned Drive folder through rclone, would be added to `dot_playback.ADAPTERS` only after the pilot's destination and identity are approved, and would have to:

1. **Verify** before every delivery: the folder's ID equals the pinned ID; its permissions list only the approved identities, with no link or domain sharing; the access hasn't expired.
2. **Put exclusively:** upload under the content-derived name; if the name exists with another checksum, stop.
3. **Read back:** size, checksum and permissions of the uploaded file, before the row is told anything.
4. **Never** change permissions or sharing, create a public link, or delete remotely.
5. Report every failure as one of the fixed blocker categories, and keep "uploaded" apart from "playback confirmed".

It needs a way to check permissions that rclone listing alone may not give; that has to be settled in the pilot scope. Remote files are outside cleanup.

## How it runs

`sync.py` records new requests (about every 10 minutes). `watch.sh` then runs `dot_requests.py run` before taking the render lock. Each request has an ID, revision, history, owner, next action and retry time in `workspace/<name>/data/dot-requests.db`. Before answering, the row is read again; before and after writing a reply it is read back, so a write whose result is unknown is never repeated blindly. Retries back off (`retry.backoff_min`) and stay at the last step.

## The board and alerts

`dashboard.enabled` adds Needs, Working, Waiting and Technical trouble to `status.html`, with each request's timeline, source freshness and a stale banner that works when nothing is writing anymore. It reads local records only and has no actions.

`alerts.enabled` sends one macOS notification per incident only the creator can resolve (a decision, access, low disk, Drive unavailable, a step that keeps failing, a stopped watcher) and rearms after recovery or a material change. It replaces the watcher's routine popups; `NOTIFY_CMD` still gets every message. A stopped watcher can only be noticed by the separate monitor:

```sh
engine/install-health.sh <pipeline>            # install: separate approval
engine/install-health.sh <pipeline> --remove
```

Each sent alert is kept with how it ended. The board counts alerts sent, founder interventions (incidents whose row a person closed or took off the creator's queue) and alerts marked false. Nothing guesses that one was false: `engine/watcher_health.py <pipeline> history` lists them and `false-alert <id>` marks one.

It waits `grace_min` after it starts or after the Mac sleeps before calling the watcher silent. It detects a watcher that no longer runs, not one that is running but stuck.

Remove the monitor when you remove the watcher.

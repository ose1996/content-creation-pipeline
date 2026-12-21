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

- The channel is the pinned log database; it must match `notion.log_open_view`, and each row's parent is checked. Dot shares the creator's Notion account, so a row can't prove who wrote it. That is why the operations are this narrow.
- Only rows created on or after `since`, or listed in `opt_in_rows`, are processed. At rollout, `python3 -B engine/dot_requests.py <pipeline> inventory` lists the existing open rows locally and changes none. `… baseline` counts the not-proposed rows, duplicate ranges and undecided suggestions without acting on any.
- `local-test` is the only delivery adapter: a folder you own with mode 0700, holding a file `.dot-destination` whose content is `pin`, outside Drive and iCloud. There is no link, upload or sharing route. Any other adapter is reported as "no approved private delivery route".
- The excerpt keeps the recording's own audio, is checked for length and sync, and is made under the render lock (a render in progress just delays it). `broll.locker_room_exclusion` applies to it; that check is a model call.
- Storage: `max_bytes` caps both `workspace/<name>/data/dot-playback/` and the destination. Nothing is ever deleted. Removing excerpts, or a leftover `.pending` file, is a person's job and needs its own authorization.

## How it runs

`sync.py` records new requests (about every 10 minutes). `watch.sh` then runs `dot_requests.py run` before taking the render lock. Each request has an ID, revision, history, owner, next action and retry time in `workspace/<name>/data/dot-requests.db`. Before answering, the row is read again; before and after writing a reply it is read back, so a write whose result is unknown is never repeated blindly. Retries back off (`retry.backoff_min`) and stay at the last step.

## The board and alerts

`dashboard.enabled` adds Needs, Working, Waiting and Technical trouble to `status.html`, with each request's timeline, source freshness and a stale banner that works when nothing is writing anymore. It reads local records only and has no actions.

`alerts.enabled` sends one macOS notification per incident only the creator can resolve (a decision, access, low disk, Drive unavailable, a step that keeps failing, a stopped watcher) and rearms after recovery or a material change. It replaces the watcher's routine popups; `NOTIFY_CMD` still gets every message. A stopped watcher can only be noticed by the separate monitor:

```sh
engine/install-health.sh <pipeline>            # install: separate approval
engine/install-health.sh <pipeline> --remove
```

It waits `grace_min` after it starts or after the Mac sleeps before calling the watcher silent. It detects a watcher that no longer runs, not one that is running but stuck.

Remove the monitor when you remove the watcher.

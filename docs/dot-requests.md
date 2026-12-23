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

## Creative library

A private record of the reviewer's creative hypotheses and the outcomes behind them. Off unless `creative-patterns` (read) or `creative-pattern-review` (record) is listed in `operations`. Production stores and shows records; the reviewer decides what they say. It scores nothing, calls no model, and never changes a card, post copy, edit plan, render, schedule or publication.

It is on only when `dot_requests.enabled` is `true` and `operations` is a list naming the operation. A row is answered only if it is Open in the pinned channel, its Who is the reviewer's name, it is new or opted in, and it is For Production (or whoever production itself last handed it to; never Everyone). Otherwise it is left alone or held. A row whose Entry or Details names a creative operation stays one: a Reply or a later edit can't turn it into another request, and a second, different request line is refused. The profile and the row are read again right before anything is added and before the reply.

The Entry is exactly `<reviewer> request: <operation>`. Details hold only `Key: value` lines, one line each, at most 800 characters. A later field line in Reply corrects one. Any other line in Details, a repeated or empty field, or a hidden character gets a question on the row.

Read (the list; one pattern, or an earlier version of it; one evidence record):

```
Entry:   Dot request: creative-patterns
Details: (empty for the list)
         Pattern: <ID>            optionally with Version: <n>
         Evidence: <source ID>@<version>      alone: the latest snapshot; with Pattern (and Version): as that version cited it
```

Record:

```
Entry:   Dot request: creative-pattern-review
Details: Pattern: <ID>
         Action: propose | revise | reuse | observe | retire
         Version: <the current version; 0 to propose>
         Reason: <why>
         Hypothesis: <text>
         Audience: <text>
         Format: <text>
         Confidence: low | medium | high
         Evidence: <source ID>@<version>, <source ID>@<version>
```

| Action | Needs, besides Pattern, Action, Version, Reason | Status after |
| --- | --- | --- |
| `propose` | a new ID; Hypothesis, Audience, Format; Evidence or `Untested: yes` | proposed |
| `revise` | at least one text field; Evidence or `Untested: yes` | proposed |
| `reuse` / `observe` | nothing more; Evidence replaces the current references | reuse / observe |
| `retire` | nothing more | retired |

Optional text fields for `propose` and `revise`: `Suggestion`, `Confounders`, `Checks`, `Cost`. Fields left out keep their current value.

- A reference is `<source ID>@<render version>`, optionally `:<first 12+ characters of the plan SHA-256>`. It is taken from the latest snapshot that records it and then pinned: the version keeps that snapshot's name, SHA-256 and retrieval time, the plan digest and its own sanitized copy of the outcomes. Later snapshots, and removing a snapshot, don't change a stored version. A snapshot's own pattern is pinned to the snapshot that first holds that version.
- With no cited outcomes (`Untested: yes`, or records without metrics) a version is labeled untested, and Confidence is left out. Otherwise `propose` and `revise` need Confidence. Nothing can be recorded as verified performance: `Confidence: verified` is refused.
- A snapshot reference with no version or no matching record is shown as unlinked, and records without a citable ID and version are counted. No version is made up.
- `Version` must be the current one, so a stale choice is refused rather than applied; correct it on the same row. A row records at most once: the same choice again returns that version (without reading evidence), and any other choice on it is refused. Send it on a new row.
- Every version is kept. A reply too long for a row says how much is not shown and keeps the caveat.

**Files**, in the pipeline's ignored data folder, `workspace/<name>/data/creative-learning/`:

- The folder must be mode 0700 and its files 0600, owned by the account that runs the watcher, with no symbolic or hard links, and no folder above it may be a link or writable by another account. Production creates them that way and never changes a mode: a snapshot placed by hand needs `chmod 700` on the folder and `600` on the file.
- Snapshots: `initial-review-YYYY-MM-DD.json` (schema 1: `retrieved_at`, `records`, `patterns`, `limits`; read only, at most 200 files of 2 MB, more is refused). A snapshot pattern's status must be `proposed` (or absent), its confidence `low`, `medium`, `high`, `untested` or absent, and each text field at most 1500 characters. Metrics must be non-negative numbers; only `completion_raw` and `for_you_raw` may also be a plain decimal or percentage in text. Anything else counts as not recorded. When snapshots repeat a record, the latest retrieval counts; an unreadable date is labeled unknown and counts as oldest.
- `patterns.db`: made for this profile, only added to, and checked whole on every use. A stored pattern takes precedence over the same ID in a snapshot.

Anything malformed, linked or not private blocks the request as an error. No request can name a file or path.

Like every request here, a row can't prove who wrote it (the shared Notion account).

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
- Two delivery adapters. `local-test`: a folder you own with mode 0700, holding a file `.dot-destination` whose content is `pin`, outside Drive and iCloud. `drive`: one owner-only Drive folder for one preauthorized row (below). There is no public link and no sharing change. Any other adapter is reported as "no approved private delivery route".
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

## Delivery to one Drive folder

Off unless the destination says so. It needs `RCLONE_REMOTE` (a `drive` remote with a sign-in token; a shared drive or service account is refused).

```json
"destination": {"adapter": "drive", "folder_id": "<folder ID>", "folder_name": "<its exact name>",
 "owner": "<the one approved Google account>", "expires": "2027-01-01T00:00:00+00:00",
 "grant": {"row": "<log row ID>", "source": "src_…", "sha256": "<recording hash>", "interval": "00:27:12-00:28:25"}}
```

- Only the `grant`'s row, recording, hash and interval are delivered. Anything else is "not preauthorized".
- Before anything is encoded, after the upload and again before the reply: the signed-in account is `owner`; the folder has that ID and name; folder and file are owned by `owner` with exactly one permission, the owner's. The one permission may show that same account's inherited writer access beside its direct ownership (as My Drive does); no other inheritance, role or kind is accepted. Link, domain, group, a second person, an expiry, a shared drive, a shortcut, trash or an unreadable list all stop it. `expires` is required.
- The folder is listed through rclone by ID. Permissions and the upload use the Drive API with rclone's token, which stays in memory and is never printed or logged.
- The listing and checks take time, so the row and then `expires` are asked about again right before each of the two upload requests. Before a queued or new link is written, the grant, recording hash and interval must still match for that row, and after the Drive checks the row is read again and `expires` checked once more. A changed row, a changed or withdrawn grant, or an expired access sends nothing.
- The file's ID is generated and saved (`data/dot-drive.json`) before the upload, so a repeated or interrupted run finds that file again. Size and checksums are read back. A different file under the same name, a changed copy, or a delivered copy that is gone stops it: nothing is overwritten, re-shared, moved or deleted.
- `max_bytes` caps the folder's total size. The copy in Drive is outside cleanup; how long it is kept is decided by a person.
- The row gets `https://drive.google.com/file/d/<ID>/view` only after verification. The board says "Verified in Drive" until the reviewer writes `Playback confirmed`.

`engine/install-watcher.sh` also checks that rclone can list the folder by ID (errors go to `data/drive-check.err`). For a single existing row, use [dot-pilot.md](dot-pilot.md) instead of changing a profile.

## Standing private playback

A separate mode (`dot_requests.standing`, off by default) for the reviewer's routine "let me watch this part": any recording of the pipeline, found on demand, delivered to the one pinned owner-only Drive folder. It changes nothing for fixed grants or the pilot: the row a `destination.grant` names stays on that path, and with the mode off nothing below applies.

```json
"standing": {"enabled": true, "activated": "2026-12-22T09:00:00-05:00", "reviewer": "<people.reviewer>",
 "folder_id": "<the playback destination's folder ID>", "folder_name": "<its exact name>", "owner": "<its approved account>",
 "max_bytes": 5000000000, "max_seconds": 120, "require_locker_check": true}
```

It also needs `dot_requests.enabled`, `"playback"` in `operations`, `playback.enabled` with the Drive destination above (its `folder_id`, `folder_name` and `owner` must equal the standing ones; there is no second folder), `channel.log_database`, and `broll.locker_room_exclusion` on. `expires` and `grant` aren't needed and aren't consulted.

**A request** is a new row in the pinned Production log: Open, Who = the reviewer, For = Production, created at or after `activated` (older rows and `opt_in_rows` never count). The request ID is the row's Notion page ID.

```
Entry:   Dot request: playback
Details: Source: <recording ID, alias or exact file name>
         Interval: 00:27:12-00:28:25
```

The Entry is exactly `<reviewer> request: playback`; Details hold one `Source:` and one `Interval: HH:MM:SS-HH:MM:SS` line and nothing else. A later Reply line `Source:` or `Interval:` corrects it (a new revision), and `Playback confirmed` closes it. Free text is never read. A wrong Entry, an extra line or field, a repeated or missing field, a path or link as Source, or an end that isn't after the start gets a plain question on the same row; nothing is guessed or partly read.

**The source** is looked up when asked, among this pipeline's own records: lives (`live.json`), ingests (`data/sources/*/manifest.json`) and B-roll (`broll-library.json`), by whole-name, case-insensitive match on the stable ID, an alias (`sources.<id>.aliases`, a live's original name) or the file name. New recordings need no profile change. Only files inside this pipeline's `inbox`, `lives` and `broll-cache` count: no paths, links, other pipelines, symlinks or rendered outputs. Not found, found twice (for different files), or its original offline gets a question on the row.

**Pinned before rendering.** For each row revision the handler saves the file, its full SHA-256 and identity (size, modification time, inode) and the exact interval in `dot-requests.db`, then makes the excerpt only from that. A retry re-checks the pin; a changed or moved original, a changed row or a switched-off mode ends it with nothing delivered. At most `max_seconds` (never above 120; exactly 120 is allowed, longer is never shortened), inside the recording's real length, original audio, length and sync checked, under the normal render lock. If another owner holds it the request waits and the lock is left alone.

**Locker room.** The excerpt is checked with the OF-013 locker-room rule (mirrors included). Another person in shirtless locker-room footage is a plain refusal asking for another interval; a check that can't be sure blocks and retries. With the check off, standing playback refuses to run unless `require_locker_check` is set false by a person.

**Delivery** is the Drive route above: pinned folder and account, owner-only checks, checksums, a saved file ID so a replay makes no second copy, the cap, and no sharing change. Account, folder, pin, source identity and the row are checked again right before the upload and before the link is written to the same row. The board shows the request as "(standing)" and "Verified in Drive, not yet confirmed" until the watcher reads `Playback confirmed` on the row; the board only displays that record.

**Held, never rerouted.** A standing request is always judged on the profile as it is on disk now: at each retry, right before bytes move, and before a queued reply or link is written. If standing is switched off, the operations list drops `playback`, the activation, reviewer, channel or Drive destination changes, or the row becomes the fixed grant's row, the request is held and nothing falls back to the fixed path. A lower `max_seconds` or `max_bytes`, a locker-room setting turned off, or a changed original (file, ID or name now ambiguous) stops the transfer. The row must be For Production (never Everyone); after production has answered, the reviewer's follow-ups on the row it handed back are accepted. Source folders that are links, or reach another pipeline or the renders through a link or `..`, aren't read. Recordings without an audio track are declined (original synced audio is the point). A backslash, tab, carriage return or hidden character in a request is a question, never stripped, and the Reply can't change the request's kind.

A queued link is judged the same way: the delivery's length, size and the locker-room and operations settings are checked against the profile as it is now (and the cap accepted when the request was pinned is the floor), and the profile and row are read again after the slow Drive checks, immediately before the link is written. A second request line in the Details is a question and never changes where the request goes: the Entry's line decides.

**Confirmation** is the reviewer's own `Playback confirmed` line written after the delivery marker that is actually on the row, for the revision delivered. Text from before the marker, on a closed row, while a delivery is still waiting to be posted, or inside a correction doesn't count.

**Roll out:** keep it off; set up the Drive destination as in [dot-pilot.md](dot-pilot.md) (the check by `install-watcher.sh` covers the folder); fill `standing`; check `inventory`; set `enabled` and `activated` together, approved by the creator; watch the board for the first request. **Turn off:** set `standing.enabled` to false. Open standing rows are held with no further work, nothing in Drive is changed or removed, and fixed grants are unaffected.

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

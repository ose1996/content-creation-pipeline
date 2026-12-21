# Play a moment against its source

Use synthetic inputs in an isolated checkout. The command makes a short private excerpt for each moment so a reviewer can verify it without downloading the full recording. It is off by default. It never polls the watcher, contacts a service, renders a post, writes copy, publishes or schedules. A ranking is editorial context only. It grants no playback sign-off, edit approval or scheduling authority. A real pilot, and any private delivery to a reviewer, need separate authorization.

```sh
python3 -B engine/source_review.py example snapshot.json synthetic.mp4
python3 -B engine/source_review.py example snapshot.json synthetic.mp4 --search 'deferred cable row'
```

Open `workspace/example/data/source-review/review.html` locally. The page loads nothing remote and has no links that leave the folder.

## Supply one private snapshot

See `snapshot()` in tests/test_source_review.py for a working example.

- Set `source_review` to `true`, `access` to `private` and `max_bytes` to the storage cap for this folder. Supply `source_hash` (bare SHA-256 of the local recording), `policy` and `analyzer` version identifiers, and the OF-008 `live` and `manifest` records with matching `sid`/`source_id` and `duration_s`. Words are `w`, `start` and `end` in recording seconds. Optional `confidence`, `uncertain` and `inaudible` mark words the transcriber was unsure of. Set `has_audio` to false for silent footage.
- Candidates may add `references` (other proposed ranges, each with `by`), `counts` (`value`, `by`), `attempts` (`at`, `status` completed, disputed or failed, `by`), `markers`, `rack_at`, `release_at`, `settle_at`, `speakers` (`range`, `role` creator, viewer, other or unknown), `links` (`id`, optional `sid` and `source_hash` for another session, `role`), `role: supporting` for footage that supports another moment, `unusable` (a reason) and `ranking`.
- `batch_limit` caps how many moments get an excerpt in one run, in ranking order. Moments beyond it stay listed and searchable with a `batch_deferred` reason.
- `privacy_checks` lists intervals a person has checked on this recording (`range`, `media`, and `private_chat` and/or `sensitive_audio` as true or false). Human OF-009 observations in `workspace/<pipeline>/data/offline-review` count as a private chat check, never as a sensitive audio check. `sensitive_audio` lists intervals to withhold. `advisory` takes OF-010 discovery items; a `possible_text` signal blocks, and an item that records a privacy concern blocks as a prior hold whatever its OF-010 status (held included). Concerns are read from the item and its `seen`, `acted`, `evidence`, `visual` and `automatic` records: a true `private_chat` or `sensitive_audio` flag, or a `reason`, `why` or `issues` text naming private chat, privacy, sensitive audio or possible on-screen text, in words or as the codes `private_chat`, `sensitive_audio` and `possible_text`. `reason` and `why` must be a string or a list of strings, `issues` a list of strings, and nested records objects, or the run stops. OF-010 only flags possible on-screen text: no machine signal clears an interval or certifies audio. All of these are optional. Privacy flags must be JSON `true` or `false` (`1` and `0` are refused), and advisory signals must use the OF-010 vocabulary exactly. A malformed or unlocatable privacy record, hold or signal stops the run with nothing playable.
- `publications` holds local publication evidence: `complete` (true only if the history is known to be complete) and `records` with `id`, `status` (published or unpublished), `platform`, `date`, `url` and `segments` (`source_hash`, `range` in source seconds, optional `at` in the post). One record can mix trims and other sources.
- Creator rules live in the profile. `profile.source_review.min_standalone_reps` applies a minimum to standalone sets only (for OseFit, set 5 in its own pipeline profile); the engine default has none, and speech is never scored by reps. `uncertain_below` sets the confidence below which a word is marked uncertain (default 0.5).

Keep the snapshot, recording and output private. Never commit them.

## What the page shows

Each moment has a timeline: hatched context on both sides, the proposed range in the middle. The excerpt is the proposed range plus 3 seconds either side, clamped to the recording, at full frame and normal speed with the recording's own audio. Truncated context, a set that may run past the recording, and a recording without audio are flagged. A set runs through release and settle, and an exchange runs through the complete answer even past a short detection. Nothing is shortened silently. If the excerpt would exceed 120 seconds it is blocked instead.

Marker buttons (setup, first rep, last attempt, rack, release, settle, or question and answer) are keyboard buttons that seek the player. Each shows source and excerpt time, and the clock under the player shows both while it plays.

- **Range** stays provisional, with every proposed range and its provenance, until a reviewer confirms one. Confirmation cannot cut the required span.
- **Reps** list each attempt with its status and source. Completed and disputed attempts are counted separately; conflicting reported counts stay visible and no count is derived without attempt markers.
- **Transcript** shows every timed word with its source and excerpt times, role and region, with uncertain, inaudible and withheld spans marked. Roles never identify a person. It is labeled exact only after a reviewer verifies the displayed revision against the excerpt audio and no uncertain span remains.
- **History** shows exact interval matches with source and mapped post intervals: published (platform, date and link), partial reuse, unpublished edits, unverified records and candidate overlaps. Without a complete history, freshness is unknown.
- **Reasons** keep the original bank reason and holds, batch deferral, overlap with a linked candidate and an unusable source as separate entries with their evidence. Linked footage from another session is labeled and never merged into the excerpt.

## Record a decision

```sh
python3 -B engine/source_review.py example snapshot.json synthetic.mp4 --confirm pullup 10 25 --reviewer dot
python3 -B engine/source_review.py example snapshot.json synthetic.mp4 --correct smith marker:rack 45.2 --reviewer dot
python3 -B engine/source_review.py example snapshot.json synthetic.mp4 --correct pullup attempt:6 completed --reviewer dot
python3 -B engine/source_review.py example snapshot.json synthetic.mp4 --verify-transcript hammer REVISION 47.0 61.0 --reviewer dot
```

The page shows the correction command for the player's current time. Each decision is versioned and bound to the recording hash, the moment's inputs and intervals, the transcript, policy, analyzer, profile rules and tool versions. When any of those change, the decision is shown as stale and not applied. A later correction makes an earlier confirmation stale. Transcript verification takes the revision and exact excerpt interval the page displays, and is refused for a stale or unknown revision, another interval, a blocked or deferred moment, a silent recording, an excerpt without audible synchronized audio, or an empty transcript. A changed recording, interval, transcript, policy, tool or privacy record makes a new revision.

## Privacy and storage

Every run, and the command line before it reads the snapshot or parses any number, first removes the old page and makes every excerpt unreadable (mode 0200). Only excerpts verified in that run for unblocked moments (unverified ones included) are made readable again, so a malformed snapshot, a failed check, changed privacy evidence or any later error leaves nothing playable. Files the tool did not name `excerpt-*` are never touched, and nothing is deleted except the old page. Each excerpt's key binds the recording, interval, audio, media tools, the moment's inputs and every privacy record touching the excerpt.

Every run evaluates all the privacy evidence it is given. Playback is blocked, and no excerpt is made, when the excerpt or either context margin overlaps a private chat report, a possible on-screen text signal, sensitive audio or a prior privacy hold (including a held advisory item with a privacy concern), or when any other blocker applies. The block names the part affected and replaces any warning. While blocked, the transcript is withheld and cannot be verified. Private chat is never transcribed, and no transcription is run here.

A documented human check is not required. Where the excerpt or either margin has no person's check for private chat, no person's check for sensitive audio, or no OF-010 signal, the owner-only private page still plays it but shows a visible **Unverified, not cleared** warning naming each part and interval. Missing evidence is reported as unverified or unknown, never as safe, and the report counts such excerpts under `metrics.unverified`. A warning grants nothing: transcript verification, confirmation, and every editorial and release gate work as before.

The folder `workspace/<pipeline>/data/source-review/` is owner-only (0700, files 0600) and outside Git. Writes go through `.pending` names. An excerpt gets a receipt only after its picture length, audio track and audio activity match the source interval; anything else is removed and reported. Storage over the cap blocks the excerpt. The folder is opened one component at a time without following links; every component under the checkout must be a real directory you own that others cannot write. Files are read, written, re-moded and removed through that directory, and only when they are plain files you own with a single name, so neither a symbolic nor a hard link can redirect them. Unsafe permissions, links or a readable-by-others file stop the run; linked entries are left untouched.

An interrupted write stops every run until you pass `--reconcile`, which removes only this tool's pending, receipt-less or receipt-only excerpt files and reports them. Changed inputs produce new excerpts; old ones are listed under `stale_files` and removed only with `--prune-stale`. A missing, unreadable or changed excerpt blocks its playback until reconciled. Encoding takes the render lock and never removes another process's lock.

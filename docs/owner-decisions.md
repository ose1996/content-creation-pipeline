# Owner decisions (OF-023 / OF-024)

Three things are documented here. **Skill approvals** and **engineering approvals** (below) are real records of the
owner's decisions, each off by default with its own switch and store. **The offline core** (the rest of this file) is
fictional only and stays unconnected to them.

## Skill approvals (`engine/owner_approvals.py`)

One action, `skill-discovery`: the owner approves **private offline evaluation of one exact tree digest, within
existing authorized limits**. It never means install, activation, publication, network or spending, and no code path
here has any of those effects. Starting a plan and deploying are "Engineering approvals" below. Publication,
skill activation and the other reserved decisions still need the owner directly.

**Switch.** `"dashboard": {"owner_approvals_enabled": true}`, exactly `true`; default `false`. A written
`"enabled": false` in the same section turns it off too. Off, the page route, its links, submissions, every command
and the status panel don't exist and nothing is written to the store. It is asked again after the password hash and
around every write.

**Where.** `~/Library/Application Support/ContentStudio/ModelControls/<pipeline>/` (0700), the model settings folder:
`owner-approvals.sqlite3` (0600), which also holds the lead records. The store is its own database with rollback journal
(`DELETE`) and `synchronous=FULL`. It carries an immutable mode marker, checked with the exact schema on every open, so
a fictional or another profile's store is refused. Every table is append-only. It is created only by `init`.

### Lead commands

Run from the main checkout with its `.venv`, after the sign-in store exists (`model_controls.py init <pipeline>`).

```
V=".venv/bin/python -B engine/owner_approvals.py"
$V init bodythesis            # once, when the owner has approved creating the real store; records the lead
$V lead bodythesis            # record or renew the current lead for 24 h
$V queue-skill bodythesis natural-speech-editing \
    --provenance "Written in this project" --license "Own work" --review "Independent Codex content review" \
    --screen "3/3 synthetic text screens" --screen-digest <sha256 the screens tested>
$V queue-source bodythesis some-skill --url https://example.com/skill --revision <rev> \
    --provenance "Upstream" --license "Unknown" --review "None"      # shown held: nothing exact to approve
$V revalidate bodythesis natural-speech-editing       # after a handoff change or expiry
$V show bodythesis natural-speech-editing             # before acting: exit 0 only if approved now
```

**One trusted checkpoint.** Set its path in the private profile; there is no default:

```json
"dashboard": {"owner_approvals_enabled": true, "owner_approvals_checkpoint": "/absolute/path/to/checkpoint.md"}
```

It must be absolute and already normal (no `..`, doubled or trailing separators), and a real file of this user's in real
folders: no link anywhere on the way, and nothing another account can change. `--checkpoint` is optional and may only
repeat that exact string. `init` binds the path into the store's immutable metadata. A missing or changed setting then
refuses every access (commands, page, decisions, status), so editing the profile can't move authority to another file.
The service compares the string only and never opens the file. There is no command to rebind: moving the checkpoint
needs a separately approved step.

A command goes ahead only when the switch is on, the selector in the main checkout's `AGENTS.md`, that checkpoint's one
`## Checkpoint` section's `Lead … · session … · handoff …` line and this session (`CODEX_THREAD_ID`, or
`CLAUDE_CODE_SESSION_ID`) agree. A Codex lead's command inside a Claude session is refused. All of it is checked again
inside the write transaction and before its commit, and once more before `show` succeeds. `show` also needs the lead
record to match that lead and be unexpired. Commands print one JSON line, never a candidate's content; exit 1 is a
refusal, 2 bad usage. `show` and a decision read the candidate and stored snapshot first, then check the switch, lead,
lead record, binding expiry and (for a decision) the form's own expiry at that later moment.

**Renewing the lead record.** Every command but `show` records the lead in the same transaction as its write. The
record lasts 24 hours, so a session still leading after that runs `lead` again. Each new interactive lead session has a
new session ID and handoff: after it updates the checkpoint it runs `lead`, then `revalidate` for each skill still
wanted. Until it does, the previous record stands for up to its 24 hours on the page and status; `show` refuses
because the actual lead no longer matches. After expiry, items show as held and the status page says unavailable.

### Candidates

Only `workspace/skill-candidates/<name>/` of the main checkout; names are lowercase words joined by hyphens. A tree is
refused whole for: a link (symbolic or hard), a special file, a file others can write, anything outside `SKILL.md`,
`LICENSE*`, `agents/`, `assets/`, `references/` and `scripts/`, an unlisted extension, a hidden or unusual name, names
that differ only by case or Unicode form, a file that isn't UTF-8 text, or more than 64 files, 128 KiB per file, 1 MiB
in all or 4 levels.

**Tree digest.** SHA-256 over these bytes: the tag `content-studio-skill-tree-v1` and a newline, then for every file,
ordered by the bytes of its UTF-8 path:

| Bytes | Content |
| --- | --- |
| 4 | path length, big endian |
| that many | the path from the candidate's folder, `/` separated, UTF-8, Unicode NFC |
| 1 | `00`, or `01` when any executable bit is set |
| 8 | file size, big endian |
| 32 | SHA-256 of the content |

The exact text is stored under that digest, so the page shows what was queued. Before a stored snapshot or a decision is
used (page, status, `revalidate`, deciding, `show`), its paths, order, types, limits, sizes, hashes, credential scan
and tree digest are checked again, and a receipt must have exactly its fields and agree with its proposal, its one
decision event and the binding that stood then. Anything else refuses the whole operation.

A credential scan runs before anything is stored. It is a heuristic: a hit names the file and rule, never the value,
and no hit doesn't prove there is no secret. Provenance, license, review and screen results are **reported by the
lead** and shown as such. A screen result carries the digest it tested (a tree or one file); the page says whether
that matches. Screens run before an approval are not activation validation, and results for other bytes don't
transfer. Source links are plain text, never fetched; their bytes are unverified, and a source proposal can't be
approved. Queue the materialized candidate separately.

### States

A proposal is one `(profile, skill-discovery, name, tree digest)`, kept for good. Changed bytes are a new revision that
replaces whatever of that skill is undecided. **Declined is final** for that digest.

It is bound to a lead session, handoff and a 7-day expiry. `revalidate` (or `queue-skill` with exactly the same
evidence) renews the binding and records the old and new handoffs, only if identity, bytes and evidence are unchanged.
It never creates or changes a decision. Differing bytes or evidence hold it; a hold for differing evidence is released
only by queueing the original evidence again. Held or expired items can't be decided or acted on.

### Deciding

On the owner's page (docs/model-controls.md), "Skill approvals": the files with scripts flagged, invisible characters
written out and any truncation said. A decision needs the signed-in session, its CSRF token, in the password mode the
password again (same throttle as sign-in; the local-link mode has none, docs/model-controls.md, "Signing in without a
password") and a signed, 10-minute challenge bound to the session, sign-in epoch, proposal, revision,
digest, evidence and the binding shown (session, handoff, expiry and its event). The bytes, lead and binding are
checked again. The sign-in store is held first and the approvals store second, both with bounded waits; lead records
are written under that second lock, so none changes between a decision's read and its commit. The receipt and its
event are one transaction. The same choice sent again with the original, unexpired form in the same session returns
the first receipt and records nothing; a different form or the other choice is refused. Enter in the password field submits
nothing.

The status page shows only how many are waiting, without names, and a link to the local page. Held and expired ones
aren't counted. With no verified lead record, or a store that can't be read (an interrupted write included), it says
**unavailable**, never zero; a lead command or a decision recovers an interrupted write.

### Limits

- Anyone who can write this user's files can change the store, the lead records, the checkpoint or the candidates. This
  is a record of the owner's choice through the signed-in page, not tamper protection.
- The service never reads the vault. After a handoff it trusts the previous lead record, for at most 24 hours, until
  the new lead records itself. `show` reads the actual checkpoint, so act only on it.
- The session variable identifies a session; it doesn't authenticate one.
- Approval binds bytes; nothing here runs or isolates the evaluation. Whoever evaluates runs `show` first and uses
  exactly that digest.

### How a decision was signed in

A new receipt says `"auth_method": "password"` or `"local-link"` inside its stored JSON, and the event holds that
JSON's hash. A receipt without the field is from before it existed, when only a password could decide, and reads as
`password`. The page and `show` report what the receipt says; changing the mode relabels nothing. A `local-link`
receipt means a session opened by the private link decided, not that the owner personally clicked. No table changed.

### Turning it off

Rolling back means setting the switch to `false` (and the sign-in mode back to `password` if wanted) **with the current
code**. Keep the database: it is the record. Earlier code gives no read guarantee: it may refuse a whole store holding a
newer receipt. Current code still reads older records.

Tests: `python -m unittest tests.test_owner_approvals` (temporary stores and synthetic candidates only).

## Engineering approvals (`engine/engineering_approvals.py`)

For decisions that need the owner. Routine work, fixes and local integration merges inside an approved scope keep their
standing authority and are not queued. Two actions, hardcoded:

| Action | A recorded approval means |
| --- | --- |
| `scope` | Start the one displayed plan revision, within its stated limits. Never deployment, spending, live access or role changes, whatever the plan says. |
| `deploy` | One local fast-forward of the running checkout's branch from the shown base to the one shown commit. No push to main and no restart. |

**Nothing is executed.** No code here starts, merges or restarts anything, and nothing claims an action was done. The
lead runs `show` immediately before acting, then acts under the existing rules and rechecks its own authority and
conditions. A later direct instruction from the owner overrides any receipt.

**A receipt authorizes nothing until the shared instructions (`AGENTS.md`) say that the lead may act on it.** That
change is reviewed and approved by the owner on its own. It must also say that deploying a commit again after a
rollback needs the owner's direct approval: after a rollback the checkout is at the base again, and `show` can't tell
that apart from never having deployed.

**Updating the checkout may change what the Watcher or later engine processes load, even without a restart.** The page
says so on every deploy request.

**Switch.** `"dashboard": {"engineering_approvals_enabled": true}`, exactly `true`; default `false`, and a written
`"enabled": false` turns it off too. It uses the same checkpoint setting, `owner_approvals_checkpoint`, and the same
page, password and session as skill approvals; neither switch turns the other on. Off, there is no route, link, status
panel, command or store access.

**Where.** `engineering-approvals.sqlite3` (0600) beside the skill store, with the same rules: explicit `init`, a mode
marker and exact schema checked on every open, append-only tables, `DELETE` journal, bound to the profile and
checkpoint path, its own lead records (24 h). Page and status reads open it read-only.

### Lead commands

```
E=".venv/bin/python -B engine/engineering_approvals.py"
$E init bodythesis          # once, when the owner has approved creating the real store
$E lead bodythesis          # record or renew the lead for 24 h; after every succession
$E queue-scope bodythesis of-000-example \
    --synopsis "One line: what the plan changes" --limits "Its stated limits" \
    --reviewer-model claude-opus-5-6 --reviewer-session <id> --author-session <id> --verdict approve \
    --review-revision r1 --review-digest <sha256 of the plan file the reviewer saw>
$E queue-deploy bodythesis --candidate <40-hex> --base <40-hex> --branch <current branch> \
    --synopsis "What changes" --limits "What is not included" --checks "Tests run and their result" \
    --reviewer-engine codex --reviewer-model <the Codex model used> --reviewer-session <id> --author-session <id> \
    --implementer-session <id> --verdict approve --review-revision <the candidate>
$E revalidate bodythesis <id>   # after expiry or a handoff change
$E show bodythesis <id>         # immediately before acting: exit 0 only if approved now
```

**Plans** are read only from `workspace/approval-plans/<slug>.md` of the running checkout: a `0600` file of this user's,
not a link or hard link, in real folders, UTF-8 text of at most 64 KiB, with no hit of the credential heuristic. The
queued bytes are stored, shown whole and hashed; the live file must still match them. `scope` is supported only on the
Codex lead's route, with a review by exactly `claude-opus-5-6`. There is no fallback model or role.

**Reviews are what the lead reports.** The model, verdict, sessions, checks, synopsis and limits are shown as reported:
nothing calls a model or proves who reviewed. A commit review must be reported as engine `codex` with its model and
session; a Claude model or another role is refused. The reviewer's session must differ from the author's and, for a commit,
the implementer's. Only an approving review of exactly this plan digest or commit can be queued.

**The checkout** is always the one this code runs from; no argument names another. At queueing, on the page, at the
decision and at `show`: the branch is the expected one; `HEAD` is the base and not already the commit; both are commit
objects and the commit descends from the base; the changed paths (no rename detection) are at most 200 and unchanged;
no Git operation (sequencer and bisect included), grafts file or index lock is present, asked again with the branch
and `HEAD` after the slower checks; no changed path or folder above one has two spellings that differ only by case or
Unicode form; and nothing staged, unstaged, untracked **or ignored** is where
the fast-forward would write or delete, file and folder conflicts and empty folders where a file must go included. A
tracked folder may become a file only if it holds nothing but what the commit removes. Other local changes are left
alone.
Submodule changes are refused. Git is only read, with replace objects, lazy fetch, optional locks, hooks, the file
monitor, external diff, textconv, user and system configuration and every transport off, and a 10-second limit. File
contents are compared by hashing them here, so no configured clean or process filter runs. A checkout that relies on
line-ending or other conversion for an affected file is held.

### Requests and decisions

One request per action, target and revision: a plan's file name and digest, or the checkout, branch and commit. The
base is evidence, not identity.

- Queueing the same again renews the binding and records nothing new.
- A changed review or base on an undeclined **deploy** request marks it superseded and creates one linked replacement,
  which needs a new decision.
- Any other changed evidence (a plan's review, a synopsis, limits) holds the request until the original is queued
  again.
- A changed plan file is a new request; undecided ones under that name are superseded. An approval of the earlier bytes
  stays on record and applies only while the file has exactly those bytes.
- **Declined is final**: for a plan digest under any file name, and for a commit on that checkout and branch whatever
  the base or evidence.
- A request expires after 7 days or with the lead's handoff. `revalidate` renews it, undecided or approved, only while
  everything it rests on still holds. It never creates or changes a decision.

Deciding works as for skills: session, CSRF token, the password again in the password mode, and a signed 10-minute form bound to this store,
action, request, evidence and binding, so a form for one store is refused by the other. The same choice sent again with
the original form returns the recorded receipt and adds nothing. The receipt names the store and action.

**The status page** shows only the number recorded as pending, or unavailable. It reads the store and the recorded
lead's expiry: no Git, plan file or selector, and nothing is renewed. A request that would show as held on the approvals
page can still be in that count.

**Limits.** The same as skill approvals: a record, not tamper protection, under one macOS user; the service trusts the
current lead record and never reads the vault, while `show` reads the actual checkpoint. `show` is a check at one
moment; the checkout can change before the lead acts.

**Turning it off.** Set the switch to `false` with the current code. Keep both databases; earlier code gives no read
guarantee for newer records.

Tests: `python -m unittest tests.test_engineering_approvals` (temporary stores, a throwaway checkout, synthetic plans).

## Automatic deployment

Off unless `dashboard.automatic_deploy_enabled` is exactly `true` with engineering approvals on. An approval of this
kind lets a short local job apply one exact, independently reviewed fast-forward once, with no chat open. The receipt
carries these words: "Approval authorizes the local deployment worker to apply this exact independently reviewed
fast-forward once, even when no chat is open. It changes the running checkout, pushes nothing, restarts nothing, and
permits no repeat after application or rollback." It uses no model and no network.

It is a separate kind: its own store (`engineering-auto-deploy-v1.sqlite3`), mode `real-engineering-auto-deploy-v1`,
proposal IDs and receipts. Manual deployment, plan and skill approvals are unchanged, and none of their receipts can
start it.

    python3 engine/engineering_approvals.py init-auto <pipeline>
    python3 engine/engineering_approvals.py lead-auto <pipeline>
    python3 engine/engineering_approvals.py queue-auto-deploy <pipeline> <the queue-deploy arguments>
    python3 engine/engineering_approvals.py revalidate-auto <pipeline> <id>      undecided requests only

**What it may change.** Only modified engine `.py` and `.html` files, `docs/*.md`, `README.md`, `tests/*.py` and
`render/src` sources. Everything else is refused at queueing and again before the merge: `AGENTS.md`, `CLAUDE.md`,
dot files and folders (`.gitattributes`, `.claude`), pipeline profiles, shell scripts and launchd files (the Watcher's
startup guard included), new or removed engine files, links, submodules, and the approval, sign-in, profile, model,
guard and worker modules with the two documents describing that authority. Those stay with the lead's release.

**Authority.** The request is bound to the checkout, branch, base, commit, paths, review and the lead's handoff, for 7
days. The lead record's 24-hour expiry doesn't apply to these decisions alone; nothing is renewed or forged. The worker
reads the switch, receipt, recorded lead, trusted checkpoint and selector after it takes the lock and again immediately
before the merge. A decided request is never renewed.

**Jobs.** One per receipt: `waiting` (a Watcher run, render or Git operation; tried again until expiry), `applying`,
`applied`, `blocked` or `present` (the checkout already had the commit; the worker didn't apply it). `blocked` is final
for that receipt: queue the manual deployment instead. The guard record is written first, then `applying`, both before
Git starts; `applying` is never retried. The checkout and then the authority are checked once more in between. A guard
record left without an `applying` job is cleared by the worker only when its paths match `HEAD`, else it becomes
`mixed`. After
an interruption the worker reads the checkout back: at the commit with matching files it records `applied` (recovered),
otherwise `blocked`. An applied job stays applied after a rollback.

**The lock.** `workspace/.deploy-guard/` holds one lock for the canonical checkout, shared by every pipeline.
`watch.sh` takes it shared before loading any other repository code and holds it until the run and its children end; the
worker takes it exclusively, waits at most 90 s, and Git inherits it. A waiting worker makes new runs stand aside. It
never touches the render lock. It does not serialize the owner's page, the health monitor, interactive Git or manual
commands: don't use Git in the checkout while a job is applying. A long-lived process started by `NOTIFY_CMD` would
keep the lock and leave jobs waiting.

**Recovery.** If the Watcher log or `launchd.log` says "Production recovery needed", the lead compares the paths in
`workspace/.deploy-guard/state.json` with `HEAD` and restores them (index and files) to whatever `HEAD` is, with the
owner's authorization. The next run resumes by itself once they match. An `applying` record is settled by the worker's
next run; if the job was removed, run `approved_deploy.py run <pipeline>` or reinstall it first. The worker never rolls
back.

**The job store** is created only while the automatic store holds no approval, so install (step 3) before the first
request is queued. If it is lost after any approval it is not recreated: automatic deployment stays unavailable for that
pipeline, and the manual route still works.

**Declines** are final across both kinds: a commit declined on a checkout and branch can't then be queued as the other
kind. Approvals never carry across.
A later decline counts too, when both kinds were already queued: the other request reads as held and can't be decided,
`show` refuses it and the worker records `blocked`. An existing but unreadable other store does the same. Each store is
read briefly and alone. A decline recorded after the last check, with Git already starting, undoes nothing, and an
`applied` record stays. The status page's pending count may still include a held request.

**Activation**, each step separately authorized by the owner:

1. Release this code by hand while the Watcher is idle.
2. `engine/install-approved-deploy.sh <pipeline> --probe`: one launchd run that only reads the checkpoint and selector.
   If it is refused (macOS privacy protection, for instance), leave the switch off and ask the owner. No copy of the
   checkpoint and no permission workaround.
3. `engine/install-approved-deploy.sh <pipeline>` installs the job (at load, then every 60 s).
4. Set `automatic_deploy_enabled`, run `init-auto`, and refresh the owner's page service.

**Turning it off.** Set the switch to `false`: nothing new is applied and waiting jobs become `blocked`. An interrupted
job is still read back. `engine/install-approved-deploy.sh <pipeline> --remove` uninstalls the job. Stores, receipts and
job records stay. Disabling rolls nothing back and permits no redeploy.

**Limits.** As above: a record under one macOS user, not tamper protection. The review is what the lead reports; the
receipt binds it and doesn't prove it. Any process of this user could technically use local credentials; agents must
never pair with the page or submit a decision.

**For the pages.** `approved_deploy.decisions(name, now)` returns each automatic request with `state`, `why` and `job`;
`oa.decide(..., book=ea.AUTO_BOOK)` records a choice (`on` must ask `ea.auto_enabled`); `approved_deploy.summary(cfg,
now)` gives `pending`, `paused`, `jobs` and `problem` from the records alone; `workspace/.deploy-guard/guard-status.js`
holds `showGuard({"paused": …, "reason": …})` while or after runs were refused.

Tests: `python -m unittest tests.test_approved_deploy tests.test_deployment_guard` (temporary stores and checkouts;
launchd is never called).

## Offline core

**Fictional records only. Not an approval channel.** `engine/owner_decisions.py` and `engine/decision_evidence.py`
are a standard-library core with no server, interface, command line, environment variable or default path. Skill
approvals borrows only the evidence module's text check; nothing runs the core, and the existing approval channels keep all authority. The Watcher and status page
are unchanged.

What it does not give you:

- **No authentication.** The owner identity comes from an injected `authenticator(credential)`; only fakes exist.
  Reviewer, author, implementer and outcome attester names are recorded text.
- **No tamper protection.** A digest mismatch is detected when a stored payload differs from its digest. Anyone who can
  write the database file can change the payload, digest, receipts and journal together, or drop the triggers that
  refuse updates and deletes. Nothing is signed or hash-chained.
- **No effect.** `approved`, `started` and `verified` are journal entries. Nothing is executed, sent or retried.
- **No real evidence.** No media is read or made. Evidence is advice only and edits nothing.

Refused operations raise `DecisionError` or `EvidenceError` (both `ValueError`) with a fixed code that never echoes
input.

## Evidence record (`validate_evidence(record, now)`)

Fields (all required; unknown fields are rejected; `schema_version` 1, `fictional` true):

| Field | Meaning |
| --- | --- |
| `evidence_id` | stable ID |
| `asset`, `revision` | `{id, sha256}` of the source asset and the edit revision |
| `capture` | `{version, captured_at, captured_by, environment, handoff}` |
| `access`, `expires_at` | an access label (it grants and enforces nothing) and an expiry |
| `timebase` | `{fps: {num, den}, speed: {num, den}, tolerance_frames: 0 or 1}`; 29.97 fps is `30000/1001` |
| `segments` | `[{source: [start, end], edit: [start, end]}]`, integer frames, half-open |
| `points` | `[{id, source_frame, edit_frame}]`; `edit_frame` is the claimed position or `null` |
| `comparisons` | `[{id, field: transcript or caption, source_frame, before, after}]` |
| `waveform` | `none` or `illustrative` |
| `claimed_status` | optional and ignored |

`speed` is source frames per edit frame, separate from the frame rate. Each segment's edit length must agree with its
source length at that speed within the tolerance. Retained frames are mapped to edit frames and to exact rational
seconds. A frame at a segment's end belongs to whatever follows it. The tolerance never extends an interval: a
position past the end of a shortened edit segment is `missing`, and a claimed position outside the segment that
retains the frame is `conflicting`.

`captured_at` must not be after `now` (`future-capture`) and must be before `expires_at` (`bad-capture-time`); such
records are refused.

The computed `status`, worst first: `expired`, `conflicting` (length, claimed position or overlapping edit intervals),
`ambiguous` (a frame reused by more than one segment), `missing` (a frame in no segment, or nothing to check),
`consistent`. `consistent` means only that the claims agree with each other. It is never "verified", and an
illustrative waveform stays illustrative. Comparisons report exact changed token positions, splitting on single spaces
with no change of case, punctuation or spacing.

Text is capped at 512 characters and lists at 200 entries. Floats, control bytes, data URIs, long encoded blobs,
absolute or `file:` paths, URLs carrying credentials or a query, and obvious credential strings are rejected. This is a
guard against mistakes, not a secret scanner.

`coverage_entry(record, now)` returns the `(id, {digest, revision, environment, handoff, captured_at,
expires_at})` a current state lists for a consistent record. Environment and handoff are the ones recorded at capture.

## Proposals

Payloads are canonical JSON (sorted keys, no spaces, UTF-8, no floats or duplicate fields); the SHA-256 digest covers
every field:

`schema_version`, `fictional`, `proposal_id`, `action`, `target`, `environment`, `handoff`, `revision`, `scope`,
`reason`, `evidence` (`[{id, digest}]`, at least one), `expires_at` (`YYYY-MM-DDTHH:MM:SSZ`), `coverage` (`none`),
`review`, `budget` (`{currency, minor_units, calls}` or `null`; required for `spend`), `owner_id`, `supersedes`.

`target` must already be normalized. No action implies another. Unknown actions are refused.

| `action` | Required `review.kind` | `revision` |
| --- | --- | --- |
| `scope` | `plan-review` | fixed plan revision |
| `push-main`, `deploy`, `restart` (activates code) | `commit-review` | 40-character SHA |
| `skill-activation` | `version-review` | pinned `x.y.z` |
| `restart-no-code`, `spend`, `publication`, `routing-change`, `data-cleanup`, `live-access` | none | fixed request revision |

A review is `{kind, reviewer, author, implementer, verdict: "passed", revision}` with a reviewer who is neither the
author nor the implementer, at exactly the proposal's revision. Where no review is required, `review` is `null`, or a
`policy-review` when the current state sets `require_review` for that target. `restart-no-code` is only for a restart
that activates no code; the core trusts the action stated.

## Store

```python
store = OwnerDecisionStore(path, owner_id=..., authenticator=..., clock=..., current_state=...)
store.submit(proposal)
nonce = store.challenge(proposal_id, digest, credential)
store.decide(proposal_id, digest, "approved" or "declined", nonce, credential)
store.start(proposal_id, digest, execution_id)
store.record_outcome(evidence)
store.get(proposal_id)
```

The database is marked fictional and bound to one owner ID; any other database is refused.

- **One per binding.** `proposal_id` is unique, and so is `(action, target, environment, revision)` among proposals
  that are not superseded. A decided binding stays closed.
- **Replacement.** An undecided proposal that has expired or belongs to a lost handoff may be replaced by a new ID that
  names it in `supersedes`. The replacement must pass the current checks.
- **Same ID, different payload.** Never overwritten. An undecided proposal becomes `held` and cannot be decided; a
  decided one keeps its receipt. Both are journalled. A held binding can be replaced only once it expires or its
  handoff is lost.
- **Deciding.** Authentication comes first. Then, in one `BEGIN IMMEDIATE` transaction, the clock and current state are
  read and the digest, nonce, handoff, environment, revision, scope, budget, coverage, expiry and evidence (listed,
  same digest; captured at the proposal's revision, environment and handoff; capture time not in the future; unexpired)
  are checked before the receipt is written. A busy database or any error rolls
  everything back. A request is expired from the instant of `expires_at`.
- **Replay.** The same nonce, digest, owner and choice returns the original receipt, even after expiry, to an
  authenticated owner. Anything else after a decision is a conflict: journalled, with no change of state.
- **States.** `pending` to `approved` or `declined`; `approved` to `started`; `started` to `uncertain`, `verified` or
  `failed`; `uncertain` to `verified` or `failed`. `start` repeats the current checks and works once. An uncertain
  outcome is never retried.
- **Outcome evidence** is `{fictional, proposal_id, digest, revision, execution_id, outcome, observed, attested_by}`.
  It is attested by the caller and not checked against any system.

## Still pending

Each needs its own security review, plan and owner approval:

1. A separate authenticated local browser component: strict Host and Origin checks (including DNS rebinding), CSRF
   protection, a secure same-site session, explicit or device-backed authentication at decision time, and OS identity
   and file access controls for the server and database.
2. A producer of current state and proposals from authoritative sources.
3. Evidence from actual media, with private access, retention and revocation.
4. Any migration of owner authority from existing channels, and activation or release.

## Tests

`python3 -m unittest tests.test_owner_decisions tests.test_decision_evidence` uses fictional data in temporary
directories.

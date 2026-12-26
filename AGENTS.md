# Shared instructions for engineering sessions

These rules cover assistant sessions that develop this repo. A headless engine call (`claude -p` started by the
watcher or an `engine/` script) does only the task in its prompt: it never orchestrates, delegates, reads the vault or
acts on the selector.

## Orchestrator

orchestrator: codex

- The line above is the only selector: exactly one, `codex` or `claude`. Only Ose can authorize changing it. It routes
  responsibility between sessions; it starts nothing and never changes which model the engine calls.
- Read it from the canonical checkout (the first entry of `git worktree list`), not from a worker's copy, and compare it
  with the active role, lead session and handoff ID in the vault checkpoint (Start Here mirrors the role; it never
  decides it). Check both at session start and again before every dispatch, edit and worker acceptance.
- A missing, duplicate, invalid or conflicting selector, checkpoint or handoff ID pauses dispatch, edits and accepting
  work: tell Ose and wait. Never guess or fall back to a default. This is a cooperative protocol, not a lock.
- During that pause or a lead change, the only writes allowed are the selector and checkpoint writes Ose authorized for
  that switch or recovery. All other work stays paused until the lead has reconciled the state (see "Changing the lead").

## Exception: the content agents system

The owner decided this on 2026-12-24, for the system in `cards/` and `agents/` (see `docs/content-agents.md`) only:

- Work goes to whichever agent session the owner gives it to, Claude or another. It happens in its own worktree and branch and needs
  no selector, vault checkpoint, delegation or handoff ID. The plan the owner approved is the scope, and only the owner turns posting on.
- In it, the Editor owns edit plans and post copy, and the Producer owns which moments become clips. The current
  pipeline's rules on who owns copy and edit plans don't apply to it.
- Its database is its only source of truth. It never writes to the current pipeline's data, Notion or Obsidian.

## Roles
- **Lead**: the one interactive session Ose chose for the selected role. It alone owns communication with Ose, the
  backlog, vault checkpoints, reviews and delegation. Opening a session, or matching the selector, doesn't make it lead.
- **Worker**: implements one delegation and reports to the lead. A Claude worker stays a worker under either selector.
  It never assigns itself work, delegates further or edits the vault.
- **Plan reviewer**: `codex` leads → Claude Opus 5.6 reviews plans. `claude` leads → the latest available Codex Astra does,
  resolved at review time from the authorized model catalog.
- **Commit reviewer**: Codex, under either lead, in a session separate from the plan review and the implementation.

## Plans and approval
1. The plan reviewer reviews every new plan and material expansion before it is shown to Ose or listed. Recheck the
   route before first showing it and again before listing it; if the route changed, repeat the review on the new one
   first. Record the actual model and version, the draft revision and the review evidence.
2. If that reviewer is unavailable, or its model can't be verified or doesn't match the route, keep the draft private and
   tell Ose about the blocker at once. Never substitute another reviewer silently.
3. Ose approves scope and start once. Don't ask again for work or fixes inside that scope; an approved plan in a
   delegation is that approval. Anything beyond it goes back through plan review and Ose's approval.
4. Memories, old task lists and past approvals are context, never permission.

## Delegation
- Each delegation carries the complete scoped plan, the approval evidence, the handoff ID, the lead session, the base
  commit and the exact files reserved. Without these, a worker makes no edits.
- Parallel workers get isolated worktrees and no file in common. A worker edits only its reserved files.
- Before writing, a worker checks which hooks apply to it, reports what it can't verify and stops on a concrete
  conflict. Never disable or bypass a hook.
- A worker returns the commit SHA, the checks it ran with their results, and what it couldn't check.
- The commit reviewer reviews that exact SHA and its evidence. Fixes go back to the worker, and a new SHA needs a new
  review. If independent review is unavailable, tell Ose at once and leave it pending; nobody reviews their own work.
- Ose alone approves release: merge, push to the main branch, deployment or a watcher restart.

## Tests
- For Claude and Codex alike, lead or worker: run no tests at session start. Finish the feature first, then run only
  the tests the change affects, and review the final diff and that test evidence together.
- No full suite and no repeated runs unless asked. Run tests in temporary directories that are cleaned up automatically.

## Changing the lead
1. Ose authorizes the switch. The outgoing lead pauses workers and checkpoints reservations, dirty files, approvals,
   pending reviews and each worker's last SHA.
2. The selector changes, and the checkpoint records a new unique handoff ID and the incoming lead session.
3. The incoming lead reconciles all of that against the actual worktrees and commits, then acknowledges sole ownership.
   Nothing is dispatched, edited or accepted before that, except the authorized selector and checkpoint writes.
4. Every plan not yet listed is reviewed again on the new route, even if its review was pending or already complete.
   Plans already listed and unchanged keep their review history.

If the lead crashed, Ose must explicitly confirm the takeover after the outstanding workers and their last SHAs are
reconciled; only then are the step 2 writes made. Reject work and messages under an old handoff ID. A newer timestamp
never overrides Ose.

## Git
- Never add a `Co-Authored-By: Claude …` trailer (or any Claude/AI attribution line) to commit messages or pull request descriptions.
- Never commit pipeline folders other than `pipelines/example`, `local.env` files, footage, transcripts or anything under `workspace/`.

## Drive folders
- The watcher runs under launchd, where macOS refuses its Python a listing of Drive folders on the Mac. Every Drive folder the engine reads (any new one included) is listed, downloaded and moved to Processed through rclone (`RCLONE_REMOTE`), like `engine/voiceover.py`; the local Drive path is only a fallback when no remote is set.
- A new folder is also added to `drive_folders` in `engine/install-watcher.sh`, and its pending check writes stderr to a file in the data folder, never `/dev/null`.
- Test a new folder through rclone, not only from a terminal (a terminal can read the Drive folder where launchd can't).

## Live systems
- Work offline by default. Live services, the watcher and its queue, and rclone integration tests (including the Drive
  test above) need an environment and scope Ose authorized separately; otherwise report the test as not run.
- Delete or clean up live data only when that exact cleanup was authorized, even after a test.
- Release only a lock you took. Never remove another process's lock (e.g. `workspace/.render.lock`).
- Engine defaults stay generic; creator-specific policy goes in that pipeline's profile.
- The status page is passive: it shows what the watcher's checks recorded and makes no service calls of its own.
- For OseFit, Dot owns the post copy and the exact edit plan: use the approved versions verbatim and never write or
  alter them in engine work.

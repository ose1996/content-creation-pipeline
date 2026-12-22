# Owner decision records and evidence: offline core (OF-023 / OF-024)

**Fictional records only. Not an approval channel.** `engine/owner_decisions.py` and `engine/decision_evidence.py`
are a standard-library core with no server, interface, command line, environment variable or default path. Nothing
imports them, nothing runs them, and the existing approval channels keep all authority. The Watcher and status page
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

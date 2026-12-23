# One posting instruction (OF-039)

For a profile with automatic release, a new release package can be posted by one instruction instead of the sign-off
line plus the release line.

## Standing authorization

The profile owner's standing rule: the reviewer's explicit instruction to post a specific current package is enough.
No extra approval and no second release sentence. Quoted text, pasted reports, discussions, approving a preview and
"prepare the package" authorize nothing. Hold, Bank, cancellation and change requests still stop sending.

## Opt in

In `pipeline.json`, with `production_review.automatic_release` already on and valid:

```json
"production_review": { "single_post_instruction": true }
```

Anything other than `true`, `false` or absent blocks release, and keeps the publishing reads strict.

## Giving the instruction

A new package shows the exact line, `<reviewer> post <full package ID>`. Type it:

- as one ordinary paragraph (not a to-do or list item), alone under the Heading 1 `<reviewer> posting`;
- from the shared Notion account;
- at least a minute after the package appears (Notion keeps times to the minute);
- once, replacing any earlier instruction there. Any other line in the section (a hold or cancellation too) blocks it;
  blank lines don't count.

Production adds the empty `<reviewer> posting` heading below the first such package, if the card has none, and writes
nothing under it. The section ends at the next Heading 1, or at a heading production wrote. "Founder sign-off" is not
used by these packages, and no sign-off from the creator is asked for.

Publish decision `Schedule` still picks the slot and platforms. Quotes, code, strikethrough, links, comments, toggles
and nested or synced content never count. A refused instruction shows one reason and the fix in the Production log.

Notion shows only the shared account, not which person typed. Production never writes the line into the posting section,
and refuses the instruction if the configured account is its own integration account.

## Before turning it on

- Confirm the reviewer's lines arrive under the configured user ID (author and last editor).
- Confirm that ID differs from the integration's (`users/me`).

## Changing the option

- Packages issued before opt-in keep the two-line rule until a genuinely new package is issued.
- Turning it off shuts unclaimed single-instruction packages. It issues nothing by itself: turn it back on, or change
  the card so a new package is made.
- Claimed, queued and published items are never replayed.

## Reads

With the option set, the Production log, decisions and card checks use the Notion API only, with no model fallback.
A failed or incomplete read (timeout, rate limit, permission, missing or renamed property, partial pagination,
unknown shape) decides nothing and withdraws nothing. Production retries and reports the outage once.

| When the card can't be read | Result |
| --- | --- |
| Before the claim | Blocked; retried next sync |
| After the claim, before the Drive copy | Claim kept as `waiting`; a later sync takes it up |
| After the Drive copy, or after a send | Stopped for a person to reconcile; never resent |
| Until the slot passes | A new Publish time is asked for; never posted late |

The planner read and send are unchanged, and both still run through an isolated headless Claude call.

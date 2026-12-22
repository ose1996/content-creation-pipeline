# Watcher decision queue: offline prototype (OF-022)

`watcher-decision-queue.html` is a standalone page. Open it in a current browser. It holds invented sample records
only, makes no requests, has no links and cannot approve or change anything. It is not connected to the Watcher,
`engine/status.py` or any live data.

A card under **Needs you** is a display of what a snapshot claims. It is not an approval, and it does not prove who
reviewed anything: reviewer and author names are recorded text that nothing authenticates.

## Snapshot schema (version 1)

| Field | Meaning |
| --- | --- |
| `schema` | `"osefit.decision-queue"` |
| `version` | `1` |
| `fictional` | must be `true` |
| `generatedAt` | ISO 8601 with `Z` or a `±hh:mm` offset |
| `handoff` | the active handoff ID |
| `environment` | the active environment |
| `currentRevisions` | list of `{action, target, revision}`: the current revision of each action and target |
| `records` | list of records |

Record fields:

| Field | Needed by | Meaning |
| --- | --- | --- |
| `id` | every record | stable ID (letters, digits, `.`, `_`, `-`) |
| `action` | every record | category, lower-case words joined by `-` |
| `target` | every record | lower-case, no spaces; parts joined by `.` `_` `/` `:` `-` |
| `revision` | every record | the fixed revision, version or SHA |
| `environment` | every record | where it applies |
| `status` | every record | `pending`, `approved`, `declined`, `covered` or `superseded` |
| `title` | optional | plain-text heading |
| `reason` | pending reserved | why the owner is being asked |
| `evidence` | pending reserved | `{summary, reference}`, both plain text |
| `handoff` | pending reserved | must equal the snapshot's |
| `expiresAt` | pending reserved | ISO 8601 with a zone |
| `coverage` | pending reserved | `none`, `covered` or `unknown` |
| `review` | pending reserved, where the category requires review | `{kind, reviewer, author, revision, verdict}` |

The page never normalizes an action or target for you. One that is not already normalized is malformed.

## Categories and required review

Where a category requires an independent review, `reviewer` differs from `author` (the implementer, for code;
compared ignoring case and outer spaces), `review.revision` equals the record's revision and `verdict` is `passed`.
These names are recorded text. Nothing authenticates them.

| `action` | Meaning | Required `review.kind` | Revision form |
| --- | --- | --- | --- |
| `scope` | new scope or material expansion | `plan-review` of that plan revision | token |
| `push-main` | push to main | `commit-review` of that commit | 40-character SHA |
| `deploy` | deployment, including activating code | `commit-review` of that commit | 40-character SHA |
| `restart` | Watcher restart that activates code | `commit-review` of the commit it activates | 40-character SHA |
| `skill-activation` | activating a skill | `version-review` of the pinned version | `1.2.3` |
| `restart-no-code` | Watcher restart with no code change | none | token (fixed request) |
| `spend` | additional spend or quota | none | token (fixed request) |
| `publication` | publication or distribution | none | token (fixed request) |
| `routing-change` | selector, lead, role or approval-rule change | none | token (fixed request) |
| `data-cleanup` | live data cleanup or deletion | none | token (fixed request) |
| `live-access` | live service or test access | none | token (fixed request) |

A category with no required review still needs the owner's decision and every other check: reason, evidence, fixed
and current revision, environment, handoff, expiry and coverage. Any `review` on such a record is ignored and not
shown.

Use `restart-no-code` only when the restart activates no code change; if unsure, use `restart`. The page cannot check
this: it trusts the action the record states.

Not reserved, so shown under Activity: `routine`, `editorial` (including Dot's editorial work), `technical`,
`approved-repair` (repairs inside approved scope) and `local-merge`. Any other action is unknown: it goes to
Activity and counts as blocked.

## What the page does with a snapshot

The steps run in this order.

1. **Snapshot check.** Missing, malformed, unsupported or not fictional means **Unavailable**: no count and no
   cards. So does a time that is missing, invalid, in the future or 15 minutes old or older. Activity and History
   are hidden too, and the reason is shown. Unavailable is never shown as zero. A fresh, valid, empty snapshot is
   zero.
2. **Record check.** A record missing an identity field goes to Activity as blocked.
3. **Same ID.** Exact copies count once. Different content under one ID gives one blocked Activity entry, and no
   version of it is used. Another pending record for the same request is blocked as well.
4. **Finished records.** A record that is not `pending` goes to History. It overrides pending records with the same
   action, target, revision and environment under any ID, whatever their handoff or expiry.
5. **Eligibility.** A pending reserved record reaches Needs you only if it is complete, unexpired, for the active
   environment and handoff, at the current revision, not covered, and reviewed where its category requires it. If any pending copy of the
   request says it is `covered`, the request is blocked. A blocked record goes to Activity with its reason.
6. **Once each.** The same action, target, revision and environment appears once. Among eligible copies the lowest
   ID (plain character order) is shown. A genuinely new current revision is a new request.

The count of blocked entries is shown beside **Needs you**. A record is in one of Needs you, Activity or History.

Time is checked on each render, once a second, and when the page becomes visible again, using the device clock.
A request is expired from the instant of `expiresAt` onward, and a snapshot is stale from exactly 15 minutes.

## Sample scenarios

The selector offers invented cases. Their times are set when a scenario is opened; choose another or reload to
reset. Left open long enough, any of them goes stale.

## Tests

`python3 -m unittest tests.test_watcher_decision_queue` runs the shipped page scripts in Node 15 or newer with a
small fake page. Without such a Node the tests are skipped, which means they were not run. They do not check layout
or screen-reader behaviour.

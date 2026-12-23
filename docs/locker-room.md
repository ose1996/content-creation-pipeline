# Locker-room footage

Set `broll.locker_room_exclusion` to `true` to exclude a shot when the creator is shirtless in a locker room and someone else appears directly or in a mirror. The creator's own reflection is allowed. A clothed shot or a shot outside a locker room can include other people. Camera focus and editorial checks still apply.

The rule applies to B-roll selection, opener photos, live candidates and revisions, and finished exports including voiceovers and reused edits. Choose an eligible stretch or skip the shot. When a required check is inconclusive, that stretch cannot be used. If a finished edit fails, it cannot advance. A revised edit needs its usual approval. Originals and approved plans are preserved. Historical decisions and already delivered files are unchanged.

The production check uses the existing visual model on temporary contact sheets at four frames per second, in groups of up to twelve seconds. Stills use one frame. A brief appearance between samples or a model mistake can escape detection. Results in `locker-room-checks.json` are specific to the rule, file identity and range. Earlier opener checks cannot certify a shot under this rule. Private source inspection remains available to find a clean range.

## Turning the rule off and keeping exact files

The rule and the byte checks on finished files are separate. Set the top-level `require_exact_export` to `true` (only `true` or `false`; anything else stops the pipeline from loading) to keep every release step holding a post to the exact bytes of a passed export check, whether or not this rule is on. Those steps are the release package, sharing by link, each Metricool send, the release and the automatic release's Drive copy. Absent or `false`, they apply only with this rule on, as before.

Turn `require_exact_export` on, on code that supports it, before turning the rule off. With it on and the rule off:

- Production makes no visual privacy check and never says privacy passed. Export summaries, packages and the status page say the creator checks it manually.
- A pass must still be for the exact version, have no problems and name the file's SHA-256. A missing, unreadable or malformed record blocks. A record saved while the rule was on is read as it is when there is no other; none is rewritten.
- A revision may add physique B-roll, and the default unusable-footage reasons no longer include bystanders (`voiceover.footage.unusable` in a profile still applies as written).
- Picture, sound, ending, caption, approval, Hold and length checks are unchanged.

The one-shot pilot keeps the rule on. The standing excerpt's own precondition is `require_locker_check`.

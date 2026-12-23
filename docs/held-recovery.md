# Held render recovery (OF-036 section 2)

An offline eligibility report and rehearsal for a render held by the incomplete-frame-coverage failure. Code:
`engine/held_recovery.py`. It works on synthetic records only. It has no Notion, Drive, rclone, Metricool, model or
renderer adapter, nothing imports it at run time, and it recovers nothing real.

    engine/held_recovery.py report <records.json>
    engine/held_recovery.py rehearse <records.json> --item <item id>

`report` writes nothing. `rehearse` takes exactly one item, runs it twice against the synthetic records in a temporary
folder that is removed afterwards, and prints both results and the number of effects the repeat made (expected: 0).

## Records
`{"schema": "held-recovery/1", "synthetic": true, "owner", "drive": [files], "items": [...]}`. Each item has `key`
(pipeline, source, cut, card, version), `media` (text that stands for the original export), `trusted`, `current`,
`authorization` and `qa_result`. The pipeline starts `syn`, the source `syn_` and the card `syn-card-`. Objects must
have exactly the expected keys and types; anything else is held. A repeated JSON key, in the records or the journal,
makes them unusable. Every Drive record, trusted record (other items' too), card observation and authorization is
type-checked each time it is read, before anything is matched or done; hashes are lowercase and the card's approval,
status and publish decision take only known values. `tests/test_held_recovery.py` has a complete example.

The item id is `pipeline/source#cN/card@vN` (`#cN` is left out without a cut).

## Eligibility
An item is eligible only when all of these hold. Otherwise it stays held, with each reason, who is responsible and the
next action.

- The trusted record has the original export's hash, an approval of this plan and copy, and an
  `incomplete_frame_coverage` failure for those exact bytes. The original still has that hash.
- The card is this source, cut and version, with that plan and copy, Approved, not archived and still Blocked.
- The post isn't banked (preview delivery holds banked posts too).
- No other record claims the same card or export.
- No file has two owners. Every other item's card is read too: what it names (receipts, preview, links), what that item
  was ever seen with and the ID it would upload under may not include a file this item has been seen with, saved or
  plans to create. Each card's references are written to the journal as it is read. Another card that can't be read or
  isn't valid holds the item being evaluated, for good.
- No bytes prove two deliveries. Every content hash an item's records carry (trusted export and failure record, receipts
  of any kind, card preview) is written to the journal as it is read, and an item whose export hash is among another's
  is held, whatever file ID goes with it and even if that record is later tidied. Another card's receipts and preview
  must also agree with its own export, version and each other, every receipt verified; otherwise both that item and the
  one being evaluated are held.
- The journal's history counts whether or not its item is still in the records: the file IDs it was seen with or would
  upload under, and its content hashes. An incomplete observation on any other item, or any durable hold on an item no
  longer listed, stops new recoveries (`expansion_stopped`), because it can't be looked at again. An ID that was never
  listed and has no history leaves nothing behind.
- No active process, pending write, queued card work, downstream receipt, uncertain or duplicate delivery. Drive is
  searched by name and by bytes before anything moves: a second match, other bytes or wider access holds the item.
  Two records with one Drive ID make the records unusable. A preview already on the card must agree in every field,
  its link included.
- Publish decision isn't Schedule and ordinary automation can't release the item.
- Both write permissions are present. No exclusion, editorial conflict or unknown hold. Plain editorial and scheduling
  holds are left as they are.

## Observed files
The card and Drive are read in one place. Every Drive ID that can be made out there, in a receipt, a preview, a link or
a matching file, even in partial or invalid data, is written to the journal right after the read that showed it, before
the next read and before anything is validated, also when the run then holds. So is what a single read shows as
unsettled: a receipt that isn't verified for these bytes, a preview or matching file that disagrees, a second file.
From then on that file must still be there and unchanged: if it disappears, or another file stands in for it, the item is held and nothing is uploaded, across restarts. `report` writes nothing, so a
file only `report` has seen is not remembered.

The same holds for every other item while one is evaluated. Its matching files in the listing are recorded for it; its
card is marked while it is read; downstream, doubtful, duplicate and malformed evidence is saved as its own hold; and a
file it was ever seen with, or its recorded preview, that is now missing or changed holds it. So tidying the records
before that item's own run doesn't clear anything.

## Pinned identity
The first evaluation that passes every gate saves the item's key and trusted record (plan and copy hashes, export hash,
approval, failure record, QA requirements) in the journal, before anything is done with them. Every later gate, in the
same run or after a restart, compares against it: any difference is `identity_changed`, held for good, also if the
records and authorization were updated to agree with each other. Changes before that first pass aren't pinned. Every
effect also rehashes the staged copy.

The Drive owner the item was eligible under is pinned with it. It is compared at every gate, after the gate's last read,
after the checks, at each readback, when a completed recovery is verified and again before any result is reported; a
report during which the owner moves says `held` for everything. Files are judged against the pinned owner. A move that
reverts before any of those looks can't be seen.

## Durable holds
Malformed or conflicting records, uncertain or duplicate delivery, an observed downstream delivery, a preview that no
longer verifies and records that moved during verification hold the item for good in that journal. Repairing the data
doesn't clear it. A malformed Drive record holds every item evaluated while it is there.

Before the first read of an evaluation, `rehearse` writes an `observation_incomplete` hold, and removes it only after
every record has been read and validated, every check made and the findings persisted. A crash, a failed read or an
invalid record leaves it, so each of those holds the item for good, also a read that failed only once. Ordinary
eligibility holds found by a complete observation of an unfinished item, such as a missing permission, can still clear.

The readback after the status change, the upload and the card write is one of those checks: a result that isn't there
(`effect_uncertain`) holds for good and isn't adopted if it appears later. A completed recovery is verified under one
mark covering both observations, needs exactly the recorded preview and its private file, and keeps every failure, so
repairing what it lost doesn't make it `recovered` again.

## Recovery
Exclusive lock, then: verified staging copy, playback and visual checks, Blocked → Rendered, one private file, the
card's preview fields. The checks run on a private copy written from staging bytes hashed just before them, after the
claim; a substituted or missing staging file is `staged_changed` and nothing is checked. Records, holds, permissions and the exact authorization (item, hash, all four actions) are read
again before each. Each step is then claimed, everything is read once more, including existing Drive matches, and only
then is it sent. A step that no longer passes is recorded as withdrawn (`not_sent`) and counts as spent. A pass counts
only for the same bytes, interval, policy and sampler, checked against the current
requirements at every step and every later inspection. The staging copy is hashed again before upload, and only the
hashed bytes are sent. The file's ID is derived from the item and hash. Creation is conditional: an existing ID is never
overwritten, a matching file found there is adopted without an upload, and any other file there holds the item. Publish decision, publish time,
holds, plan, copy and approval must not change. The original is only read.

Each step is claimed in `held-recovery.db` before it runs, in one order: staging, checks, status, file, card. A staging
failure is recorded and stops every item. Records and authority are read again after the staging claim, right before
any copy; if they no longer pass, nothing is copied and the step is withdrawn. A crash during staging stops other items until the same item, which may stage
again, finishes. The first journal is built aside and renamed into place, and
a marker records that it existed: an empty, damaged or missing journal after that is `store_unavailable` and is never
made again. A claim found unfinished is adopted only when the world
shows exactly its result (the status, the file under its saved ID, the card fields); otherwise the item is held and the
write isn't repeated. An interrupted or failed check is never run again. While any recovery is started and unfinished,
no other item is started. Another journal version is neither read nor rewritten. A journal whose steps are out of
order, whose evidence isn't exactly what its step writes, or whose card step names another file, hash or version than
the earlier steps, is `store_unavailable`.

A completed recovery is read again before another item is reported eligible and before each of its effects. If it no
longer verifies for any reason, including a later legitimate delivery recorded downstream, no other item is started.

`qa_passed` and `preview_verified` are reported separately: a recorded pass that is still bound to the current bytes and
requirements is reported even when the preview never started or no longer verifies. The original is hashed again for
that report. `recovered` needs two complete, matching observations of the records, the card and the file, the second passing every
gate (`state_changed` if they differ), with a fresh readback of the file (ID, hash,
size, owner, access, type) and of the card.

## Limits
- The checks, Notion and Drive are stand-ins. A passing rehearsal says nothing about a real file, account or card, and
  it doesn't establish why any real render failed.
- The sampler and policy versions are values in the records; nothing here ties them to `engine/locker_room.py`.
- There is no command that releases an unfinished or failed item. That needs a person and a separately reviewed change.
- A live adapter, live recovery and any historical item each need their own authorization.

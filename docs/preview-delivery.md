# Private preview delivery

Off unless `pipeline.json` `preview_delivery.enabled` is exactly `true`. Code: `engine/preview_delivery.py`.

Every finished render with a passed playback check is put on its content-calendar card as a private Drive link, no
matter what the Publish decision or Publish time is. It approves nothing and schedules nothing.

## Setup
- `preview_delivery.folder_id`, `folder_name`, `owner`: the `drive.ready` folder, owned by and shared with only that account.
- `notion.calendar_db`, and `RCLONE_REMOTE` (the same account) and `NOTION_TOKEN` in `local.env`.
- The first write adds these calendar properties if missing: Preview status (Pending upload, Ready for review, Delivery
  failed, Superseded), Render version, Drive file ID, QA result, Render completed at (Notion keeps minutes), Render
  completed UTC (exact), Render SHA-256, Preview error. A property of the same name with another type or options stops
  delivery. "Footage or edit" (a URL) receives only the link; no other code writes it while this is on.

## What a pass does
Every watcher run, and right after a render, for each rendered script and rendered voiceover take not yet released:
1. The card must be in the calendar, not archived or banked, and name this source and version ("Script version"). A live
   highlight needs the reviewer's exact approval line (not "Changes requested"); anything else needs Approved, and a
   voiceover the same plan on the card. This, the file's bytes and production's record are checked again before each
   Drive request and before the card is written.
2. The exact file must match a passed check saved with its SHA-256. Older renders without one are held and said so;
   nothing is rendered or checked again for them.
3. One private copy: an identical file of the same name in the folder is used, otherwise one is uploaded under an ID
   saved first. A different file of that name, or any sharing beyond the owner, stops it. Nothing is replaced or deleted.
4. The card is written and read back. Queued log rows for the card are sent first, through the API only.

A delivered preview that still matches its card costs one card read: no upload, write, check or model call. A failed
step is retried alone (after 1, 5, 15, then every 60 minutes), shown as Delivery failed with its error when the card can
be written, and reported through the usual stuck-step record. When the card moves to a later version that still shows
the old preview, its status becomes Superseded.

A "Blocked" status is cleared (to Rendered) only when production's own record shows the block was a release package
with no Publish time. A post without a Publish time gets no release package and no Blocked status.

## Release
The private file is never shared. A live highlight goes out through its release package as before. A talking head or
voiceover is sent to Metricool, or swapped there, only when the card says Schedule with a valid time, still authorizes
this version, has the exact final sign-off line, `approval.render_signoff` is on, the file passed its check, the size
label or voiceover record passes and the copy is approved. These are asked again right before the share and before each
Metricool change. Then a separate
copy in "Production automatic release/preview-…" is shared and used. Until then it is recorded as held and read again
after `release.copy_recheck_min`.

## Limits
- With `RCLONE_REMOTE` set, the MP4 is not copied into the local Ready folder; it arrives when Drive syncs, and release
  waits for it. Earlier renders in the Ready folder are left there.
- Voiceover takes from before this feature have no hash in their saved check, so they are held.

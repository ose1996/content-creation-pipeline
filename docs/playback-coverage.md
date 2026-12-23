# Playback coverage

How the locker-room check (`docs/locker-room.md`) picks the pictures it shows the model, and how a pass is tied to them. Sampler `frames2`, in `engine/frame_coverage.py`. It uses the installed FFmpeg only.

## The fault this replaces

The old sampler asked FFmpeg for `ceil(seconds × 4)` pictures from the container's length. In a synthetic file with 63.00 s of picture and a 63.06 s container, the last 3.06 s asked for 13 and got 12, with exit status 0. This shows a plausible cause of an "incomplete frame coverage" hold. It does not show what happened to any particular recording; that needs an authorized look at the original.

## Sampling

- Times are exact fractions from the container's start. A supplied float boundary is read as the simplest fraction it is the nearest float to (`0.1` is 1/10, `2/30` is 1/15), never rounded to a number of decimal places, and the windows are counted from those same values. A boundary carrying arithmetic noise just past a quarter second or a 12 s mark therefore keeps it. The frame table comes from the container's samples; before any sheet is drawn, every frame from the first sample to the last is decoded in one run and its time compared with the table, including frames between two sheets. Each sheet's stretch is decoded and compared again when drawn.
- Every window of a range is decoded and drawn before the first visual call, so a fault late in the range costs no call.
- Four targets a second over the half-open range, in windows of 12 s, at most 48 pictures a sheet. Each target gets the picture on screen at that moment. A long-held picture covers several targets only as far as its own stated duration reaches; where the next picture starts later than that, even by one tick, or no picture has started yet, the range is held. The only rounding allowed is the microsecond to which FFmpeg prints the container's start. Some variable-rate files with reordered (B) pictures state durations that fall short and are held for this.
- For a whole export the targets run to where the picture ends, even when the container's length is rounded down below it. No target is dropped: if one needs more than the authorized sheets, the export is held, even if it would show a picture already sampled.
- The last picture that comes on screen before the end is always shown. It is added only if no target already shows it. For a whole export this is the file's last picture, even where the container's rounded length stops just short of it.
- The range's end may pass the picture's end by 0.02 s (container rounding), or by up to 0.25 s when decoded sound reaches the end. Nothing is padded. A sample target past the picture's end, or a range running more than 0.02 s past it, needs one unbroken stretch of decoded sound from the picture's end to the range's exact end; a missing sample anywhere in it, or sound stopping short, is held, with no tolerance. A container more than 0.25 s longer than its picture likewise needs unbroken sound up to within 0.25 s of its end. FFmpeg prints a file's length in hundredths, so a file whose printed length rounds up past its last sound sample can be held.
- A finished export's picture must be within 0.5 s of its approved length, and its sound may outlast the picture by at most 0.25 s. These are the tolerances `autoedit.qa_video` already uses.

Held, with no model call: a missing or repeated timestamp, a frame without a duration, a gap in the frame table, any FFmpeg error message (including with exit status 0), fewer decoded frames than listed, a container longer than its streams explain, a picture that ends early, a finished export with no approved length, or a file that changed during the check.

Limits, enforced while FFmpeg runs: 128 MB for each output stream of a listing (the exact picture bytes for a decode), 2,000,000 frames, 300 s per listing, 900 s for the whole-range decode, 90 s per sheet decode, and 900 s to prepare one range's sheets (checked between windows).

## Visual calls

A range of L seconds never takes more than `ceil(L / 12)` calls on its exact length, nor more than the earlier sampler's own window loop made on the supplied values (`frame_coverage.baseline_windows`): the lower of the two. Where exact coverage needs more (`0.3 - 0.2` to `12.1` is a little over 12 s exactly, but one window in floats), or the loop wouldn't advance, the range is held before any call. One case needs a decision: if every available sheet is full and the last picture isn't on it (a range whose final window is longer than 11.75 s and at most 12 s, with a new picture in its last quarter second), the range is held instead of spending another call. Allowing it would mean one more call for such a range.

**Limitation: one earlier verdict stops all new checks.** While `data/locker-room-checks.json` holds any verdict from another sampler, nothing that isn't already saved under this one is inspected: no range, substitute clip, new recording or finished export, in this run or any later one. Each is held. On a profile that used the rule before the upgrade, that is every new check, until a separately authorized migration, which this change doesn't include. Saved passes of this sampler are still read. A saved-verdict file that can't be read, or a malformed entry, also holds. Earlier code writes its own verdicts after a rollback, so upgrading again stops new checks again. A profile with no saved verdicts checks as usual.

A render recorded before the upgrade is still recognized as the same edit, so it is checked or held, not rendered again.

## Interfaces

- `locker_room.check(cfg, path, start, end)` → `(True | False | None, why)`, unchanged.
- `locker_room.inspect(cfg, path, start, end, expected_s, known)` → `(ok, why, qa_code)`; a `known` dict receives `end` and `qa_facts`.
- `locker_room.finished(cfg, path, expected_s)` → `(problems, binding)`; each problem has `.qa_code` and `.qa_facts`.
- `QAError.qa_facts` is a dict with whichever of `expected_samples`, `decoded_samples`, `expected_s`, `decoded_s` are known (numbers; empty if none). For a gap between files' stated lengths, `expected_s` is the longer length and `decoded_s` what the streams or picture reach.
- `frame_coverage.QAError(RuntimeError)` has `.qa_code`. Script renders, reused renders and voiceover renders raise it when a finished export fails. Values: `coverage` (pictures or timing not verified), `exclusion` (confirmed excluded shot), `unknown` (undecided picture or any other failed check). Treat an exception without `qa_code` as `unknown`. The message text is as before.

## Saved evidence, upgrade and rollback

With the rule on, a passed export check carries `locker: {sampler, policy, sha256, expected_s, interval, picture_s}` and is saved as `export-check…-v<N>.frames2.json`. `picture_s` is where the verified frame timing says the picture ends; `interval` is `[0, checked length]`. `logbook.export_check` returns a pass only if `picture_s` is within 0.5 s of `expected_s`, the interval ends between 0.02 s before and 0.25 s after `picture_s`, and `expected_s` equals production's own approved length for that version (the voiceover take's plan, or the script draft). Without a valid approved length, `finished()` inspects nothing: no visual call, no cached verdict. With the rule off, names and contents are unchanged.

Asked fresh at each release step, for exactly the released bytes (`logbook.sha_problem`, or `evidence_problem` for a file):

- `publish.py` and `preview_delivery.py`: package posting (also for an unchanged file), sharing by link (before every `rclone link` attempt: the Ready copy and the local render are read and compared, unchanged across the reads, with their pass, and Drive's own MD5 must match, so a copy still uploading waits), before each Metricool send, and the private-preview gate. An unreadable Drive copy is still reported and retried as unreadable.
- `release.release()`: before anything when an entry is still a draft, and again before each schedule. Entries already queued as approved are only confirmed. The voiceover record check also compares the pass's SHA-256 with the released bytes.
- The automatic release's Drive copy (`metricool_auto.drive_copy`): after the copy is read back and right before it is shared by link, every release check is asked again. A failure leaves the copy unshared and ends that release for a person, like any other stop after it is claimed.
- Stored packages (`release.package_asset_problems`, used by the adapter, automatic and supervised routes): before the first write and before each later one. A supervised handoff already delivered is also blocked if its bytes have no current pass.

- New code accepts a pass only with this sampler, this policy and the same bytes. A render in flight, or a delivered preview not yet released, that has only an earlier check is held at its next delivery or release step. Nothing rechecks or releases it automatically.
- Earlier code reads only the old file name, so after a rollback it finds no new pass. It also computes different keys for cached verdicts and reusable renders.
- Previews already delivered and posts already released are not rewritten.
- Rolling back does not remove an old check saved before the upgrade for the same render; earlier code reads it as it did before.

## How a script render's pass is saved

Fresh and reused script renders save through `logbook.save_export_check`: written beside the file, read back, checked, then moved into place. A failed save raises, leaves what was there and the render isn't reported as done. When the package step finds no pass, it says if the file changed since it was checked, or if the only matching pass is from before the current sampler; either way the post stays blocked. Byte checks with the rule off: `docs/locker-room.md`.

## Limits

- Sampling is still four a second; a shorter appearance can be missed.
- Tested on synthetic H.264 and AAC in MP4. HEVC, MOV from a phone and long live recordings are untested. A file whose decoder logs an error when starting mid-stream, or whose container has tracks more than 0.25 s longer than picture and sound, is held.
- Each check reads the file's whole frame table and hashes the whole file.

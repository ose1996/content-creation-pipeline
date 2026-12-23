# Playback coverage

How the locker-room check (`docs/locker-room.md`) picks the pictures it shows the model, and how a pass is tied to them. Sampler `frames2`, in `engine/frame_coverage.py`. It uses the installed FFmpeg only.

## The fault this replaces

The old sampler asked FFmpeg for `ceil(seconds × 4)` pictures from the container's length. In a synthetic file with 63.00 s of picture and a 63.06 s container, the last 3.06 s asked for 13 and got 12, with exit status 0. This shows a plausible cause of an "incomplete frame coverage" hold. It does not show what happened to any particular recording; that needs an authorized look at the original.

## Sampling

- Times are exact fractions from the container's start. The frame table comes from the container's samples; every frame in a window is then decoded and its time compared with the table.
- Four targets a second over the half-open range, in windows of 12 s, at most 48 pictures a sheet. Each target gets the picture on screen at that moment. A long-held picture covers several targets because the next frame's timestamp, or the last frame's duration, proves how long it stayed.
- The last picture that comes on screen before the end is always shown. It is added only if no target already shows it.
- The range's end may pass the picture's end by 0.02 s (container rounding), or by up to 0.25 s when decoded sound reaches the end. Nothing is padded.
- A finished export's picture must be within 0.5 s of its approved length, and its sound may outlast the picture by at most 0.25 s. These are the tolerances `autoedit.qa_video` already uses.

Held, with no model call: a missing or repeated timestamp, a frame without a duration, a gap in the frame table, any FFmpeg error message (including with exit status 0), fewer decoded frames than listed, a container longer than its streams explain, a picture that ends early, or a file that changed during the check. The whole range is planned before the first sheet is shown.

## Visual calls

A range of L seconds never takes more than `ceil(L / 12)` calls, the same ceiling as before. One case needs a decision: if every available sheet is full and the last picture isn't on it (a range whose final window is longer than 11.75 s and at most 12 s, with a new picture in its last quarter second), the range is held instead of spending another call. Allowing it would mean one more call for such a range.

Verdicts cached by the earlier sampler are not read. Each range that is asked about again costs its calls once more.

## Interfaces

- `locker_room.check(cfg, path, start, end)` → `(True | False | None, why)`, unchanged.
- `locker_room.inspect(cfg, path, start, end, expected_s)` → `(ok, why, qa_code)`.
- `locker_room.finished(cfg, path, expected_s)` → `(problems, binding)`; each problem has `.qa_code`.
- `frame_coverage.QAError(RuntimeError)` has `.qa_code`. Script renders, reused renders and voiceover renders raise it when a finished export fails. Values: `coverage` (pictures or timing not verified), `exclusion` (confirmed excluded shot), `unknown` (undecided picture or any other failed check). Treat an exception without `qa_code` as `unknown`. The message text is as before.

## Saved evidence, upgrade and rollback

With the rule on, a passed export check carries `locker: {sampler, policy, sha256, expected_s, interval}` and is saved as `export-check…-v<N>.frames2.json`. With the rule off, names and contents are unchanged.

- New code accepts a pass only with this sampler, this policy and the same bytes. A render in flight, or a delivered preview not yet released, that has only an earlier check is held at its next delivery or release step. Nothing rechecks or releases it automatically.
- Earlier code reads only the old file name, so after a rollback it finds no new pass. It also computes different keys for cached verdicts and reusable renders.
- Previews already delivered and posts already released are not rewritten.
- Rolling back does not remove an old check saved before the upgrade for the same render; earlier code reads it as it did before.

## Limits

- Sampling is still four a second; a shorter appearance can be missed.
- Tested on synthetic H.264 and AAC in MP4. HEVC, MOV from a phone and long live recordings are untested. A file whose decoder logs an error when starting mid-stream, or whose container has tracks more than 0.25 s longer than picture and sound, is held.
- Each check reads the file's whole frame table and hashes the whole file.

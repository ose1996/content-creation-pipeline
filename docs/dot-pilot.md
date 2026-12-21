# One private excerpt for one existing row

`engine/dot_pilot.py` answers one row that is already in the Production log, at one pinned revision, from a temporary config. It reads and changes no profile, and keeps its records in its own folder. Running it against real services needs the creator's approval of the folder, account, access, how long the copy is kept, the row, and the test notification.

## Config

Keep it outside the repository, writable only by you.

```json
{
 "state": "/private/tmp/dot-pilot-state",
 "workspace": "/absolute/path/to/the/live/checkout/workspace",
 "env_files": ["/absolute/path/local.env", "/absolute/path/pipelines/<name>/local.env"],
 "people": {"creator": "<creator>", "reviewer": "<reviewer>"},
 "channel": {"log_database": "<Production log database ID>"},
 "row": "<the row's page ID>",
 "revision": "<from readback>",
 "source": {"id": "src_…", "path": "/absolute/path/recording.mp4", "sha256": "<64 hex>"},
 "interval": "00:27:12-00:28:25",
 "max_bytes": 500000000,
 "destination": {"adapter": "drive", "folder_id": "…", "folder_name": "…", "owner": "…", "expires": "…"}
}
```

- `state` is created with mode 0700, outside `workspace`. Keep it until the delivery is finished with: it holds the ID that stops a second upload.
- `workspace` is the live checkout's: its `.render.lock` is taken while the excerpt is encoded, and is never removed if someone else holds it.
- FFmpeg is the live checkout's `tools/bin/ffmpeg`; `"ffmpeg": "/absolute/path"` overrides it.
- `env_files` supply `NOTION_TOKEN` and `RCLONE_REMOTE`. Nothing from them is printed.
- The destination fields are those in [dot-requests.md](dot-requests.md); the `grant` is made from `row`, `source` and `interval`.

## Steps

Run each as `.venv/bin/python -B engine/dot_pilot.py --config pilot.json <command>`.

1. `readback`: the row as it reads now, with its `revision`. Check it is the right question and copy the revision into the config.
2. `dry-run`: row, recording hash and interval, disk, account, folder permissions and the rclone listing. Nothing is encoded, uploaded or written to the row. (rclone may renew its own token.)
3. `run`: encodes the excerpt (with the locker-room check, a model call), uploads it, verifies it, and appends one `— production:` line with the link to Reply. The row must be Open, a question for the reviewer, with an earlier reply, an empty Ref and the pinned revision. For, Status, Ref and the earlier reply stay as they are. Running it again sends and writes nothing.
4. `confirm`: once the reviewer has written `Playback confirmed` after that line.
5. `dashboard`: writes `status.html` in `state` from local records, including a cleanup dry run (nothing is removed).
6. `alert`: one test notification, then any that are due. "Accepted by macOS" doesn't prove it was seen: look at the screen.

A command that is stopped prints a fixed reason and exits 1. A blocked `run` writes nothing to the row; it shows on the dashboard and, when only the creator can resolve it, `alert` notifies. If the row changed, `readback` again and have the new revision approved.

## Limits

- The last row read and the write or upload are separate requests, so a change made in the moment between them isn't seen.
- The config is read once, when a command starts. Expiry is checked again as time passes, but an edit to the file during a run applies to the next one.
- A permission added after the reply is sent isn't noticed until the next run or a person looks.
- Writing Reply sends the whole property back with the earlier pieces unchanged; a piece Notion won't take back stops the write.
- A shared Notion account can't prove who wrote "Playback confirmed".
- An upload whose result is unknown, followed by a change to the row, can leave a verified private copy in the folder with no reply.

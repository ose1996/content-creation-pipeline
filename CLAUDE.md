# Instructions for Claude Code in this repo

## Git
- Never add a `Co-Authored-By: Claude …` trailer (or any Claude/AI attribution line) to commit messages or pull request descriptions.
- Never commit pipeline folders other than `pipelines/example`, `local.env` files, footage, transcripts or anything under `workspace/`.

## Drive folders
- The watcher runs under launchd, where macOS refuses its Python a listing of Drive folders on the Mac. Every Drive folder the engine reads (any new one included) is listed, downloaded and moved to Processed through rclone (`RCLONE_REMOTE`), like `engine/voiceover.py`; the local Drive path is only a fallback when no remote is set.
- A new folder is also added to `drive_folders` in `engine/install-watcher.sh`, and its pending check writes stderr to a file in the data folder, never `/dev/null`.
- Test a new folder through rclone, not only from a terminal (a terminal can read the Drive folder where launchd can't).

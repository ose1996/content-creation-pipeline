#!/bin/bash
# Turn on (or off) the background watcher for a pipeline on this Mac.
#   engine/install-watcher.sh <pipeline>          install + start (runs every 60 s, survives restarts)
#   engine/install-watcher.sh <pipeline> --remove stop + uninstall
#   engine/install-watcher.sh <pipeline> --check  only check that rclone can read every Drive folder
#
# The watcher runs under launchd, where macOS refuses its Python a listing of Drive folders on the Mac (Operation not
# permitted). So every Drive folder the engine reads goes through rclone (RCLONE_REMOTE in pipelines/<name>/local.env),
# and installing stops if rclone can't list one of the folders pipeline.json names. A new Drive folder in the engine
# must be read through rclone too, and added to drive_folders below.
set -eu
NAME="${1:?usage: install-watcher.sh <pipeline> [--remove]}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.contentstudio.$NAME"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${2:-}" = "--remove" ]; then launchctl unload "$PLIST" 2>/dev/null || true; rm -f "$PLIST"; echo "removed $LABEL"
  [ -f "$HOME/Library/LaunchAgents/$LABEL.health.plist" ] && echo "the health monitor is still installed and will report the watcher stopped: engine/install-health.sh $NAME --remove"
  exit 0; fi

[ -f "$ROOT/pipelines/$NAME/pipeline.json" ] || { echo "no pipeline '$NAME'"; exit 1; }
# every Drive folder pipeline.json names: drive.inbox, drive.ready, drive.lives, voiceover.drive_folder, broll.drive_folder
drive_folders() {
  python3 - "$ROOT/pipelines/$NAME/pipeline.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
d = c.get("drive") or {}
names = [d.get("inbox"), d.get("ready"), d.get("lives") if c.get("live") else None,
         (c.get("voiceover") or {}).get("drive_folder"), (c.get("broll") or {}).get("drive_folder") if c.get("broll") else None]
print("\n".join(n for n in names if n))
PY
}
# the pinned Drive delivery folder (dot_requests.playback.destination, "adapter": "drive"): listed by its ID
delivery_folder() {
  python3 - "$ROOT/pipelines/$NAME/pipeline.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
d = c.get("dot_requests") or {}
p = d.get("playback") or {}
x = p.get("destination") or {}
if d.get("enabled") is True and p.get("enabled") is True and x.get("adapter") == "drive":
    print(x.get("folder_id") or "missing-folder-id")
PY
}
check_drive() {
  remote=$(sed -nE 's/^RCLONE_REMOTE=["'\'']?([^"'\'']*)["'\'']?$/\1/p' "$ROOT/pipelines/$NAME/local.env" 2>/dev/null | tail -1)
  folders=$(drive_folders)
  delivery=$(delivery_folder)
  [ -n "$folders$delivery" ] || return 0
  if [ -z "$remote" ]; then
    echo "RCLONE_REMOTE isn't set in pipelines/$NAME/local.env. Under launchd the watcher can't list Drive folders"
    echo "on this Mac, so it reads them through rclone. Set it to the rclone remote for this Drive (rclone config)."
    return 1
  fi
  rcl=$(command -v rclone || echo /usr/local/bin/rclone); bad=0
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if "$rcl" lsf --max-depth 1 "$remote:$f" >/dev/null 2>&1; then echo "  ok   $f"
    else echo "  FAIL $f: rclone can't list $remote:$f (missing folder, or rclone not signed in)"; bad=1; fi
  done <<< "$folders"
  if [ -n "$delivery" ]; then
    mkdir -p "$ROOT/workspace/$NAME/data"
    errors="$ROOT/workspace/$NAME/data/drive-check.err"
    if "$rcl" lsf --max-depth 1 "$remote:" --drive-root-folder-id "$delivery" >/dev/null 2>"$errors"; then
      echo "  ok   delivery folder (by ID)"
    else echo "  FAIL delivery folder: rclone can't list it by ID (details: $errors)"; bad=1; fi
  fi
  return $bad
}
echo "Drive folders (read through rclone):"
if ! check_drive; then
  [ "${2:-}" = "--check" ] && exit 1
  echo "not installing: fix the folders above, then run this again"; exit 1
fi
[ "${2:-}" = "--check" ] && exit 0
launchctl unload "$PLIST" 2>/dev/null || true
mkdir -p "$ROOT/workspace/$NAME/data" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$ROOT/engine/watch.sh</string><string>$NAME</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$ROOT/workspace/$NAME/data/launchd.log</string>
  <key>StandardErrorPath</key><string>$ROOT/workspace/$NAME/data/launchd.log</string>
</dict>
</plist>
EOF
launchctl load "$PLIST"
echo "watching '$NAME' every 60 s ($LABEL). Log: workspace/$NAME/data/watch.log"

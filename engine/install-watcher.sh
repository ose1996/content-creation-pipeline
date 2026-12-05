#!/bin/bash
# Turn on (or off) the background watcher for a pipeline on this Mac.
#   engine/install-watcher.sh <pipeline>          install + start (runs every 60 s, survives restarts)
#   engine/install-watcher.sh <pipeline> --remove stop + uninstall
set -eu
NAME="${1:?usage: install-watcher.sh <pipeline> [--remove]}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.contentstudio.$NAME"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl unload "$PLIST" 2>/dev/null || true
if [ "${2:-}" = "--remove" ]; then rm -f "$PLIST"; echo "removed $LABEL"; exit 0; fi

[ -f "$ROOT/pipelines/$NAME/pipeline.json" ] || { echo "no pipeline '$NAME'"; exit 1; }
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

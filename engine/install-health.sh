#!/bin/bash
# The opt-in health monitor for a pipeline on this Mac: a second background job that notices a stopped watcher.
#   engine/install-health.sh <pipeline>           install + start (every 5 minutes; "alerts": {"enabled": true} first)
#   engine/install-health.sh <pipeline> --remove  stop + uninstall
# It only reads local files and posts macOS notifications (engine/watcher_health.py).
set -eu
NAME="${1:?usage: install-health.sh <pipeline> [--remove]}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.contentstudio.$NAME.health"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${2:-}" = "--remove" ]; then launchctl unload "$PLIST" 2>/dev/null || true; rm -f "$PLIST"; echo "removed $LABEL"; exit 0; fi

[ -f "$ROOT/pipelines/$NAME/pipeline.json" ] || { echo "no pipeline '$NAME'"; exit 1; }
python3 -c "import json,sys; sys.exit(0 if (json.load(open(sys.argv[1])).get('alerts') or {}).get('enabled') is True else 1)" \
  "$ROOT/pipelines/$NAME/pipeline.json" || { echo "alerts are off: set \"alerts\": {\"enabled\": true} in pipelines/$NAME/pipeline.json"; exit 1; }
launchctl unload "$PLIST" 2>/dev/null || true
mkdir -p "$ROOT/workspace/$NAME/data" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$ROOT/.venv/bin/python</string><string>-B</string><string>$ROOT/engine/watcher_health.py</string><string>$NAME</string><string>check</string><string>--monitor</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$ROOT/workspace/$NAME/data/health.log</string>
  <key>StandardErrorPath</key><string>$ROOT/workspace/$NAME/data/health.log</string>
</dict>
</plist>
EOF
launchctl load "$PLIST"
echo "health monitor for '$NAME' every 5 min ($LABEL). Log: workspace/$NAME/data/health.log"
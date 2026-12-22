#!/bin/bash
# The owner's model settings page for one pipeline on this Mac: its own background service on 127.0.0.1:8765
# (docs/model-controls.md). It never touches the watcher and never turns the profile's switch on.
#   engine/install-model-controls.sh <pipeline>              set up the stores, install, start and check the service
#   engine/install-model-controls.sh <pipeline> --uninstall  stop and remove this service; passwords and choices stay
set -eu
umask 077
usage="usage: install-model-controls.sh <pipeline> [--uninstall]"
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || { echo "$usage"; exit 2; }
NAME="$1"
[[ "$NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo "not a pipeline name"; exit 2; }
[ "$#" -eq 1 ] || [ "$2" = "--uninstall" ] || { echo "$usage"; exit 2; }
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.contentstudio.$NAME.model-controls"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "missing $PY"; exit 1; }
CONTROLS=("$PY" -B "$ROOT/engine/model_controls.py")
# a launchd file already there must be exactly this service's own before it is unloaded, removed or replaced
"${CONTROLS[@]}" check-plist "$NAME" || { echo "nothing was changed."; exit 1; }

if [ "${2:-}" = "--uninstall" ]; then
  [ -f "$PLIST" ] || { echo "$LABEL is not installed."; exit 0; }
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "removed $LABEL"
  exit 0
fi

[ -f "$ROOT/pipelines/$NAME/pipeline.json" ] || { echo "no pipeline '$NAME'"; exit 1; }

if [ -f "$PLIST" ]; then launchctl unload "$PLIST" 2>/dev/null || true; fi  # this service only
free=0
for _ in 1 2 3 4 5 6; do
  if "${CONTROLS[@]}" port "$NAME"; then free=1; break; fi
  sleep 1
done
if [ "$free" -ne 1 ]; then
  echo "port 8765 is in use by another process. It was left alone and nothing was installed."
  exit 1
fi

"${CONTROLS[@]}" init "$NAME"
mkdir -p "$HOME/Library/LaunchAgents"
tmp="$(mktemp "$HOME/Library/LaunchAgents/.$LABEL.XXXXXX")"  # its own new 0600 file
trap 'rm -f "$tmp"' EXIT
"${CONTROLS[@]}" plist "$NAME" > "$tmp"
"${CONTROLS[@]}" check-plist "$NAME" || { echo "nothing was installed."; exit 1; }
mv -f "$tmp" "$PLIST"
launchctl load "$PLIST"
if ! "${CONTROLS[@]}" health "$NAME" || ! launchctl list "$LABEL" >/dev/null 2>&1; then
  echo "the service didn't become ready. Its log is service.log in the pipeline's ModelControls folder."
  exit 1
fi
echo "model settings service ready ($LABEL)."
echo "With \"model_settings_enabled\": true in the profile's \"dashboard\", open Model settings from the status page."

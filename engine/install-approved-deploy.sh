#!/bin/bash
# The automatic deployment job for one pipeline on this Mac (engine/approved_deploy.py, docs/owner-decisions.md). It
# never turns a profile switch on, and needs the owner's separate authorization for each step.
#   engine/install-approved-deploy.sh <pipeline> --probe    once, under launchd: can the job read the checkpoint?
#   engine/install-approved-deploy.sh <pipeline>            install and start, only after a passing probe
#   engine/install-approved-deploy.sh <pipeline> --remove   stop and uninstall; stores and records stay
set -eu
umask 077
usage="usage: install-approved-deploy.sh <pipeline> [--probe|--remove]"
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || { echo "$usage"; exit 2; }
NAME="$1"
MODE="${2:-}"
[[ "$NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo "not a pipeline name"; exit 2; }
case "$MODE" in ""|--probe|--remove) ;; *) echo "$usage"; exit 2 ;; esac
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
LABEL="com.contentstudio.$NAME.approved-deploy"
AGENTS="$HOME/Library/LaunchAgents"
PLIST="$AGENTS/$LABEL.plist"

if [ "$MODE" = "--remove" ]; then
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "removed $LABEL"
  exit 0
fi

[ -d "$ROOT/.git" ] || { echo "install from the main checkout, not a worktree"; exit 1; }
[ -f "$ROOT/pipelines/$NAME/pipeline.json" ] || { echo "no pipeline '$NAME'"; exit 1; }
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "missing $PY"; exit 1; }
WORKER=("$PY" -B "$ROOT/engine/approved_deploy.py")
mkdir -p "$AGENTS"

if [ "$MODE" = "--probe" ]; then
  probe="$AGENTS/$LABEL-probe.plist"
  [ ! -e "$probe" ] || { echo "a probe job file is already there; nothing was changed"; exit 1; }
  "${WORKER[@]}" init "$NAME"  # makes the private folder the job logs to
  trap 'launchctl unload "$probe" 2>/dev/null || true; rm -f "$probe"' EXIT
  "${WORKER[@]}" probe-plist "$NAME" > "$probe"
  launchctl load "$probe"
  for _ in $(seq 1 30); do
    if "${WORKER[@]}" probed "$NAME"; then echo "probe passed: launchd can read the checkpoint"; exit 0; fi
    sleep 1
  done
  echo "probe refused or unanswered. Leave \"automatic_deploy_enabled\" off and tell the owner."
  exit 1
fi

"${WORKER[@]}" probed "$NAME" || { echo "run --probe first; nothing was installed"; exit 1; }
# a Watcher run from before the guard holds no lock: wait until none is going
if pgrep -f "$ROOT/engine/watch.sh" >/dev/null 2>&1; then
  echo "a Watcher run is still going; run this again when it is idle. Nothing was installed."
  exit 1
fi
"${WORKER[@]}" init "$NAME"
launchctl unload "$PLIST" 2>/dev/null || true
"${WORKER[@]}" plist "$NAME" > "$PLIST"
launchctl load "$PLIST"
echo "automatic deployment job installed ($LABEL). It acts only while \"automatic_deploy_enabled\" is true."

#!/bin/bash
# Watch one pipeline's inbox and turn new videos into drafts.  Usage: engine/watch.sh <pipeline>
# Run every minute by launchd (engine/install-watcher.sh <pipeline> sets that up).
#
# Sources (from pipelines/<name>/pipeline.json + local.env):
#   Google Drive  DRIVE_ROOT/<drive.inbox>  — checked every run; originals move to <inbox>/Processed
#   iCloud Photos <photos.album>            — only if USE_PHOTOS=1; checked every 30 min (Photos is restarted,
#                                             since it only shows new iCloud items after a relaunch)
# Then: transcribe (ingest.py) → Notion brief + auto-edit + render (autoedit.py) → drafts to DRIVE_ROOT/<drive.ready>
# → captions + Metricool draft (publish.py); every 30 min, brief updates re-render drafts (revise.py).
# (and the Photos ready album when the video came from Photos). Status messages go to a macOS notification
# and, if set, NOTIFY_CMD (e.g. Hermes → Telegram).
set -u
NAME="${1:?usage: watch.sh <pipeline>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$ROOT/.venv/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
eval "$(python3 "$ROOT/engine/common.py" shell "$NAME")" || exit 2
LOG="$P_DATA/watch.log"
LOCK="$ROOT/workspace/.render.lock"   # one edit at a time across all pipelines (rendering is heavy)
PHOTOS_EVERY_MIN=${PHOTOS_EVERY_MIN:-30}
SYNC_WAIT=${SYNC_WAIT:-120}
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
notify() {
  osascript -e "display notification \"$1\" with title \"$P_DISPLAY\"${2:+ sound name \"$2\"}" 2>/dev/null
  log "$1"
  if [ -n "$NOTIFY_CMD" ]; then $NOTIFY_CMD "$P_DISPLAY: $1" >> "$LOG" 2>&1 || log "NOTIFY_CMD failed"; fi
}

# ---- what is waiting? (cheap checks first, no lock needed) ----
drive_files=()
if [ -n "$DRIVE_IN" ]; then
  if [ ! -d "$DRIVE_ROOT" ]; then
    pgrep -x "Google Drive" >/dev/null || open -g -a "Google Drive"
    stamp="$P_DATA/.drive-missing"
    if [ -z "$(find "$stamp" -mmin -60 2>/dev/null)" ]; then
      touch "$stamp"; notify "Google Drive folder not found on this Mac ($DRIVE_ROOT). Is Drive signed in?"
    fi
  else
    mkdir -p "$DRIVE_IN/Processed" "$DRIVE_OUT"
    shopt -s nullglob nocaseglob
    drive_files=("$DRIVE_IN"/*.mov "$DRIVE_IN"/*.mp4 "$DRIVE_IN"/*.m4v)
    shopt -u nullglob nocaseglob
  fi
fi
photos_due=0
if [ -n "$PHOTOS_ALBUM" ] && [ -z "$(find "$P_DATA/.photos-checked" -mmin -"$PHOTOS_EVERY_MIN" 2>/dev/null)" ]; then
  photos_due=1
fi
# Drafts waiting to go to the reviewer in Metricool (their Drive copy may still be uploading).
publish_pending=0
if [ -n "$DRIVE_OUT" ] && [ -f "$P_DATA/studio.db" ] && python3 -c "import json,sys; sys.exit(0 if (json.load(open('$ROOT/pipelines/$NAME/pipeline.json')).get('metricool') or {}).get('brand_id') else 1)" 2>/dev/null; then
  publish_pending=$(sqlite3 "$P_DATA/studio.db" "select count(*) from drafts where status='ready' and source_id not in (select source_id from publish)" 2>/dev/null || sqlite3 "$P_DATA/studio.db" "select count(*) from drafts where status='ready'")
fi
publish() {
  [ "${publish_pending:-0}" -gt 0 ] || [ "${1:-}" = force ] || return 0
  pub_out=$(python3 "$ROOT/engine/publish.py" "$NAME" --ready-dir "$DRIVE_OUT" 2>&1); echo "$pub_out" >> "$LOG"
  p=$(echo "$pub_out" | sed -nE 's/^PUBLISHED=([0-9]+).*/\1/p')
  [ "${p:-0}" -gt 0 ] && notify "$p draft(s) sent to Metricool as drafts with proposed captions — waiting for Dot's approval." Glass
  echo "$pub_out" | grep -q "FAILED" && notify "Sending a draft to Metricool failed — see workspace/$NAME/data/watch.log" Basso
  return 0
}

# Planner updates: every REVISE_EVERY_MIN, re-read the Notion brief of each unpublished draft; if it changed,
# re-render, delete the previous version and swap the video in the Metricool draft (engine/revise.py).
REVISE_EVERY_MIN=${REVISE_EVERY_MIN:-30}
revise_due=0
if [ -n "$DRIVE_OUT" ] && [ -f "$P_DATA/studio.db" ] && [ -z "$(find "$P_DATA/.revise-checked" -mmin -"$REVISE_EVERY_MIN" 2>/dev/null)" ] \
   && python3 -c "import json,sys; sys.exit(0 if (json.load(open('$ROOT/pipelines/$NAME/pipeline.json')).get('notion') or {}).get('calendar') else 1)" 2>/dev/null; then
  revise_due=1
fi
revise() {
  [ "$revise_due" -eq 1 ] || return 0
  touch "$P_DATA/.revise-checked"
  rev_out=$(python3 "$ROOT/engine/revise.py" "$NAME" --ready-dir "$DRIVE_OUT" 2>&1); echo "$rev_out" >> "$LOG"
  r=$(echo "$rev_out" | sed -nE 's/^REVISED=([0-9]+).*/\1/p')
  [ "${r:-0}" -gt 0 ] && notify "$r draft(s) re-rendered after a brief update in Notion; old version deleted." Glass
  echo "$rev_out" | grep -q "FAILED" && notify "A re-render after a Notion update failed — see workspace/$NAME/data/watch.log" Basso
  return 0
}

if [ ${#drive_files[@]} -eq 0 ] && [ "$photos_due" -eq 0 ]; then
  [ "$publish_pending" -gt 0 ] || [ "$revise_due" -eq 1 ] || exit 0
  mkdir "$LOCK" 2>/dev/null || exit 0
  trap 'rm -rf "$LOCK"' EXIT
  publish
  revise
  exit 0
fi

if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +360)" ]; then rm -rf "$LOCK"; mkdir "$LOCK"; else exit 0; fi
fi
trap 'rm -rf "$LOCK"' EXIT

n=0
# ---- Google Drive ----
for f in "${drive_files[@]}"; do
  name=$(basename "$f")
  dest="$P_INBOX/drive_$(date +%F_%H%M%S)_$name"
  if python3 "$ROOT/engine/fetch.py" "$f" "$dest" 2>>"$LOG"; then   # downloads online-only Drive files too
    mv "$f" "$DRIVE_IN/Processed/$name"; n=$((n+1)); log "received $name (Drive)"
  else
    rm -f "$dest"; log "could not read $name yet; will retry"
  fi
done

# ---- iCloud Photos (slow backup route) ----
photos_new=0
if [ "$photos_due" -eq 1 ]; then
  touch "$P_DATA/.photos-checked"
  front=$(osascript -e 'tell application "System Events" to get name of first process whose frontmost is true' 2>/dev/null)
  if [ "$front" != "Photos" ]; then
    osascript -e 'if application "Photos" is running then tell application "Photos" to quit' 2>/dev/null
    for _ in $(seq 1 20); do pgrep -x Photos >/dev/null || break; sleep 1; done
    open -g -j -a Photos
    sleep "$SYNC_WAIT"
  fi
  out=$(osxphotos export "$P_INBOX" --album "$PHOTOS_ALBUM" --only-movies --update --download-missing \
    --filename "{created.strftime,%Y-%m-%d_%H%M}_{original_name}" 2>&1)
  summary=$(echo "$out" | grep -E "^Processed:")
  log "photos: ${summary:-export failed: $(echo "$out" | tail -2 | tr '\n' ' ')}"
  photos_new=$(echo "$summary" | sed -nE 's/.*exported: ([0-9]+).*/\1/p'); photos_new=${photos_new:-0}
  n=$((n + photos_new))
fi
[ "$n" -eq 0 ] && exit 0

notify "Got $n new video(s) — editing now (~10 min each)"
python3 "$ROOT/engine/ingest.py" "$NAME" >> "$LOG" 2>&1
args=()
[ -n "$DRIVE_OUT" ] && [ -d "$DRIVE_ROOT" ] && args+=(--ready-dir "$DRIVE_OUT")
[ "$photos_new" -gt 0 ] && args+=(--photos)
edit_out=$(python3 "$ROOT/engine/autoedit.py" "$NAME" "${args[@]+"${args[@]}"}" 2>&1); echo "$edit_out" >> "$LOG"
d=$(echo "$edit_out" | sed -nE 's/^DRAFTS_READY=([0-9]+)/\1/p')
failed=$(echo "$edit_out" | grep -c "^   failed")
if [ "${d:-0}" -gt 0 ]; then
  where=${DRIVE_OUT:+"Drive → $(basename "$DRIVE_OUT")"}
  notify "$d draft(s) ready${where:+ in $where}. Watch, then post or skip." Glass
fi
[ "$failed" -gt 0 ] && notify "$failed video(s) failed to edit — see workspace/$NAME/data/watch.log" Basso
[ "${d:-0}" -eq 0 ] && [ "$failed" -eq 0 ] && notify "Video received but nothing to edit (no speech?)"
[ "${d:-0}" -gt 0 ] && publish force
exit 0

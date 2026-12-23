#!/bin/bash
# Watch one pipeline's inbox and turn new videos into drafts.  Usage: engine/watch.sh <pipeline>
# Run every minute by launchd (engine/install-watcher.sh <pipeline> sets that up).
#
# Sources (from pipelines/<name>/pipeline.json + local.env):
#   Google Drive  DRIVE_ROOT/<drive.inbox>  — checked every run; originals move to <inbox>/Processed
#   iCloud Photos <photos.album>            — only if USE_PHOTOS=1; checked every 30 min (Photos is restarted,
#                                             since it only shows new iCloud items after a relaunch)
# Then: transcribe (ingest.py) → Notion brief + pre-edit script on the content-calendar card, Pending (script.py new).
# Nothing renders until the reviewer approves that script version: every SCRIPT_CHECK_MIN (10) the card is read
# (script.py check) → approved: render exactly that → drafts to DRIVE_ROOT/<drive.ready> → Metricool draft
# (publish.py); changes requested: next script version. Every 30 min, brief updates post a new script version (revise.py).
# (and the Photos ready album when the video came from Photos). Status messages go to a macOS notification
# and, if set, NOTIFY_CMD (e.g. Hermes → Telegram).
#
# Drive folders: this runs under launchd, where macOS refuses the watcher's Python a listing of Drive folders on the
# Mac (Operation not permitted). Every Drive folder the engine reads (voiceover, B-roll, lives, inventory) is listed,
# downloaded and moved through rclone (RCLONE_REMOTE in local.env). A new folder must do the same; a check's stderr
# goes to a file in $P_DATA, never to /dev/null, so a refused read shows. install-watcher.sh checks every folder.
set -u
NAME="${1:?usage: watch.sh <pipeline>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$ROOT/.venv/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
# The deployment lock (engine/deployment_guard.py), before any other repository code, profile or service: shared, on
# fd 9 until this run and its children end. A run is skipped while a deployment has the checkout or needs recovery.
GUARD="$ROOT/engine/deployment_guard.py"
GUARD_LOCK="$ROOT/workspace/.deploy-guard/lock"
[ -f "$GUARD_LOCK" ] || python3 -I "$GUARD" prepare || exit 1
exec 9<"$GUARD_LOCK" || exit 1
python3 -I "$GUARD" shared 9 || exit 0
eval "$(python3 "$ROOT/engine/common.py" shell "$NAME")" || exit 2
LOG="$P_DATA/watch.log"
touch "$P_DATA/.beat-watch"  # alive: the status page and the health monitor read its age
# Held and stalled renders (engine/render_incidents.py, off unless the profile's pipeline.json has "render_diagnosis"):
# local records only. Also in the loop below, since a render keeps this run busy.
DIAGNOSE=0; grep -q '"render_diagnosis"' "$ROOT/pipelines/$NAME/pipeline.json" 2>/dev/null && DIAGNOSE=1
diagnose() { [ "$DIAGNOSE" != 1 ] || python3 "$ROOT/engine/render_incidents.py" "$NAME" cycle >> "$LOG" 2>&1; }
diagnose
# status page data (workspace/<name>/status-data.js): read-only, a fraction of a second, every minute. Not in the
# background: launchd ends a run's leftover background jobs when the run exits.
python3 "$ROOT/engine/status.py" "$NAME" >/dev/null 2>&1
# a long run (a render, B-roll tagging) blocks the next minute's run, so keep the data fresh while this one lasts
( while sleep 30 && kill -0 $$ 2>/dev/null; do touch "$P_DATA/.beat-watch"; diagnose; python3 "$ROOT/engine/status.py" "$NAME" >/dev/null 2>&1; done ) &
LOCK="$ROOT/workspace/.render.lock"   # one edit at a time across all pipelines (rendering is heavy)
# Stall diagnosis owns a render only when the run that started it has just made the lock itself: never a lock it found,
# took over or inherited word of. Said to the scripts this run starts; nothing unless the profile has diagnosis.
unset RENDER_LOCK_BINDING
bind_lock() {
  [ "$DIAGNOSE" != 1 ] || export RENDER_LOCK_BINDING="$(python3 -I -c 'import os,sys; s=os.stat(sys.argv[1]); print(f"{s.st_dev}:{s.st_ino}:{s.st_mtime_ns}")' "$LOCK")"
}
PHOTOS_EVERY_MIN=${PHOTOS_EVERY_MIN:-30}
SYNC_WAIT=${SYNC_WAIT:-120}
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
notify() {
  if [ "${P_ALERTS:-0}" = 1 ]; then  # engine/watcher_health.py alerts instead: once per incident, only when needed
    [ "${2:-}" = Basso ] && python3 "$ROOT/engine/watcher_health.py" "$NAME" failure "$1" >> "$LOG" 2>&1
    [ "${3:-}" = keep ] && osascript -e "display notification \"$1\" with title \"$P_DISPLAY\"" 2>/dev/null
  else
    osascript -e "display notification \"$1\" with title \"$P_DISPLAY\"${2:+ sound name \"$2\"}" 2>/dev/null
  fi
  log "$1"
  if [ -n "$NOTIFY_CMD" ]; then $NOTIFY_CMD "$P_DISPLAY: $1" >> "$LOG" 2>&1 || log "NOTIFY_CMD failed"; fi
}

# The reviewer's requests (engine/dot_requests.py) run before the render lock is taken: an excerpt takes that lock itself.
[ "${P_DOT:-0}" = 1 ] && python3 "$ROOT/engine/dot_requests.py" "$NAME" run >> "$LOG" 2>&1
[ "${P_DOT:-0}" = 1 ] && python3 "$ROOT/engine/dot_cleanup.py" "$NAME" run >> "$LOG" 2>&1  # hourly; its own locks
[ "${P_ALERTS:-0}" = 1 ] && python3 "$ROOT/engine/watcher_health.py" "$NAME" check >> "$LOG" 2>&1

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
  # never sent, or a failed send that is due one of its few retries (engine/publish.py retry_due)
  publish_pending=$(python3 "$ROOT/engine/publish.py" "$NAME" --ready-dir "$DRIVE_OUT" --pending 2>/dev/null | tail -1)
  [[ "$publish_pending" =~ ^[0-9]+$ ]] || publish_pending=$(sqlite3 "$P_DATA/studio.db" "select count(*) from drafts where status='ready' and source_id not in (select source_id from publish)" 2>/dev/null || echo 0)
fi
# Videos copied to the Mac but not transcribed yet (a failed try is retried with backoff; engine/intake.py).
transcribe_due=$(python3 "$ROOT/engine/intake.py" "$NAME" pending 2>/dev/null | tail -1)
[[ "$transcribe_due" =~ ^[0-9]+$ ]] || transcribe_due=0
# New clips in the Drive B-roll folder not tagged into the library yet (engine/broll.py).
broll_due=$(python3 "$ROOT/engine/broll.py" "$NAME" pending 2>&1 | tail -1)
if ! [[ "$broll_due" =~ ^[0-9]+$ ]]; then  # e.g. rclone can't reach Drive: logged at most every 30 min
  [ -z "$(find "$P_DATA/.broll-check-failed" -mmin -30 2>/dev/null)" ] && { touch "$P_DATA/.broll-check-failed"; log "B-roll check failed: $broll_due"; }
  broll_due=0
fi
# Transcribed videos with no script yet (e.g. a run cut off between transcribing and scripting; engine/script.py).
script_due=$(python3 "$ROOT/engine/script.py" "$NAME" pending 2>/dev/null | tail -1)
[[ "$script_due" =~ ^[0-9]+$ ]] || script_due=0
# WATCH_NO_PUBLISH=1 (test runs): no renders, no Metricool, no publishing; cards and the Production log still work.
NO_PUB=${WATCH_NO_PUBLISH:-0}
publish() {
  [ "$NO_PUB" = 1 ] && return 0
  [ "${publish_pending:-0}" -gt 0 ] || [ "${1:-}" = force ] || return 0
  pub_out=$(python3 "$ROOT/engine/publish.py" "$NAME" --ready-dir "$DRIVE_OUT" 2>&1); echo "$pub_out" >> "$LOG"
  p=$(echo "$pub_out" | sed -nE 's/^PUBLISHED=([0-9]+).*/\1/p')
  [ "${p:-0}" -gt 0 ] && notify "$p post(s) sent to Metricool as unpublished drafts, one per platform. Check copy and times, then approve to schedule." Glass
  pk=$(echo "$pub_out" | sed -nE 's/^PACKAGED=([0-9]+).*/\1/p')  # live highlights with the production review
  [ "${pk:-0}" -gt 0 ] && notify "$pk release package(s) on their cards, ready for $P_CREATOR's sign-off." Glass keep && sync_due=1
  echo "$pub_out" | grep "FAILED" | grep -qv "FAILED package" && notify "Sending a draft to Metricool failed — see workspace/$NAME/data/watch.log" Basso
  return 0
}

# Private previews (engine/preview_delivery.py, off unless the profile enables it): every run puts each finished,
# QA-passed render on its card, before anything is published. Not in test runs (WATCH_NO_PUBLISH=1).
preview_due=0
if [ "${P_PREVIEW:-0}" = 1 ] && [ "$NO_PUB" != 1 ]; then
  preview_due=$(python3 "$ROOT/engine/preview_delivery.py" "$NAME" pending 2>"$P_DATA/.preview-pending.err" | tail -1)
  [[ "$preview_due" =~ ^[0-9]+$ ]] || preview_due=0
fi
preview() {
  [ "${P_PREVIEW:-0}" = 1 ] && [ "$NO_PUB" != 1 ] || return 0
  pv_out=$(python3 "$ROOT/engine/preview_delivery.py" "$NAME" run 2>&1); [ -z "$pv_out" ] || echo "$pv_out" >> "$LOG"
  return 0
}

# Pre-edit scripts waiting on the reviewer: read their Notion cards every SCRIPT_CHECK_MIN.
SCRIPT_CHECK_MIN=${SCRIPT_CHECK_MIN:-10}
check_due=0
if [ -f "$P_DATA/studio.db" ] && [ -z "$(find "$P_DATA/.scripts-checked" -mmin -"$SCRIPT_CHECK_MIN" 2>/dev/null)" ] \
   && [ "$(python3 "$ROOT/engine/script.py" "$NAME" due 2>/dev/null | tail -1 | grep -E '^[0-9]+$' || echo 0)" -gt 0 ]; then
  check_due=1
fi
check_scripts() {
  [ "$check_due" -eq 1 ] || return 0
  touch "$P_DATA/.scripts-checked"
  args=(); [ -n "$DRIVE_OUT" ] && [ -d "$DRIVE_ROOT" ] && [ "$NO_PUB" != 1 ] && args+=(--ready-dir "$DRIVE_OUT")
  [ "$NO_PUB" = 1 ] && args+=(--no-render)
  chk_out=$(python3 "$ROOT/engine/script.py" "$NAME" check "${args[@]+"${args[@]}"}" 2>&1); echo "$chk_out" >> "$LOG"
  r=$(echo "$chk_out" | sed -nE 's/^RENDERED=([0-9]+).*/\1/p'); v=$(echo "$chk_out" | sed -nE 's/^REVISED=([0-9]+).*/\1/p')
  h=$(echo "$chk_out" | sed -nE 's/^HELD=([0-9]+).*/\1/p')
  bk=$(echo "$chk_out" | sed -nE 's/^BANKED=([0-9]+).*/\1/p')
  preview
  if [ "${r:-0}" -gt 0 ]; then
    notify "$P_REVIEWER approved $r script(s); rendered to Drive → $(basename "${DRIVE_OUT:-ready}")." Glass
    publish force
  fi
  [ "${v:-0}" -gt 0 ] && notify "$P_REVIEWER asked for changes; posted $v new script version(s) in Notion for review."
  [ "${bk:-0}" -gt 0 ] && notify "$P_REVIEWER banked $bk script(s); no new version."
  [ "${h:-0}" -gt 0 ] && notify "$h script(s) held: production couldn't make a version that does what $P_REVIEWER asked. The reasons are in the Production log." Basso
  echo "$chk_out" | grep -q "FAILED render" && notify "Rendering an approved script failed. See workspace/$NAME/data/watch.log" Basso
  return 0
}

# Voiceover-first posts (engine/voiceover.py): the creator's reads from the Drive voiceover folder, matched to their cards,
# planned against existing footage and posted Pending; an approved plan renders (not with WATCH_NO_PUBLISH=1). New
# recordings go now; takes waiting on a card change or a review are looked at every SCRIPT_CHECK_MIN.
vo_due=0
read -r vo_new vo_wait <<< "$(python3 "$ROOT/engine/voiceover.py" "$NAME" pending 2>"$P_DATA/.voiceover-pending.err" | tail -1)"
[[ "${vo_new:-}" =~ ^[0-9]+$ ]] || vo_new=0
[[ "${vo_wait:-}" =~ ^[0-9]+$ ]] || vo_wait=0
if [ "$vo_new" -gt 0 ] || { [ "$vo_wait" -gt 0 ] && [ -z "$(find "$P_DATA/.voiceover-checked" -mmin -"$SCRIPT_CHECK_MIN" 2>/dev/null)" ]; }; then
  vo_due=1
fi
voiceovers() {
  [ "$vo_due" -eq 1 ] || return 0
  touch "$P_DATA/.voiceover-checked"
  vo_args=(); [ "$NO_PUB" = 1 ] && vo_args+=(--no-render)
  [ "$NO_PUB" != 1 ] && [ -n "$DRIVE_OUT" ] && [ -d "$DRIVE_ROOT" ] && vo_args+=(--ready-dir "$DRIVE_OUT")
  vo_out=$(python3 "$ROOT/engine/voiceover.py" "$NAME" run "${vo_args[@]+"${vo_args[@]}"}" 2>&1); echo "$vo_out" >> "$LOG"
  echo "$vo_out" | grep -q "^received " && notify "Got new voiceover recording(s); matching them to their cards." && sync_due=1 && inv_due=1
  echo "$vo_out" | grep -qE ": (unmatched|ambiguous|incomplete) " && notify "A voiceover couldn't be matched to one card; production asked you in the Production log." Basso && sync_due=1
  echo "$vo_out" | grep -q ": blocked" && sync_due=1
  echo "$vo_out" | grep -q "plan v[0-9]* posted" && notify "Voiceover plan(s) posted on the content calendar for review." Glass && sync_due=1
  echo "$vo_out" | grep -q "Traceback" && notify "The voiceover step failed. See workspace/$NAME/data/watch.log" Basso
  preview
  return 0
}

# Livestreams (engine/live.py): lives from the Drive lives folder are transcribed, their footage scanned for lifts, and one
# batch of moments posted to Live candidates for the reviewer (nothing renders). Long steps stop after live.budget_min and
# carry on next run. The reviewer's Keep / Rework / Bank decisions are read every SCRIPT_CHECK_MIN; Keep posts an exact
# plan Pending on the content calendar, and from there the normal approval steps apply.
live_due=0
read -r live_work live_wait <<< "$(python3 "$ROOT/engine/live.py" "$NAME" pending 2>"$P_DATA/.live-pending.err" | tail -1)"
[[ "${live_work:-}" =~ ^[0-9]+$ ]] || live_work=0
[[ "${live_wait:-}" =~ ^[0-9]+$ ]] || live_wait=0
if [ "$live_work" -gt 0 ] || { [ "$live_wait" -gt 0 ] && [ -z "$(find "$P_DATA/.live-checked" -mmin -"$SCRIPT_CHECK_MIN" 2>/dev/null)" ]; }; then
  live_due=1
fi
lives() {
  [ "$live_due" -eq 1 ] || return 0
  touch "$P_DATA/.live-checked"
  lv_out=$(python3 "$ROOT/engine/live.py" "$NAME" run 2>&1); echo "$lv_out" >> "$LOG"
  echo "$lv_out" | grep -q "^live received" && notify "Got a new livestream; finding its moments (an hour of video takes a while)." && inv_due=1
  echo "$lv_out" | grep -q "batch posted" && notify "Live highlights posted in Notion (Live candidates) for $P_REVIEWER to keep, rework or bank." Glass && sync_due=1
  echo "$lv_out" | grep -qE ": plan v1 posted|: idea card made" && notify "A kept live moment is on the content calendar for $P_REVIEWER's approval." && sync_due=1
  echo "$lv_out" | grep -qE "step failed|not done yet|Traceback" && notify "The live highlights step hit a problem. See workspace/$NAME/data/watch.log" Basso && sync_due=1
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
  [ "$revise_due" -eq 1 ] && [ "$NO_PUB" != 1 ] || return 0
  touch "$P_DATA/.revise-checked"
  rev_out=$(python3 "$ROOT/engine/revise.py" "$NAME" --ready-dir "$DRIVE_OUT" 2>&1); echo "$rev_out" >> "$LOG"
  r=$(echo "$rev_out" | sed -nE 's/^REVISED=([0-9]+).*/\1/p')
  [ "${r:-0}" -gt 0 ] && notify "Notion brief changed: posted $r new script version(s) for $P_REVIEWER to approve before re-rendering."
  echo "$rev_out" | grep -q "FAILED" && notify "$P_REVIEWER changed a brief, but the new script version failed a check. Details are in the Production log." Basso
  return 0
}

# Shared Production log + Metricool reconcile (engine/sync.py): queued log rows, the reviewer's replies and Publish decisions,
# changes made in Metricool by anyone else.
sync_due=0
if python3 -c "import json,sys; sys.exit(0 if (json.load(open('$ROOT/pipelines/$NAME/pipeline.json')).get('notion') or {}).get('log') else 1)" 2>/dev/null; then
  { [ -s "$P_DATA/outbox.jsonl" ] || [ -z "$(find "$P_DATA/.sync-inbox" -mmin -10 2>/dev/null)" ] \
    || [ -z "$(find "$P_DATA/.sync-metricool" -mmin -15 2>/dev/null)" ]; } && sync_due=1
fi
sync_log() {
  [ "$sync_due" -eq 1 ] || return 0
  sy_args=(); [ "$NO_PUB" = 1 ] && sy_args+=(--no-metricool)
  sy_out=$(python3 "$ROOT/engine/sync.py" "$NAME" "${sy_args[@]+"${sy_args[@]}"}" 2>&1); echo "$sy_out" >> "$LOG"
  echo "$sy_out" | grep -q "passed to $P_CREATOR" && notify "$P_REVIEWER left something in the Production log that needs you." Glass
  echo "$sy_out" | grep -q "FAILED" && notify "Production log sync failed. See workspace/$NAME/data/watch.log" Basso
  return 0
}

# Tag new B-roll into the library, so the planner can use it for talking heads from the same session.
index_broll() {
  [ "${broll_due:-0}" -gt 0 ] || return 0
  b_out=$(python3 "$ROOT/engine/broll.py" "$NAME" index 2>&1); echo "$b_out" >> "$LOG"
  bi=$(echo "$b_out" | sed -nE 's/^BROLL_INDEXED=([0-9]+)/\1/p'); bg=$(echo "$b_out" | sed -nE 's/^BROLL_GAVE_UP=([0-9]+)/\1/p')
  [ "${bi:-0}" -gt 0 ] && notify "Tagged $bi new B-roll clip(s) for the planner; the tags are in the Production log to check." && sync_due=1
  [ "${bg:-0}" -gt 0 ] && notify "Tagging $bg B-roll clip(s) failed 3 times; production asked you in the Production log." Basso && sync_due=1
  broll_due=$(python3 "$ROOT/engine/broll.py" "$NAME" pending 2>/dev/null | tail -1)
  [[ "$broll_due" =~ ^[0-9]+$ ]] || broll_due=0
  return 0
}

# Transcribe what is due (new or retried), tag new B-roll, then write the pre-edit script for every transcribed video
# without one. Scripts wait while B-roll is still being tagged (a clip uploaded with the talking head is usable in its post).
transcribe_and_script() {
  tr_out=$(python3 "$ROOT/engine/intake.py" "$NAME" transcribe 2>&1); echo "$tr_out" >> "$LOG"
  t=$(echo "$tr_out" | sed -nE 's/^TRANSCRIBED=([0-9]+).*/\1/p'); f=$(echo "$tr_out" | sed -nE 's/^FAILED=([0-9]+).*/\1/p')
  g=$(echo "$tr_out" | sed -nE 's/^GAVE_UP=([0-9]+).*/\1/p')
  [ "${f:-0}" -gt 0 ] && notify "Transcribing $f video(s) failed; production retries automatically. See workspace/$NAME/data/watch.log" Basso
  [ "${g:-0}" -gt 0 ] && notify "Transcription failed 3 times for $g video(s); production stopped retrying and asked you in the Production log." Basso
  index_broll  # after transcribing: the tagger reads what he said on camera the same day (his names for the lifts)
  [ "${t:-0}" -gt 0 ] || [ "${script_due:-0}" -gt 0 ] || return 0
  if [ "${broll_due:-0}" -gt 0 ]; then log "scripts wait: $broll_due B-roll clip(s) still being tagged"; return 0; fi
  edit_out=$(python3 "$ROOT/engine/script.py" "$NAME" new 2>&1); echo "$edit_out" >> "$LOG"
  d=$(echo "$edit_out" | sed -nE 's/^SCRIPTS_POSTED=([0-9]+)/\1/p')
  failed=$(echo "$edit_out" | grep -c "FAILED")
  [ "${d:-0}" -gt 0 ] && notify "$d edit script(s) posted on the Notion content calendar. Waiting for $P_REVIEWER's approval before rendering." Glass
  [ "$failed" -gt 0 ] && notify "$failed video(s) failed at the script step. See workspace/$NAME/data/watch.log" Basso
  hd=$(echo "$edit_out" | grep -c "HELD post")
  [ "$hd" -gt 0 ] && notify "$hd post idea(s) held for a missing payoff; what to film next is in workspace/$NAME/data/watch.log"
  [ "${d:-0}" -eq 0 ] && [ "$failed" -eq 0 ] && notify "Video transcribed but nothing to edit (no speech?)"
  sync_due=1
  return 0
}

# Recording Inventory in Notion (engine/inventory.py): one row per Drive recording, keyed by its Drive file ID, with
# its folder, lane, state and post draft. Every INVENTORY_EVERY_MIN, and right after anything new was received.
INVENTORY_EVERY_MIN=${INVENTORY_EVERY_MIN:-5}
inv_due=0
if python3 -c "import json,sys; sys.exit(0 if (json.load(open('$ROOT/pipelines/$NAME/pipeline.json')).get('notion') or {}).get('inventory_db') else 1)" 2>/dev/null \
   && [ -z "$(find "$P_DATA/.inventory-synced" -mmin -"$INVENTORY_EVERY_MIN" 2>/dev/null)" ]; then
  inv_due=1
fi
inventory() {
  [ "$inv_due" -eq 1 ] || [ "${1:-}" = force ] || return 0
  python3 -c "import json,sys; sys.exit(0 if (json.load(open('$ROOT/pipelines/$NAME/pipeline.json')).get('notion') or {}).get('inventory_db') else 1)" 2>/dev/null || return 0
  inv_out=$(python3 "$ROOT/engine/inventory.py" "$NAME" sync --force 2>&1 | grep -v "NOTICE:"); echo "$inv_out" >> "$LOG"
  echo "$inv_out" | grep -q "Traceback\|couldn't" && notify "Updating the Recording Inventory in Notion failed. See workspace/$NAME/data/watch.log" Basso
  return 0
}

if [ ${#drive_files[@]} -eq 0 ] && [ "$photos_due" -eq 0 ]; then
  [ "$publish_pending" -gt 0 ] || [ "$revise_due" -eq 1 ] || [ "$check_due" -eq 1 ] || [ "$sync_due" -eq 1 ] \
    || [ "$transcribe_due" -gt 0 ] || [ "$script_due" -gt 0 ] || [ "$broll_due" -gt 0 ] || [ "$vo_due" -eq 1 ] \
    || [ "$inv_due" -eq 1 ] || [ "$live_due" -eq 1 ] || [ "$preview_due" -gt 0 ] || exit 0
  mkdir "$LOCK" 2>/dev/null || exit 0
  trap 'rm -rf "$LOCK"' EXIT
  bind_lock
  transcribe_and_script
  preview
  publish
  check_scripts
  voiceovers
  lives
  revise
  inventory
  sync_log
  exit 0
fi

if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +360)" ]; then rm -rf "$LOCK"; mkdir "$LOCK"; else exit 0; fi
else
  bind_lock
fi
trap 'rm -rf "$LOCK"' EXIT

n=0
# ---- Google Drive ---- (copied and checked before the original moves to Processed; engine/intake.py)
if [ ${#drive_files[@]} -gt 0 ]; then
  rc_out=$(python3 "$ROOT/engine/intake.py" "$NAME" receive --drive-in "$DRIVE_IN" 2>&1); echo "$rc_out" >> "$LOG"
  n=$(echo "$rc_out" | sed -nE 's/^RECEIVED=([0-9]+).*/\1/p'); n=${n:-0}
fi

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
[ "$n" -gt 0 ] && notify "Got $n new video(s). Writing the edit script for $P_REVIEWER (~3 min each)."
preview
transcribe_and_script
voiceovers
lives
inventory force
sync_log
exit 0

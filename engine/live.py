#!/usr/bin/env python3
"""Live highlights: standalone posts from the creator's hour-long livestreams. One moment, one post, one payoff.

Off unless the profile has a "live" block and a Drive lives folder (pipeline.json drive.lives). Steps, one live at a
time, each resumable (state in data/live.json):
  receive      lives in DRIVE_ROOT/<drive.lives> are copied to workspace/<name>/lives, checked, and the original moves
               to Processed (intake.receive). They never reach the talking-head inbox or its script step.
  transcribe   ingest.py on the whole live (whisper word timings)
  scan         footage pass 1: a frame every live.scan_every_s, 16 to a contact sheet, a few sheets per Claude call:
               which frames show the creator lifting
  sets         footage pass 2: each lifting stretch frame by frame (live.set_fps): setup shown, every rep and whether
               it was completed, the creator in frame, one continuous shot
  find         one read of the transcript and the checked sets with the profile's rules (live.rules): up to
               live.max_candidates distinct moments, the rest banked with a specific reason; then fixed checks
               (min reps, word-safe start/end and trims, no overlaps) and a look at each spoken moment's footage
               (the creator on camera, leading or clearly agreeing)
  batch        one row per candidate (and per banked moment) in the Live candidates database, one Production log
               note for the reviewer. Nothing renders.
Then, on every run, the reviewer's Decision on each row:
  Keep    the moment is cut from the live (with only the trims shown on the row), transcribed, and posted as an exact
          plan v1 Pending on a new content-calendar card: from there the normal approval and private-render steps
          (script.py). A kept voiceover idea becomes an Idea card instead. Nothing is scheduled or published here.
  Rework  production re-proposes that moment from the reviewer's Why as the row's next version, waiting again
  Bank    recorded; nothing else
Usage: python3 engine/live.py <pipeline> run|pending|setup-db [--parent PAGE]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import locker_room  # noqa: E402
import model_policy  # noqa: E402
from common import pipeline  # noqa: E402
from ingest import FFMPEG, VIDEO_EXT, source_id  # noqa: E402

ENGINE = Path(__file__).resolve().parent
DEFAULTS = {  # pipeline.json "live" overrides these; with no "live" block the step is off
    "max_candidates": 5,     # distinct moments per live, at most
    "min_reps": 5,           # a lift needs at least this many completed reps (the minimum, not the cut point)
    "scan_every_s": 2.0,     # footage pass 1: one frame every this many seconds
    "set_fps": 2.0,          # footage pass 2: frames per second over each lifting stretch
    "sheets_per_call": 4,    # contact sheets (16 frames each) per Claude call in pass 1
    "budget_min": 20,        # one watcher run works on lives at most this long, then lets the other steps run
    "breathe_s": 0.7,        # after the last word, at least this much (up to 1.5 s, before any next word)
    "rules": "",             # the profile's editorial rules for choosing and banking moments
    "candidates_db": "",     # the Live candidates database (setup-db makes it)
    "view": "",              # a link to its view grouped by live, for the Production log note
}
KINDS = ("Lift", "Mindset", "Q&A", "Insight", "Voiceover idea")
TRIES = 3
PER_SHEET = 16


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rules(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("live") or {})}


def drive_lives(cfg: dict) -> Path | None:
    root, name = cfg["env"].get("DRIVE_ROOT", ""), (cfg.get("drive") or {}).get("lives")
    return Path(root) / name if root and name else None


def remote(cfg: dict, name: str = "") -> str | None:
    """rclone path of the Drive lives folder (or a file in it). The watcher runs under launchd, where macOS refuses its
    Python a listing of Drive folders on the Mac (Operation not permitted), so every Drive folder is read through
    rclone (CLAUDE.md, "Drive folders"). The local folder is used only when no RCLONE_REMOTE is set."""
    r, name_ = cfg["env"].get("RCLONE_REMOTE"), (cfg.get("drive") or {}).get("lives")
    return f"{r}:{name_}" + (f"/{name}" if name else "") if r and name_ else None


def rc(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    from broll import rclone
    return subprocess.run([rclone(), *args], capture_output=True, text=True, timeout=timeout)


def drive_listing(cfg: dict, sub: str = "") -> list[dict]:
    """[{name, size, id}] of the videos at the top of the Drive lives folder (or its subfolder `sub`), via rclone."""
    import intake
    rp = remote(cfg)
    if not rp:
        d = drive_lives(cfg)
        d = d / sub if d and sub else d
        return [{"name": f.name, "size": f.stat().st_size, "id": None} for f in intake.videos(d)] \
            if d and d.is_dir() else []
    r = rc("lsjson", rp + (f"/{sub}" if sub else ""), "--files-only", "--no-mimetype", "--no-modtime")
    if r.returncode:
        if "directory not found" in (r.stderr or "").lower():
            return []
        raise RuntimeError("rclone couldn't list the Drive lives folder: " + (r.stderr or r.stdout).strip()[-300:])
    return sorted(({"name": x["Name"], "size": int(x["Size"]), "id": x.get("ID")} for x in json.loads(r.stdout or "[]")
                   if not x["Name"].startswith(".") and Path(x["Name"]).suffix.lower() in VIDEO_EXT),
                  key=lambda x: x["name"])


def fetch_drive(cfg: dict, st: dict, f: dict) -> None:
    """Copy one live from Drive into workspace/<name>/lives (size checked), then move the untouched original to the
    folder's Processed subfolder. Recorded in live.json before the move, so a restart reuses the copy."""
    key = f["id"] or f["name"]
    rec = st["drive"].setdefault(key, {"name": f["name"], "size": f["size"]})
    local = lives_dir(cfg) / (rec.get("local") or f["name"])
    if local.exists() and local.stat().st_size != f["size"] and not rec.get("local"):
        local = local.with_name(f"{local.stem}_{key[-8:]}{local.suffix}")
    rec["local"] = local.name
    if not (local.exists() and local.stat().st_size == f["size"]):
        part = local.with_name(local.name + ".part")
        part.unlink(missing_ok=True)
        rec["started"] = now()  # the status page shows the download's progress from the .part file's size
        save(cfg, st)
        if remote(cfg):
            r = rc("copyto", remote(cfg, f["name"]), str(part), timeout=4 * 3600)
            ok = r.returncode == 0
            err = (r.stderr or r.stdout).strip()[-300:]
        else:
            ok = subprocess.run([sys.executable, str(ENGINE / "fetch.py"), str(drive_lives(cfg) / f["name"]),
                                 str(part)]).returncode == 0
            err = "fetch.py failed"
        if not ok or not part.exists() or part.stat().st_size != f["size"]:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"couldn't copy {f['name']} from Drive ({f['size']} bytes): {err}")
        part.replace(local)
        rec["fetched"] = now()
    taken = {x["name"] for x in drive_listing(cfg, "Processed")}
    dest = f["name"] if f["name"] not in taken else f"{Path(f['name']).stem}_{key[-8:]}{Path(f['name']).suffix}"
    if remote(cfg):
        r = rc("moveto", remote(cfg, f["name"]), remote(cfg, f"Processed/{dest}"), timeout=600)
        if r.returncode:
            raise RuntimeError(f"copied {f['name']}, but couldn't move it to Processed: {(r.stderr or r.stdout).strip()[-200:]}")
    else:
        (drive_lives(cfg) / "Processed").mkdir(exist_ok=True)
        shutil.move(str(drive_lives(cfg) / f["name"]), str(drive_lives(cfg) / "Processed" / dest))
    rec["moved"] = now()


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("live")) and bool((cfg.get("drive") or {}).get("lives"))


def lives_dir(cfg: dict) -> Path:
    d = cfg["lives"]
    d.mkdir(parents=True, exist_ok=True)
    return d


def work_dir(cfg: dict, sid: str) -> Path:
    d = cfg["data"] / "lives" / sid
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(cfg: dict) -> dict:
    p = cfg["data"] / "live.json"
    st = json.loads(p.read_text()) if p.exists() else {}
    st.setdefault("lives", {})
    st.setdefault("names", {})  # local file name → source id (so files aren't hashed again every run)
    st.setdefault("drive", {})  # Drive file ID → {name, size, local, fetched, moved}
    return st


def save(cfg: dict, st: dict) -> None:
    p = cfg["data"] / "live.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False))
    tmp.replace(p)


def hms(t: float | None) -> str:
    if t is None:
        return "?"
    t = max(0.0, float(t))
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:04.1f}"


def short_name(lv: dict) -> str:
    return re.sub(r"^drive_\d{4}-\d\d-\d\d_\d{6}_", "", lv.get("original") or Path(lv["local"]).name)


def live_label(lv: dict) -> str:
    """The batch's name on its rows (the database view groups by it): the day it arrived and the file."""
    try:
        day = datetime.fromisoformat(lv["received"]).astimezone().strftime("%b %-d")
    except (KeyError, ValueError):
        day = "?"
    return f"{day} · {short_name(lv)}"[:90]


def drive_link(lv: dict) -> str | None:
    return f"https://drive.google.com/file/d/{lv['drive_id']}/view" if lv.get("drive_id") else None


def stage_pin(cfg: dict, task: str):
    """() → the ask() arguments of one discovery stage's model choice: resolved once, and only when a call is really
    about to be made (a cached answer needs none). Raises model_policy.ModelPolicyHold."""
    got = []

    def pinned() -> dict:
        if not got:
            from publish import CLAUDE
            pin = model_policy.choose(cfg, task, CLAUDE)
            got.append({} if pin is None else {"pin": pin})
        return got[0]
    return pinned


def ask(prompt: str, tools: str = "", timeout: int = 600, cfg: dict | None = None, accept=lambda v: True,
        pin=None) -> dict:
    """A model's JSON answer. With the production review a reply that can't be read is kept (by the prompt's digest),
    so it is never paid for again with the whole context: only the answer goes back to be put right, once. A readable
    answer is the caller's to remember (its own cache decides). An answer accept() refuses (a failed check) leaves
    nothing behind, so the question is asked afresh next time. pin: a discovery stage's model_policy.Pin, used for the
    question and for putting its answer right."""
    from publish import json_in, run_claude
    pinned = {} if pin is None else {"pin": pin}
    if not common.one_pass(cfg):
        return json_in(run_claude(prompt, tools=tools, timeout=timeout, **pinned))

    def readable(v) -> bool:
        try:
            json_in(str(v))
            return True
        except (RuntimeError, ValueError):
            return False
    raw = [common.digest([prompt, tools])]
    out = common.cached(cfg, "raw reply", "2", raw, lambda: run_claude(prompt, tools=tools, timeout=timeout, **pinned),
                        keep=lambda v: bool(str(v).strip()) and not readable(v))
    if readable(out) or not str(out).strip():
        return json_in(out)
    common.tally("model answers put right")
    fix = "Return this answer as one valid JSON object, changing nothing else. Reply with only the JSON.\n" + out[-20000:]
    got = json_in(common.cached(cfg, "raw reply", "2", [common.digest([fix])],
                                lambda: run_claude(fix, timeout=300, **pinned),
                                keep=lambda v: readable(v) and accept(json_in(str(v)))))
    if not accept(got):
        common.forget(cfg, "raw reply", raw)
    return got


CHECKS_V = "2"  # the footage and audio checks' version: bump it when what they ask or measure changes


MEDIA_KEYS, MEDIA_KEPT = "media-keys.json", 200  # data/: file → its content digest and the stat it was read under


def media_key(path: Path, cfg: dict | None = None) -> str:
    """Which exact recording this is: the SHA-256 of all of its bytes, so the same bytes are the same recording whatever
    their file times, and any changed byte is another one. Reading a live is slow, so the digest is remembered (with
    cfg, across runs in data/media-keys.json) against the file's identity on disk: device, inode, size, modification
    and status-change times. Every write to the file, a replaced file and a modification time put back by hand all
    change that identity (the status-change time can't be set back), so the file is then read again; nothing is
    reused on the size or the modification time alone."""
    p, s = str(Path(path).resolve()), path.stat()
    ident = [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]
    memo = _MEDIA.get(p)
    if memo and memo[0] == ident:
        return memo[1]
    store = cfg["data"] / MEDIA_KEYS if cfg and common.one_pass(cfg) else None
    hit = common.read_json(store, {}).get(p) if store else None
    if isinstance(hit, dict) and hit.get("stat") == ident and isinstance(hit.get("key"), str):
        _MEDIA[p] = (ident, hit["key"])
        return hit["key"]
    key = f"sha256:{file_digest(path)}"
    after = path.stat()
    if [after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns] != ident:
        return key  # changed while it was read: not remembered, read again next time
    _MEDIA[p] = (ident, key)
    if store:
        j = common.read_json(store, {})
        j[p] = {"stat": ident, "key": key, "at": time.time()}
        for old in sorted(j, key=lambda k: (j[k] or {}).get("at") or 0)[:max(0, len(j) - MEDIA_KEPT)]:
            del j[old]
        common.write_json(store, j)
    return key


def file_digest(path: Path) -> str:
    """SHA-256 of a file's bytes, read in 8 MB pieces."""
    common.tally("media hashes")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_MEDIA: dict = {}


def seen(cfg: dict, src: Path, kind: str, template: str, parts: list, make, keep=lambda v: True):
    """A look at the footage (or a listen to its audio), done once per recording, range, question and rules. keep:
    which answers may be remembered (a failed check is asked again, never replayed)."""
    if not common.one_pass(cfg):
        return make()
    return common.cached(cfg, kind, CHECKS_V, [media_key(src, cfg), common.digest(template, 16), common.creator(cfg), *parts], make,
                         keep)


def look_passed(v: dict) -> bool:
    """A look that found the creator on camera and the focus. A private_chat answer from an older look is ignored."""
    return bool(v.get("on_camera")) and v.get("focus") != "other"


# ---------- receive and transcribe ----------

def receive(cfg: dict, st: dict) -> list[str]:
    """New lives from the Drive lives folder, then every copy in workspace/<name>/lives registered once."""
    import intake
    got = []
    for f in drive_listing(cfg):
        try:
            fetch_drive(cfg, st, f)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            print(f"live: {f['name']}: not received yet: {e}")
        save(cfg, st)
    by_local = {r.get("local"): (did if r.get("name") != did else None, {"original": r["name"]})
                for did, r in st["drive"].items()}
    ist = intake.load(cfg)  # lives received before the rclone switch went through intake.receive
    for did, r in ist["drive"].items():
        by_local.setdefault(r.get("local"), (did, r))
    for f in intake.videos(lives_dir(cfg)):
        if f.name in st["names"]:
            continue
        sid = source_id(f)
        st["names"][f.name] = sid
        if sid in st["lives"]:
            continue
        did, r = by_local.get(f.name, (None, {}))
        st["lives"][sid] = {"sid": sid, "local": str(f), "original": r.get("original") or f.name, "drive_id": did,
                            "received": now(), "status": "received", "tries": {}}
        got.append(sid)
        print(f"live received {r.get('original') or f.name}")
    return got


def manifest(cfg: dict, sid: str) -> dict | None:
    p = cfg["data"] / "sources" / sid / "manifest.json"
    return json.loads(p.read_text()) if p.exists() else None


def ingest_file(cfg: dict, path: Path, sid: str) -> dict:
    """ingest.py on one file (probe, contact sheet, whisper) → its manifest."""
    r = subprocess.run([sys.executable, str(ENGINE / "ingest.py"), cfg["name"], str(path)], capture_output=True,
                       text=True, timeout=4 * 3600)
    man = manifest(cfg, sid)
    if not man:
        raise RuntimeError("transcription failed: " + ((r.stdout or "") + (r.stderr or "")).strip()[-400:])
    return man


def step_transcribe(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    print(f"live {short_name(lv)}: transcribing (an hour of video takes a while)", flush=True)
    from ingest import probe
    t0 = time.time()
    lv["transcribing"] = {"started": now(), "video_s": probe(Path(lv["local"])).get("duration_s")}
    save(cfg, st)  # the status page estimates the time left from the video's length and past lives' speed
    man = ingest_file(cfg, Path(lv["local"]), lv["sid"])
    lv["transcribe_s"] = round(time.time() - t0)
    if man.get("orientation") != "vertical":
        print(f"live {short_name(lv)}: not vertical ({man.get('width')}x{man.get('height')}); clips are center-cropped")
    lv.update(status="transcribed", duration_s=man["duration_s"], words=len((man.get("transcript") or {}).get("words") or []))


# ---------- footage: contact sheets read by Claude ----------

def sheets(src: Path, a: float, b: float, fps: float, out: Path, prefix: str, width: int = 240) -> list[Path]:
    """Frames of src from a to b at fps, 16 to a 4×4 contact sheet in reading order (made once, then reused)."""
    done = out / f".{prefix}.done"
    if done.exists():
        return sorted(out.glob(f"{prefix}_*.jpg"))
    for old in out.glob(f"{prefix}_*.jpg"):  # a run stopped half way: made again
        old.unlink()
    r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src),
                        "-vf", f"fps={fps},scale={width}:-2,tile=4x4:padding=2:color=white", "-q:v", "5",
                        str(out / f"{prefix}_%04d.jpg")], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"frames couldn't be read: {(r.stderr or '').strip()[-200:]}")
    done.touch()
    return sorted(out.glob(f"{prefix}_*.jpg"))


WHO = ("{creator} is the person the livestream is about: usually nearest the camera, the one it follows. Other gym-goers "
       "may be around.")

SCAN_PROMPT = """Read these images with the Read tool, in order:
{sheets}
They are contact sheets from {creator}'s gym livestream. Each holds 16 frames in reading order (left to right, top to
bottom), numbered continuously across the sheets as listed; one frame every {step:g} s. """ + WHO + """
List every frame where {creator} is performing a lift: moving a weight, a machine or his bodyweight through reps.
Setting up, resting, walking, talking or someone else lifting don't count. If you can't tell whether it's him, include
it with "unsure": true.
Reply with only JSON: {{"lifting": [{{"frame": 12, "exercise": "barbell back squat", "unsure": false}}]}}"""


def step_scan(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    """Pass 1: which frames show the creator lifting; saved per call, so a stopped run carries on where it was."""
    lr = rules(cfg)
    step, dur = float(lr["scan_every_s"]), float(lv["duration_s"])
    d = work_dir(cfg, lv["sid"]) / "scan"
    d.mkdir(exist_ok=True)
    sh = sheets(Path(lv["local"]), 0.0, dur, 1 / step, d, "s")
    scan = lv.setdefault("scan", {"step": step, "sheets": len(sh), "done": {}})
    k = int(lr["sheets_per_call"])
    pinned = stage_pin(cfg, "live-scan")
    for g in range(0, len(sh), k):
        if str(g) in scan["done"]:
            continue
        if time.time() > deadline:
            return
        group = sh[g:g + k]
        listing = "\n".join(f"- {p} (frames {(g + i) * PER_SHEET + 1}–{(g + i + 1) * PER_SHEET}, from "
                            f"{hms((g + i) * PER_SHEET * step)})" for i, p in enumerate(group))
        res = seen(cfg, Path(lv["local"]), "scan", SCAN_PROMPT, [step, g, k, lr["rules"]], lambda: ask(
            common.speak(cfg, SCAN_PROMPT).format(sheets=listing, creator=common.creator(cfg), step=step), tools="Read",
            **pinned()))
        scan["done"][str(g)] = [x for x in res.get("lifting") or [] if isinstance(x, dict) and isinstance(x.get("frame"), int)]
        save(cfg, st)
    hits = sorted({(x["frame"] - 1) * step: x for v in scan["done"].values() for x in v}.items())
    stretches = []
    for t, x in hits:
        if t > dur:
            continue
        if stretches and t - stretches[-1]["last"] <= 3 * step + 0.01:
            stretches[-1]["last"] = t
            stretches[-1]["frames"] += 1
            stretches[-1]["exercise"].append(x.get("exercise") or "")
        else:
            stretches.append({"first": t, "last": t, "frames": 1, "exercise": [x.get("exercise") or ""]})
    lv["stretches"] = [{"from": round(max(0.0, s["first"] - 3 * step), 2), "to": round(min(dur, s["last"] + 4 * step), 2),
                        "exercise": max(set(s["exercise"]), key=s["exercise"].count) or "a lift"}
                       for s in stretches if s["frames"] >= 2]
    lv["status"] = "scanned"
    print(f"live {short_name(lv)}: footage scanned, {len(lv['stretches'])} lifting stretch(es)")


SET_PROMPT = """Read these images with the Read tool, in order:
{sheets}
They are contact sheets from {creator}'s gym livestream: 16 frames each in reading order (left to right, top to
bottom), numbered continuously across the sheets as listed; frame n is at {t0} + (n − 1) × {step:g} s of the live.
""" + WHO + """ They cover one stretch where he seems to be lifting ({exercise}). Check it like a strict editor:
- set_start: the first frame of the setup for the set (getting into position, unracking, gripping), or null if the
  setup isn't shown
- reps: one entry per rep he attempts, with the frame where it ends and whether it was completed (full range, not
  failed or helped)
- end: the frame where the set is clearly over (weight racked or put down), or null if it isn't shown
- in_frame: is he, and the lift, fully in frame from set_start to end? out_of_frame: frames where he or the lift isn't
- continuous: one continuous shot from set_start to end (no cut, no camera move that loses the lift, no phone flip)?
- others: is someone else the focus instead of him (he's spotting, coaching or filming someone)? null if not
- If the frames show more than one separate set, describe only the one with the most reps and say so in notes.
Reply with only JSON: {{"exercise": "...", "set_start": 3, "reps": [{{"end": 9, "completed": true}}], "end": 40,
"in_frame": true, "out_of_frame": [], "continuous": true, "others": null, "notes": "..."}}"""


def step_sets(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    """Pass 2: each lifting stretch frame by frame; what the frames show, turned into times of the live."""
    lr = rules(cfg)
    lv.setdefault("sets", {})
    d = work_dir(cfg, lv["sid"]) / "sets"
    d.mkdir(exist_ok=True)
    pinned = stage_pin(cfg, "live-sets")
    for k, s in enumerate(lv.get("stretches") or []):
        if str(k) in lv["sets"]:
            continue
        if time.time() > deadline:
            return
        a, b = s["from"], s["to"]
        fps = float(lr["set_fps"]) if b - a <= 120 else max(0.5, 240 / (b - a))  # at most ~15 sheets in one call
        step = 1 / fps
        sh = sheets(Path(lv["local"]), a, b, fps, d, f"set{k}")
        listing = "\n".join(f"- {p} (frames {i * PER_SHEET + 1}–{(i + 1) * PER_SHEET})" for i, p in enumerate(sh))
        res = seen(cfg, Path(lv["local"]), "set tags", SET_PROMPT, [a, b, fps, s["exercise"], lr["rules"]], lambda: ask(
            common.speak(cfg, SET_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a), step=step,
                                                 exercise=s["exercise"]), tools="Read", timeout=900, **pinned()))
        at = lambda n: round(a + (int(n) - 1) * step, 2) if isinstance(n, (int, float)) else None  # noqa: E731
        reps = [r for r in res.get("reps") or [] if isinstance(r, dict)]
        lv["sets"][str(k)] = {
            "n": k + 1, "exercise": res.get("exercise") or s["exercise"], "from": a, "to": b,
            "setup_at": at(res.get("set_start")), "end_at": at(res.get("end")),
            "rep_ends": [at(r.get("end")) for r in reps if r.get("completed") and r.get("end") is not None],
            "reps": sum(1 for r in reps if r.get("completed")), "attempted": len(reps),
            "in_frame": bool(res.get("in_frame")), "out_of_frame": [at(x) for x in res.get("out_of_frame") or []
                                                                    if isinstance(x, (int, float))],
            "continuous": bool(res.get("continuous")), "others": res.get("others"), "notes": res.get("notes") or ""}
        save(cfg, st)
    lv["status"] = "sets_checked"
    print(f"live {short_name(lv)}: {len(lv['sets'])} set(s) checked frame by frame")


def set_verdict(s: dict, min_reps: int) -> str | None:
    """Why a checked set can't be a post (None: it qualifies). The profile's rule: at least min_reps completed reps,
    the whole set from setup through the final rep in one continuous shot, the creator in frame throughout."""
    if s.get("others"):
        return f"someone else is the focus ({s['others']})"
    if s["reps"] < min_reps:
        return f"fewer than {min_reps} completed reps ({s['reps']})"
    if s.get("setup_at") is None:
        return "the setup isn't shown"
    if not s.get("in_frame") or s.get("out_of_frame"):
        where = ", ".join(hms(t) for t in s.get("out_of_frame") or [] if t is not None)
        return "he or the lift goes out of frame" + (f" (at {where})" if where else "")
    if not s.get("continuous"):
        return "not one continuous shot from setup to the final rep"
    if s.get("end_at") is None and not s.get("rep_ends"):
        return "the end of the set isn't shown"
    return None


def set_range(s: dict, dur: float) -> tuple[float, float]:
    """A lift's clip: a beat before the setup through the set's end (or a beat after the final rep)."""
    a = max(0.0, s["setup_at"] - 1.0)
    end = s.get("end_at") or (max(t for t in s["rep_ends"] if t is not None) + 2.0)
    return round(a, 2), round(min(dur, end + 1.5), 2)


# ---------- finding the moments ----------

def sentences(words: list, a: float = 0.0, b: float = 1e9) -> list[tuple[float, float, str]]:
    out, cur = [], []
    for w in words:
        if w["start"] < a or w["start"] > b:
            continue
        cur.append(w)
        if re.search(r"[.?!]$", w["w"]) or len(cur) >= 40:
            out.append((cur[0]["start"], cur[-1]["end"], " ".join(x["w"] for x in cur)))
            cur = []
    if cur:
        out.append((cur[0]["start"], cur[-1]["end"], " ".join(x["w"] for x in cur)))
    return out


def transcript_text(words: list, a: float = 0.0, b: float = 1e9) -> str:
    return "\n".join(f"[{hms(s)}] {t}" for s, _, t in sentences(words, a, b)) or "(no speech)"


def sets_text(lv: dict, min_reps: int) -> str:
    rows = []
    for s in sorted((lv.get("sets") or {}).values(), key=lambda s: s["n"]):
        v = set_verdict(s, min_reps)
        rows.append(f"set {s['n']}: {s['exercise']}, {hms(s['from'])}–{hms(s['to'])}, {s['reps']} completed reps of "
                    f"{s['attempted']} attempted; " + (f"does NOT qualify: {v}" if v else "qualifies (whole set, in frame, "
                                                         "one continuous shot)") + (f"; {s['notes']}" if s.get("notes") else ""))
    return "\n".join(rows) or "(no lifts found in the footage)"


FIND_PROMPT = """You find standalone short posts in {creator}'s gym livestream ({file}, {dur} long). The creator's rules:
{rules}

Material:
1. The transcript, one sentence per line, "[h:mm:ss.s] text" (start time in the live). There are no speaker labels:
   other voices (gym-goers, someone he talks with) are mixed in; viewer comments he reads out are in his voice.
{transcript}

2. Lifts found in the footage, checked frame by frame (production enforces the lift rules from these checks):
{sets}

Choose up to {max} distinct moments, fewer if fewer are worth posting. Each is ONE moment with ONE payoff that a
viewer who missed the live understands: the setup, then the point or action finishing.
- Speech moments: "start" just before the first word of the setup, "end" right after the last word of the complete
  closing thought, in seconds of the live (use the transcript's times). "trims": only an obvious restart or a long
  pause (over ~1.5 s) inside the range, as {{"from": s, "to": s, "why": "..."}} between words, never cutting a word;
  usually none.
- Lifts: give the set number from list 2 (only sets that qualify); production sets the exact range from the check.
- A strong idea whose visuals aren't there: kind "Voiceover idea", not a live cut.
Bank, with a specific reason, every other moment you considered and every lift in list 2 you don't use (e.g. "fewer
than 5 completed reps (4)", "setup missing", "point unfinished", "candidate 2 already covers this idea").
Reply with only JSON:
{{"candidates": [{{"kind": "Lift|Mindset|Q&A|Insight|Voiceover idea", "title": "a simple title that matches the clip",
"start": 1234.5, "end": 1290.2, "set": null, "opening": "the first line (or the first visual, for a lift)",
"closing": "the last line (or the last visual)", "payoff": "one sentence: what the viewer gets",
"shown": "how he's shown: lifting, leading, or clearly agreeing with whom", "others": "who else speaks, and how
their line and his response stay together; or null", "trims": []}}],
"banked": [{{"kind": "...", "title": "...", "start": 0.0, "end": 0.0, "set": null, "reason": "specific reason"}}]}}"""


TALK_RULE = """
A conversation is worth proposing for the exchange itself: it needs no finished lesson, only a moment that stands on
its own. Production never banks: list what you don't propose under "banked" with its reason, and the reviewer decides."""


SHOWN_PROMPT = """Read these images with the Read tool, in order:
{sheets}
Contact sheets from {creator}'s gym livestream, 16 frames each in reading order, one frame every {step:g} s from
{t0} to {t1}. """ + WHO + """ In this stretch he's meant to be {what}.
Answer like a strict editor:
- on_camera: is he clearly in frame for most of it?
- focus: "him" (he's the center), "exchange" (he's in a conversation and visibly part of it), or "other" (someone
  else is the subject; he's in the background, silently listening, or not shown)
- shown: one short line on how he's shown (e.g. "talking to camera at the squat rack")
Reply with only JSON: {{"on_camera": true, "focus": "him", "shown": "..."}}"""


def centred(cfg: dict, lv: dict, c: dict, a: float, b: float) -> str | None:
    """Why the creator isn't shown right on exactly a–b of this recording (not on camera or not the focus), or None.
    A look is reused only when it PASSED on exactly this range of exactly this recording: a failed look, another
    range (an end moved by the audio check) or a replaced recording is looked at again."""
    src = Path(lv["local"])
    s, mk = c.get("seen") or {}, media_key(src, cfg)
    if s.get("ok") is True and s.get("range") == [a, b] and s.get("media") == mk:
        common.tally("checks reused")
        return None
    v = look(cfg, lv, a, b, c.get("shown") or "talking", "k")
    why = common.speak(cfg, NOT_CENTRAL) if not v.get("on_camera") or v.get("focus") == "other" else None
    c["seen"] = {"range": [a, b], "media": mk, "ok": why is None}
    c["shown"] = v.get("shown") or c.get("shown")
    return why


def look(cfg: dict, lv: dict, a: float, b: float, what: str, tag: str) -> dict:
    """The footage of a spoken moment, seen: is the creator on camera and the focus (or visibly part of the exchange).
    Up to two contact sheets across the range."""
    step = max(2.0, (b - a) / 32)
    d = work_dir(cfg, lv["sid"]) / "look"
    d.mkdir(exist_ok=True)
    key = hashlib.sha1(f"{a:.2f}-{b:.2f}".encode()).hexdigest()[:8]
    sh = sheets(Path(lv["local"]), a, b, 1 / step, d, f"{tag}_{key}")[:2]
    listing = "\n".join(f"- {p}" for p in sh)
    return seen(cfg, Path(lv["local"]), "look", SHOWN_PROMPT, [a, b, what], lambda: ask(
        common.speak(cfg, SHOWN_PROMPT).format(sheets=listing, creator=common.creator(cfg), step=step,
                                               t0=hms(a), t1=hms(b), what=what), tools="Read", cfg=cfg,
        accept=look_passed), keep=look_passed)


def word_safe(words: list, a: float, b: float, breathe: float) -> tuple[float, float, list[str]]:
    """A speech range that never cuts a word: the start moved before any word it lands in (a short lead, never into
    the word before), the end after the last word plus a breath (up to 1.5 s, before the next word)."""
    notes = []
    inside = [w for w in words if w["start"] < b and w["end"] > a]
    if not inside:
        return a, b, ["no speech in this range"]
    first = inside[0]  # dead time before the first word goes; a start inside a word moves before it
    i = words.index(first)
    prev = words[i - 1]["end"] if i else 0.0
    new_a = max(first["start"] - 0.25, (prev + first["start"]) / 2, 0.0)
    if new_a - a > 1.0:
        notes.append(f"dead time before \"{first['w']}\" trimmed: starts at {hms(new_a)}")
    elif a - new_a > 0.3:
        notes.append(f"start moved to {hms(new_a)} so \"{first['w']}\" isn't cut")
    a = new_a
    last = [w for w in words if w["start"] < b][-1]
    j = words.index(last)
    k = j  # the closing thought is complete: an end inside a sentence runs on to its end (within 12 s)
    while not re.search(r"[.?!]$", words[k]["w"]) and k + 1 < len(words) and \
            words[k + 1]["start"] - words[k]["end"] < 1.2 and words[k + 1]["end"] - last["end"] < 12:
        k += 1
    if k > j and re.search(r"[.?!]$", words[k]["w"]):
        notes.append(f"end runs on to the end of the sentence (\"…{' '.join(w['w'] for w in words[j + 1:k + 1])}\")")
        last, j = words[k], k
    nxt = words[j + 1]["start"] if j + 1 < len(words) else None
    end = min(max(b, last["end"] + breathe), last["end"] + 1.5)  # the last words breathe; dead time after goes
    if nxt is not None and end > nxt - 0.08:  # never into the next word
        end = max(nxt - 0.08, (last["end"] + nxt) / 2)
    if end < b - 0.3:
        notes.append(f"end moved to {hms(end)}, right after \"{last['w']}\"")
    return round(a, 2), round(end, 2), notes


def safe_trims(words: list, a: float, b: float, trims: list) -> tuple[list[dict], list[str]]:
    """Trims inside the range that touch no word; the rest are left out, with why."""
    ok, no = [], []
    for t in trims or []:
        try:
            x, y = float(t["from"]), float(t["to"])
        except (KeyError, TypeError, ValueError):
            continue
        why = str(t.get("why") or "pause")
        if not (a < x < y < b):
            no.append(f"trim {hms(x)}–{hms(y)} ({why}): outside the clip")
        elif any(w["start"] < y - 0.02 and w["end"] > x + 0.02 for w in words):
            no.append(f"trim {hms(x)}–{hms(y)} ({why}): it would cut words, so it isn't proposed")
        elif y - x < 0.4:
            continue
        else:
            ok.append({"from": round(x, 2), "to": round(y, 2), "why": why})
    return sorted(ok, key=lambda t: t["from"]), no


def locker_problem(cfg, lv, c):
    if locker_room.enabled(cfg):
        for start, end in keep_ranges(c):
            ok, why = locker_room.check(cfg, Path(lv["local"]), start, end)
            if ok is not True:
                return why
    return None


def check_candidate(cfg: dict, lv: dict, c: dict, words: list) -> tuple[dict, str | None]:
    """Fixed checks on one proposed moment → (the moment as it will be shown, why it's banked or None)."""
    lr = rules(cfg)
    dur = float(lv["duration_s"])
    c = {k: c.get(k) for k in ("kind", "title", "start", "end", "set", "opening", "closing", "payoff", "shown", "others",
                               "trims")}
    c["kind"] = c["kind"] if c.get("kind") in KINDS else "Insight"
    c["title"] = str(c.get("title") or "Live moment").strip()[:90]
    c["notes"] = []
    if c["kind"] == "Lift":
        s = (lv.get("sets") or {}).get(str(int(c["set"]) - 1)) if isinstance(c.get("set"), (int, float)) else None
        if not s:
            return c, "no checked set matches this lift"
        c["reps"], c["exercise"] = s["reps"], s["exercise"]
        v = set_verdict(s, int(lr["min_reps"]))
        if v:
            return c, v
        c["start"], c["end"] = set_range(s, dur)
        c["trims"] = []  # one continuous shot
        c["shown"] = c.get("shown") or f"lifting: {s['exercise']}, {s['reps']} completed reps"
        if s["attempted"] > s["reps"]:
            c["notes"].append(f"{s['attempted'] - s['reps']} attempted rep(s) not completed (failed or helped)")
        return c, locker_problem(cfg, lv, c)
    try:
        a, b = float(c["start"]), float(c["end"])
    except (TypeError, ValueError):
        return c, "no exact start and end"
    if not 0 <= a < b <= dur + 0.5:
        return c, f"the range {hms(a)}–{hms(b)} isn't inside the live"
    if c["kind"] == "Voiceover idea":
        c["start"], c["end"], c["trims"] = round(a, 2), round(b, 2), []
        return c, locker_problem(cfg, lv, c)
    a, b, notes = word_safe(words, a, min(b, dur), float(lr["breathe_s"]))
    c["notes"] += notes
    if "no speech in this range" in notes:
        return c, "no speech in this range"
    c["start"], c["end"] = a, b
    c["trims"], no = safe_trims(words, a, b, c.get("trims") or [])
    c["notes"] += no
    return c, locker_problem(cfg, lv, c)


def lifts_by_code(lv: dict, min_reps: int) -> dict:
    """The find step's answer when nothing is said in the live: every checked set that qualifies, most reps first, as a
    lift (its range comes from the check), so no transcript goes to a model. The rest are accounted for by the caller."""
    ok = sorted((s for s in (lv.get("sets") or {}).values() if not set_verdict(s, min_reps)),
                key=lambda s: (-s["reps"], s["n"]))
    return {"candidates": [{"kind": "Lift", "title": f"{s['exercise']}: {s['reps']} reps".capitalize(), "set": s["n"],
                            "opening": "the setup", "closing": "the final rep", "payoff": f"{s['reps']} completed reps",
                            "shown": f"lifting: {s['exercise']}, {s['reps']} completed reps"} for s in ok], "banked": []}


def overlap(x: dict, y: dict) -> float:
    return max(0.0, min(x["end"], y["end"]) - max(x["start"], y["start"]))


def step_find(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    lr = rules(cfg)

    def started() -> None:
        lv["finding_started"] = now()
        save(cfg, st)
    man = manifest(cfg, lv["sid"]) or {}
    words = (man.get("transcript") or {}).get("words") or []
    one = common.one_pass(cfg)
    if one and not words:  # nothing said: the moments are the checked sets that qualify, chosen by code, no model call
        started()
        res = lifts_by_code(lv, int(lr["min_reps"]))
        common.tally("moments found by code", len(res["candidates"]))
    else:
        prompt = common.speak(cfg, FIND_PROMPT).format(
            creator=common.creator(cfg), file=short_name(lv), dur=hms(lv["duration_s"]), rules=lr["rules"] or "(none)",
            transcript=transcript_text(words)[:180000], sets=sets_text(lv, int(lr["min_reps"])),
            max=int(lr["max_candidates"])) + (TALK_RULE if one else "")
        pinned, asked = stage_pin(cfg, "live-find"), []

        def find() -> dict:
            chosen = pinned()  # a held choice leaves the live as it was
            started()
            asked.append(True)
            return ask(prompt, timeout=1200, cfg=cfg, **chosen)
        res = seen(cfg, Path(lv["local"]), "moments", "", [common.digest(prompt)], find)
        if not asked:  # the answer was remembered
            started()
    kept, banked = [], []
    for c in res.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        c, why = check_candidate(cfg, lv, c, words)
        if why:
            banked.append(dict(c, reason=why))
            continue
        twin = next((k for k in kept if overlap(k, c) > 0.25 * min(k["end"] - k["start"], c["end"] - c["start"])), None)
        if twin:
            banked.append(dict(c, reason=f"overlaps \"{twin['title']}\", which covers the same moment"))
            continue
        kept.append(c)
    for c in kept[int(lr["max_candidates"]):]:
        banked.append(dict(c, reason=f"more than {lr['max_candidates']} moments; the stronger ones are proposed"))
    kept = kept[:int(lr["max_candidates"])]
    final = []
    for c in kept:  # the footage of each spoken moment, seen (a lift was checked frame by frame already)
        if c["kind"] in ("Lift", "Voiceover idea"):
            final.append(c)
            continue
        v = look(cfg, lv, c["start"], c["end"], c.get("shown") or "talking", "c")
        c["shown"] = v.get("shown") or c.get("shown")
        if one:  # what this look found, on exactly this range of exactly this recording; a failure is never a pass
            c["seen"] = {"range": [c["start"], c["end"]], "media": media_key(Path(lv["local"]), cfg), "ok": look_passed(v)}
        if not v.get("on_camera") or v.get("focus") == "other":
            banked.append(dict(c, reason="he isn't the focus on camera here (someone else is the subject, or he's only "
                                         "listening or out of frame)"))
        else:
            final.append(c)
    used_sets = {int(c["set"]) for c in final if c["kind"] == "Lift" and isinstance(c.get("set"), (int, float))}
    named = {int(b["set"]) for b in res.get("banked") or [] if isinstance(b, dict) and isinstance(b.get("set"), (int, float))}
    for b in res.get("banked") or []:
        if isinstance(b, dict):
            banked.append({**{k: b.get(k) for k in ("kind", "title", "start", "end", "set")},
                           "reason": str(b.get("reason") or "not chosen")[:300], "notes": []})
    for s in (lv.get("sets") or {}).values():  # every checked set is accounted for on the batch
        if s["n"] not in used_sets | named | {int(b["set"]) for b in banked if isinstance(b.get("set"), (int, float))}:
            banked.append({"kind": "Lift", "title": f"{s['exercise']} set", "start": s["from"], "end": s["to"],
                           "set": s["n"], "reps": s["reps"], "notes": [],
                           "reason": set_verdict(s, int(lr["min_reps"])) or "not chosen: the proposed moments are stronger"})
    for b in banked:
        if b.get("kind") == "Lift" and isinstance(b.get("set"), (int, float)) and b.get("reps") is None:
            s = (lv.get("sets") or {}).get(str(int(b["set"]) - 1))
            if s:
                b["reps"] = s["reps"]
    for i, c in enumerate(final, 1):
        c.update(id=f"L{i}", version=1)
    for i, b in enumerate(banked, 1):
        b.update(id=f"B{i}", version=1, kind=b.get("kind") if b.get("kind") in KINDS else "Insight",
                 title=str(b.get("title") or "Moment")[:90])
    lv.update(candidates=final, banked=banked, status="found")
    if one:  # everything a plan depends on is settled now, on the exact range, before the reviewer is asked
        for c in final:
            if c["kind"] == "Voiceover idea":
                continue
            t0 = time.time()
            try:
                with common.purpose("evidence"):
                    why = resolve(cfg, lv, c)
                common.tally("moments resolved")
                outcome = why or "resolved"
            except Exception as e:  # noqa: BLE001  (one moment's check failing holds up no other; checked again on Keep)
                why, outcome = None, f"unresolved: {str(e)[-200:]}"  # reported apart: never counted as checked
                common.tally("moments unresolved")
                print(f"live {short_name(lv)} {c['id']}: not checked yet ({str(e)[-200:]})")
            common.clip_stage(f"{lv['sid']}#{c['id']}", "evidence", outcome, t0)
            save(cfg, st)
    print(f"live {short_name(lv)}: {len(final)} candidate(s), {len(banked)} " + ("not proposed" if one else "banked"))


# ---------- Notion: the batch and the reviewer's decisions ----------

DB_PROPS = {
    "Candidate": {"title": {}},
    "Live": {"select": {}},
    "Source": {"url": {}},
    "Start": {"rich_text": {}},
    "End": {"rich_text": {}},
    "Kind": {"select": {"options": [{"name": k} for k in KINDS]}},
    "Reps": {"number": {}},
    "Production's call": {"select": {"options": [{"name": "Proposed"}, {"name": "Banked by production"}]}},
    "Decision": {"select": {"options": [{"name": "Keep", "color": "green"}, {"name": "Rework", "color": "yellow"},
                                        {"name": "Bank", "color": "gray"}]}},
    "Why": {"rich_text": {}},
    "Version": {"number": {}},
    "Status": {"select": {"options": [{"name": n} for n in ("Waiting on {reviewer}", "Banked by production", "Reworking",
                                                            "Card made", "Idea card made", "Banked")]}},
    "Card": {"url": {}},
    "Live ID": {"rich_text": {}},
    "Candidate ID": {"rich_text": {}},
}
WAITING = "Waiting on {reviewer}"


def waiting(cfg: dict) -> str:
    return WAITING.format(reviewer=common.reviewer(cfg))


def setup_db(cfg: dict, parent: str) -> str:
    """Create the Live candidates database under `parent` (a Notion page the integration can edit)."""
    import notion_api
    props = json.loads(json.dumps(DB_PROPS).replace(WAITING, waiting(cfg)))
    r = notion_api.write(cfg, "databases", {
        "parent": {"type": "page_id", "page_id": notion_api.page_id(parent)},
        "title": [{"type": "text", "text": {"content": "Live candidates"}}],
        "description": [{"type": "text", "text": {"content": (
            f"Moments production found in {common.creator(cfg)}'s livestreams, one row each. {common.reviewer(cfg)}: set "
            "Decision to Keep, Rework or Bank and say why in Why. Keep makes an exact plan on the content calendar; "
            "nothing renders before that plan is approved.")}}],
        "properties": props}, "POST")
    return r["url"]


def row_body(cfg: dict, lv: dict, c: dict) -> list[str]:
    link = drive_link(lv)
    lift = c.get("kind") == "Lift"
    L = [f"Source: {short_name(lv)} {hms(c.get('start'))}–{hms(c.get('end'))}" + (f" · {link}" if link else ""),
         ("First visual: " if lift else "Opening line: ") + str(c.get("opening") or "—"),
         ("Last visual: " if lift else "Closing line: ") + str(c.get("closing") or "—"),
         "Payoff for the viewer: " + str(c.get("payoff") or "—"),
         f"How {common.creator(cfg)} is shown: " + str(c.get("shown") or "—")]
    if lift:
        L.append(f"Lift: {c.get('exercise') or ''}, {c.get('reps')} completed reps, the whole set from setup through the "
                 "final rep in one continuous shot.")
    if c.get("others"):
        L.append("Others in it: " + str(c["others"]))
    tr = c.get("trims") or []
    L.append("Proposed trims: " + ("; ".join(f"{hms(t['from'])}–{hms(t['to'])} ({t['why']})" for t in tr) if tr else
                                   "none: dead time trimmed at the start and end only"))
    if c.get("kind") == "Voiceover idea":
        L.append(f"Possible voiceover: the idea is strong but the live footage doesn't support it. Keep makes an Idea "
                 f"card on the content calendar for {common.creator(cfg)} to record.")
    for n in c.get("notes") or []:
        L.append("Note: " + n)
    if common.one_pass(cfg):
        rev, ev = common.reviewer(cfg), c.get("evidence") or {}
        if c.get("attempted_extra"):
            L.append(f"In the clip but not counted: {c['attempted_extra']} borderline attempt(s).")
        if ev.get("why"):
            L.append(f"Production can't make it as it is: {ev['why']}. Keep won't post a plan until that changes.")
        if c.get("reason"):
            L.append(f"Not proposed by production: {c['reason']}.")
        L.append(f"{rev}: set Decision to Keep, Rework or Bank, and say why in Why. Only {rev} banks: with Decision Bank, "
                 f"write \"Bank v{int(c.get('version') or 1)}\" on this row (a comment or a line) from your own Notion "
                 "account. To use an approved format write \"format: <name> v<N>\" in Why. Keep posts one exact plan (v1 "
                 "Pending) or one list of what's in the way.")
    elif c.get("reason"):
        L.append("Banked by production: " + c["reason"] + f". {common.reviewer(cfg)} can still set Keep or Rework with a "
                 "Why; production re-proposes it if the rules allow.")
    else:
        L.append(f"{common.reviewer(cfg)}: set Decision to Keep, Rework or Bank, and say why in Why. Keep makes an exact "
                 "plan (v1 Pending) on the content calendar; nothing renders before it's approved.")
    return L


def row_props(cfg: dict, lv: dict, c: dict, banked: bool) -> dict:
    from notion_api import rt
    p = {"Candidate": {"title": rt(f"{c['id']}. {c['title']}")}, "Live": {"select": {"name": live_label(lv)}},
         "Start": {"rich_text": rt(hms(c.get("start")))}, "End": {"rich_text": rt(hms(c.get("end")))},
         "Kind": {"select": {"name": c["kind"]}}, "Version": {"number": c.get("version") or 1},
         "Production's call": {"select": {"name": "Banked by production" if banked else "Proposed"}},
         "Status": {"select": {"name": "Banked by production" if banked else waiting(cfg)}},
         "Live ID": {"rich_text": rt(lv["sid"])}, "Candidate ID": {"rich_text": rt(c["id"])}}
    if common.one_pass(cfg):  # banking is the reviewer's: every row waits for a decision, proposed or not
        p["Status"] = {"select": {"name": waiting(cfg)}}
        if banked:
            p.pop("Production's call")
    if drive_link(lv):
        p["Source"] = {"url": drive_link(lv)}
    if c.get("reps") is not None:
        p["Reps"] = {"number": c["reps"]}
    return p


def step_batch(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    import notion_api
    from logbook import emit
    db = rules(cfg)["candidates_db"]
    if not db:
        raise RuntimeError("no Live candidates database (pipeline.json live.candidates_db)")
    rows = lv.setdefault("rows", {})
    for banked, group in ((False, lv.get("candidates") or []), (True, lv.get("banked") or [])):
        for c in group:
            if c["id"] in rows:
                continue  # already on the batch (a stopped run carries on without duplicates)
            if common.one_pass(cfg):  # found again by its live and candidate ids if a try broke off
                same = lambda k, v: {"property": k, "rich_text": {"equals": v}}  # noqa: E731
                r = notion_api.put_page(cfg, f"row:{lv['sid']}:{c['id']}", db, row_props(cfg, lv, c, banked),
                                        [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": notion_api.rt(x)}}
                                         for x in row_body(cfg, lv, c)],
                                        {"and": [same("Live ID", lv["sid"]), same("Candidate ID", c["id"])]})
            else:
                r = notion_api.create_page(cfg, db, row_props(cfg, lv, c, banked), row_body(cfg, lv, c))
            rows[c["id"]] = r["id"]
            save(cfg, st)
    n, b = len(lv.get("candidates") or []), len(lv.get("banked") or [])
    view = rules(cfg).get("view")
    emit(cfg, lv["sid"], "Question", f"Live highlights to review: {short_name(lv)}",
         f"{n} candidate(s) and {b} moment(s) " + ("not proposed" if common.one_pass(cfg) else "banked by production")
         + ", each with its reason, in Live candidates under "
         f"\"{live_label(lv)}\"" + (f" ({view})" if view else "") + ". Set Decision to Keep, Rework or Bank on each "
         "candidate and say why. Keep makes an exact plan on the content calendar; nothing renders before that plan "
         "is approved, and nothing is scheduled or published from the live.", status="Open", for_="reviewer")
    lv.update(status="batched", batched=now())
    print(f"live {short_name(lv)}: batch posted for {common.reviewer(cfg)} ({n} candidate(s), {b} banked)")


def find_row(lv: dict, page: str) -> dict | None:
    pid = page.replace("-", "")
    cid = next((k for k, v in (lv.get("rows") or {}).items() if v.replace("-", "") == pid), None)
    return next((c for c in (lv.get("candidates") or []) + (lv.get("banked") or []) if c["id"] == cid), None)


def decisions(cfg: dict, st: dict) -> int:
    """The reviewer's Decision on every open row: Keep, Rework or Bank, each acted on once per row version."""
    import notion_api
    db = rules(cfg)["candidates_db"]
    if not db or not any(lv.get("status") == "batched" for lv in st["lives"].values()):
        return 0
    if common.one_pass(cfg):
        return decide(cfg, st)
    pages = notion_api.query(cfg, db, {"filter": {"and": [
        {"property": "Decision", "select": {"is_not_empty": True}},
        {"or": [{"property": "Status", "select": {"equals": waiting(cfg)}},
                {"property": "Status", "select": {"equals": "Banked by production"}}]}]}})
    done = 0
    for pg in pages:
        lv = st["lives"].get(notion_api.prop(pg, "Live ID") or "")
        c = find_row(lv, pg["id"]) if lv else None
        if not c:
            continue
        dec, why = notion_api.prop(pg, "Decision"), (notion_api.prop(pg, "Why") or "").strip()
        key = f"{c.get('version') or 1}:{dec}"
        h = c.setdefault("handled", {})
        try:
            if dec == "Bank":
                h[key] = {"at": now(), "result": "banked"}
                notion_api.write(cfg, f"pages/{pg['id']}", {"properties": {"Status": {"select": {"name": "Banked"}}}})
            elif dec == "Keep" and not c.get("reason"):
                res = h.get(key) or {}
                try:
                    url = res.get("card") or keep(cfg, st, lv, c, why)
                except Banked as b:
                    bank_on_keep(cfg, lv, c, pg, why, str(b))
                    h[key] = {"at": now(), "result": "banked by production", "reason": str(b)}
                    done += 1
                    save(cfg, st)
                    continue
                h[key] = {"at": now(), "result": "card", "card": url}
                save(cfg, st)
                props = {"Status": {"select": {"name": "Idea card made" if c["kind"] == "Voiceover idea" else "Card made"}},
                         "Card": {"url": url}}
                if c.get("verified"):  # a lift's range as checked on its exact clip (the end may have moved)
                    props.update(Start={"rich_text": notion_api.rt(hms(c["start"]))},
                                 End={"rich_text": notion_api.rt(hms(c["end"]))},
                                 Reps={"number": c["verified"]["reps"]})
                notion_api.write(cfg, f"pages/{pg['id']}", {"properties": props})
            elif dec in ("Rework", "Keep"):  # Keep on a banked moment: re-proposed only if the rules allow it
                rework(cfg, st, lv, c, pg, why, dec)
                h[key] = {"at": now(), "result": f"v{c['version']}"}
            done += 1
        except Exception as e:  # noqa: BLE001
            from logbook import trouble
            print(f"live {short_name(lv)} {c['id']}: {dec} not done yet ({str(e)[-300:]}); will retry")
            trouble(cfg, f"{lv['sid']}#{c['id']}", f"acting on {dec} for live moment \"{c['title']}\"", str(e)[-400:],
                    for_="creator", contact_class="technical")
        save(cfg, st)
    return done


def bank_on_keep(cfg: dict, lv: dict, c: dict, pg: dict, why: str, reason: str) -> None:
    """Kept, but the clip can't pass the fixed checks: banked by production, the reason on the row, no card."""
    import notion_api
    c["reason"] = reason
    c.setdefault("notes", []).append(f"kept, then banked on its exact clip: {reason}")
    print(f"live {short_name(lv)} {c['id']}: kept, but banked: {reason}")
    notion_api.append_text(cfg, pg["id"], f"Version {c.get('version') or 1} banked by production after Keep", [
        f"{common.reviewer(cfg)} kept it" + (f": {why}" if why else "") + ".",
        f"Checked frame by frame on the exact clip ({hms(c['start'])}–{hms(c['end'])}): {reason}.",
        "No card was made. Rework with a why to try a different range, or leave it banked."])
    notion_api.write(cfg, f"pages/{pg['id']}", {"properties": {
        "Status": {"select": {"name": "Banked by production"}}, "Decision": {"select": None},
        "Production's call": {"select": {"name": "Banked by production"}}}})


REWORK_PROMPT = """{reviewer} reviewed a moment production proposed from {creator}'s gym livestream and asked for a rework.
The creator's rules:
{rules}
The moment as proposed (version {version}; times in seconds of the live):
{cand}
{reviewer}'s decision: {decision}. Why: {why}
The transcript around it, "[h:mm:ss.s] text":
{transcript}
Lifts checked frame by frame:
{sets}
Re-propose this ONE moment as {reviewer} asks, within the rules (same JSON fields; for a lift, a set number from the
list). If it can't be done within the rules, say why instead.
Reply with only JSON: {{"candidate": {{"kind": "...", "title": "...", "start": 0.0, "end": 0.0, "set": null,
"opening": "...", "closing": "...", "payoff": "...", "shown": "...", "others": null, "trims": []}}, "changes": "what
changed and why, in one line"}} or {{"cannot": "why"}}"""


def rework(cfg: dict, st: dict, lv: dict, c: dict, pg: dict, why: str, dec: str) -> None:
    import notion_api
    lr = rules(cfg)
    man = manifest(cfg, lv["sid"]) or {}
    words = (man.get("transcript") or {}).get("words") or []
    a, b = float(c.get("start") or 0), float(c.get("end") or 0)
    cand = {k: c.get(k) for k in ("kind", "title", "start", "end", "set", "opening", "closing", "payoff", "shown",
                                  "others", "trims", "reason")}
    one = common.one_pass(cfg)
    prompt = common.speak(cfg, REWORK_PROMPT).format(
        reviewer=common.reviewer(cfg), creator=common.creator(cfg), rules=lr["rules"] or "(none)",
        version=c.get("version") or 1, cand=json.dumps(cand, ensure_ascii=False), decision=dec, why=why or "(none given)",
        transcript=transcript_text(words, max(0.0, a - 120), b + 120), sets=sets_text(lv, int(lr["min_reps"])))
    res = seen(cfg, Path(lv["local"]), "rework", "", [common.digest(prompt)], lambda: ask(prompt, cfg=cfg))

    def note(heading: str, lines: list[str]) -> None:
        if one:
            notion_api.put_blocks(cfg, f"rework:{lv['sid']}:{c['id']}:{common.digest([c.get('version'), dec, why], 12)}",
                                  pg["id"], notion_api.text_blocks(heading, lines))
        else:
            notion_api.append_text(cfg, pg["id"], heading, lines)
    new, problem = None, res.get("cannot")
    if not problem and isinstance(res.get("candidate"), dict):
        new, problem = check_candidate(cfg, lv, res["candidate"], words)
        if not problem and new["kind"] not in ("Lift", "Voiceover idea"):
            if one:
                problem = centred(cfg, lv, new, new["start"], new["end"])
            else:
                v = look(cfg, lv, new["start"], new["end"], new.get("shown") or "talking", "r")
                new["shown"] = v.get("shown") or new.get("shown")
                if not v.get("on_camera") or v.get("focus") == "other":
                    problem = "he isn't the focus on camera there"
    ver = int(c.get("version") or 1)
    if problem or not new:
        note(f"Rework of version {ver} not made", [
            f"{common.reviewer(cfg)} asked: {dec}: {why or '(no reason given)'}",
            f"Not possible within the rules: {problem or 'no new version came back'}.",
            f"Version {ver} above still stands: set Keep (if it was proposed), Bank, or Rework with a different why."])
        notion_api.write(cfg, f"pages/{pg['id']}", {"properties": {"Decision": {"select": None}}})
        c.setdefault("notes", []).append(f"rework asked ({why}) not possible: {problem}")
        return
    new.update(id=c["id"], version=ver + 1, history=(c.get("history") or []) + [
        {k: c.get(k) for k in ("version", "start", "end", "title", "trims", "reason")} | {"asked": f"{dec}: {why}"}])
    new["changes"] = str(res.get("changes") or "")[:300]
    if one and new["kind"] != "Voiceover idea":
        resolve(cfg, lv, new)  # the new version's row says at once whether it can be made
    changes = [f"Changes: {new['changes']}"] if new.get("changes") else []
    if one:  # on the row first: a try that breaks off is made again from the same answer
        note(f"Version {new['version']} (rework: {why or dec})", changes + row_body(cfg, lv, new))
    for k in list(c):
        if k not in ("handled", "acted"):
            c.pop(k)
    c.update(new)
    if c.get("reason") is not None:
        c.pop("reason", None)
    if not one:
        note(f"Version {c['version']} (rework: {why or dec})", changes + row_body(cfg, lv, c))
    props = row_props(cfg, lv, c, banked=False)
    props.pop("Candidate ID", None), props.pop("Live ID", None)
    props["Decision"] = {"select": None}
    notion_api.write(cfg, f"pages/{pg['id']}", {"properties": props})


# ---------- Keep: the clip, then the normal card and approval flow ----------

VERIFY_PROMPT = """Read these images with the Read tool, in order:
{sheets}
They are contact sheets of the exact clip production would post from {creator}'s gym livestream: 16 frames each in
reading order (left to right, top to bottom), numbered continuously across the sheets as listed; frame n is at
{t0} + (n − 1) × {step:g} s of the live, and the frames end at {t1}. """ + WHO + """ The clip should be one set of
{exercise}. Judge only what these frames show, like a strict editor:
- setup: the frame where he gets into position for the set (gripping, unracking, sitting down to it), or null if the
  frames start after the set has begun
- reps: one entry per rep he attempts. A rep is one full cycle (lowering and pressing back up, or lifting and lowering
  back), counted once, at the frame where the weight is back at the start position; whether it was completed (full
  range, not failed or helped by someone). Count carefully: frames are a quarter second apart, so one rep spans
  several frames.
- in_frame: are he and the lift fully in frame from the setup through the final rep? out_of_frame: frames where not
- cut: the first frame of a different shot (a cut, a phone flip, a jump to other footage), or null if every frame is
  one continuous shot. A camera drifting or turning while still showing him is not a cut.
- others: is someone else the focus instead of him (he's spotting, coaching or filming them)? null if not
- box: the part of the picture that holds him and the weight through the whole set, as fractions of a frame's width
  and height [left, top, right, bottom], with a little room around them
Reply with only JSON: {{"setup": 2, "reps": [{{"end": 9, "completed": true}}], "in_frame": true, "out_of_frame": [],
"cut": null, "others": null, "box": [0.0, 0.3, 1.0, 0.75], "notes": "..."}}"""

REPS_PROMPT = """Read these images with the Read tool, in order:
{sheets}
They are close-up contact sheets of {creator} doing one set of {exercise} in his gym livestream: 16 frames each in
reading order, numbered continuously across the sheets as listed, a quarter second apart. Count his reps, carefully:
a rep is one full cycle (lowering and pressing back up, or lifting and lowering back), counted once, when the weight
returns to the start position. Follow the weight frame by frame; one rep spans several frames. A rep is completed if
it goes through the full range without failing or being helped.
Reply with only JSON: {{"reps": [{{"end": 9, "completed": true}}], "notes": "..."}}"""


def count_reps(cfg: dict, lv: dict, c: dict, a: float, b: float, box: list | None) -> int | None:
    """A third, close-up count of a lift's completed reps (from the setup to just after the last rep), when the set
    check and the clip check disagree about the minimum."""
    d = work_dir(cfg, lv["sid"]) / "verify"
    x0, y0, x1, y1 = (box if isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box)
                      else [0, 0, 1, 1])
    x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
    if x1 - x0 < 0.2 or y1 - y0 < 0.2:
        x0, y0, x1, y1 = 0.0, 0.0, 1.0, 1.0
    fps = min(4.0, 240 / max(1.0, b - a))
    key = hashlib.sha1(f"reps-{a:.2f}-{b:.2f}-{x0:.2f}{y0:.2f}{x1:.2f}{y1:.2f}".encode()).hexdigest()[:8]
    out = d / f"{c['id']}_{key}"
    out.mkdir(parents=True, exist_ok=True)
    done_flag = out / ".done"
    if not done_flag.exists():
        r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i",
                            str(lv["local"]), "-vf", f"fps={fps},crop=iw*{x1 - x0:.3f}:ih*{y1 - y0:.3f}:iw*{x0:.3f}:"
                            f"ih*{y0:.3f},scale=360:-2,tile=4x4:padding=2:color=white", "-q:v", "4",
                            str(out / "r_%04d.jpg")], capture_output=True, text=True)
        if r.returncode:
            return None
        done_flag.touch()
    sh = sorted(out.glob("r_*.jpg"))
    listing = "\n".join(f"- {p} (frames {i * PER_SHEET + 1}–{(i + 1) * PER_SHEET})" for i, p in enumerate(sh))
    res = seen(cfg, Path(lv["local"]), "rep count", REPS_PROMPT, [a, b, [x0, y0, x1, y1], c.get("exercise")], lambda: ask(
        common.speak(cfg, REPS_PROMPT).format(sheets=listing, creator=common.creator(cfg),
                                              exercise=c.get("exercise") or "a lift"), tools="Read", timeout=900))
    reps = res.get("reps")
    return sum(1 for r in reps if isinstance(r, dict) and r.get("completed")) if isinstance(reps, list) else None


END_PROMPT = """Read these images with the Read tool, in order:
{sheets}
They are contact sheets of the end of a clip from {creator}'s gym livestream: 16 frames each in reading order (left to
right, top to bottom), numbered continuously across the sheets as listed; frame n is at {t0} + (n − 1) × {step:g} s
of the live. """ + WHO + """ He is finishing a set of {exercise}. Look closely at where the weight is in each frame.
- settled: the first frame where the set is over: the weight is racked (on the hooks, safeties or the machine's rest),
  set down (on the floor, bench or his lap), or let go, and he is no longer moving it. Holding it at lockout or at the
  top of a rep, or pausing between reps, is NOT settled. null if no frame is.
- weight_first / weight_last: where the weight is in the first and the last frame: "in_hands", "racked", "down",
  "released" or "unclear"
- cut: the first frame of a different shot (a cut or a jump to other footage, not a camera drift), or null
Reply with only JSON: {{"settled": 9, "weight_first": "in_hands", "weight_last": "racked", "cut": null, "notes": "..."}}"""


def ending(cfg: dict, lv: dict, c: dict, a: float, b: float) -> dict:
    """A close look at the end of a lift's clip (bigger frames, 4 a second): where it comes to rest, and any cut."""
    d = work_dir(cfg, lv["sid"]) / "verify"
    d.mkdir(exist_ok=True)
    step = 0.25
    key = hashlib.sha1(f"end-{a:.2f}-{b:.2f}".encode()).hexdigest()[:8]
    sh = sheets(Path(lv["local"]), a, b, 1 / step, d, f"{c['id']}_{key}", width=360)
    listing = "\n".join(f"- {p} (frames {i * PER_SHEET + 1}–{(i + 1) * PER_SHEET})" for i, p in enumerate(sh))
    res = seen(cfg, Path(lv["local"]), "lift ending", END_PROMPT, [a, b, step, c.get("exercise")], lambda: ask(
        common.speak(cfg, END_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a), step=step,
                                             exercise=c.get("exercise") or "a lift"), tools="Read", timeout=600))
    at = lambda n: round(a + (int(n) - 1) * step, 2) if isinstance(n, (int, float)) else None  # noqa: E731
    return {"from": round(a, 2), "to": round(b, 2), "settled_at": at(res.get("settled")), "cut_at": at(res.get("cut")),
            "weight_first": res.get("weight_first"), "weight_last": res.get("weight_last"),
            "notes": str(res.get("notes") or "")[:300]}


def verify_lift(cfg: dict, lv: dict, c: dict) -> tuple[dict, str | None]:
    """The exact clip of a kept lift, checked before its plan is posted → (the verified range and counts, why it has
    to be banked or None).
    The ending: the clip must reach the set's end as the set check recorded it, and a close look at its last seconds
    (and up to 4 s after the approved end) must find the weight racked or set down; the clip ends 1 s after that,
    never earlier than the approved end, never past a cut. Then the whole final clip, frame by frame: one continuous
    shot, the setup shown, the creator and the lift in frame through the final rep, nobody else the focus, and at
    least min_reps completed reps (in this clip and in the set check; the card shows the lower count)."""
    lr = rules(cfg)
    dur, need = float(lv.get("duration_s") or 0), int(lr["min_reps"])
    a, b0 = float(c["start"]), float(c["end"])
    run_on = 4.0
    s = (lv.get("sets") or {}).get(str(int(c["set"]) - 1)) if isinstance(c.get("set"), (int, float)) else None
    set_end = (s or {}).get("end_at")
    v = c["verified"] = {"approved": [round(a, 2), round(b0, 2)], "set_check_end": set_end, "checked": now()}
    if set_end is not None and set_end > b0 + run_on:
        return c, (f"the approved clip ends at {hms(b0)}, but the set check has the set ending at {hms(set_end)}, "
                   f"{set_end - b0:.1f} s later")
    lo, hi = max(a, b0 - 3.0), round(min(dur, b0 + run_on), 2)
    e = v["ending"] = ending(cfg, lv, c, lo, hi)
    settled, cut = e["settled_at"], e["cut_at"]
    if settled is not None and cut is not None and cut <= settled:
        settled = None
    if settled is None:
        if cut is not None:
            return c, f"the shot changes at {hms(cut)}, before the set comes to rest: no settled ending"
        held = {"in_hands": "still in his hands", "racked": "racked", "down": "set down", "released": "let go"}.get(
            e.get("weight_last") or "", "not clearly at rest")
        why = (f"the live ends {max(0.0, dur - b0):.1f} s after it" if dur - b0 < run_on else
               f"the weight is {held} {run_on:g} s later")
        return c, f"the set hasn't come to rest by the end of the clip ({hms(b0)}) and {why}: no settled ending"
    end = max(b0, settled + 1.0, set_end or 0)
    if cut is not None:
        end = min(end, cut - 0.05)
    end = round(min(end, hi), 2)
    if end < settled + 0.4:
        return c, f"the shot changes at {hms(cut)}, right as the set comes to rest: no settled ending"
    fps = min(4.0, 240 / max(1.0, end - a))  # about 4 frames a second, at most ~15 sheets
    step = 1 / fps
    d = work_dir(cfg, lv["sid"]) / "verify"
    key = hashlib.sha1(f"{a:.2f}-{end:.2f}-{fps:.3f}".encode()).hexdigest()[:8]
    sh = sheets(Path(lv["local"]), a, end, fps, d, f"{c['id']}_{key}")
    listing = "\n".join(f"- {p} (frames {i * PER_SHEET + 1}–{(i + 1) * PER_SHEET})" for i, p in enumerate(sh))
    res = seen(cfg, Path(lv["local"]), "lift check", VERIFY_PROMPT, [a, end, fps, c.get("exercise")], lambda: ask(
        common.speak(cfg, VERIFY_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a),
                                                t1=hms(end), step=step, exercise=c.get("exercise") or "a lift"),
        tools="Read", timeout=900))
    at = lambda n: round(a + (int(n) - 1) * step, 2) if isinstance(n, (int, float)) else None  # noqa: E731
    reps = [(at(r.get("end")), bool(r.get("completed"))) for r in res.get("reps") or [] if isinstance(r, dict)]
    done = [t for t, ok in reps if ok and t is not None]
    last = max(done, default=None)
    setup, cut2 = at(res.get("setup")), at(res.get("cut"))
    oof = [t for t in (at(n) for n in res.get("out_of_frame") or [] if isinstance(n, (int, float)))
           if t is not None and (last is None or t <= last + 0.5)]
    scan_reps = c.get("reps") if isinstance(c.get("reps"), int) else None  # the set check the row showed
    v.update(range=[round(a, 2), end], fps=round(fps, 2), attempted=len(reps), clip_reps=len(done),
             reps_set_check=scan_reps, setup_at=setup, last_rep_at=last, settled_at=settled, cut_at=cut2,
             out_of_frame=oof, others=res.get("others") or None, notes=str(res.get("notes") or "")[:400])
    if v["others"]:
        return c, f"someone else is the focus in the clip ({v['others']})"
    if cut2 is not None:
        return c, f"the shot changes at {hms(cut2)}: not one continuous shot from the setup to the end of the set"
    if setup is None:
        return c, f"the setup isn't in the clip ({hms(a)}–{hms(end)}): it starts after the set has begun"
    if oof or res.get("in_frame") is False:
        return c, "he or the lift goes out of frame between the setup and the final rep" + \
            (f" (from {hms(min(oof))})" if oof else "")
    # Rep counts from frames can miss or double a fast rep: two counts (the set check, this clip), and a third
    # close-up count when they disagree about the minimum; two of three decide. The card shows the lowest passing count.
    counts = [x for x in (scan_reps, len(done)) if x is not None]
    if len({x >= need for x in counts}) > 1:
        third = count_reps(cfg, lv, c, setup, min(end, (last or end) + 1.5), res.get("box"))
        v["reps_close_up"] = third
        if third is not None:
            counts.append(third)
    v["counts"] = counts
    passing = [x for x in counts if x >= need]
    if len(passing) * 2 <= len(counts):
        said = ", ".join(str(x) for x in counts)
        return c, f"not enough completed reps: counted {said} ({hms(a)}–{hms(end)}); at least {need} are needed"
    v["reps"] = min(passing)
    c["start"], c["end"] = round(a, 2), end
    return c, None


class Banked(Exception):
    """A kept moment the fixed checks can't post: banked by production with this reason."""

def keep_ranges(c: dict) -> list[tuple[float, float]]:
    a, b = float(c["start"]), float(c["end"])
    out, t = [], a
    for tr in c.get("trims") or []:
        out.append((t, tr["from"]))
        t = tr["to"]
    out.append((t, b))
    return [(x, y) for x, y in out if y - x > 0.05]


def cut_clip(src: Path, rngs: list[tuple[float, float]], out: Path) -> None:
    """The kept ranges of the live, joined, re-encoded at high quality; the audio as recorded (tiny fades only where
    a trim joins two ranges, so a join doesn't click)."""
    t0 = max(0.0, rngs[0][0] - 2.0)
    parts, F = [], 0.02
    for k, (a, b) in enumerate(rngs):
        x, y = a - t0, b - t0
        af = f"[0:a:0]atrim={x:.3f}:{y:.3f},asetpts=PTS-STARTPTS"
        if len(rngs) > 1:
            af += (f",afade=t=in:d={F}" if k else "") + (f",afade=t=out:st={max(0.0, y - x - F):.3f}:d={F}"
                                                         if k < len(rngs) - 1 else "")
        parts.append(f"[0:v:0]trim={x:.3f}:{y:.3f},setpts=PTS-STARTPTS[v{k}];{af}[a{k}]")
    fc = ";".join(parts) + ";" + "".join(f"[v{k}][a{k}]" for k in range(len(rngs))) + \
        f"concat=n={len(rngs)}:v=1:a=1[v][a]"
    r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{rngs[-1][1] - t0 + 1:.3f}",
                        "-i", str(src), "-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-c:v", "libx264",
                        "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k",
                        str(out)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("cutting the clip from the live failed: " + (r.stderr or "").strip()[-300:])


# ---------- clip ends, checked against the live's own audio ----------

def window_words(cfg: dict, src: Path, a: float, b: float) -> list[dict]:
    """The words heard in the live from a to b, transcribed fresh (whisper.cpp on this stretch only), in live time.
    The full live's transcript drifts over an hour (2 s early at 40 min in the Dec 18 live), so a clip end taken from
    it can stop mid-sentence; a short stretch transcribed on its own doesn't drift."""
    import os
    from ingest import WHISPER, WHISPER_DIR, transcribe
    model = WHISPER_DIR / "models" / "ggml-small.en.bin"
    if not (WHISPER.exists() and model.exists()):
        raise RuntimeError("whisper.cpp isn't built: the clip's ends can't be checked against the live's audio")
    tmp = lives_dir(cfg) / "bounds"
    tmp.mkdir(exist_ok=True)
    base = tmp / f"{src.stem}_{a:.2f}-{b:.2f}"
    wav = base.with_suffix(".wav")
    r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src), "-vn",
                        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("reading the live's audio failed: " + (r.stderr or "").strip()[-200:])
    try:
        t = transcribe(wav, base, model, max(1, (os.cpu_count() or 4) - 1))
    finally:
        wav.unlink(missing_ok=True)
        Path(str(base) + ".json").unlink(missing_ok=True)
    return [{**w, "start": round(w["start"] + a, 3), "end": round(w["end"] + a, 3)} for w in t["words"]]


def heard_at(cfg: dict, src: Path, a: float, b: float) -> list[dict]:
    """window_words, listened to once per recording and boundary."""
    def listen():
        common.tally("boundary audio checks")
        return window_words(cfg, src, a, b)
    return seen(cfg, src, "boundary audio", "small.en dtw", [round(a, 2), round(b, 2)], listen)


def check_ends(cfg: dict, src: Path, a: float, b: float, dur: float) -> tuple[float, float, list[str]]:
    """A spoken clip's start and end, checked against fresh word times from the live's audio around each end.
    The start moves earlier only if it cuts into the clip's own first words (a word running straight on into the
    next); the end runs on to the end of the sentence
    plus a breath (word_safe's rule) and never moves earlier. Returns (start, end, what changed)."""
    breathe = float(rules(cfg)["breathe_s"])
    notes = []
    ws = heard_at(cfg, src, max(0.0, a - 6), min(dur, a + 6))
    inw = next((w for w in ws if w["start"] + 0.03 < a < w["end"] - 0.03), None)
    nxt = ws[ws.index(inw) + 1] if inw and ws.index(inw) + 1 < len(ws) else None
    if inw and nxt and nxt["start"] - inw["end"] < 0.3:  # the clip's own first word is cut: start before it
        # (a word followed by a pause is the end of the thought before; the plan starts on the first kept word)
        i = ws.index(inw)
        prev = ws[i - 1]["end"] if i else max(0.0, a - 6)
        new_a = round(max(inw["start"] - 0.25, (prev + inw["start"]) / 2, 0.0), 2)
        notes.append(f"start moved from {hms(a)} to {hms(new_a)}: it fell inside \"{inw['w']}\" in the live's audio")
        a = new_a
    we = heard_at(cfg, src, max(0.0, b - 8), min(dur, b + 12))
    if [w for w in we if w["start"] < b]:
        _, b2, _ = word_safe(we, max(0.0, b - 8), b, breathe)
        b2 = round(min(b2, dur), 2)
        if b2 > b + 0.05:
            last = [w for w in we if w["end"] <= b2 + 0.01]
            tail = " ".join(w["w"] for w in last if w["start"] >= b - 0.05)
            notes.append(f"end moved from {hms(b)} to {hms(b2)}: in the live's audio the sentence runs on past the old end"
                         + (f" (\"…{tail}\")" if tail else ""))
            b = b2
    return a, b, notes


def clip_manifest(cfg: dict, path: Path, sid: str) -> dict:
    """A re-cut clip transcribed and registered under the post's existing source id (the card, its versions and its
    scripts row stay the same post). The manifest it replaces is kept next to it."""
    import os
    from ingest import WHISPER_DIR, contact_sheet, edit_density, probe, silence, transcribe
    work = cfg["data"] / "sources" / sid
    work.mkdir(parents=True, exist_ok=True)
    mpath = work / "manifest.json"
    if mpath.exists():
        old = json.loads(mpath.read_text())
        mpath.replace(work / f"manifest-{Path(old.get('filename') or 'before').stem}.json")
    meta = probe(path)
    man = {"source_id": sid, "path": str(path), "filename": path.name, **meta, "ingested_at": now(),
           "edit": edit_density(path, meta["duration_s"])}
    contact_sheet(path, meta["duration_s"], work / "contact.jpg")
    man["contact_sheet"] = str(work / "contact.jpg")
    wav = work / "audio.wav"
    subprocess.run([str(FFMPEG), "-hide_banner", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-c:a",
                    "pcm_s16le", str(wav)], capture_output=True)
    man["audio"] = silence(wav, meta["duration_s"])
    man["transcript"] = transcribe(wav, work / "transcript", WHISPER_DIR / "models" / "ggml-small.en.bin",
                                   max(1, (os.cpu_count() or 4) - 1))
    wav.unlink(missing_ok=True)
    mpath.write_text(json.dumps(man, indent=2))
    t = man["transcript"]
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("update sources set path = ?, filename = ?, duration_s = ?, word_count = ?, transcript = ?, ingested_at = ?, "
                "manifest = ? where id = ?", (str(path), path.name, meta["duration_s"], t.get("word_count", 0),
                                              t.get("text", ""), man["ingested_at"], str(mpath), sid))
    con.commit()
    con.close()
    return man


def rebase_plan(plan: dict, man: dict) -> tuple[dict, list[str]]:
    """The same edit on the re-cut clip: scenes from its fresh transcript; the reviewer's cuts, dropped scenes and
    caption fixes found again by their words; out-points measured again (settle_ending). Returns (plan, lost)."""
    from autoedit import split_scenes
    from script import _w
    words = (man.get("transcript") or {}).get("words") or []
    toks = [(_w(w["w"]) or [""])[0] for w in words]

    def span(text: str) -> tuple[int, int] | None:
        want = _w(text)
        for k in range(len(toks) - len(want) + 1) if want else []:
            if toks[k:k + len(want)] == want:
                return k, k + len(want) - 1
        return None

    scenes = []
    for n, (a, b) in enumerate(split_scenes(words) if words else [], 1):
        scenes.append({"n": n, "words": [a, b], "src_in": round(words[a]["start"], 2), "src_out": round(words[b]["end"], 2),
                       "out_start": round(words[a]["start"], 2), "out_end": round(words[b]["end"], 2),
                       "spoken": " ".join(w["w"] for w in words[a:b + 1])})

    def scene_of(i: int) -> int | None:
        return next((s["n"] for s in scenes if s["words"][0] <= i <= s["words"][1]), None)

    lost, cuts, drop = [], [], set()
    for c in plan.get("cuts") or []:
        sp = span(c.get("text") or "")
        if sp and scene_of(sp[0]) == scene_of(sp[1]):
            cuts.append({**c, "scene": scene_of(sp[0]), "words": [sp[0], sp[1]]})
        else:
            lost.append(f"the cut \"{c.get('text')}\" isn't in the re-cut clip's words")
    old = {s["n"]: s for s in plan.get("scenes") or []}
    for n in plan.get("drop") or []:
        sp = span((old.get(n) or {}).get("spoken") or "")
        if not sp:
            lost.append(f"dropped scene {n} (\"{(old.get(n) or {}).get('spoken')}\") isn't in the re-cut clip's words")
            continue
        drop |= {s["n"] for s in scenes if sp[0] <= s["words"][0] and s["words"][1] <= sp[1]}
    for f in plan.get("fixes") or []:  # fixes name word numbers of the old transcript: the new one is read fresh
        lost.append(f"caption fix \"{f.get('w')}\" wasn't carried over (the captions come from the new transcription)")
    new = {**plan, "scenes": scenes, "cuts": cuts, "drop": sorted(drop), "fixes": [], "scene_times": [],
           "source": {"filename": man["filename"], "duration_s": man["duration_s"], "created": man.get("created")},
           "duration_s": man["duration_s"]}
    pl = plan.get("payoff_lands")
    if isinstance(pl, dict) and pl.get("quote"):
        sp = span(pl["quote"])
        new["payoff_lands"] = {**pl, "scene": scene_of(sp[0]) if sp else pl.get("scene")}
    return new, lost


def recut_for_revision(cfg: dict, key: str, plan: dict, man: dict) -> tuple[dict, dict, list[str]] | None:
    """Before a live highlight's next version: its clip's ends checked against the live's own audio. If the clip
    stops mid-sentence (or starts inside a word), it is cut again from the live and the plan is moved onto it.
    Returns (manifest, plan, notes for the card); (None, None, notes) when the live can't be read; None when the clip
    already holds the whole thought."""
    lvi = plan.get("live") or {}
    if not lvi.get("source") or lvi.get("lift"):
        return None
    lv = load(cfg)["lives"].get(lvi["source"])
    src = Path((lv or {}).get("local") or "")
    if not lv or not src.is_file():
        return None, None, [f"the live {lvi.get('file')} isn't on the Mac any more, so the clip's ends weren't checked "
                            "against its audio"]
    a0, b0 = float(lvi["start"]), float(lvi["end"])
    a, b, notes = check_ends(cfg, src, a0, b0, float(lv.get("duration_s") or 1e9))
    if not notes:
        return None
    c = {"start": a, "end": b, "trims": lvi.get("trims") or []}
    if problem := locker_problem(cfg, lv, c):
        return None, None, [problem]
    out = lives_dir(cfg) / "clips" / f"{lv['sid']}_{lvi.get('candidate')}_v{lvi.get('version') or 1}_{a:.2f}-{b:.2f}.mp4"
    if not out.exists():
        part = out.with_suffix(".part.mp4")
        cut_clip(src, keep_ranges(c), part)
        part.replace(out)
    sid = key.split("#")[0]
    new_man = clip_manifest(cfg, out, sid)
    new, lost = rebase_plan(plan, new_man)
    old_range = lvi.get("range") or f"{hms(a0)}–{hms(b0)}"
    rng = f"{hms(a)}–{hms(b)}"
    new["live"] = {**lvi, "start": a, "end": b, "range": rng}
    said = (new_man.get("transcript") or {}).get("words") or []
    last = " ".join(w["w"] for w in said[-8:])
    # the clip's own range line is updated; the reviewer's quoted words after it ("kept by …: …") stay as written
    new["flags"] = [(lambda h, sep, t: h.replace(old_range, rng) + sep + t)(*str(f).partition(", kept by "))
                    if str(f).startswith("Live highlight:") else f for f in new.get("flags") or []]
    card = [f"Re-cut from the live: {rng} (was {old_range}), checked against the live's own audio: " + "; ".join(notes)
            + f". Captions are from a fresh transcription of the new clip; it ends \"…{last}\""] + \
        [f"After the re-cut: {x}" for x in lost]
    old_last = " ".join(w["w"] for w in ((man.get("transcript") or {}).get("words") or [])[-6:])
    new["_recut_brief"] = (f"Already done by production (not the reviewer's words): the old clip ({old_range}) stopped "
                           f"mid-sentence; its transcript's last words \"…{old_last}\" were a guess at a cut-off word. "
                           f"The clip was cut again from the live ({rng}) so it holds the whole sentence, \"…{last}\", "
                           "and the scenes and captions are from the new clip's own transcription. So the speech was "
                           "extended, not left as it was. The card already says this: don't repeat it in your notes, "
                           "and don't describe the old clip's sentence as intact.")
    print(f"{key}: clip re-cut from the live {rng} (was {old_range}): " + "; ".join(notes))
    return new_man, new, card


def live_plan(cfg: dict, lv: dict, c: dict, sid: str, man: dict, why: str) -> dict:
    """The exact plan for a kept moment: the clip as cut plays whole (original speed and audio), a simple title,
    captions where there's speech. No B-roll, physique opener, data card, speed change or time cap."""
    from autoedit import split_scenes
    words = (man.get("transcript") or {}).get("words") or []
    scenes = []
    for n, (a, b) in enumerate(split_scenes(words) if words else [], 1):
        scenes.append({"n": n, "words": [a, b], "src_in": round(words[a]["start"], 2), "src_out": round(words[b]["end"], 2),
                       "out_start": round(words[a]["start"], 2), "out_end": round(words[b]["end"], 2),
                       "spoken": " ".join(w["w"] for w in words[a:b + 1])})
    link = drive_link(lv)
    tr = c.get("trims") or []
    flags = [f"Live highlight: {short_name(lv)} {hms(c['start'])}–{hms(c['end'])}" + (f" ({link})" if link else "")
             + f", kept by {common.reviewer(cfg)}" + (f": {why}" if why else ""),
             "Removed inside the clip: " + ("; ".join(f"{hms(t['from'])}–{hms(t['to'])} ({t['why']})" for t in tr)
                                            if tr else "nothing (dead time trimmed at the start and end only)"),
             f"Payoff: {c.get('payoff') or '—'}", f"How {common.creator(cfg)} is shown: {c.get('shown') or '—'}"]
    if c["kind"] == "Lift":
        v = c.get("verified") or {}
        flags[1] = ("Lift only: one continuous shot straight from the live, original speed and gym audio; no captions, "
                    "no B-roll, nothing removed inside it")
        flags.append(f"Lift checked on this exact clip: at least {v.get('reps', c.get('reps'))} completed reps"
                     + (f" (counted {', '.join(str(x) for x in v['counts'])} in separate checks; the lowest count "
                        "of at least the minimum is shown)" if len(set(v.get("counts") or [])) > 1 else "")
                     + (f"; {common.creator(cfg)} in frame from the setup ({hms(v['setup_at'])}) through the final rep "
                        f"({hms(v['last_rep_at'])})" if v.get("setup_at") is not None and v.get("last_rep_at") else "")
                     + (f"; the set comes to rest (weight racked or set down) at {hms(v['settled_at'])} and the clip "
                        f"ends {c['end'] - v['settled_at']:.1f} s later" if v.get("settled_at") is not None else ""))
    mc = cfg.get("metricool") or {}
    return {"sid": sid, "title": c["title"], "subtitle": None, "data_card": None, "fixes": [], "scenes": scenes,
            "drop": [], "takeaway": c.get("payoff"), "flags": flags, "tags": {"topic": c["kind"].lower(), "cta": "none"},
            "director": None, "brief": None, "cut": 1, "lane": "talking_head", "format": "title_only", "broll": [],
            "opener": None, "opener_wanted": False, "opener_why": "live highlight: no physique opener",
            "cut_name": "live highlight",
            "mode": "full_take", "start_at": 0.0, "cuts": [], "scene_times": [],
            "networks": mc.get("networks", ["tiktok"]),
            "source": {"filename": man["filename"], "duration_s": man["duration_s"], "created": man.get("created")},
            "duration_s": man["duration_s"],
            "live": {"source": lv["sid"], "file": short_name(lv), "candidate": c["id"], "version": c.get("version") or 1,
                     "start": c["start"], "end": c["end"], "trims": tr, "range": f"{hms(c['start'])}–{hms(c['end'])}",
                     "lift": c["kind"] == "Lift",
                     "removed": "; ".join(f"{hms(t['from'])}–{hms(t['to'])} ({t['why']})" for t in tr)}}


def lift_manifest(cfg: dict, path: Path, sid: str) -> dict:
    """A lift's clip registered without transcription: probed and recorded like any source, with an empty transcript
    (captions off). Works whether or not anything is said; gym noise never becomes captions."""
    from ingest import contact_sheet, probe
    meta = probe(path)
    work = cfg["data"] / "sources" / sid
    work.mkdir(parents=True, exist_ok=True)
    contact_sheet(path, meta["duration_s"], work / "contact.jpg")
    man = {"source_id": sid, "path": str(path), "filename": path.name, **meta, "ingested_at": now(),
           "contact_sheet": str(work / "contact.jpg"), "audio": None, "lift_only": True,
           "transcript": {"model": None, "segments": [], "words": [], "text": "", "word_count": 0,
                          "captions": "off for a lift"}}
    (work / "manifest.json").write_text(json.dumps(man, indent=2))
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("""create table if not exists sources (id text primary key, path text, filename text, duration_s real,
        width int, height int, orientation text, has_audio int, created text, cuts_per_min real, sound_ratio real,
        word_count int, transcript text, ingested_at text, manifest text)""")
    con.execute("insert or replace into sources values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        sid, str(path), path.name, meta["duration_s"], meta["width"], meta["height"], meta["orientation"],
        int(meta["has_audio"]), meta["created"], None, None, 0, "", man["ingested_at"], str(work / "manifest.json")))
    con.commit()
    con.close()
    return man


def no_captions(cfg: dict, sid: str, man: dict) -> dict:
    """A lift's clip plays without captions: over a set, speech-to-text "hears" lines in gym noise (a live test had
    repeated "Good luck…" over every set), and the set is the payoff. What it heard is kept as transcript_heard."""
    t = man.get("transcript") or {}
    man["transcript_heard"] = t
    man["transcript"] = {**{k: v for k, v in t.items() if k not in ("words", "segments", "text")}, "words": [],
                         "segments": [], "text": "", "word_count": 0, "captions": "off for a lift"}
    p = cfg["data"] / "sources" / sid / "manifest.json"
    p.write_text(json.dumps(man, indent=2))
    return man


def keep(cfg: dict, st: dict, lv: dict, c: dict, why: str) -> str:
    """Keep → the content-calendar card (a voiceover idea: an Idea card; else the exact plan v1 Pending)."""
    import notion_api
    if c["kind"] == "Voiceover idea":
        cal = (cfg.get("notion") or {}).get("calendar_db")
        r = notion_api.create_page(cfg, cal, {"Name": {"title": notion_api.rt(c["title"])},
                                              "Status": {"status": {"name": "Idea"}}}, [
            f"Possible voiceover from {common.creator(cfg)}'s live {short_name(lv)} {hms(c['start'])}–{hms(c['end'])}"
            + (f" ({drive_link(lv)})" if drive_link(lv) else "") + ": the idea is strong but the live footage doesn't "
            "support it.",
            f"What he said: {c.get('opening') or ''} … {c.get('closing') or ''}", f"Payoff: {c.get('payoff') or ''}",
            f"Kept by {common.reviewer(cfg)}" + (f": {why}" if why else "")])
        print(f"live {short_name(lv)} {c['id']}: idea card made")
        return r["url"]
    import script
    clips = lives_dir(cfg) / "clips"
    clips.mkdir(exist_ok=True)
    lift = c["kind"] == "Lift"
    if lift:  # lift only: one continuous scene from the live, seen and checked on its exact range first
        c["trims"] = []
        c, reason = verify_lift(cfg, lv, c)
        if reason:
            raise Banked(reason)
        out = clips / f"{lv['sid']}_{c['id']}_v{c.get('version') or 1}_{c['start']:.2f}-{c['end']:.2f}.mp4"
    else:  # the ends come from the full live's transcript, which drifts: checked against the live's own audio first
        ends = []
        if c.get("kind") != "Voiceover idea":
            c["start"], c["end"], ends = check_ends(cfg, Path(lv["local"]), float(c["start"]), float(c["end"]),
                                                    float(lv.get("duration_s") or 1e9))
        tag = f"_{c['start']:.2f}-{c['end']:.2f}" if ends else ""
        out = clips / f"{lv['sid']}_{c['id']}_v{c.get('version') or 1}{tag}.mp4"
    if problem := locker_problem(cfg, lv, c):
        raise RuntimeError(problem)
    if not out.exists():
        part = out.with_suffix(".part.mp4")
        cut_clip(Path(lv["local"]), keep_ranges(c), part)
        part.replace(out)
    sid = source_id(out)
    if lift:
        man = manifest(cfg, sid) or lift_manifest(cfg, out, sid)
    else:
        man = manifest(cfg, sid) or ingest_file(cfg, out, sid)
    key = f"{sid}#c1"
    con = sqlite3.connect(cfg["data"] / "studio.db")
    script.table(con)
    row = con.execute("select page_url from scripts where source_id = ?", (key,)).fetchone()
    if not row:
        plan = live_plan(cfg, lv, c, sid, man, why)
        if not lift and ends:
            plan["flags"].append("Ends checked against the live's own audio: " + "; ".join(ends))
        script.post_new_version(cfg, con, key, man, plan, 1, f"kept from the live {short_name(lv)}")
        con.commit()
        row = con.execute("select page_url from scripts where source_id = ?", (key,)).fetchone()
    con.close()
    if not row or not row[0]:
        raise RuntimeError("the plan wasn't posted on a card")
    print(f"live {short_name(lv)} {c['id']}: plan v1 posted ({row[0]})")
    return row[0].split("?")[0]


# ---------- one pass (pipeline.json production_review): evidence first, one plan or one blocker per decision ----------

class InTheWay(Exception):
    """Everything that stops a kept moment from becoming a plan, reported together."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class Moved(Exception):
    """The row or the card changed while production worked on it: nothing is posted, the next run reads it again."""


NOT_CENTRAL = "he isn't the focus on camera there"
TIME = r"(\d{1,2}:\d\d(?::\d\d)?(?:\.\d+)?)"
RANGE = re.compile(TIME + r"\s*(?:to|until|through|–|—|-)\s*" + TIME + r"(?![\d:])(?!\s*(?:[ap]\.?m\b|E[SD]?T\b))", re.I)
NEAR_S = 5.0  # two ranges name the same moment when both ends are this close


def secs(t: str) -> float:
    s = 0.0
    for p in t.split(":"):
        s = s * 60 + float(p)
    return s


def stated_ranges(text: str | None) -> list[tuple[float, float]]:
    """The source ranges a person wrote ("0:02:00 to 0:02:28"), in seconds of the live. Clock times don't count."""
    return [(a, b) for a, b in ((secs(m[1]), secs(m[2])) for m in RANGE.finditer(text or "")) if a < b]


def near(x, y) -> bool:
    return abs(x[0] - y[0]) <= NEAR_S and abs(x[1] - y[1]) <= NEAR_S


def live_words(cfg: dict, lv: dict) -> list[dict]:
    return ((manifest(cfg, lv["sid"]) or {}).get("transcript") or {}).get("words") or []


def backing(cfg: dict, lv: dict, c: dict, r) -> int | bool | None:
    """What production has checked at a range: the number of a set of the same lift there, or (speech) whether the
    moment's own opening words are said there. None: nothing."""
    if c["kind"] == "Lift":
        want = (c.get("exercise") or "").strip().lower()
        for s in sorted((lv.get("sets") or {}).values(), key=lambda s: s["n"]):
            spans = [(s.get("setup_at") or s["from"], s.get("end_at") or s["to"])]
            if not set_verdict(s, 0):
                spans.append(set_range(s, float(lv["duration_s"])))
            if any(near(r, x) for x in spans) and (not want or s["exercise"].strip().lower() == want):
                return s["n"]
        return None
    from script import _w
    want = _w(c.get("opening"))[:4]
    said = [t for w in live_words(cfg, lv) if r[0] - NEAR_S <= w["start"] <= r[0] + NEAR_S + 3 for t in _w(w["w"])]
    return True if want and any(said[i:i + len(want)] == want for i in range(len(said))) else None


def settle_range(cfg: dict, lv: dict, c: dict, said: list[str], answers: list[str]) -> str | None:
    """Which source range the decision is about. People's times that differ from the candidate's are compared with what
    was checked: exactly one range backed by that decides; two do not, and nothing is guessed. An answer to
    production's own question decides between them. Returns what's in the way, or None (c["asked_range"] is set)."""
    own = tuple(c.setdefault("asked_range", [float(c["start"]), float(c["end"])]))

    def adopt(r, n) -> str | None:
        if c["kind"] == "Lift":
            s = next(s for s in lv["sets"].values() if s["n"] == n)
            why = set_verdict(s, int(rules(cfg)["min_reps"]))
            if why:
                return f"the set at {hms(r[0])}–{hms(r[1])}: {why}"
            c.update(set=n, reps=s["reps"], exercise=s["exercise"])
            r = set_range(s, float(lv["duration_s"]))
        c.update(start=r[0], end=r[1], asked_range=[r[0], r[1]])
        c.pop("evidence", None), c.pop("verified", None), c.pop("seen", None)
        return None

    decided = [r for t in answers for r in stated_ranges(t)]
    if decided:
        r = decided[-1]
        if near(r, own):
            return None
        n = backing(cfg, lv, c, r)
        return adopt(r, n) if n else (f"nothing production checked is at {hms(r[0])}–{hms(r[1])} (the range in the answer)")
    others: list = []
    for r in (r for t in said for r in stated_ranges(t)):
        if not near(r, own) and not any(near(r, x) for x in others):
            others.append(r)
    if not others:
        return None
    found = [(r, n) for r in others if (n := backing(cfg, lv, c, r))]
    mine = backing(cfg, lv, c, own)
    if mine and not found:
        c["range_note"] = (f"Times given: {', '.join(f'{hms(a)}–{hms(b)}' for a, b in others)}. Nothing checked in the live "
                           f"matches them; this plan uses the checked moment at {hms(own[0])}–{hms(own[1])}")
        return None
    if len(found) == 1 and not mine:
        return adopt(*found[0])
    what = [f"{hms(own[0])}–{hms(own[1])} (the candidate" + (f", set {c['set']}" if c.get("set") else "") + ")"] + [
        f"{hms(a)}–{hms(b)} (the note" + (f", set {n}" if isinstance(n, int) and n is not True else "") + ")"
        for (a, b), n in (found or [(r, None) for r in others])]
    return "the source times disagree and the footage can't settle it: " + " or ".join(what) + ". Say which one range to use"


def words_at_ends(cfg: dict, src: Path, a: float, b: float, dur: float) -> list[str]:
    """A lift keeps its gym audio: speech the clip's start or end cuts into is named on the card, never moved or hidden."""
    out = []
    for name, t, x, y in (("start", a, max(0.0, a - 6), min(dur, a + 6)), ("end", b, max(0.0, b - 8), min(dur, b + 12))):
        w = next((w for w in heard_at(cfg, src, x, y) if w["start"] + 0.05 < t < w["end"] - 0.05), None)
        if w:
            out.append(f"someone is speaking at the clip's {name} (\"{w['w']}\" is cut); the set's own range is kept")
    return out


def resolve(cfg: dict, lv: dict, c: dict) -> str | None:
    """Everything a plan needs from the source, checked on the exact range and kept as evidence: the continuous shot, the
    completed reps and the settled ending (a lift), the creator on camera and the audio at both ends. The same range
    under the same rules is never checked twice. Returns what's in the way, or None."""
    lr, src = rules(cfg), Path(lv["local"])
    dur, most = float(lv.get("duration_s") or 0), float(common.review_rules(cfg)["max_clip_s"])
    a, b = c.setdefault("asked_range", [float(c["start"]), float(c["end"])])
    lift = c["kind"] == "Lift"
    key = common.digest([CHECKS_V, media_key(src, cfg), a, b, [] if lift else c.get("trims") or [], c["kind"], c.get("set"),
                         c.get("exercise"), int(lr["min_reps"]), lr["breathe_s"], most], 24)
    if locker_room.enabled(cfg):
        key = common.digest([key, locker_room.VERSION], 24)
    ev = c.get("evidence") or {}
    if ev.get("key") == key and not locker_room.enabled(cfg):
        common.tally("checks reused")
        return ev.get("why")
    t = {**c, "start": a, "end": b}
    t.pop("verified", None)
    why, notes, ends = None, [], []
    if not 0 <= a < b <= dur + 0.5:
        why = f"the range {hms(a)}–{hms(b)} isn't inside the live"
    elif lift:
        t["trims"] = []
        t, why = verify_lift(cfg, lv, t)
        if not why:
            notes = words_at_ends(cfg, src, t["start"], t["end"], dur)
    else:  # the look passes on the asked range, the ends are checked by ear, and the final range is looked at too
        why = centred(cfg, lv, c, a, b)
        if not why:
            t["start"], t["end"], ends = check_ends(cfg, src, a, b, dur)
            if [t["start"], t["end"]] != [a, b]:
                why = centred(cfg, lv, c, t["start"], t["end"])
    length = sum(y - x for x, y in keep_ranges(t)) if not why else 0
    if length > most:
        why = f"the clip runs {length:.0f} s; production makes live clips up to {most:g} s"
    if not why:
        why = locker_problem(cfg, lv, t)
    v = t.get("verified") or {}
    c["attempted_extra"] = max(0, int(v.get("attempted") or 0) - int(v.get("clip_reps") or 0)) or None
    if why:
        c.update(start=a, end=b)
        c.pop("verified", None)
    else:
        c.update(start=t["start"], end=t["end"], trims=t.get("trims") or [])
        if lift:
            c.update(verified=v, reps=v["reps"])
    c["evidence"] = {"key": key, "why": why, "range": [c["start"], c["end"]], "notes": notes, "ends": ends, "checked": v}
    c["evidence"]["digest"] = common.digest([key, why, c["evidence"]["range"], notes, ends,
                                             {k: x for k, x in v.items() if k != "checked"}], 24)
    return why


def instruction(cfg: dict, lv: dict, c: dict, pg: dict, fresh: bool = False, rng: list | None = None) -> dict:
    """What people said about one row: its Decision and Why, their comments (an edited comment is a new one), their
    answers to production's questions and the open Production log rows asking for this same clip, with their words.
    `digest` changes when any of it, the row's version or the recording does. fresh: the log is read again now (right
    before a plan is posted). rng: the source range log rows were matched against (the one first used)."""
    import notion_api
    src = Path(lv["local"])
    rng = list(rng or c.get("asked_range") or [float(c["start"]), float(c["end"])])
    probe = {**c, "asked_range": rng}
    ins = {"decision": notion_api.prop(pg, "Decision"), "why": (notion_api.prop(pg, "Why") or "").strip(),
           "comments": [[x["id"], x["text"]] for x in notion_api.human_comments(cfg, pg["id"])],
           "replies": [[x.get("text"), bool(x.get("answer"))] for x in c.get("replies") or []],
           "log": [{"url": r["url"], "Entry": r.get("Entry") or "", "Details": r.get("Details") or ""}
                   for r in open_requests(cfg, fresh) if same_clip(lv, probe, r)]}
    key, _ = asked_format(said_in(ins) + [t for t, answer in ins["replies"] if answer])
    ins["digest"] = common.digest([c.get("version") or 1, ins, media_key(src, cfg) if src.is_file() else None,
                                   format_problem(cfg, key) if key not in (None, "one-off") else None], 24)
    ins["range"] = rng
    return ins


def log_seen(r: dict) -> str:
    """One Production log row as it was read: its link and its words (an edited row is another request)."""
    return common.digest([r.get("url"), (r.get("Entry") or "").strip(), (r.get("Details") or "").strip()], 16)


def said_in(ins: dict) -> list[str]:
    return [x for x in [ins["why"], *(t for _, t in ins["comments"]), *(t for t, answer in ins["replies"] if not answer),
                        *(f"{r['Entry']}\n{r.get('Details') or ''}" for r in ins["log"])] if x and x.strip()]


def same_clip(lv: dict, c: dict, row: dict) -> bool:
    """A Production log row that asks for this very candidate: its Ref names it, or it is about this live and gives the
    candidate's title or times. A question is never one: it gets its own answer."""
    from script import _w
    text, ref = f"{row.get('Entry') or ''}\n{row.get('Details') or ''}", (row.get("Ref") or "").strip()
    if "?" in (row.get("Entry") or ""):
        return False
    if ref == f"{lv['sid']}#{c['id']}":
        return True
    if ref and ref != lv["sid"] or not ref and short_name(lv).lower() not in text.lower():
        return False
    title, said = _w(c.get("title")), _w(text)
    return (len(title) > 1 and any(said[i:i + len(title)] == title for i in range(len(said)))) or any(
        near(r, c.get("asked_range") or (c["start"], c["end"])) for r in stated_ranges(text))


def open_requests(cfg: dict, fresh: bool = False) -> list[dict]:
    """The open Production log rows people addressed to production, read once a run (fresh: read again now)."""
    memo = cfg.setdefault("_memo", {})
    if not ((cfg.get("notion") or {}).get("log_open_view")):
        return []
    if fresh or "log" not in memo:
        from sync import log_rows
        rows = [r for r in log_rows(cfg) if r.get("Who") != "Production" and r.get("For") in ("Production", "Everyone")]
        for r in rows:  # as sync's inbox reads them: Notion's markdown escapes taken out
            r["Entry"] = (r.get("Entry") or "").replace("\\[", "[").replace("\\]", "]")
            r["Ref"] = re.sub(r"\\([\\_*#\[\]`~])", r"\1", r.get("Ref") or "")
        memo["log"] = rows
    return memo["log"]


def decide(cfg: dict, st: dict) -> int:
    """The one-pass form of decisions(): every row with a Decision is read in one query, and only a changed instruction
    is acted on. Keep ends in exactly one posted plan or one blocker; no row waits for another."""
    import notion_api
    from logbook import blocked, changed, trouble, trouble_cleared, unblocked
    opts = lambda *names: {"or": [{"property": "Status", "select": {"equals": n}} for n in names]}  # noqa: E731
    pages = notion_api.query(cfg, rules(cfg)["candidates_db"], {"filter": {"and": [
        {"property": "Decision", "select": {"is_not_empty": True}}, opts(waiting(cfg), "Banked by production", "Card made")]}})
    done = 0
    for pg in pages:
        lv = st["lives"].get(notion_api.prop(pg, "Live ID") or "")
        c = find_row(lv, pg["id"]) if lv else None
        if not c or pg.get("archived") or pg.get("in_trash"):
            continue
        ref, dec, t0 = f"{lv['sid']}#{c['id']}", notion_api.prop(pg, "Decision"), time.time()
        what = f"acting on {dec} for live moment \"{c['title']}\""
        act, h = c.get("acted") or {}, c.setdefault("handled", {})
        hkey = f"{c.get('version') or 1}:{dec}"
        try:
            if notion_api.prop(pg, "Status") == "Card made":
                if dec != "Keep" and act.get("late") != dec:  # the card owns the post now; the row can't undo it
                    blocked(cfg, ref, f"{dec} was set after the card was made: {c['title']}",
                            f"This moment already has a card: {act.get('card') or notion_api.prop(pg, 'Card')}. Nothing was changed.",
                            unblock=f"say it on that card (Pre-edit review or {common.notes_heading(cfg)}).", key=f"late {dec}")
                    c["acted"] = {**act, "late": dec}
                    done += 1
                continue
            ins = instruction(cfg, lv, c, pg)
            if act.get("digest") == ins["digest"] and act.get("result") == "blocked" \
                    and act.get("edited", pg.get("last_edited_time")) == pg.get("last_edited_time"):
                continue  # already answered, and nothing it depends on changed (a bank: nor the row's own lines)
            if dec == "Bank":
                why = candidate_bank(cfg, pg, c)
                if why:  # the Decision alone, or anyone else's words, never bank
                    line = f"Bank v{int(c.get('version') or 1)}"
                    blocked(cfg, ref, f"Bank not applied: {c['title']}", f"Decision is Bank, but {why}. Nothing was "
                            "banked or changed.", key=f"bank {ins['digest']}", unblock=f"{common.reviewer(cfg)} writes "
                            f"\"{line}\" on this row (a comment or a line) from their own Notion account.")
                    c["acted"] = {"digest": ins["digest"], "result": "blocked", "why": [why],
                                  "edited": pg.get("last_edited_time")}
                    common.clip_stage(ref, "bank", "blocked: " + why, t0)
                    done += 1
                    save(cfg, st)
                    continue
                notion_api.write(cfg, f"pages/{pg['id']}", {"properties": {"Status": {"select": {"name": "Banked"}}}})
                h[hkey] = {"at": now(), "result": "banked"}
                c["acted"] = {"digest": ins["digest"], "result": "banked"}
                changed(cfg, f"Banked by {common.reviewer(cfg)}: {c['title']}")
            elif dec == "Keep":
                url = act.get("card") if act.get("digest") == ins["digest"] and act.get("result") == "card" else None
                if not url:
                    url = keep_one(cfg, st, lv, c, pg, ins)
                    h[hkey] = {"at": now(), "result": "card", "card": url}
                    c["acted"] = {"digest": ins["digest"], "result": "card", "card": url, "log": [log_seen(r) for r in ins["log"]]}
                    save(cfg, st)
                props = {"Status": {"select": {"name": "Idea card made" if c["kind"] == "Voiceover idea" else "Card made"}},
                         "Card": {"url": url}, "Start": {"rich_text": notion_api.rt(hms(c["start"]))},
                         "End": {"rich_text": notion_api.rt(hms(c["end"]))}}
                if c.get("verified"):
                    props["Reps"] = {"number": c["verified"]["reps"]}
                notion_api.write(cfg, f"pages/{pg['id']}", {"properties": props})
            elif dec == "Rework":
                rework(cfg, st, lv, c, pg, "\n".join(said_in(ins) + [t for t, answer in ins["replies"] if answer]), dec)
                h[hkey] = {"at": now(), "result": f"v{c['version']}"}
                changed(cfg, f"Candidate version {c['version']} on the row: {c['title']}")
            done += 1
            unblocked(cfg, ref)
            trouble_cleared(cfg, ref, what)
            common.clip_stage(ref, dec.lower(), "done", t0)
        except Moved:
            print(f"live {short_name(lv)} {c['id']}: the row changed while production worked on it; read again next run")
        except (InTheWay, notion_api.Conflict) as e:
            probs = e.problems if isinstance(e, InTheWay) else [str(e)]
            blocked(cfg, ref, f"No plan yet: {c['title']}", "Production can't make an exact plan from this moment:\n- "
                    + "\n- ".join(probs), unblock="answer all of it in one reply here, or change the row's Why or Decision. "
                    "Production looks again when something changes.", key=ins["digest"])
            c["acted"] = {"digest": ins["digest"], "result": "blocked", "why": probs, "log": [log_seen(r) for r in ins["log"]]}
            print(f"live {short_name(lv)} {c['id']}: blocked: {'; '.join(probs)}")
            common.clip_stage(ref, dec.lower(), "blocked: " + "; ".join(probs), t0)
            done += 1
        except Exception as e:  # noqa: BLE001
            print(f"live {short_name(lv)} {c['id']}: {dec} not done yet ({str(e)[-300:]}); will retry")
            trouble(cfg, ref, what, str(e)[-400:], for_="creator", contact_class="technical")
            common.clip_stage(ref, dec.lower(), "retry: " + str(e)[-120:], t0)
        save(cfg, st)
    return done


def candidate_bank(cfg: dict, pg: dict, c: dict) -> str | None:
    """None when the reviewer's own Notion account wrote exactly "Bank v<N>" for the row's current version on the row,
    as a line or a comment, after that version was put there (v1: the row; a rework: its "Version N" heading);
    otherwise why not. The Decision property alone never banks: Notion can't say who set it."""
    import notion_api
    v = int(c.get("version") or 1)
    blocks = notion_api.page_blocks(cfg, pg["id"])
    if v == 1:
        after = pg.get("created_time")
    else:
        heads = [b.get("created_time") for b in blocks if b.get("type") in notion_api.HEADINGS
                 and notion_api.block_text(b).startswith(f"Version {v} (")]
        after = heads[-1] if heads else None
    why = notion_api.command_by(cfg, pg["id"], re.compile(rf"\s*bank\s+v{v}\s*[.!]?\s*", re.I),
                                common.identity(cfg, "reviewer"), after, blocks)
    return why and notion_api.command_why(why, common.reviewer(cfg), f"Bank v{v}", f"a bank of v{v}")


def keep_one(cfg: dict, st: dict, lv: dict, c: dict, pg: dict, ins: dict) -> str:
    """Keep, in one pass: the instruction, the range, the evidence and the constraints are all settled first; then one
    card with one exact plan. Raises InTheWay with everything that isn't settled."""
    import notion_api
    import script
    ref, src = f"{lv['sid']}#{c['id']}", Path(lv["local"])
    if c["kind"] == "Voiceover idea":
        cal = script.calendar_db(cfg)
        r = notion_api.put_page(cfg, f"idea:{ref}", cal, {"Name": {"title": notion_api.rt(c["title"])},
                                                          "Status": {"status": {"name": "Idea"}}},
                                notion_api.text_blocks("Possible voiceover", [
                                    f"From {common.creator(cfg)}'s live {short_name(lv)} {hms(c['start'])}–{hms(c['end'])}"
                                    + (f" ({drive_link(lv)})" if drive_link(lv) else ""),
                                    f"Said: {c.get('opening') or ''} … {c.get('closing') or ''}", f"Payoff: {c.get('payoff') or ''}",
                                    f"Kept by {common.reviewer(cfg)}" + (f": {ins['why']}" if ins["why"] else "")]),
                                {"property": "Name", "title": {"equals": c["title"]}})
        print(f"live {short_name(lv)} {c['id']}: idea card made")
        return r["url"]
    if not src.is_file():
        raise InTheWay([f"the live {short_name(lv)} isn't on this machine any more, so nothing can be checked or cut"])
    if c.get("reason"):  # not proposed, and the reviewer keeps it anyway: only the fixed rules can stop that
        fixed, hard = check_candidate(cfg, lv, c, live_words(cfg, lv))
        if hard:
            raise InTheWay([hard])
        c.update({k: v for k, v in fixed.items() if v is not None})
    problems = [p for p in [settle_range(cfg, lv, c, said_in(ins), [t for t, answer in ins["replies"] if answer])] if p]
    with common.purpose("evidence"):  # a range resolved on the find step is reused here without a call
        why = None if problems else resolve(cfg, lv, c)
    problems += [why] if why else []
    fmt, p = asked_format([t for t, answer in ins["replies"] if answer and ASKED.search(t)][-1:] or said_in(ins))
    p = p or (format_problem(cfg, fmt) if fmt not in (None, "one-off") else None)
    problems += [p] if p else []
    if problems:
        raise InTheWay(problems)
    # this exact stretch of this exact recording: a file replaced under the same source ID is another clip
    cid = common.digest([lv["sid"], c["kind"] == "Lift", keep_ranges(c), media_key(src, cfg)], 12)
    reg = st.setdefault("clips", {})
    if (reg.get(cid) or {}).get("card") and reg[cid]["row"] != ref:
        print(f"live {short_name(lv)} {c['id']}: the same clip as {reg[cid]['row']}; its card stands for both")
        return reg[cid]["card"]
    old = c.get("clip") or {}
    out = lives_dir(cfg) / "clips" / f"{lv['sid']}_{c['id']}_{cid}.mp4"
    out.parent.mkdir(exist_ok=True)
    man = manifest(cfg, old["sid"]) if old.get("id") == cid and old.get("sid") and out.exists() else None
    if not man:
        if not out.exists():
            part = out.with_suffix(".part.mp4")
            cut_clip(src, keep_ranges(c), part)
            part.replace(out)
        sid = source_id(out)
        man = manifest(cfg, sid) or (lift_manifest if c["kind"] == "Lift" else ingest_file)(cfg, out, sid)
        c["clip"] = {"id": cid, "sid": sid}
        save(cfg, st)
    sid = c["clip"]["sid"]
    key = f"{sid}#c1"
    con = sqlite3.connect(cfg["data"] / "studio.db")
    try:
        script.table(con)
        row = con.execute("select page_url from scripts where source_id = ?", (key,)).fetchone()
        if not row:
            plan = live_plan(cfg, lv, c, sid, man, ins["why"])
            plan["live"].update(clip=cid, evidence=c["evidence"]["digest"], ends_checked=CHECKS_V)
            plan["live"]["reps"] = c["verified"]["reps"] if c.get("verified") else None
            plan["flags"] += extra_flags(cfg, c, ins)
            bad = use_format(cfg, fmt, plan, man, plan["live"]["reps"])
            if bad:  # all of it at once, and no card: not a plan with a hole in it
                raise InTheWay(bad)

            def unchanged() -> None:  # the row, its comments and the matching log rows (read again), right before posting
                now_pg = notion_api.get(cfg, f"pages/{notion_api.page_id(pg['id'])}")
                if now_pg.get("archived") or notion_api.prop(now_pg, "Status") != notion_api.prop(pg, "Status") \
                        or instruction(cfg, lv, c, now_pg, fresh=True, rng=ins["range"])["digest"] != ins["digest"]:
                    raise Moved()
            script.post_new_version(cfg, con, key, man, plan, 1, f"kept from the live {short_name(lv)}", guard=unchanged)
            con.commit()
            row = con.execute("select page_url from scripts where source_id = ?", (key,)).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        raise RuntimeError("the plan wasn't posted on a card")
    url = row[0].split("?")[0]
    reg[cid] = {"row": ref, "card": url, "key": key}
    print(f"live {short_name(lv)} {c['id']}: plan v1 posted ({url})")
    return url


def extra_flags(cfg: dict, c: dict, ins: dict) -> list[str]:
    """What the reviewer should see on the plan beyond live_plan's own lines."""
    ev = c.get("evidence") or {}
    return ([f"Ends checked against the live's own audio: {'; '.join(ev['ends'])}"] if ev.get("ends") else []) + \
        [f"Audio: {n}" for n in ev.get("notes") or []] + \
        ([f"In the clip but not counted as completed: {c['attempted_extra']} borderline attempt(s)"]
         if c.get("attempted_extra") else []) + \
        ([c["range_note"]] if c.get("range_note") else []) + \
        ([f"Not proposed at first ({c['reason']}); kept by {common.reviewer(cfg)}"] if c.get("reason") else []) + \
        [f"Comment on the candidate: {t}" for _, t in ins["comments"]] + \
        [f"Also asked in the Production log: {r['Entry']}" + (f" ({r['Details']})" if r.get("Details") else "")
         for r in ins["log"]] + [f"Answer to production's question: {t}" for t, answer in ins["replies"] if answer]


CANDIDATE_REF = re.compile(r"(src_[0-9a-f]+)#([LB]\d+)")


def take_answer(cfg: dict, st: dict, r: dict) -> str | None:
    """A reply to production's blocker about a candidate becomes part of that candidate's instruction, once."""
    m = CANDIDATE_REF.fullmatch((r.get("Ref") or "").strip())
    lv = st["lives"].get(m[1]) if m else None
    c = next((c for c in (lv.get("candidates") or []) + (lv.get("banked") or []) if c["id"] == m[2]), None) if lv else None
    if not c:
        return None
    got = c.setdefault("replies", [])
    if not any(x.get("row") == r["url"] and x.get("text") == r["Reply"].strip() for x in got):
        got.append({"row": r["url"], "text": r["Reply"].strip(), "answer": True, "at": now()})
    return "Picked up: production looks at this moment again with your answer on its next check."


def coalesce(cfg: dict, st: dict, r: dict) -> dict | None:
    """A log row asking for a moment that is already a candidate: what to write on it (no second analysis, no second
    card), or None when it isn't one."""
    for lv in st["lives"].values():
        for c in (lv.get("candidates") or []) + (lv.get("banked") or []):
            if not same_clip(lv, c, r):
                continue
            act, rev = c.get("acted") or {}, common.reviewer(cfg)
            name = f"candidate {c['id']} (\"{c['title']}\") of {live_label(lv)}"
            if act.get("result") == "card" and log_seen(r) in (act.get("log") or []):  # these very words were planned
                return {"Status": "Done", "Reply": f"Production: the same clip as {name}, planned once: {act['card']}. What "
                                                   "this row says is on that plan."}
            if act.get("result") == "card":  # written after the plan: it may ask for something new, so it stays open
                return {"For": rev, "Reply": f"Production (status): the same clip as {name}; its card is {act['card']}. The "
                                             "plan was posted before this row was read, so nothing in it was applied. Put "
                                             "any change on that card, or close this row."}
            got, text = c.setdefault("replies", []), f"{r['Entry']}\n{r.get('Details') or ''}".strip()
            if not any(x.get("row") == r["url"] and x.get("text") == text for x in got):  # an edited row is new words
                got.append({"row": r["url"], "text": text, "at": now()})
            return {"Status": "Done", "Reply": f"Production: the same clip as {name}. This is now part of that candidate's "
                                               f"instruction; set its Decision in Live candidates to act on it."}
    return None


# ---------- reusable formats: approved once, pinned, filled only within their bounds ----------
#
# The reviewer picks a successful post as the reference with a Production log row "Format: <name>" whose Ref is that post.
# Production writes the format down as an immutable version on its own calendar card (Pending); Approved there approves
# the format, once. "format: <name> v<N>" on a candidate then uses it. Being released never makes a post a format.

FORMATS = "live-formats.json"  # data/: "<name> v<N>" → {"def": the canonical rules, "digest", "card", "approved"}
ASKED = re.compile(r"\bformat\s*:\s*([a-z][a-z0-9-]*)(?:\s+v(\d+))?", re.I)
SHAPES = {  # what each kind of format fixes, and the bounds of what may vary
    "conversation": {"picture": "one clip of the live at original speed, the creator central", "audio": "original, as recorded",
                     "captions": "speech, word by word", "b_roll": "none", "inside_cuts": "only the trims shown on the plan",
                     "lesson": "not required", "slots": {"title_lines": 2, "caption_lines": 3, "duration_s": [8, None],
                                                         "trims": 2}},
    "lift": {"picture": "one continuous shot from the setup through the rest, original speed, the creator central",
             "audio": "original gym audio, as recorded", "captions": "none", "b_roll": "none", "inside_cuts": "none",
             "lesson": "not required", "slots": {"title_lines": 2, "caption_lines": 0, "duration_s": [10, None], "trims": 0,
                                                 "completed_reps": [5, None]}}}
TITLE_PX, CAPTION_PX = (56, 860), (62, 820)  # letter size and line width in render/src/Short.tsx


def lines_of(text: str, px: tuple, upper: bool) -> int:
    """How many lines a text takes at this size and width, from average letter widths (an estimate, on the wide side)."""
    room, n, cur = int(px[1] / (px[0] * (0.62 if upper else 0.55))), 1, 0
    for w in text.split():
        if len(w) > room:  # a word wider than the line runs out of the safe zone however it wraps
            return 99
        if cur and cur + 1 + len(w) > room:
            n, cur = n + 1, 0
        cur += len(w) + (1 if cur else 0)
    return n


def caption_groups(words: list[dict]) -> list[str]:
    """The captions as the renderer groups them (groupWords in render/src/Short.tsx)."""
    out, cur = [], []
    for i, w in enumerate(words):
        prev = words[i - 1] if i else None
        left = next((k + 1 for k, x in enumerate(words[i:]) if re.search(r"[.?!,]$", x["w"])), len(words) - i)
        if cur and (len(cur) >= 7 or (len(cur) >= 5 and left > 2) or w["start"] - prev["end"] > 0.5
                    or re.search(r"[.?!]$", prev["w"]) or (prev["w"].endswith(",") and len(cur) >= 2)):
            out.append(" ".join(cur))
            cur = []
        cur.append(w["w"])
    return out + ([" ".join(cur)] if cur else [])


def formats(cfg: dict) -> dict:
    return common.read_json(cfg["data"] / FORMATS, {})


def format_text(cfg: dict, name: str, f: dict) -> str:
    """The format's card: its canonical rules, one line each."""
    rev, flat = common.reviewer(cfg), []

    def walk(k, v):
        if isinstance(v, dict):
            for x in sorted(v):
                walk(f"{k}.{x}" if k else x, v[x])
        else:
            flat.append(f"- {k}: {json.dumps(v, ensure_ascii=False)}")
    walk("", f["def"])
    return "\n".join([f"## Reusable format {name}", f"For {rev}: one line approves this format once, for every later clip "
                      f"that fits it: write \"{format_line(name, f)}\" on this card (a comment, or a line at the end) from "
                      "your own Notion account; Pre-edit review alone doesn't approve it. Each clip's exact plan is still "
                      "approved on its own card, and the finished render is signed off separately. This version never "
                      "changes: an edit here isn't picked up, ask for a new version instead. Removing the line, setting "
                      "Pre-edit review to Changes requested, or archiving this card retires it.",
                      f"To use it: \"format: {name}\" in a candidate's Why.", f"Digest: {f['digest']}", "### Canonical rules", *flat])


def format_line(key: str, f: dict) -> str:
    """The reviewer's one approval of a format version, naming exactly its rules."""
    return f"Approve format {key} · {f['digest'][:12]}"


def propose_format(cfg: dict, con: sqlite3.Connection, r: dict) -> str | None:
    """A log row "Format: <name>" about a rendered live highlight → its next immutable version on a card, Pending.
    Returns the reply for the row, or None when it isn't such a row."""
    import notion_api
    import script
    from autoedit import file_sha256, pins
    m = re.fullmatch(r"\s*format\s*:\s*([a-z][a-z0-9-]*)\s*", r.get("Entry") or "", re.I)
    if not m:
        return None
    if r.get("Who") != common.reviewer(cfg):
        return f"Not done: only {common.reviewer(cfg)} chooses a format's reference."
    name, ref = m[1].lower(), (r.get("Ref") or "").strip()
    row = con.execute("select s.version, s.status, s.page_url, s.plan, d.output from scripts s join drafts d on d.source_id = "
                      "s.source_id where s.source_id = ?", (ref,)).fetchone()
    plan = json.loads(row[3]) if row else {}
    if not row or row[1] != "rendered" or not plan.get("live"):
        return f"Not done: Ref must name a live highlight that is rendered in its current version (\"{ref or 'empty'}\" isn't one)."
    out, lift = Path(row[4] or ""), bool(plan["live"].get("lift"))
    if not out.is_file():
        return "Not done: the reference's finished file isn't on this machine, so it can't be pinned."
    th = cfg.get("theme") or {}
    shape = json.loads(json.dumps(SHAPES["lift" if lift else "conversation"]))
    shape["slots"]["duration_s"][1] = common.review_rules(cfg)["max_clip_s"]
    if lift:
        shape["slots"]["completed_reps"][0] = max(5, int(rules(cfg)["min_reps"]))
    known = formats(cfg)
    body = {"kind": "lift" if lift else "conversation", "name": name, "platforms": sorted(plan.get("networks") or []),
            "reference": {"post": ref, "version": row[0], "card": (row[2] or "").split("?")[0], "preview": out.name,
                          "preview_sha256": file_sha256(out)},
            "layout": {"frame": [1080, 1920], "title_top": th.get("titleTop", 240), "caption_top": th.get("captionTop", 1180),
                       "title_px": list(TITLE_PX), "caption_px": list(CAPTION_PX), "uppercase_captions": th.get("uppercase", True)},
            "rules": shape, "pins": pins(cfg)}
    gone = [k for k, v in body["pins"].items() if v is None]
    if gone:
        return "Not done: these parts of the renderer are missing, so they can't be pinned: " + ", ".join(gone) + "."
    mine = sorted((k for k in known if known[k]["def"]["name"] == name), key=lambda k: known[k]["def"]["version"])
    last = known[mine[-1]] if mine else None
    if last and {k: v for k, v in last["def"].items() if k != "version"} == body:
        ver = last["def"]["version"]  # the same request again, or one that broke off: the same version
    else:
        ver = last["def"]["version"] + 1 if last else 1
    key, d = f"{name} v{ver}", {**body, "version": ver}
    f = known.get(key) or {"def": d, "digest": common.digest(d), "card": None, "approved": None}
    known[key] = f
    common.write_json(cfg["data"] / FORMATS, known)  # written down before its card: a retry proposes this same version
    if not f["card"]:
        db = script.calendar_db(cfg)
        types, mark = notion_api.schema(cfg, db), f"format {key} · {f['digest'][:12]}"
        vals = {"Name": f"Reusable format: {key}", "Status": "In review", "Pre-edit review": "Pending", "Script version": mark}
        f["card"] = notion_api.put_page(cfg, f"format:{key}", db, {k: notion_api.prop_value(types[k], v) for k, v in vals.items()
                                                                   if k in types}, notion_api.md_blocks(format_text(cfg, key, f)),
                                        {"property": "Script version", "rich_text": {"equals": mark}})["url"]
        common.write_json(cfg["data"] / FORMATS, known)
    return f"{key} is written down from {ref} v{row[0]} and waits for your approval: {f['card']}. Nothing uses it before that."


def format_problem(cfg: dict, key: str, fresh: bool = False) -> str | None:
    """Why a format version can't be used now, or None: its card in Notion must still approve exactly these rules, and
    the renderer, packages, theme and font must be byte for byte the ones it was approved with."""
    import notion_api
    import script
    from autoedit import pins
    known = formats(cfg)
    f = known.get(key)
    if not f:
        return f"there is no format \"{key}\" (known: {', '.join(sorted(known)) or 'none yet'})"
    if common.digest(f["def"]) != f["digest"]:
        return f"format {key}: production's stored rules don't match their digest, so they can't be trusted"
    memo = cfg.setdefault("_memo", {})
    if fresh:
        memo.pop("formats", None), memo.pop(f"format:{key}", None)
    if "formats" not in memo:
        memo["formats"] = notion_api.query(cfg, script.calendar_db(cfg), {"filter": {
            "property": "Script version", "rich_text": {"starts_with": "format "}}})
    mark = f"format {key} · {f['digest'][:12]}"
    cards = [p for p in memo["formats"] if notion_api.prop(p, "Script version") == mark
             and not (p.get("archived") or p.get("in_trash"))]
    if len(cards) != 1:
        return f"more than one card claims to be format {key}" if cards else \
            f"format {key} is retired (its card is archived or gone)"
    review = notion_api.prop(cards[0], "Pre-edit review")
    if review not in (None, "", "Pending", "Approved"):  # the card says no: retired, or never approved
        return f"format {key} is " + (f"retired (its card says {review})" if f.get("approved") else
                                      f"not approved yet ({f['card']})")
    if f"format:{key}" not in memo:
        memo[f"format:{key}"] = (notion_api.page_blocks(cfg, cards[0]["id"]), notion_api.human_comments(cfg, cards[0]["id"]))
    blocks, comments = memo[f"format:{key}"]
    want = [notion_api.sent_text(b) for b in notion_api.md_blocks(format_text(cfg, key, f))]
    if [t for b in blocks if (t := notion_api.block_text(b))][:len(want)] != want:
        return (f"the card of format {key} was edited: what was approved isn't what production wrote down. Ask for a new "
                "version with the change")
    d = f["def"]  # one line from the reviewer's own account approves it: never the property, never anyone else's words
    why = notion_api.command_by(cfg, cards[0]["id"], re.compile(
        rf"\s*approve\s+format\s+{re.escape(d['name'])}\s+v{int(d['version'])}\s*[·:\-–—]?\s*{f['digest'][:12]}\s*[.!]?\s*",
        re.I), common.identity(cfg, "reviewer"), cards[0].get("created_time"), blocks, comments)
    if why:
        said = notion_api.command_why(why, common.reviewer(cfg), format_line(key, f), f"an approval of format {key}")
        return f"format {key} is " + (f"retired ({said})" if f.get("approved") else f"not approved yet: {said} ({f['card']})")
    if not f.get("approved"):
        f["approved"] = now()
        common.write_json(cfg["data"] / FORMATS, known)
    have = pins(cfg)
    gone = [k for k, v in have.items() if v is None]
    moved = [k for k, v in f["def"]["pins"].items() if have.get(k) is not None and have[k] != v]
    if gone:
        return f"format {key}: missing on this machine: {', '.join(gone)}"
    if moved:
        return f"format {key} was approved with another version of: {', '.join(moved)}"
    return None


def format_misfit(f: dict, plan: dict, man: dict, reps: int | None) -> list[str]:
    """Every bound of the format this exact plan breaks (its own checked inputs only, nothing from the reference)."""
    d, out = f["def"], []
    s, lift = d["rules"]["slots"], bool((plan.get("live") or {}).get("lift"))
    words = (man.get("transcript") or {}).get("words") or []
    name = f"format {d['name']} v{d['version']}"
    if lift != (d["kind"] == "lift"):
        return [f"{name} is for a {d['kind']}, and this clip is a {'lift' if lift else 'conversation'}"]
    extra = [n for n in plan.get("networks") or [] if n not in d["platforms"]]
    if extra or not plan.get("networks"):
        out.append(f"{name} covers {', '.join(d['platforms'])}, not {', '.join(extra) or 'a plan without platforms'}")
    if not (plan.get("title") or "").strip():
        out.append(f"{name} needs a title")
    elif lines_of(plan["title"], TITLE_PX, False) > s["title_lines"]:
        out.append(f"the title \"{plan['title']}\" doesn't fit {s['title_lines']} lines")
    if plan.get("subtitle"):
        out.append(f"{name} has no subtitle")
    lo, hi = s["duration_s"]
    if not lo <= float(plan["duration_s"]) <= hi:
        out.append(f"the clip is {float(plan['duration_s']):.1f} s; {name} runs {lo}–{hi} s")
    if len(plan["live"].get("trims") or []) > s["trims"]:
        out.append(f"{len(plan['live']['trims'])} trims inside the clip; {name} allows {s['trims']}")
    if plan.get("mode") != "full_take" or any(plan.get(k) for k in ("broll", "opener", "data_card", "drop", "cuts")):
        out.append(f"{name} plays the clip whole, without B-roll, cuts or cards")
    if lift:
        if words:
            out.append(f"{name} has no captions, and this clip has a transcript")
        if reps is None or reps < s["completed_reps"][0]:
            out.append(f"{reps if reps is not None else 'no'} completed reps; {name} needs {s['completed_reps'][0]}")
        return out
    wide = [g for g in shown_captions(plan, man) if lines_of(g, CAPTION_PX, d["layout"]["uppercase_captions"]) > s["caption_lines"]]
    if not words:
        out.append(f"{name} captions speech, and nothing is said in this clip")
    if wide:
        out.append(f"a caption doesn't fit {s['caption_lines']} lines: \"{wide[0][:80]}\"")
    return out


def shown_captions(plan: dict, man: dict) -> list[str]:
    """The captions as the clip will show them: the transcript with the plan's corrections, in its caption groups."""
    fixed = {x["i"]: x["w"] for x in plan.get("fixes") or []}
    return caption_groups([dict(w, w=fixed.get(i, w["w"])) for i, w in enumerate((man.get("transcript") or {}).get("words") or [])])


def asked_format(texts: list[str]) -> tuple[str | None, str | None]:
    """(format key, problem) from "format: <name> v<N>" in people's words; ("one-off", None) for none on purpose."""
    got = list(dict.fromkeys((m[1].lower(), m[2]) for t in texts for m in ASKED.finditer(t or "")))
    if not got:
        return None, None
    if len(got) > 1:
        return None, "more than one format is named: " + ", ".join(f"{n} v{v}" if v else n for n, v in got)
    n, v = got[0]
    if n in ("one-off", "none"):
        return "one-off", None
    return (f"{n} v{v}", None) if v else (None, f"which version of format \"{n}\"? Versions are never picked for you")


def use_format(cfg: dict, key: str | None, plan: dict, man: dict, reps: int | None, fresh: bool = False) -> list[str]:
    """Fill the format's slots from this clip and record which version, digest and values the plan uses. Returns what
    stops it, all of it, so a plan is either complete or not made."""
    plan["flags"] = [x for x in plan.get("flags") or [] if not str(x).startswith("Format ")]
    plan.pop("format_use", None)
    if key in (None, "one-off"):
        if key:
            plan["flags"].append("Format none: a one-off, reviewed on its own")
        return []
    why = format_problem(cfg, key, fresh)
    if why:
        return [why]
    f = formats(cfg)[key]
    bad = format_misfit(f, plan, man, reps)
    if bad:
        return bad
    lift = plan["live"].get("lift")
    values = {"title": plan["title"], "platforms": plan["networks"], "duration_s": round(float(plan["duration_s"]), 2),
              "trims": len(plan["live"].get("trims") or []), "completed_reps": reps if lift else None,
              "captions": None if lift else common.digest(
                  [g.upper() if f["def"]["layout"]["uppercase_captions"] else g for g in shown_captions(plan, man)], 16)}
    plan["format_use"] = {"format": key, "digest": f["digest"], "values": values}
    plan["flags"].append(
        f"Format {key} (approved, digest {f['digest'][:12]}): same layout, captions and audio rules as its reference. "
        f"Different in this clip: title \"{values['title']}\"; {values['duration_s']} s; platforms {', '.join(values['platforms'])}; "
        f"{values['trims']} trim(s); " + (f"{reps} completed reps" if lift else "its own captions"))
    common.tally("formats reused")
    return []


# ---------- the run ----------

STEPS = {"received": step_transcribe, "transcribed": step_scan, "scanned": step_sets, "sets_checked": step_find,
         "found": step_batch}


def run(cfg: dict) -> None:
    with common.single_writer(cfg) as mine:
        if not mine:
            print("live: another production run is writing; this one leaves it to that run")
            return
        with common.ledger(cfg, "live"):
            work(cfg)
            if common.one_pass(cfg):
                from logbook import batch_done
                batch_done(cfg)


def work(cfg: dict) -> None:
    from logbook import blocked, trouble, trouble_cleared
    st = load(cfg)
    receive(cfg, st)
    save(cfg, st)
    deadline = time.time() + float(rules(cfg)["budget_min"]) * 60
    for sid, lv in sorted(st["lives"].items(), key=lambda kv: kv[1].get("received") or ""):
        while lv["status"] in STEPS and time.time() < deadline:
            stage = lv["status"]
            try:
                with common.purpose("discovery"):  # finding moments in the recording, before anyone decided anything
                    STEPS[stage](cfg, st, lv, deadline)
                trouble_cleared(cfg, sid, f"live {stage}")
            except model_policy.ModelPolicyHold as e:  # not a try or a failure: the live waits at this step
                print(f"live {short_name(lv)}: {stage} step waits: {e}")
                save(cfg, st)
                break
            except Exception as e:  # noqa: BLE001
                n = lv.setdefault("tries", {}).get(stage, 0) + 1
                lv["tries"][stage] = n
                lv["error"] = str(e)[-400:]
                print(f"live {short_name(lv)}: {stage} step failed (try {n} of {TRIES}): {str(e)[-300:]}")
                if n >= TRIES:
                    lv["status"] = "failed"
                    blocked(cfg, sid, f"Live {short_name(lv)} stopped at the {stage} step", str(e)[-600:], for_="creator",
                            contact_class="technical",
                            unblock="tell the creator: the cause needs a look; the live stays in workspace lives.")
                else:
                    trouble(cfg, sid, f"live {stage}", str(e)[-400:], for_="creator", contact_class="technical")
                save(cfg, st)
                break
            save(cfg, st)
            if lv["status"] == stage:  # out of time in a long step: carries on next run
                break
    with common.purpose("review"):  # acting on the reviewer's decisions
        n = decisions(cfg, st)
    save(cfg, st)
    print(f"LIVE_DECISIONS={n}")


def pending(cfg: dict) -> tuple[int, int]:
    """(lives with work to do now, batches waiting on the reviewer)."""
    import intake
    st = load(cfg)
    try:
        new = len(drive_listing(cfg))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:  # the watcher writes stderr to .live-pending.err
        print(f"live pending: {e}", file=sys.stderr)
        new = 0
    new += sum(1 for f in intake.videos(cfg["lives"]) if f.name not in st["names"]) if cfg["lives"].is_dir() else 0
    work = sum(1 for lv in st["lives"].values() if lv["status"] in STEPS)
    wait = sum(1 for lv in st["lives"].values() if lv["status"] == "batched")
    return new + work, wait


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["run", "pending", "setup-db"])
    ap.add_argument("--parent", help="setup-db: the Notion page to create the database under")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if a.cmd == "pending":
        print(*pending(cfg) if enabled(cfg) else (0, 0))
    elif a.cmd == "setup-db":
        print(setup_db(cfg, a.parent))
    elif enabled(cfg):
        run(cfg)
    else:
        print("live highlights are off for this profile (no \"live\" block or drive.lives)")


if __name__ == "__main__":
    main()

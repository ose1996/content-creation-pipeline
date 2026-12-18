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
               (the creator on camera, leading or clearly agreeing; no private chat on screen)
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


def ask(prompt: str, tools: str = "", timeout: int = 600) -> dict:
    from publish import json_in, run_claude
    return json_in(run_claude(prompt, tools=tools, timeout=timeout))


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
    for g in range(0, len(sh), k):
        if str(g) in scan["done"]:
            continue
        if time.time() > deadline:
            return
        group = sh[g:g + k]
        listing = "\n".join(f"- {p} (frames {(g + i) * PER_SHEET + 1}–{(g + i + 1) * PER_SHEET}, from "
                            f"{hms((g + i) * PER_SHEET * step)})" for i, p in enumerate(group))
        res = ask(common.speak(cfg, SCAN_PROMPT).format(sheets=listing, creator=common.creator(cfg), step=step),
                  tools="Read")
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
        res = ask(common.speak(cfg, SET_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a), step=step,
                                                     exercise=s["exercise"]), tools="Read", timeout=900)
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


SHOWN_PROMPT = """Read these images with the Read tool, in order:
{sheets}
Contact sheets from {creator}'s gym livestream, 16 frames each in reading order, one frame every {step:g} s from
{t0} to {t1}. """ + WHO + """ In this stretch he's meant to be {what}.
Answer like a strict editor:
- on_camera: is he clearly in frame for most of it?
- focus: "him" (he's the center), "exchange" (he's in a conversation and visibly part of it), or "other" (someone
  else is the subject; he's in the background, silently listening, or not shown)
- private_chat: is a phone or screen with readable private messages or chat shown?
- shown: one short line on how he's shown (e.g. "talking to camera at the squat rack")
Reply with only JSON: {{"on_camera": true, "focus": "him", "private_chat": false, "shown": "..."}}"""


def look(cfg: dict, lv: dict, a: float, b: float, what: str, tag: str) -> dict:
    """The footage of a spoken moment, seen: is the creator on camera and the focus (or visibly part of the exchange),
    and is no private chat on screen. Up to two contact sheets across the range."""
    step = max(2.0, (b - a) / 32)
    d = work_dir(cfg, lv["sid"]) / "look"
    d.mkdir(exist_ok=True)
    key = hashlib.sha1(f"{a:.2f}-{b:.2f}".encode()).hexdigest()[:8]
    sh = sheets(Path(lv["local"]), a, b, 1 / step, d, f"{tag}_{key}")[:2]
    listing = "\n".join(f"- {p}" for p in sh)
    return ask(common.speak(cfg, SHOWN_PROMPT).format(sheets=listing, creator=common.creator(cfg), step=step,
                                                     t0=hms(a), t1=hms(b), what=what), tools="Read")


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
        return c, None
    try:
        a, b = float(c["start"]), float(c["end"])
    except (TypeError, ValueError):
        return c, "no exact start and end"
    if not 0 <= a < b <= dur + 0.5:
        return c, f"the range {hms(a)}–{hms(b)} isn't inside the live"
    if c["kind"] == "Voiceover idea":
        c["start"], c["end"], c["trims"] = round(a, 2), round(b, 2), []
        return c, None
    a, b, notes = word_safe(words, a, min(b, dur), float(lr["breathe_s"]))
    c["notes"] += notes
    if "no speech in this range" in notes:
        return c, "no speech in this range"
    c["start"], c["end"] = a, b
    c["trims"], no = safe_trims(words, a, b, c.get("trims") or [])
    c["notes"] += no
    return c, None


def overlap(x: dict, y: dict) -> float:
    return max(0.0, min(x["end"], y["end"]) - max(x["start"], y["start"]))


def step_find(cfg: dict, st: dict, lv: dict, deadline: float) -> None:
    lr = rules(cfg)
    lv["finding_started"] = now()
    save(cfg, st)
    man = manifest(cfg, lv["sid"]) or {}
    words = (man.get("transcript") or {}).get("words") or []
    res = ask(common.speak(cfg, FIND_PROMPT).format(
        creator=common.creator(cfg), file=short_name(lv), dur=hms(lv["duration_s"]), rules=lr["rules"] or "(none)",
        transcript=transcript_text(words)[:180000], sets=sets_text(lv, int(lr["min_reps"])),
        max=int(lr["max_candidates"])), timeout=1200)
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
        if v.get("private_chat"):
            banked.append(dict(c, reason="private chat is readable on screen"))
        elif not v.get("on_camera") or v.get("focus") == "other":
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
    print(f"live {short_name(lv)}: {len(final)} candidate(s), {len(banked)} banked")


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
    "Status": {"select": {"options": [{"name": n} for n in ("Waiting on Dot", "Banked by production", "Reworking",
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
    props = json.loads(json.dumps(DB_PROPS).replace("Waiting on Dot", waiting(cfg)))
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
    if c.get("reason"):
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
            r = notion_api.create_page(cfg, db, row_props(cfg, lv, c, banked), row_body(cfg, lv, c))
            rows[c["id"]] = r["id"]
            save(cfg, st)
    n, b = len(lv.get("candidates") or []), len(lv.get("banked") or [])
    view = rules(cfg).get("view")
    emit(cfg, lv["sid"], "Question", f"Live highlights to review: {short_name(lv)}",
         f"{n} candidate(s) and {b} moment(s) banked by production, each with its reason, in Live candidates under "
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
                    for_="creator")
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
    res = ask(common.speak(cfg, REWORK_PROMPT).format(
        reviewer=common.reviewer(cfg), creator=common.creator(cfg), rules=lr["rules"] or "(none)",
        version=c.get("version") or 1, cand=json.dumps(cand, ensure_ascii=False), decision=dec, why=why or "(none given)",
        transcript=transcript_text(words, max(0.0, a - 120), b + 120), sets=sets_text(lv, int(lr["min_reps"]))))
    new, problem = None, res.get("cannot")
    if not problem and isinstance(res.get("candidate"), dict):
        new, problem = check_candidate(cfg, lv, res["candidate"], words)
        if not problem and new["kind"] not in ("Lift", "Voiceover idea"):
            v = look(cfg, lv, new["start"], new["end"], new.get("shown") or "talking", "r")
            new["shown"] = v.get("shown") or new.get("shown")
            if v.get("private_chat"):
                problem = "private chat is readable on screen"
            elif not v.get("on_camera") or v.get("focus") == "other":
                problem = "he isn't the focus on camera there"
    ver = int(c.get("version") or 1)
    if problem or not new:
        notion_api.append_text(cfg, pg["id"], f"Rework of version {ver} not made", [
            f"{common.reviewer(cfg)} asked: {dec}: {why or '(no reason given)'}",
            f"Not possible within the rules: {problem or 'no new version came back'}.",
            f"Version {ver} above still stands: set Keep (if it was proposed), Bank, or Rework with a different why."])
        notion_api.write(cfg, f"pages/{pg['id']}", {"properties": {"Decision": {"select": None}}})
        c.setdefault("notes", []).append(f"rework asked ({why}) not possible: {problem}")
        return
    new.update(id=c["id"], version=ver + 1, history=(c.get("history") or []) + [
        {k: c.get(k) for k in ("version", "start", "end", "title", "trims", "reason")} | {"asked": f"{dec}: {why}"}])
    new["changes"] = str(res.get("changes") or "")[:300]
    for k in list(c):
        if k != "handled":
            c.pop(k)
    c.update(new)
    if c.get("reason") is not None:
        c.pop("reason", None)
    notion_api.append_text(cfg, pg["id"], f"Version {c['version']} (rework: {why or dec})",
                           ([f"Changes: {c['changes']}"] if c.get("changes") else []) + row_body(cfg, lv, c))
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
    res = ask(common.speak(cfg, REPS_PROMPT).format(sheets=listing, creator=common.creator(cfg),
                                                  exercise=c.get("exercise") or "a lift"), tools="Read", timeout=900)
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
    res = ask(common.speak(cfg, END_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a), step=step,
                                                 exercise=c.get("exercise") or "a lift"), tools="Read", timeout=600)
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
    res = ask(common.speak(cfg, VERIFY_PROMPT).format(sheets=listing, creator=common.creator(cfg), t0=hms(a),
                                                    t1=hms(end), step=step, exercise=c.get("exercise") or "a lift"),
              tools="Read", timeout=900)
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


def check_ends(cfg: dict, src: Path, a: float, b: float, dur: float) -> tuple[float, float, list[str]]:
    """A spoken clip's start and end, checked against fresh word times from the live's audio around each end.
    The start moves earlier only if it cuts into the clip's own first words (a word running straight on into the
    next); the end runs on to the end of the sentence
    plus a breath (word_safe's rule) and never moves earlier. Returns (start, end, what changed)."""
    breathe = float(rules(cfg)["breathe_s"])
    notes = []
    ws = window_words(cfg, src, max(0.0, a - 6), min(dur, a + 6))
    inw = next((w for w in ws if w["start"] + 0.03 < a < w["end"] - 0.03), None)
    nxt = ws[ws.index(inw) + 1] if inw and ws.index(inw) + 1 < len(ws) else None
    if inw and nxt and nxt["start"] - inw["end"] < 0.3:  # the clip's own first word is cut: start before it
        # (a word followed by a pause is the end of the thought before; the plan starts on the first kept word)
        i = ws.index(inw)
        prev = ws[i - 1]["end"] if i else max(0.0, a - 6)
        new_a = round(max(inw["start"] - 0.25, (prev + inw["start"]) / 2, 0.0), 2)
        notes.append(f"start moved from {hms(a)} to {hms(new_a)}: it fell inside \"{inw['w']}\" in the live's audio")
        a = new_a
    we = window_words(cfg, src, max(0.0, b - 8), min(dur, b + 12))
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


# ---------- the run ----------

STEPS = {"received": step_transcribe, "transcribed": step_scan, "scanned": step_sets, "sets_checked": step_find,
         "found": step_batch}


def run(cfg: dict) -> None:
    from logbook import blocked, trouble, trouble_cleared
    st = load(cfg)
    receive(cfg, st)
    save(cfg, st)
    deadline = time.time() + float(rules(cfg)["budget_min"]) * 60
    for sid, lv in sorted(st["lives"].items(), key=lambda kv: kv[1].get("received") or ""):
        while lv["status"] in STEPS and time.time() < deadline:
            stage = lv["status"]
            try:
                STEPS[stage](cfg, st, lv, deadline)
                trouble_cleared(cfg, sid, f"live {stage}")
            except Exception as e:  # noqa: BLE001
                n = lv.setdefault("tries", {}).get(stage, 0) + 1
                lv["tries"][stage] = n
                lv["error"] = str(e)[-400:]
                print(f"live {short_name(lv)}: {stage} step failed (try {n} of {TRIES}): {str(e)[-300:]}")
                if n >= TRIES:
                    lv["status"] = "failed"
                    blocked(cfg, sid, f"Live {short_name(lv)} stopped at the {stage} step", str(e)[-600:], for_="creator",
                            unblock="tell the creator: the cause needs a look; the live stays in workspace lives.")
                else:
                    trouble(cfg, sid, f"live {stage}", str(e)[-400:], for_="creator")
                save(cfg, st)
                break
            save(cfg, st)
            if lv["status"] == stage:  # out of time in a long step: carries on next run
                break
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

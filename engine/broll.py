#!/usr/bin/env python3
"""B-roll indexer: tag new clips in DRIVE_ROOT/<broll.drive_folder> into data/broll-library.json, so the cut planner
(cuts.py) can use them. Founder rule (pipeline.json broll.role): B-roll is checked for usable stretches and chopped
into tagged segments when uploaded; a post is only put together when a talking head arrives.

For each new video: copy it to broll-cache (the renderer reads it from there), read its length and capture time, cut
timed contact sheets, and ask the model for the library entry: exercise, outfit, shirtless (and view), and each usable
stretch (a workout set from the unrack or first movement through the last rep and re-rack; for shirtless footage the usable poses). Code checks every time against the clip and drops what doesn't fit.
A file still growing waits for the next run; a failure is retried (5 min, 30 min) and after 3 tries goes to the
Production log for the creator. Photos aren't tagged here. With RCLONE_REMOTE set, Drive is listed and read through rclone:
under launchd macOS refuses the watcher most Drive folders on the Mac.

Usage: python3 engine/broll.py <pipeline> index      tag what's new (watch.sh runs this before scripting)
       python3 engine/broll.py <pipeline> pending    how many clips are waiting
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import locker_room  # noqa: E402
import model_policy  # noqa: E402
from common import pipeline  # noqa: E402

VIDEO_EXT = {".mov", ".mp4", ".m4v"}
BACKOFF_MIN = [5, 30]
MAX_TRIES = 3
COLS, ROWS = 5, 4  # frames per contact sheet: COLS x ROWS, left to right, top to bottom
MAX_FRAMES = 240
MIN_SEG_S = 2.0  # shorter stretches aren't usable shots

SHIRTLESS_RULE = """- Shirtless footage (the creator with no top on): give separate entries for a front view and a back view if both
  are shown, with view "front" or "back".
"""
TAG_PROMPT = """You are tagging one B-roll clip for {display}'s video library. About the creator: {creator}

File: {name} ({dur:.1f} s long). Frames from it are in these contact-sheet images, read in order:
{sheets}
Each sheet is a grid of {cols} columns x {rows} rows read left to right, top to bottom. Frame k (counting from 0
across all sheets) is at {step:g} s x k into the clip, so cell (row r, column c) of sheet s (from 0) is at
{step:g} x (s x {per} + r x {cols} + c) seconds. Blank cells after the last frame mean the clip has ended.

Rules from the creator:
- Workout footage: {workout}
- One exercise per clip entry; if the clip has several sets, give each set its own segment.
- Other people: {people}
{shirtless_rule}- Times are seconds into the clip, to the nearest {step:g} s. Put a set's start on the first frame of real movement
  and its end on the frame after the last rep (or the re-rack), never mid-rep. Don't guess: if you can't tell where a
  set starts or ends, leave it out and say why in excluded.
- outfit: garment types and colours (e.g. "black sleeveless top, grey sweatpants"){shirtless_outfit}.
- exercise: the movement and equipment, e.g. "chest-supported T-bar row (Hoist machine)"; null for non-workout clips.
{scenes_rule}- Nothing usable (camera blocked, only walking or resting): segments [] and say why in excluded.
{tag_notes}
What he said on camera the same day (his names for the lifts he did; use them when the footage matches, but don't
name a lift just because he mentioned it):
{said}

Corrections the creator made to earlier tags (don't repeat these mistakes):
{fixes}

Reply with only JSON:
{{"entries": [{{{view_key}"exercise": "..." | null, "outfit": "..."{shirtless_key},
  "segments": [{{"in": 0.0, "out": 0.0, "kind": "what this stretch shows, e.g. 'T-bar row set 1, first pull to last rep'"}}],
  "excluded": [{{"in": 0.0, "out": 0.0, "why": "..."}}]}}]}}"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def library_path(cfg: dict) -> Path:
    return cfg["data"] / "broll-library.json"


def state_path(cfg: dict) -> Path:
    return cfg["data"] / "broll-index.json"


def load_json(p: Path, default: dict) -> dict:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def save_json(p: Path, data: dict) -> None:
    """Write atomically: the planner may read the library at any moment."""
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, p)


def folder(cfg: dict) -> Path | None:
    """The pipeline's Drive B-roll folder; None when the pipeline has no B-roll or no Drive."""
    from autoedit import broll_dir
    if not cfg.get("broll") or not cfg["env"].get("DRIVE_ROOT"):
        return None
    return broll_dir(cfg)


def known(cfg: dict) -> set[str]:
    """Files the library already has (any view of them)."""
    lib = load_json(library_path(cfg), {"clips": []})
    return {c["file"].split("#")[0] for c in lib.get("clips", []) if c.get("file")}


LIST_EVERY_S = 300  # how often the Drive folder is listed through rclone (pending runs every minute)


def rclone() -> str:
    import shutil
    return shutil.which("rclone") or "/usr/local/bin/rclone"


def remote_path(cfg: dict, name: str = "") -> str | None:
    """rclone path of the B-roll folder (or a file in it), when RCLONE_REMOTE is set. Under launchd macOS refuses the
    watcher a listing of most Drive folders on the Mac (Operation not permitted), so Drive is read through rclone."""
    remote = cfg["env"].get("RCLONE_REMOTE")
    if not remote:
        return None
    rel = (cfg.get("broll") or {}).get("drive_folder") or "B-roll"
    return f"{remote}:{rel}" + (f"/{name}" if name else "")


def listing(cfg: dict, fresh: bool = False) -> list[dict]:
    """[{name, size}] of files at the top of the B-roll folder (not subfolders such as Archive): through rclone (cached
    for LIST_EVERY_S unless fresh), or the folder on the Mac when there's no rclone remote."""
    rp = remote_path(cfg)
    if not rp:
        d = folder(cfg)
        return [{"name": f.name, "size": f.stat().st_size} for f in sorted(d.iterdir()) if f.is_file()] \
            if d and d.is_dir() else []
    cache = cfg["data"] / "broll-listing.json"
    old = load_json(cache, {})
    if not fresh and old.get("at") and (now() - datetime.fromisoformat(old["at"])).total_seconds() < LIST_EVERY_S:
        return old.get("files", [])
    r = subprocess.run([rclone(), "lsjson", rp, "--files-only", "--no-mimetype", "--no-modtime"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode:
        raise RuntimeError("rclone couldn't list the B-roll folder: " + (r.stderr or r.stdout).strip()[-300:])
    files = [{"name": x["Name"], "size": int(x["Size"])} for x in json.loads(r.stdout or "[]")]
    save_json(cache, {"at": now().isoformat(timespec="seconds"), "files": files})
    return files


def candidates(cfg: dict, fresh: bool = False) -> list[dict]:
    return sorted((c for c in listing(cfg, fresh) if Path(c["name"]).suffix.lower() in VIDEO_EXT
                   and not c["name"].startswith(".")), key=lambda c: c["name"])


def download(cfg: dict, name: str, size: int, dest: Path) -> None:
    """Copy a B-roll file to dest (the renderer's cache): rclone when set up, otherwise from the Drive folder on the
    Mac (fetch.py downloads online-only files). Checked against the size Drive reports."""
    rp = remote_path(cfg, name)
    if rp:
        r = subprocess.run([rclone(), "copyto", rp, str(dest)], capture_output=True, text=True, timeout=1800)
    else:
        r = subprocess.run([sys.executable, str(Path(__file__).parent / "fetch.py"), str(folder(cfg) / name), str(dest)],
                           capture_output=True, text=True)
    if r.returncode or not dest.exists() or dest.stat().st_size != size:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"couldn't copy {name} from Drive: {(r.stderr or r.stdout or 'size mismatch').strip()[-200:]}")


def due(cfg: dict, st: dict) -> list[dict]:
    """New videos that are ready to tag: not in the library, not given up on, no retry pending, and the same size as
    at the last check (Drive has finished writing them)."""
    if not folder(cfg):
        return []
    have, out = known(cfg), []
    files = st.setdefault("files", {})
    for f in candidates(cfg, fresh=True):
        if f["name"] in have:
            continue
        rec = files.setdefault(f["name"], {})
        size = f["size"]
        if rec.get("bytes") != size:  # first sight, or still growing: wait for the next run
            rec.update(bytes=size)
            continue
        if rec.get("attempts", 0) >= MAX_TRIES:
            continue
        if rec.get("next_try") and datetime.fromisoformat(rec["next_try"]) > now():
            continue
        out.append(f)
    return out


def sample_step(dur: float) -> float:
    step = 0.5 if dur <= 60 else 1.0
    while dur / step > MAX_FRAMES:
        step *= 2
    return step


def sheets(cfg: dict, clip: Path, dur: float, work: Path) -> tuple[list[Path], float]:
    from autoedit import FFMPEG
    step = sample_step(dur)
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("sheet_*.jpg"):
        old.unlink()
    subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", str(clip), "-vf",
                    f"fps=1/{step},scale=240:-2,tile={COLS}x{ROWS}:padding=4:color=white",
                    "-start_number", "0", str(work / "sheet_%02d.jpg")], check=True)
    out = sorted(work.glob("sheet_*.jpg"))
    if not out:
        raise RuntimeError("no frames could be read from the clip")
    return out, step


FINE_STEP = 0.25
FINE_SPAN = 5.0  # seconds around each boundary: 20 frames = one sheet

REFINE_PROMPT = """You are tightening the start and end of usable stretches in one B-roll clip ({name}, {dur:.1f} s).
For each boundary below there's one contact sheet: a grid of {cols} columns x {rows} rows read left to right, top to
bottom, frames {fine:g} s apart, the first frame at the time given. Cell (row r, column c) is at
start + {fine:g} x (r x {cols} + c) seconds.

Rules: {workout}
A start goes on the first frame of real movement (the unrack or first pull), after any adjusting, sitting down,
lying down or grip setup. An end goes on the frame after the last rep finishes (or the re-rack), never mid-rep.
{shirtless_bound}
{items}

Reply with only JSON: {{"boundaries": [{{"id": "s0-in", "t": 0.0}}, ...]}} using the ids above. If a sheet doesn't show
the boundary clearly, give its rough time unchanged."""


def window_sheet(clip: Path, t0: float, out: Path) -> Path:
    from autoedit import FFMPEG
    subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{t0:.2f}", "-t", f"{FINE_SPAN:.2f}", "-i", str(clip),
                    "-vf", f"fps={1 / FINE_STEP:g},scale=240:-2,tile={COLS}x{ROWS}:padding=4:color=white",
                    "-frames:v", "1", str(out)], check=True)
    return out


def refine(cfg: dict, clip: Path, name: str, dur: float, entries: list[dict], work: Path, ask=None, pin=None) -> None:
    """Second look at FINE_STEP around each rough boundary; moves a boundary by at most FINE_SPAN, in place."""
    from publish import json_in, run_claude
    ask = ask or (lambda prompt: json_in(run_claude(prompt, tools="Read", timeout=600,
                                                    **({} if pin is None else {"pin": pin}))))
    items, where = [], {}
    for ei, e in enumerate(entries):
        for si, sg in enumerate(e["segments"]):
            for side in ("in", "out"):
                t = sg[side]
                t0 = max(0.0, min(dur - FINE_SPAN, t - (1.0 if side == "in" else 3.0)))
                key = f"e{ei}s{si}-{side}"
                img = window_sheet(clip, t0, work / f"fine_{key}.jpg")
                items.append(f"{key}: {'start' if side == 'in' else 'end'} of '{sg['kind']}', rough time {t:g} s; "
                             f"sheet {img} starts at {t0:.2f} s")
                where[key] = (sg, side, t0)
    if not items:
        return
    br = cfg.get("broll") or {}
    reply = ask(REFINE_PROMPT.format(name=name, dur=dur, cols=COLS, rows=ROWS, fine=FINE_STEP, items="\n".join(items),
                                     shirtless_bound=("Exclude other people and their reflections when the creator "
                                                      "is shirtless in a locker room.\n" if locker_room.enabled(cfg) else ""),
                                     workout=br.get("workout_shots", "a full set, no setup, walking or resting")))
    for b in reply.get("boundaries") or []:
        hit = where.get(str(b.get("id")))
        try:
            t = float(b.get("t"))
        except (TypeError, ValueError):
            continue
        if hit and hit[2] - 0.01 <= t <= hit[2] + FINE_SPAN + 0.01:  # only inside the sheet it was shown
            hit[0][hit[1]] = round(t, 2)
    for e in entries:  # a boundary pair that crossed or shrank too far is dropped
        e["segments"] = [sg for sg in e["segments"] if sg["out"] - sg["in"] >= MIN_SEG_S]


def clean(entries: list, name: str, dur: float, captured: str | None, physique: bool = True) -> list[dict]:
    """Model reply → library entries. Times are clamped to the clip; empty, reversed or too-short stretches dropped."""
    out, views = [], set()
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        view = e.get("view") if e.get("view") in ("front", "back") else None
        shirtless = bool(e.get("shirtless")) and physique  # a profile without the physique opener has none
        segs = []
        for s in e.get("segments") or []:
            try:
                a, b = max(0.0, float(s["in"])), min(dur, float(s["out"]))
            except (KeyError, TypeError, ValueError):
                continue
            if b - a >= MIN_SEG_S:
                segs.append({"in": round(a, 2), "out": round(b, 2), "kind": str(s.get("kind") or "")[:160]})
        segs.sort(key=lambda s: s["in"])
        segs = [s for i, s in enumerate(segs) if not i or s["in"] >= segs[i - 1]["out"]]  # no overlapping stretches
        people = str(e.get("people_check") or "").strip()
        key = view if shirtless else None
        if key in views:  # one entry per view
            continue
        views.add(key)
        file = name if not out else f"{name}#{view or len(out)}"
        ent = {"file": file, "captured": captured, "duration_s": round(dur, 2),
               "exercise": e.get("exercise") or None, "outfit": str(e.get("outfit") or "")[:120],
               "shirtless": shirtless, "segments": segs,
               "excluded": [x for x in (e.get("excluded") or []) if isinstance(x, dict)][:12]}
        if shirtless:
            ent["view"] = view or "front"
            ent["people_check"] = people[:300]
            w = re.search(r"(?<![\d_])(\d{2,3}(?:\.\d)?)(?![\d])", Path(name).stem)  # 'front 185' → 185
            ent["weight_source"] = (f"file name '{name}' ({w[1]} lb)" if w
                                    else "no weight in the file name: the label shows none")
        ent["indexed"] = {"by": "broll.py", "at": now().isoformat(timespec="seconds")}
        out.append(ent)
    return out


def same_day_words(cfg: dict, captured: str | None, per: int = 1500, total: int = 4500) -> str:
    """Transcripts of talking heads filmed the same local day as the clip: his own names for the lifts."""
    import sqlite3
    from cuts import local_date
    day, db = local_date(captured), cfg["data"] / "studio.db"
    if not day or not db.exists():
        return "(none)"
    con = sqlite3.connect(db)
    try:
        rows = con.execute("select filename, created, transcript from sources where transcript is not null").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    out = [f"{re.sub(r'^drive_[^_]*_[^_]*_', '', fn)}: {(tx or '')[:per]}" for fn, cr, tx in sorted(rows, key=lambda r: r[1] or "")
           if local_date(cr) == day and (tx or "").strip()]
    return "\n".join(out)[:total] or "(none)"


def fixes_path(cfg: dict) -> Path:
    return cfg["data"] / "broll-corrections.json"


def past_fixes(cfg: dict, n: int = 15) -> str:
    fx = load_json(fixes_path(cfg), {"fixes": []}).get("fixes", [])[-n:]
    return "\n".join(f"- {f['file']}: {f['field']} was \"{f['was']}\", is \"{f['now']}\"" for f in fx) or "(none)"


def scenes_rule(scenes: dict) -> str:
    """The profile's non-lift footage tags (broll.scenes: tag → what counts) as a tagging rule; "" when none."""
    if not scenes:
        return ""
    return ("- Non-lift footage he uses too: when the clip shows one of these, start exercise with the exact tag, then a "
            "colon and a short description (e.g. \"" + next(iter(scenes)) + ": …\"). Its usable stretches are steady, "
            "in-focus shots of it (kind says what each shows); walking or moving counts when the tag is about it. Tags: "
            + "; ".join(f"{k} ({v})" if v else k for k, v in scenes.items()) + ".\n")


def tag(cfg: dict, f: dict) -> list[dict]:
    from ingest import probe
    from publish import CLAUDE, json_in, run_claude
    name = f["name"]
    pin = model_policy.choose(cfg, "broll-tag-refine", CLAUDE)  # one choice for both looks, before any work
    pinned = {} if pin is None else {"pin": pin}
    cache = cfg["data"].parent / "broll-cache" / name  # where the renderer (autoedit.broll_clip) reads it
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists() or cache.stat().st_size != f["size"]:
        download(cfg, name, f["size"], cache)
    meta = probe(cache)
    if not meta["duration_s"]:
        raise RuntimeError("not a readable video")
    shots, step = sheets(cfg, cache, meta["duration_s"], cfg["data"] / "broll-index" / Path(name).stem)
    br = cfg.get("broll") or {}
    tag_notes = br.get("tag_notes") or []
    prompt = common.speak(cfg, TAG_PROMPT).format(
        shirtless_rule=common.physique(cfg, common.speak(cfg, SHIRTLESS_RULE)),
        view_key=common.physique(cfg, '"view": null | "front" | "back", '),
        shirtless_key=common.physique(cfg, ', "shirtless": true | false'), shirtless_outfit=common.physique(cfg, ', or "shirtless, <bottoms>"'),
        tag_notes="".join(f"- {n}\n" for n in ([tag_notes] if isinstance(tag_notes, str) else tag_notes)),
        scenes_rule=scenes_rule(br.get("scenes") or {}),
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""), name=name,
        dur=meta["duration_s"], sheets="\n".join(str(s) for s in shots), cols=COLS, rows=ROWS, per=COLS * ROWS,
        step=step, workout=br.get("workout_shots", "a full set, unrack to re-rack, no setup, walking or resting"),
        people=br.get("no_other_people", "allowed") if locker_room.enabled(cfg) else "allowed",
        said=same_day_words(cfg, meta.get("created")), fixes=past_fixes(cfg))
    reply = json_in(run_claude(prompt, tools="Read", timeout=600, **pinned))
    entries = clean(reply.get("entries"), name, meta["duration_s"], meta.get("created"), common.physique_on(cfg))
    if not entries:
        raise RuntimeError("the reply had no library entry")
    refine(cfg, cache, name, meta["duration_s"], entries, cfg["data"] / "broll-index" / Path(name).stem, **pinned)
    if locker_room.enabled(cfg):
        for entry in entries:
            entry["segments"] = [segment for segment in entry["segments"]
                                 if locker_room.check(cfg, cache, segment["in"], segment["out"])[0] is True]
    return entries


def index(cfg: dict, tagger=None) -> dict:
    tagger = tagger or tag
    st = load_json(state_path(cfg), {"files": {}})
    todo = due(cfg, st)
    save_json(state_path(cfg), st)
    res, tagged = {"INDEXED": 0, "FAILED": 0, "GAVE_UP": 0}, []
    for f in todo:
        name = f["name"]
        rec = st["files"][name]
        print(f"broll {name}", flush=True)
        try:
            entries = tagger(cfg, f)
        except model_policy.ModelPolicyHold as e:  # not a try: no count, backoff or give-up; the other clips go on
            print(f"  {e}; not tagged, the clip stays waiting")
            continue
        except Exception as e:  # noqa: BLE001
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["error"] = str(e)[-400:]
            if rec["attempts"] >= MAX_TRIES:
                res["GAVE_UP"] += 1
                print(f"  BROLL_GAVE_UP after {rec['attempts']} tries: {rec['error'][-200:]}")
                from logbook import emit
                emit(cfg, f"broll:{name}", "Question", f"Couldn't tag B-roll {name}",
                     f"Production tried {rec['attempts']} times and stopped. Last error: {rec['error'][-300:]}. The "
                     "planner can't use this clip until it's tagged. Fix the cause and reply here; nothing else "
                     "happens to it meanwhile.", status="Open", for_="creator", contact_class="technical")
            else:
                rec["next_try"] = (now() + timedelta(minutes=BACKOFF_MIN[rec["attempts"] - 1])).isoformat(timespec="seconds")
                res["FAILED"] += 1
                print(f"  BROLL_FAILED (try {rec['attempts']} of {MAX_TRIES}): {rec['error'][-200:]}")
            save_json(state_path(cfg), st)
            continue
        lib = load_json(library_path(cfg), {"clips": []})  # re-read: keep anything written meanwhile
        lib.setdefault("clips", []).extend(entries)
        save_json(library_path(cfg), lib)
        rec.update(done=now().isoformat(timespec="seconds"), error=None, next_try=None)
        save_json(state_path(cfg), st)
        res["INDEXED"] += 1
        tagged += entries
        for e in entries:
            print(f"  {e['file']}: {e.get('exercise') or e.get('outfit')} · "
                  f"{len(e['segments'])} usable stretch(es) {[(s['in'], s['out']) for s in e['segments']]}")
    if tagged:
        report(cfg, tagged)
    for k, v in res.items():
        print(f"BROLL_{k}={v}")
    return res


def describe(e: dict) -> str:
    what = e.get("exercise") or e.get("outfit") or "?"
    if e.get("shirtless"):
        what = f"shirtless, {e.get('view') or 'front'} view; {e.get('weight_source', '')}"
    secs = ", ".join(f"{s['in']:g}–{s['out']:g} s" for s in e["segments"]) or "nothing usable"
    return f"{e['file']}: {what} · outfit {e.get('outfit') or '?'} · {secs}"


def report(cfg: dict, entries: list[dict]) -> None:
    """One Production log row per batch, so the creator or the reviewer can correct a tag by replying."""
    from logbook import emit
    emit(cfg, "broll", "Question", f"Check B-roll tags: {len(entries)} new",
         "Production tagged new B-roll for the planner:\n" + "\n".join(describe(e) for e in entries)
         + "\nReply with any correction (for example \"IMG_0245 is a rack pull\", \"IMG_0250 is unusable\", "
         "\"IMG_0247 outfit: sage t-shirt\"). If they're right, close this row. A new row for Production starting "
         "\"B-roll:\" also corrects any clip.", status="Open", for_="Everyone")


CORRECT_PROMPT = """You are updating a B-roll library from a correction the creator or the reviewer wrote.

Library entries (file · exercise · outfit · shirtless):
{entries}

Correction: {text}

Map it to changes on the files above (use the exact file names; "0245" means IMG_0245.MOV). Only change what the
correction says. Fields: exercise (the lift, as precise as the correction; for non-lift footage its tag, a colon
and a short description), outfit, shirtless (true/false), unusable
(true if the clip shouldn't be used at all). Reply with only JSON:
{{"changes": [{{"file": "IMG_0245.MOV", "exercise": "rack pull"}}], "unclear": "what you couldn't map, or empty"}}"""


def apply_corrections(cfg: dict, text: str, ask=None) -> str:
    """A reply on a "Check B-roll tags" row, or a "B-roll:" row, → library changes made by code. Returns the note
    for the row. Every change is remembered and shown to the tagger next time."""
    from publish import json_in, run_claude
    ask = ask or (lambda prompt: json_in(run_claude(prompt, timeout=300)))
    lib = load_json(library_path(cfg), {"clips": []})
    clips = lib.get("clips", [])
    listing_txt = "\n".join(f"{c['file']} · {c.get('exercise')} · {c.get('outfit')} · {bool(c.get('shirtless'))}"
                             for c in clips if not c.get("archived"))
    res = ask(CORRECT_PROMPT.format(entries=listing_txt, text=text.strip()[:1500]))
    fx = load_json(fixes_path(cfg), {"fixes": []})
    done = []
    for ch in res.get("changes") or []:
        base = str(ch.get("file") or "").split("#")[0]
        hits = [c for c in clips if c["file"].split("#")[0] == base]
        if not hits:
            continue
        for field in ("exercise", "outfit", "shirtless", "unusable"):
            if field not in ch or ch[field] in (None, ""):
                continue
            for c in hits:
                if field == "unusable":
                    if not ch[field]:
                        continue
                    was, c["segments"], now_v = f"{len(c['segments'])} usable stretch(es)", [], "unusable"
                elif field == "shirtless":
                    if c.get("shirtless") == bool(ch[field]):
                        continue
                    was, c["shirtless"], now_v = c.get("shirtless"), bool(ch[field]), bool(ch[field])
                else:
                    if c.get(field) == str(ch[field]):
                        continue
                    was, c[field], now_v = c.get(field), str(ch[field])[:160], str(ch[field])[:160]
                c["corrected"] = {"at": now().isoformat(timespec="seconds"), "note": text.strip()[:300]}
                fx.setdefault("fixes", []).append({"file": c["file"], "field": field, "was": str(was), "now": str(now_v),
                                                   "at": now().isoformat(timespec="seconds")})
                done.append(f"{c['file']} {field} → {now_v}")
    if done:
        save_json(library_path(cfg), lib)
        save_json(fixes_path(cfg), fx)
    note = ("Updated the B-roll library: " + "; ".join(done) + ".") if done else "Nothing changed in the B-roll library."
    if (res.get("unclear") or "").strip():
        note += f" Not understood: {res['unclear'].strip()[:200]}. Write it again as a new row for Production starting \"B-roll:\"."
    return note


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["index", "pending"])
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if a.cmd == "index":
        index(cfg)
    else:
        print(pending(cfg))


def pending(cfg: dict) -> int:
    """Read-only count for watch.sh: new clips not given up on and with no retry waiting (a size seen for the first
    time counts, so the next index run records it)."""
    if not folder(cfg):
        return 0
    try:  # held clips aren't due: watch.sh makes scripts wait for due ones, and a hold stops only its own task
        from publish import CLAUDE
        model_policy.choose(cfg, "broll-tag-refine", CLAUDE)
    except model_policy.ModelPolicyHold:
        return 0
    st = load_json(state_path(cfg), {"files": {}}).get("files", {})
    have, n = known(cfg), 0
    for f in candidates(cfg):
        if f["name"] in have:
            continue
        rec = st.get(f["name"]) or {}
        if rec.get("attempts", 0) >= MAX_TRIES:
            continue
        if rec.get("next_try") and rec.get("bytes") == f["size"] and datetime.fromisoformat(rec["next_try"]) > now():
            continue
        n += 1
    return n


if __name__ == "__main__":
    main()

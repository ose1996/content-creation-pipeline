#!/usr/bin/env python3
"""Voiceover-first posts: the creator records one complete read of a card's script; production pairs it with existing footage.

The script and shot notes live on the content-calendar card, under a heading that starts "New voiceover" or "Read
this" (an "Earlier draft … don't record" section never counts). Nothing here rewrites the story: the read plays whole,
at the creator's own pace, from its first word through the sign-off and a natural beat after it. No length target, no time cap,
no pause removal, no splitting, no ending trim.

  receive    copy each new recording from the Drive voiceover folder (pipeline.json voiceover.drive_folder) to this
             Mac, check the copy, and only then move the untouched original to the folder's Processed subfolder.
             Voice Memos (.m4a) and phone videos (.mov/.mp4/.m4v) are both narration; of a video only its first audio
             track is used, never its picture.
  match      transcribe each take (Whisper) and match it to ONE card: by the card title in the file name, or by the
             card's exact hook spoken at the start. No match, two candidates, a title that points at one card and a
             hook at another, or two takes for one card: logged for the creator, nothing combined, nothing guessed.
  plan       one plan per matched take, from the card, the take and the B-roll library, by fixed code: the voice
             range, the cut from the physique opener to the workout (when the full hook has been heard), the label
             (confirmed height + that capture's weight only), the workout shots (classified by exercise; the whole
             working set when it fits, else its uninterrupted ending through the final rep; nothing reused), and the
             captions (what the creator actually says). The Notion review is generated from that same plan, with its hash.
             Anything that can't be done (missing footage, an unconfirmed label, a bystander) is a blocker: logged
             exactly, and the plan is not posted.
  check      a posted plan is rendered only when its card says Approved for exactly that version, the card's read
             hasn't changed since, and the card shows the posted plan's hash. The export is checked at normal speed
             (captions vs what's heard, the full ending, the voice untouched). It goes to Drive Ready with its link on
             the card; the creator's sign-off on the finished file and the separate Publish decision stay as they are.
  metricool  each take's current render goes into the drafts table as "ready", so publish.py puts it in Metricool
             as unpublished drafts (one per platform, captions from the card). A newer version of a take that is
             already there swaps the video inside the existing drafts (revise.swap_into_metricool).

Usage: voiceover.py <pipeline> run [--no-post] [--no-render]  |  pending
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import locker_room  # noqa: E402
from frame_coverage import QAError  # noqa: E402
from common import pipeline  # noqa: E402
from ingest import FFMPEG, WHISPER, WHISPER_DIR, source_id, transcribe as whisper  # noqa: E402
import notion_api  # noqa: E402
import preview_delivery  # noqa: E402

AUDIO_EXT = {".m4a"}
VIDEO_EXT = {".mov", ".mp4", ".m4v"}
STILL_EXT = {".jpg", ".jpeg", ".png", ".heic"}
READ_HEAD = re.compile(r"^\s*((new|current) voiceover|voiceover\b|read this)", re.I)
SKIP_HEAD = re.compile(r"reference only|don.?t record|do not record|earlier draft|set aside", re.I)
# "Voiceover source and match", "Voiceover recording", "Voiceover plan v2", "Voiceover notes": about the read, not the read
NOT_SCRIPT = re.compile(r"\b(source|match(?:ing)?|recordings?|notes?|plans?|review)\b", re.I)
SHOT_HEAD = re.compile(r"\bshot|footage", re.I)
PLAN_HEAD = re.compile(r"\s*Template:", re.I)  # production's own posted plan sections are never the card's shot notes
WAITING = ("unmatched", "ambiguous")  # no clear card yet: matched again whenever the cards change, for as long as it takes
MOVABLE = ("matched", "blocked", "posted", "planned")  # not rendered yet: may move to the card whose hook fits
PLAN_RULES = "11"    # bump when the planning rules change: blocked takes are planned again
FADE_S = 0.5         # physique and opener shots cross-fade into the next shot (FADE = 15 frames in Short.tsx)
END_BEAT = 1.0        # natural beat kept after the sign-off (never into further speech)
LEAD_IN = 0.25        # breath before the first word
UNUSABLE_DEFAULT = (r"talk|selfie|camera|phone|blocked|empty|rest\b|resting|walking (?:off|away|back|to the)|"
                    r"walks|unstrap|lets go|bystander|person")

# Everything below is the profile's (pipeline.json "voiceover"), set by configure(cfg). These defaults are generic:
# matching on the hook, no footage classes or templates, no slowed or extended footage, no physique opener or label.
HOOK_MIN = 0.80       # matching.hook_min: how alike the start of the take must be to a card's hook (close, not exact)
HOOK_LEAD = 0.15      # matching.hook_lead: the best card must beat every other card by this much, or production asks
HOOK_PREAMBLE = 6     # matching.preamble_words: words the take may start with before the hook ("okay, take two")
TEST_CARD = re.compile(r"^\s*\\?\[test\\?\]", re.I)  # matching.test_prefix: such cards never get a real recording
FAMILIES: dict = {}   # footage.classes: class → patterns; footage is paired with the read only within the class it names
PARENT: dict = {}     # footage.parents: a specific class → its general class ("hammer curl" → "curl")
SLOW_MIN = 1.0        # footage.slow_min: slowest a clip may play when there isn't enough footage for a line (1 = never)
LEAD_MAX = 0.0        # footage.lead_max_s: seconds of setup before a set that may be shown when a line needs more picture
TAIL_MAX = 0.0        # footage.tail_max_s: seconds of set-down after a set, likewise
UNUSABLE = re.compile(UNUSABLE_DEFAULT, re.I)  # footage.unusable: excluded stretches never shown, by their reason
TEMPLATES: dict = {}  # templates: id → {name, beats: [[id, description], ...]}
FACE_FIRST: set = set()  # face_first: template ids that are face to camera, never a voiceover
SCENES: set = set()      # broll.scenes: non-lift footage classes (meal prep, cardio…): any steady stretch, no sets
PHYSIQUE_OPENER = False  # opener.physique: the hook plays over the newest moving front-pose clip
STAMP_PX = None       # label.size_px: the height/weight label's size (None: the renderer's default)


def physique_template(tid: str | None) -> bool:
    """A check-in template (pipeline.json voiceover.templates.<id>.footage = "physique"): the whole read plays over
    moving physique footage at normal speed; no same-exercise workout footage is needed."""
    return (TEMPLATES.get(tid or "") or {}).get("footage") == "physique"


def configure(cfg: dict) -> dict:
    """Load the profile's voiceover rules (pipeline.json "voiceover") into this module. Called by every entry point;
    a missing setting falls back to the generic default above. Returns the voiceover block."""
    global HOOK_MIN, HOOK_LEAD, HOOK_PREAMBLE, TEST_CARD, FAMILIES, PARENT, SLOW_MIN, LEAD_MAX, TAIL_MAX, UNUSABLE
    global TEMPLATES, FACE_FIRST, PHYSIQUE_OPENER, STAMP_PX, SCENES
    vo = cfg.get("voiceover") or {}
    m, f, lab = vo.get("matching") or {}, vo.get("footage") or {}, vo.get("label") or {}
    HOOK_MIN = float(m.get("hook_min", 0.80))
    HOOK_LEAD = float(m.get("hook_lead", 0.15))
    HOOK_PREAMBLE = int(m.get("preamble_words", 6))
    pre = m.get("test_prefix", "[Test]")
    TEST_CARD = re.compile(r"^\s*" + re.escape(pre).replace(r"\[", r"\\?\[").replace(r"\]", r"\\?\]"), re.I) \
        if pre else re.compile(r"(?!)")
    FAMILIES = {k: list(v) for k, v in (f.get("classes") or {}).items()}
    PARENT = dict(f.get("parents") or {})
    SLOW_MIN = float(f.get("slow_min", 1.0))
    LEAD_MAX = float(f.get("lead_max_s", 0.0))
    TAIL_MAX = float(f.get("tail_max_s", 0.0))
    default = UNUSABLE_DEFAULT  # bystanders are the creator's own check under manual privacy
    if common.manual_privacy(cfg):
        default = default.replace("|bystander|person", "")
    UNUSABLE = re.compile(f.get("unusable") or default, re.I)
    TEMPLATES = {k: {"name": t.get("name"), "beats": [tuple(x) for x in t.get("beats") or []],
                     "footage": t.get("footage") or "workout",  # physique: covered by physique footage, not lifts
                     "labels": [str(x) for x in t.get("labels") or []], "subtitle": t.get("subtitle") or None,
                     "result": t.get("result") or None, "examples_ok": bool(t.get("examples_ok"))}
                 for k, t in (vo.get("templates") or {}).items()}
    SCENES = set(((cfg.get("broll") or {}).get("scenes") or {}).keys())  # footage classes that aren't lifts
    FACE_FIRST = set(vo.get("face_first") or [])
    PHYSIQUE_OPENER = bool((vo.get("opener") or {}).get("physique"))
    STAMP_PX = lab.get("size_px")
    return vo


def enabled(cfg: dict) -> bool:
    """The voiceover lane runs only for a profile with a voiceover folder and a content calendar."""
    return bool((cfg.get("voiceover") or {}).get("drive_folder") and (cfg.get("notion") or {}).get("calendar_db"))


NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
       "8": "eight", "9": "nine", "10": "ten", "11": "eleven", "12": "twelve"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def words_of(text: str) -> list[str]:
    t = (text or "").lower().replace("’", "'").replace("‘", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return [NUM.get(w, w) for w in (x.strip("'") for x in t.split()) if w]


def mentions(text: str) -> list[tuple[int, int, str]]:
    """(start, end, class) of every exercise named in a text; a specific variation hides the general class there."""
    t, out = (text or "").lower(), []
    for fam, pats in FAMILIES.items():
        for p in pats:
            for m in re.finditer(p, t):
                if not any(a < m.end() and m.start() < b for a, b, _ in out):
                    out.append((m.start(), m.end(), fam))
    return sorted(out)


def families(text: str, parents: bool = False) -> list[str]:
    """Exercise classes named in a text, in order of first mention (with their general class if parents)."""
    out = []
    for _, _, f in mentions(text):
        for x in (f, PARENT.get(f)) if parents else (f,):
            if x and x not in out:
                out.append(x)
    return out


# ---------- config and state ----------

def vo_cfg(cfg: dict) -> dict:
    return dict(cfg.get("voiceover") or {})


def drive_folder(cfg: dict) -> Path | None:
    if cfg.get("_vo_drive"):  # tests
        return Path(cfg["_vo_drive"])
    root, folder = cfg["env"].get("DRIVE_ROOT"), vo_cfg(cfg).get("drive_folder")
    return Path(root) / folder if root and folder else None


def takes_dir(cfg: dict) -> Path:
    d = cfg["data"].parent / "voiceover"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path(cfg: dict) -> Path:
    return cfg["data"] / "voiceover.json"


def load(cfg: dict) -> dict:
    p = state_path(cfg)
    st = json.loads(p.read_text()) if p.exists() else {}
    st.setdefault("takes", {})
    return st


def save(cfg: dict, st: dict) -> None:
    p = state_path(cfg)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False))
    tmp.replace(p)


def log(cfg: dict, ref: str, kind: str, entry: str, details: str, **kw) -> None:
    from logbook import emit
    emit(cfg, ref, kind, entry, details, **kw)


def block(cfg: dict, ref: str, entry: str, reason: str, **kw) -> None:
    """Production can't do something on this take's card: Blocked, with the reason on the card and in the log."""
    from logbook import blocked
    blocked(cfg, ref, entry, reason, **kw)


# ---------- cards ----------

REC_NAME = re.compile(r"[\w][\w .()-]*?\.(?:m4a|mov|mp4|m4v)\b", re.I)
REC_CONTEXT = re.compile(r"voice ?over|recording|audio|\bread\b|narration", re.I)
# a recording named on the card by its Drive file ID or Drive link; never the render IDs in the founder's sign-off
DRIVE_ID = re.compile(r"(?:Drive file ID[:\s]*|drive\.google\.com/file/d/|[?&]id=)([A-Za-z0-9_-]{20,})")
NOT_RECORDING = re.compile(r"sign-?off|approved render|\brender\b", re.I)


def card_script(cfg: dict, page: str) -> dict | None:
    """What a card gives a voiceover, read by code: its template (the structure), shot notes, any recording it names,
    the lifts it is about, and a hook only if the card still carries a read. Cards no longer carry the exact script.
    None if the card isn't a voiceover card (no voiceover template, no read, no recording named)."""
    secs = notion_api.sections(cfg, page)
    read = next((s for s in secs if READ_HEAD.match(s["heading"]) and not SKIP_HEAD.search(s["heading"])
                 and not NOT_SCRIPT.search(s["heading"]) and s["paras"]), None)
    shots = [p["text"] for s in secs if s["heading"] == "" or (SHOT_HEAD.search(s["heading"])
                                                                and not SKIP_HEAD.search(s["heading"])
                                                                and not PLAN_HEAD.match(s["heading"]))
             for p in s["paras"]]
    intro = "\n".join(p["text"] for p in secs[0]["paras"]) if secs else ""
    tm = re.search(r"\b([a-z]+(?:-[a-z]+)*-v\d+)\b", intro + "\n" + "\n".join(shots))
    template = tm.group(1) if tm else None
    if not template:  # a card labelled with a template's name ("Research Voiceover") where the profile lists it
        text = (intro + "\n" + "\n".join(s["heading"] for s in secs)).lower()
        template = next((k for k, t in TEMPLATES.items() for lb in t["labels"] if lb.lower() in text), None)
    fields = card_fields(secs, TEMPLATES.get(template))
    # recordings the card names as its voiceover ("RPReplay_….mp4 is the recording for this brief")
    recs = sorted({m.group(0).strip().lower() for s in secs for p in s["paras"]
                   if REC_CONTEXT.search(s["heading"] + " " + p["text"]) for m in REC_NAME.finditer(p["text"])})
    ids = sorted({m.group(1) for s in secs for p in s["paras"] if not NOT_RECORDING.search(s["heading"] + " " + p["text"])
                  for m in DRIVE_ID.finditer(p["text"])})
    hook = None
    if read:
        first = read["paras"][0]
        hook = first["text"] if first["bold"] else re.split(r"(?<=[.!?])\s+", first["text"].strip(), maxsplit=1)[0]
    if not (read or (template in TEMPLATES and template not in FACE_FIRST)):
        return None
    return {"heading": read["heading"] if read else None, "hook": hook, "template": template, "recordings": recs,
            "drive_ids": ids,
            "lifts": families(intro + "\n" + "\n".join(shots)),
            "notes_hash": hashlib.sha1(json.dumps([template, shots] + ([fields] if fields else [])).encode()).hexdigest()[:10],
            "shots": "\n".join(shots), **({"fields": fields} if fields else {})}


def card_fields(secs: list[dict], tpl: dict | None) -> dict:
    """The card sections a template reads besides the shot notes: its subtitle (e.g. "Citation") and its result
    (e.g. "Approved result"), by exact heading; "" when the section is missing or empty."""
    out = {}
    for key in ("subtitle", "result"):
        head = ((tpl or {}).get(key) or {}).get("heading")
        if not head:
            continue
        sec = next((s for s in secs if s["heading"].strip().rstrip(":").strip().lower() == head.lower()), None)
        out[key] = "\n".join(p["text"].strip() for p in (sec or {}).get("paras") or [] if p["text"].strip())
    return out


NUM_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                         "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
NUM_WORDS.update(thirty=30, forty=40, fifty=50, sixty=60, seventy=70, eighty=80, ninety=90, hundred=100)
SHOW_WHEN = re.compile(r"^\s*show (?:it )?(?:when|after|as) \w+ says\s*[:\-]?\s*[\"“']?(.+?)[\"”']?\s*$", re.I)
STUDY_WORDING = re.compile(r"\b(stud(?:y|ies)|research|trial|participants|subjects|meta-?analysis)\b", re.I)


def numbers_in(text: str) -> list[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")]


def spoken_number(w: str) -> float | None:
    """A transcript word as a number: "3.4", "20%", "8kg", "eight" → the value; anything else None."""
    t = w.lower().strip(".,!?\"'()")
    m = re.fullmatch(r"[~+\-]?(\d[\d,]*(?:\.\d+)?)(?:%|kg|lbs?|g|x|k)?", t)
    return float(m[1].replace(",", "")) if m else NUM_WORDS.get(t)


def result_overlay(words: list, v0: float, lo: float, hi: float, text: str, rc: dict, notes: list,
                   questions: list, who: str = "the creator") -> dict | None:
    """The card's approved result, word for word, from when the creator says it (the first number in it, or the words a
    "Show when he says: …" line names) until a few seconds later, never past the sign-off. Blank → no overlay.
    Timing that isn't clear (said never, or more than once) → one question, no guess."""
    head = rc.get("heading") or "Approved result"
    lines, cue = [], None
    for ln in (x.strip() for x in (text or "").splitlines()):
        m = SHOW_WHEN.match(ln) if ln else None
        if m:
            cue = m[1]
        elif ln:
            lines.append(ln)
    if not lines:
        return None
    if sum(len(x) for x in lines) > int(rc.get("max_chars") or 90):
        questions.append(f"the card's \"{head}\" is {sum(len(x) for x in lines)} characters; the result overlay holds "
                         f"{int(rc.get('max_chars') or 90)}. What's the short approved wording?")
        return None
    span = [(i, w) for i, w in enumerate(words) if lo - 0.05 <= w["start"] - v0 < hi]
    if cue:
        want, what = words_of(cue), f"\"{cue}\""
        hits = [i for k, (i, _) in enumerate(span)
                if [x for _, w in span[k:k + len(want) + 2] for x in words_of(w["w"])][:len(want)] == want]
    else:
        nums = numbers_in(" ".join(lines))
        if not nums:
            questions.append(f"the card's \"{head}\" has no number to line it up with what {who} says. Which words should "
                             f"it appear on? Add a line to \"{head}\": Show when he says: <his words>")
            return None
        what = f"the number {nums[0]:g}"
        hits = [i for i, w in span if spoken_number(w["w"]) == nums[0]]
    if len(hits) != 1:
        where = ", ".join(mmss(words[i]["start"] - v0) for i in hits)
        questions.append(f"the approved result can't be timed: {who} says {what} "
                         + (f"{len(hits)} times ({where})" if hits else "nowhere between the cut and the sign-off")
                         + f". Which words should it appear on? Add a line to \"{head}\": Show when he says: <his words>")
        return None
    a = round(words[hits[0]]["start"] - v0, 2)
    b = round(min(a + float(rc.get("show_s") or 4.0), hi), 2)
    if b - a < 1.5:
        questions.append(f"the approved result would show only {b - a:.1f} s: {who} says {what} at {mmss(a)}, right before "
                         f"the sign-off. Which earlier words should it appear on? Add a line to \"{head}\": Show when "
                         "he says: <his words>")
        return None
    label = [] if STUDY_WORDING.search(" ".join(lines)) else [rc.get("label") or "Study result"]
    notes.append(f"Result overlay (the card's \"{head}\", word for word"
                 + (f", under a \"{label[0]}\" label so it reads as the study's result, not {who}'s" if label else "")
                 + f"): {mmss(a)}–{mmss(b)}, from when {who} says {what}.")
    return {"lines": label + lines, "from": a, "to": b, "when": what}


def voiceover_cards(cfg: dict) -> list[dict]:
    """Every voiceover card that isn't published yet. Test cards ("[Test] …") are never offered to a real recording."""
    out = []
    for p in notion_api.query(cfg, cfg["notion"]["calendar_db"]):
        if p.get("archived") or p.get("in_trash") or notion_api.prop(p, "Status") == "Published":
            continue
        if TEST_CARD.match(notion_api.prop(p, "Name") or ""):
            continue
        s = card_script(cfg, p["id"])
        if not s:
            continue
        ver = notion_api.prop(p, "Script version") or ""
        m = re.match(r"\s*v(\d+)\b", ver)
        out.append({"url": p["url"].split("?")[0], "id": p["id"], "title": notion_api.prop(p, "Name") or "",
                    "status": notion_api.prop(p, "Status"), "review": notion_api.prop(p, "Pre-edit review"),
                    "version": int(m.group(1)) if m else None,
                    "height": (notion_api.prop(p, "Height (confirmed)") or "").strip() or None,
                    "weight": (notion_api.prop(p, "Shoot-day weight (confirmed)") or "").strip() or None, **s})
    return out


# ---------- 1. intake ----------

def media(d: Path) -> list[Path]:
    if not d or not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if f.is_file() and not f.name.startswith(".")
                  and f.suffix.lower() in AUDIO_EXT | VIDEO_EXT)


def remote(cfg: dict, name: str = "") -> str | None:
    """rclone path of the voiceover folder (or a file in it). Under launchd macOS refuses the watcher's Python a
    listing of the Drive folder on the Mac (Operation not permitted), so Drive is read through rclone, as for B-roll."""
    r = cfg["env"].get("RCLONE_REMOTE")
    if not r or cfg.get("_vo_drive"):
        return None
    return f"{r}:{vo_cfg(cfg)['drive_folder']}" + (f"/{name}" if name else "")


def rc(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    from broll import rclone
    return subprocess.run([rclone(), *args], capture_output=True, text=True, timeout=timeout)


def listing(cfg: dict) -> list[dict]:
    """[{name, size}] of the recordings at the top of the voiceover folder (not Processed)."""
    rp = remote(cfg)
    if not rp:
        return [{"name": f.name, "size": f.stat().st_size} for f in media(drive_folder(cfg))]
    r = rc("lsjson", rp, "--files-only", "--no-mimetype", "--no-modtime")
    if r.returncode:
        if "directory not found" in (r.stderr or "").lower():
            return []
        raise RuntimeError("rclone couldn't list the voiceover folder: " + (r.stderr or r.stdout).strip()[-300:])
    return sorted(({"name": x["Name"], "size": int(x["Size"]), "id": x.get("ID")} for x in json.loads(r.stdout or "[]")
                   if not x["Name"].startswith(".") and Path(x["Name"]).suffix.lower() in AUDIO_EXT | VIDEO_EXT),
                  key=lambda x: x["name"])


def fetch_one(cfg: dict, name: str, size: int, dest: Path) -> bool:
    rp = remote(cfg, name)
    if rp:
        r = rc("copyto", rp, str(dest), timeout=1800)
        ok = r.returncode == 0
    else:
        ok = subprocess.run([sys.executable, str(Path(__file__).parent / "fetch.py"), str(drive_folder(cfg) / name),
                             str(dest)]).returncode == 0
    if not ok or not dest.exists() or dest.stat().st_size != size:
        dest.unlink(missing_ok=True)
        return False
    return True


def to_processed(cfg: dict, name: str, tid: str) -> None:
    """Move the untouched original into the folder's Processed subfolder (a server-side move: same bytes)."""
    taken = {x["name"] for x in processed_listing(cfg)}
    dest = name if name not in taken else f"{Path(name).stem}_{tid[3:11]}{Path(name).suffix}"
    rp = remote(cfg)
    if rp:
        r = rc("moveto", f"{rp}/{name}", f"{rp}/Processed/{dest}", timeout=600)
        if r.returncode:
            raise RuntimeError(f"couldn't move {name} to Processed: {(r.stderr or r.stdout).strip()[-200:]}")
    else:
        d = drive_folder(cfg) / "Processed"
        d.mkdir(exist_ok=True)
        shutil.move(str(drive_folder(cfg) / name), str(d / dest))


def processed_listing(cfg: dict) -> list[dict]:
    rp = remote(cfg)
    if not rp:
        d = drive_folder(cfg) / "Processed"
        return [{"name": f.name} for f in d.iterdir()] if d.is_dir() else []
    r = rc("lsjson", f"{rp}/Processed", "--files-only", "--no-mimetype", "--no-modtime")
    return [{"name": x["Name"]} for x in json.loads(r.stdout or "[]")] if r.returncode == 0 else []


def receive(cfg: dict) -> list[str]:
    """New recordings → takes on this Mac. Each copy is checked against the size Drive reports, then identified by its
    content; only after that is the original moved to Processed, unchanged."""
    st, got = load(cfg), []
    for f in listing(cfg):
        inc = takes_dir(cfg) / "incoming"
        inc.mkdir(exist_ok=True)
        tmp = inc / f["name"]
        if not fetch_one(cfg, f["name"], f["size"], tmp):
            print(f"{f['name']}: could not copy it completely yet; will retry")
            from logbook import trouble
            trouble(cfg, f"file:{f['name']}", f"copying the voiceover {f['name']} from Drive", "the copy stays incomplete",
                    after_min=60, unblock="check the upload finished in Drive. Production picks it up by itself.",
                    contact_class="operational")
            continue
        from logbook import trouble_cleared
        trouble_cleared(cfg, f"file:{f['name']}", f"copying the voiceover {f['name']} from Drive")
        tid = "vo_" + source_id(tmp)[4:]
        if tid in st["takes"]:  # the same recording uploaded again
            tmp.unlink()
            t = st["takes"][tid]
            if t["status"] in ("unmatched", "ambiguous", "incomplete") and f["name"] != t["original"]:
                # re-uploaded under a new name (e.g. the card's title): match it again with that name
                t.update(original=f["name"], status="prepared", renamed=now())
                save(cfg, st)
                print(f"{f['name']}: same recording as before ({tid}), new name; matching it again")
            else:
                print(f"{f['name']}: same recording as {t['original']} ({tid}); moved to Processed")
        else:
            d = takes_dir(cfg) / tid
            d.mkdir(parents=True, exist_ok=True)
            local = d / f"original{Path(f['name']).suffix.lower()}"
            tmp.replace(local)
            st["takes"][tid] = {"original": f["name"], "local": str(local), "bytes": f["size"], "drive_id": f.get("id"),
                                "kind": "voice memo" if Path(f["name"]).suffix.lower() in AUDIO_EXT
                                else "video (audio only)", "received": now(), "status": "received"}
            save(cfg, st)  # recorded before the original moves: a restart reuses this take
            got.append(tid)
            print(f"received {f['name']} → {tid}")
        to_processed(cfg, f["name"], tid)
    return got


def prepare(cfg: dict, tid: str, take: dict) -> None:
    """Narration (the first audio track only, copied as is) and its transcript."""
    d = Path(take["local"]).parent
    narr = d / "narration.m4a"
    if not narr.exists():
        r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", take["local"], "-map", "0:a:0", "-vn", "-c:a", "copy",
                            str(narr)], capture_output=True, text=True)
        if r.returncode:  # e.g. PCM audio in a .mov: encode it (no other change)
            r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", take["local"], "-map", "0:a:0", "-vn", "-c:a",
                                "aac", "-b:a", "256k", str(narr)], capture_output=True, text=True)
        if r.returncode:
            narr.unlink(missing_ok=True)
            raise RuntimeError("no audio track: " + r.stderr[-200:])
    tj = d / "transcript.json"
    if not tj.exists():
        model = WHISPER_DIR / "models" / "ggml-small.en.bin"
        if not (WHISPER.exists() and model.exists()):
            raise RuntimeError("whisper isn't installed")
        wav = d / "audio.wav"
        subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", str(narr), "-ac", "1", "-ar", "16000",
                        "-af", "apad=pad_dur=1.5", "-c:a", "pcm_s16le", str(wav)], check=True)
        t = whisper(wav, d / "transcript", model, 4)
        wav.unlink(missing_ok=True)
        tj.write_text(json.dumps(t, indent=1))
    from autoedit import stream_seconds
    take.update(narration=str(narr), transcript=str(tj), duration_s=stream_seconds(narr, "a"),
                sha=source_id(narr))


# ---------- 2. match ----------

def hook_match(take_words: list[str], hook: str) -> tuple[float, int]:
    """(how alike, where the hook starts): the card's hook against the start of the take, word by word."""
    h = words_of(hook)
    if not h:
        return 0.0, 0
    # share of the hook's words heard, in order, from each possible start; a window a little longer than the hook
    # lets one extra or misheard word through, and the earliest start wins a tie (so the hook's first word stays in)
    best = (0.0, 0)
    for off in range(0, min(HOOK_PREAMBLE, max(0, len(take_words) - 1)) + 1):
        seg = take_words[off:off + len(h) + 2]
        sm = difflib.SequenceMatcher(None, h, seg, autojunk=False)
        blocks = sm.get_matching_blocks()
        r = sum(b.size for b in blocks) / len(h)
        if blocks and blocks[0].size and blocks[0].b != 0:  # the hook must start where this window starts
            r -= 0.1
        if r > best[0] + 1e-9:
            best = (round(r, 3), off)
    return best


def title_in_name(title: str, filename: str) -> bool:
    t, n = " ".join(words_of(title)), " ".join(words_of(Path(filename).stem))
    return bool(t) and f" {t} " in f" {n} "


def named_on_card(card: dict, filename: str) -> bool:
    n = filename.strip().lower()
    return any(r == n or r.endswith("/" + n) or r.endswith(" " + n) for r in card.get("recordings") or [])


def lift_match(take_lifts: list[str], card: dict) -> float:
    """How well the lifts the creator names in the take fit the lifts the card's title, promise and shot notes are about."""
    t = set(take_lifts)
    c = set(families(card["title"])) | set(card.get("lifts") or [])
    return len(t & c) / len(t | c) if t and c else 0.0


def match_take(cfg: dict, take: dict, cards: list[dict]) -> dict:
    """One take → one card, by the hook alone: the take must open with words close to one card's hook (HOOK_MIN, a few
    misheard, extra or reworded words are fine) and that card must beat every other card by HOOK_LEAD. Two cards that
    close → ambiguous, never guessed; no card close enough → unmatched (it waits for its card in Notion). File names,
    Drive file IDs and lifts never decide: the lifts heard are kept only to point at near cards in the question."""
    words = [w for w in (json.loads(Path(take["transcript"]).read_text()).get("words") or [])]
    tw = words_of(" ".join(w["w"] for w in words))
    heard = " ".join(w["w"] for w in words[:30])
    scored = sorted(((hook_match(tw, c["hook"]), c) for c in cards if c.get("hook")), key=lambda x: -x[0][0])
    tl = families(" ".join(w["w"] for w in words))
    lifts = sorted(((lift_match(tl, c), c) for c in cards if c.get("template") not in FACE_FIRST),
                   key=lambda x: -x[0])
    near = [(round(s, 2), c["title"]) for s, c in lifts[:3] if s > 0]
    res = {"heard_start": heard, "take_lifts": tl, "near": near,
           "hooks": [(sc, c["title"]) for (sc, _), c in scored[:3] if sc > 0]}
    best = scored[0][0][0] if scored else 0.0
    if best < HOOK_MIN:
        res.update(status="unmatched", why="its opening words don't match any card's hook closely enough"
                   + (f" (closest: '{scored[0][1]['title']}' {best:.0%})" if best > 0 else ""))
        return res
    cands = [((sc, at), c) for (sc, at), c in scored if sc > best - HOOK_LEAD]
    if len(cands) > 1:
        res.update(status="ambiguous", why="more than one card's hook fits its opening words: " + "; ".join(
            f"'{c['title']}' {sc:.0%}" for (sc, _), c in cands))
        return res
    (sc, at), c = cands[0]
    signoff = words_of(cfg.get("signoff") or "")
    has_signoff = not signoff or " ".join(signoff) in " ".join(tw[-(len(signoff) + 8):])
    res.update(card=c["url"], card_title=c["title"], by="hook", hook_score=sc, hook_at_word=at, signoff_heard=has_signoff)
    if not has_signoff:
        res.update(status="incomplete", why="the take doesn't end with the sign-off (\"" + cfg["signoff"]
                   + "\"), so it isn't one complete read")
    else:
        res.update(status="matched")
    return res


def match_all(cfg: dict, st: dict, cards: list[dict]) -> None:
    """Match every new or waiting take. A take with no clear card waits: it is matched again whenever the cards change
    (run() resets it), and the creator is asked once per reason, not on every retry. Production never starts a card itself."""
    fresh = {tid: t for tid, t in st["takes"].items() if t["status"] in ("received", "prepared")}
    for tid, t in fresh.items():
        try:
            prepare(cfg, tid, t)
            t["status"] = "prepared"
        except Exception as e:  # noqa: BLE001
            t.update(status="failed", why=str(e)[-300:])
            log(cfg, tid, "Question", f"Voiceover couldn't be read: {t['original']}",
                f"{t['original']} ({t['kind']}): {t['why']}. The original is unchanged in the voiceover folder's "
                "Processed subfolder.", status="Open", for_="creator", contact_class="technical")
            continue
        t["match"] = match_take(cfg, t, cards)
    bound = {t["match"]["card"] for tid, t in st["takes"].items() if tid not in fresh
             and (t.get("match") or {}).get("status") == "matched"}
    new_hits: dict[str, list[str]] = {}
    for tid, t in fresh.items():
        if (t.get("match") or {}).get("status") == "matched":
            new_hits.setdefault(t["match"]["card"], []).append(tid)
    for card, tids in new_hits.items():  # one read per post: a second take is never combined or picked by guess
        if card in bound or len(tids) > 1:
            for tid in tids:
                m = st["takes"][tid]["match"]
                m.update(status="ambiguous", why=f"another take is already {'matched to' if card in bound else 'here for'}"
                         f" '{m['card_title']}': say which one to use")
    unsure = []
    for tid, t in fresh.items():
        m = t.get("match")
        if not m:
            continue
        t["status"] = m["status"]
        t["checked"] = now()
        if m["status"] == "matched":
            t.pop("asked", None)
            log(cfg, tid, "Note", f"Voiceover matched: {t['original']} → {m['card_title']}",
                f"Matched by its hook ({m['hook_score']:.0%} alike; ends with the sign-off). Kind: {t['kind']}. "
                "Original kept in Processed.", card=m["card"], for_="creator")
            print(f"{t['original']}: matched → {m['card_title']}")
            continue
        # asked again only when the reason changes: still no card (whatever the closest one is now), or a new tie
        reason = f"{m['status']}: {m['why']}" if m["status"] == "ambiguous" else m["status"]
        if t.get("asked") == reason:  # same reason as last time: keep waiting quietly
            print(f"{t['original']}: still waiting for its card")
            continue
        t["asked"] = reason
        unsure.append((tid, t, m))
        print(f"{t['original']}: {m['status']} ({m['why']})")
    fix = ("Nothing was combined or guessed; the originals are unchanged in Processed. When this voiceover's card is in "
           + common.speak(cfg, "Notion with its script (the first line is the hook he opens with), ") + "production matches it on its own: it "
           "checks again whenever the cards change. A recording that doesn't end with the sign-off needs a new take.")
    if len(unsure) == 1:
        tid, t, m = unsure[0]
        near = ", ".join(f"'{n}' {s:.0%}" for s, n in m.get("near") or []) or "none"  # lift fit
        log(cfg, tid, "Question", f"Voiceover waiting for its card ({m['status']}): {t['original']}",
            f"{m['why']}. Heard at the start: \"{m['heard_start'][:220]}\". Closest cards by lifts: {near}. " + fix,
            status="Open", for_="creator",  # a new take is the creator's own to make
            contact_class="owner-relay" if m["status"] == "incomplete" else "operational")
    elif unsure:  # one question for the whole batch; the matched recordings above keep moving
        lines = [f"- {t['original']} [{tid}]: {m['status']}: {m['why']}. Starts: \"{m['heard_start'][:90]}\""
                 for tid, t, m in unsure]
        log(cfg, unsure[0][0], "Question", f"{len(unsure)} voiceovers waiting for their cards",
            "\n".join(lines)[:1600] + "\n" + fix, status="Open", for_="creator",
            contact_class="owner-relay" if any(m["status"] == "incomplete" for _, _, m in unsure) else "operational")


RESET = ("match", "version", "posted", "plan", "sig", "revision", "footage_gaps", "why", "asked", "shots")


def rehome(cfg: dict, st: dict, cards: list[dict]) -> None:
    """After the cards change: a take not rendered yet whose card is gone (deleted, or a test card) is matched again;
    one whose card's hook doesn't fit it moves when another card's hook clearly does. A rendered take (or anything
    sent to Metricool) is never moved or reset: the creator is asked once instead."""
    by_url = {c["url"]: c for c in cards}
    for tid, t in st["takes"].items():
        cur = (t.get("match") or {}).get("card")
        if not cur or not t.get("transcript") or (t.get("match") or {}).get("status") != "matched":
            continue
        try:
            m = match_take(cfg, t, cards)
        except (OSError, ValueError):
            continue
        card = by_url.get(cur)
        fits = card is not None and m.get("card") == cur
        elsewhere = m.get("status") in ("matched", "incomplete") and m.get("card") not in (None, cur)
        if fits or (card is not None and not elsewhere):
            continue  # its card still fits, or nothing better: it stays where it is
        if t["status"] not in MOVABLE and not elsewhere:
            continue  # rendered on a card no longer listed (published, archived): nothing to ask
        old = (t.get("match") or {}).get("card_title") or cur
        if t["status"] in MOVABLE:
            for k in RESET:
                t.pop(k, None)
            t["status"] = "prepared"
            log(cfg, tid, "Note", f"Voiceover re-matched: {t['original']}",
                f"Its card '{old}' " + ("is gone or is a test card" if card is None else "doesn't fit its hook") +
                (f"; '{m['card_title']}' does, so it moves there and gets a fresh plan." if elsewhere else
                 "; it waits for its card in Notion."), card=m.get("card") or cur, for_="creator")
            print(f"{t['original']}: re-matching (was '{old}')")
        elif t.get("move_asked") != m.get("card"):
            t["move_asked"] = m.get("card")
            log(cfg, tid, "Question", f"Rendered voiceover on the wrong card? {t['original']}",
                f"It is {t['status']} on '{old}', but " + f"'{m.get('card_title')}' fits its hook better" + ". Nothing was moved or changed (its render and "
                "anything in Metricool stay as they are): say what to do.", card=cur, status="Open", for_="creator",
                contact_class="owner-relay")


# ---------- 3. plan ----------

def library(cfg: dict) -> list[dict]:
    from broll import library_path
    p = library_path(cfg)
    return json.loads(p.read_text()).get("clips") if p.exists() else []


def local_day(iso: str | None) -> str:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).astimezone().strftime("%b %-d")
    except ValueError:
        return "?"


def label_cfg(cfg: dict) -> dict:
    """The physique label's source (pipeline.json voiceover.label): the measurements database, its display name and
    the property that marks a row confirmed. Empty: no label."""
    lab = dict((cfg.get("voiceover") or {}).get("label") or {})
    if lab and not lab.get("measurements_db"):
        lab["measurements_db"] = (cfg.get("notion") or {}).get("measurements_db")
    return lab if lab.get("measurements_db") else {}


def measurements(cfg: dict) -> list[dict]:
    """Every row of the profile's measurements table: the one place the physique label comes from."""
    lab = label_cfg(cfg)
    db, confirmed = lab.get("measurements_db"), lab.get("confirmed_property") or "Confirmed"
    if "_measurements" not in cfg and not db:
        return []
    if "_measurements" not in cfg:
        cfg["_measurements"] = [{"clip": (notion_api.prop(p, "Clip") or "").strip(),
                                 "day": ((notion_api.prop(p, "Capture day") or {}) or {}).get("start"),
                                 "height": (notion_api.prop(p, "Height") or "").strip() or None,
                                 "weight": notion_api.prop(p, "Weight (lb)"),
                                 "confirmed": bool(notion_api.prop(p, confirmed)), "url": p.get("url")}
                                for p in notion_api.query(cfg, db) if not p.get("archived") and not p.get("in_trash")]
    return cfg["_measurements"]


def measurement(cfg: dict, clip: str) -> dict | None:
    """The measurements row for a physique capture (matched by file name, "IMG_0252" or "IMG_0252.MOV")."""
    stem = lambda x: Path(x.split("#")[0]).stem.lower().strip()  # noqa: E731
    rows = [r for r in measurements(cfg) if r["clip"] and stem(r["clip"]) == stem(clip)]
    return rows[0] if len(rows) == 1 else ({"ambiguous": len(rows)} if rows else None)


def local_iso_day(iso: str | None) -> str | None:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return None


def size_label(row: dict | None, captured: str | None, cfg: dict | None = None) -> tuple[list[str], list[str]]:
    """The physique label from the measurements table: confirmed height and the weight from THAT capture day only.
    (label, blockers). Never from a card, never guessed."""
    lab = label_cfg(cfg) if cfg else {}
    where = lab.get("name") or "the measurements table"
    if row is None:
        return [], [f"{where} has no row for this physique capture, so the label can't be made"]
    if row.get("ambiguous"):
        return [], [f"{where} has {row['ambiguous']} rows for this capture; keep one"]
    b = []
    if not row["confirmed"]:
        b.append(f"the {where} row isn't ticked '{lab.get('confirmed_property') or 'Confirmed'}'")
    if not row["height"]:
        b.append(f"the {where} row has no height")
    if row["weight"] in (None, ""):
        b.append(f"the {where} row has no weight")
    want = local_iso_day(captured)
    if row["day"] != want:
        b.append(f"the {where} row is for {row['day'] or 'no day'}, but the footage was captured {want}")
    if b:
        return [], b
    h = re.sub(r"\s*\(.*?\)", "", row["height"]).replace("'", "′").replace('"', "″").strip()
    w = row["weight"]
    w = int(w) if float(w).is_integer() else w
    return [f"{h} · {w} lb"], []


def latest_label(cfg: dict) -> tuple[list[str], list[str], dict | None]:
    """The label from the LATEST confirmed row of the measurements table (by capture day), whatever footage opens the
    post: (label, blockers, row)."""
    rows = [r for r in measurements(cfg) if r["confirmed"] and r["height"] and r["weight"] not in (None, "")]
    if not rows:
        return [], [f"{label_cfg(cfg).get('name') or 'the measurements table'} has no confirmed row with a height and a "
                    "weight"], None
    r = max(rows, key=lambda x: x["day"] or "")
    h = re.sub(r"\s*\(.*?\)", "", r["height"]).replace("'", "′").replace('"', "″").strip()
    w = r["weight"]
    w = int(w) if float(w).is_integer() else w
    return [f"{h} · {w} lb"], [], r


CLIP = r"IMG[\s_\\]*_?(\d{3,5})"
# a clip the card says NOT to use ("supersedes IMG_0251", "Leave IMG_0251 out", "instead of IMG_0251") isn't named
NOT_THIS_CLIP = re.compile(r"\b(?:supersed(?:es|ing)|instead of|replac(?:es|ing)|leave|leaving|drop|dropping|skip|"
                           r"skipping|without|not|no|don['’]t use|do not use|never use|avoid|exclud(?:e|es|ing))\s+"
                           r"(?:the\s+)?(?:old\s+|earlier\s+|previous\s+)?" + CLIP, re.I)
CLIP_OUT = re.compile(CLIP + r"(?:\.\w+)?\s+out\b", re.I)


def named_clips(text: str) -> list[str]:
    """The clips the card asks for, in order. A clip it only mentions to rule out is left out."""
    out = {f"IMG_{m.group(1)}" for rx in (NOT_THIS_CLIP, CLIP_OUT) for m in rx.finditer(text or "")}
    seen = []
    for m in re.finditer(CLIP, text or ""):
        n = f"IMG_{m.group(1)}"
        if n not in seen and n not in out:
            seen.append(n)
    return seen


def one_set(cands: list, need: float) -> list:
    """One continuous set beats joining sets: when a single (clip, set) of the candidates, in order (the card's named
    clips first), covers `need` seconds at normal speed, only that set is used, whole or its uninterrupted ending
    through the final rep. Otherwise all candidates, to be joined, extended or slowed as before."""
    alone = [(c, g) for c, g in cands if g["out"] - g["in"] >= need - 0.05]
    return alone[:1] or cands


def still_time(text: str) -> float | None:
    m = re.search(r"still[^.\n]{0,40}?~?\s*(\d+):(\d{2})", (text or "").replace("\\~", "~"), re.I)
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def front_still(cfg: dict, name: str, t: float) -> tuple[Path | None, str | None]:
    """The card's front still: a frame where his mouth is closed (it plays under his voice), as checked before."""
    from script import confirm_still, grab_frame
    cache = cfg["data"].parent / "broll-cache" / name
    still = cache.with_name(f"{cache.stem} still {t:.2f}.jpg")
    if not still.exists():
        if not cache.exists():
            return None, f"{name} isn't downloaded yet"
        grab_frame(cache, t, still)
    store = cfg["data"] / "opener-checks.json"
    seen = json.loads(store.read_text()) if store.exists() else {}
    ok_frames = [x for k, v in seen.items() if k.startswith(name + "@") and k.endswith("#still") for x in v]
    if not any(abs(x - t) < 0.01 for x in ok_frames):
        k = f"mouth:{still.name}"
        if k not in seen:
            seen[k] = confirm_still(cfg, {"sid": "voiceover-checks"}, cache, t)
            store.write_text(json.dumps(seen, indent=1))
        if not seen[k]:
            return None, (f"in the still of {name} at {t // 60:.0f}:{t % 60:05.2f} "
                          + common.speak(cfg, "his mouth is open (he'd look like he's speaking)"))
    return still, None


def ear_end(narr: str, after: float, limit: float, word: str) -> tuple[float, bool | None]:
    """Where `word` (transcript end `after`) really stops, by the audio, and whether it is heard in full there."""
    from autoedit import EDGE, audio_levels, last_word_heard, speech_end_candidates
    t0 = max(0.0, after - 2.0)
    lv = audio_levels(narr, t0, limit + 0.3)
    for e in speech_end_candidates(lv, t0, after, limit) or [round(limit - EDGE, 3)]:
        ok = last_word_heard(narr, max(0.0, e - 4.0), e, word)
        if ok is not False:
            return e, ok
    return round(limit - EDGE, 3), False


def sentences_of(words: list, a: int, b: int) -> list[tuple[int, int]]:
    """(first, last) word index of each sentence in words[a:b]."""
    out, start = [], a
    for i in range(a, b):
        if re.search(r"[.!?]$", words[i]["w"]) or i == b - 1:
            out.append((start, i))
            start = i + 1
    return out


def spare(clip: dict, seg: dict) -> tuple[float, float]:
    """Seconds of usable footage just before a set's first rep and just after its final rep (setup, set-down), up to
    LEAD_MAX / TAIL_MAX: stopping at the clip's ends, at another set, and at anything tagged as unusable."""
    bad = [(e["in"], e["out"]) for e in clip.get("excluded") or [] if UNUSABLE.search(e.get("why") or "")]
    sets = [(g["in"], g["out"]) for g in clip.get("segments") or [] if g is not seg]
    # a range that reaches into the set (e.g. unstrapping tagged from 68 s, set out at 69.75 s) leaves no spare there
    lo = max([0.0, seg["in"] - LEAD_MAX] + [min(b, seg["in"]) for a, b in bad + sets if a < seg["in"]])
    hi = min([float(clip.get("duration_s") or seg["out"]), seg["out"] + TAIL_MAX]
             + [max(a, seg["out"]) for a, b in bad + sets if b > seg["out"]])
    return max(0.0, round(seg["in"] - lo, 2)), max(0.0, round(hi - seg["out"], 2))


def fix_captions(caps: list[dict], fixes: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
    """Spelling fixes to the captions only (the audio is never touched): each {"heard", "correct"} replaces every run
    of caption words that reads `heard`, keeping that run's timing. (captions, fixes applied, problems)."""
    caps = [dict(c) for c in caps]
    done, probs = [], []
    for f in fixes:
        h, c = words_of(f.get("heard") or ""), str(f.get("correct") or "").split()
        if not h or not c:
            continue
        hits, k = 0, 0
        while k < len(caps):
            m, toks = k, []
            while m < len(caps) and len(toks) < len(h):
                toks += words_of(caps[m]["w"])
                m += 1
            run = caps[k:m]
            if toks == h:
                tail = re.search(r"[.,!?;:]+$", run[-1]["w"])
                new = c[:]
                if tail and not re.search(r"[.,!?;:]$", new[-1]):
                    new[-1] += tail.group(0)
                if len(new) == len(run):
                    for w, t in zip(run, new):
                        w["w"] = t
                else:  # a different number of words: the fixed text over the run's whole span
                    run[0].update(w=" ".join(new), end=run[-1]["end"])
                    del caps[k + 1:m]
                hits += 1
                k += 1
                continue
            k += 1
        if hits:
            done.append({"heard": f["heard"], "correct": f["correct"], "times": hits})
        else:
            probs.append(f"caption fix \"{f['heard']}\" → \"{f['correct']}\": those words aren't in the captions")
    return caps, done, probs


SHOT_KEYS = ("workout", "avoid", "opener", "cut_after", "physique", "ending")
PHYSIQUE_KEYS = ("physique", "ending")  # check-in revisions only (progress-check templates)


def clip_stem(name: str | None) -> str:
    """"IMG_0279.MOV", "IMG\\_0279", "img 0279" → "IMG_0279"; any other file name without its extension."""
    hit = named_clips(str(name or ""))
    return hit[0] if hit else str(name or "").split("#")[0].rsplit(".", 1)[0].strip()


def merge_shots(old: dict | None, new: dict | None) -> dict:
    """Shot requests from earlier revisions, with the newest revision's requests replacing them field by field."""
    out = {k: v for k, v in (old or {}).items() if k in SHOT_KEYS and v}
    out.update({k: v for k, v in (new or {}).items() if k in SHOT_KEYS and v})
    return out


def requested_cut(words: list, first_i: int, hook_last_i: int, last_i: int, word: str) -> int | None:
    """The transcript index of the spoken word the opener should cut after: its first occurrence from the hook's last
    word on (never inside the hook, never in the sign-off line)."""
    want = words_of(word or "")
    if not want:
        return None
    for i in range(hook_last_i, last_i):
        got = [x for j in range(max(first_i, i - len(want) + 1), i + 1) for x in words_of(words[j]["w"])]
        if got[-len(want):] == want:
            return i
    return None


def requested_workout(lib: list[dict], named: list[str], shots: dict, done: list, not_done: list) -> tuple[list, list]:
    """The notes' workout clips (in order, each optionally an exact source range) and clips to leave out → the library
    and named-clip order the planner uses. A range must sit inside one tagged usable set, or it isn't used."""
    lib = list(lib)
    avoid = {clip_stem(x) for x in shots.get("avoid") or []}
    first = []
    for r in shots.get("workout") or []:
        r = r if isinstance(r, dict) else {"clip": r}
        name = clip_stem(r.get("clip"))
        k = next((j for j, c in enumerate(lib) if clip_stem(c["file"]) == name and not c.get("shirtless")), None)
        if k is None:
            not_done.append(f"workout clip {r.get('clip')}: not a tagged workout clip in the B-roll library")
            continue
        c = lib[k]
        if r.get("in") is not None or r.get("out") is not None:
            segs = c.get("segments") or []
            try:
                a = float(r["in"]) if r.get("in") is not None else None
                b = float(r["out"]) if r.get("out") is not None else None
            except (TypeError, ValueError):
                not_done.append(f"workout clip {c['file']}: the requested times aren't numbers")
                continue
            seg = next((g for g in segs if (a is None or g["in"] - 0.5 <= a < g["out"])
                        and (b is None or g["in"] < b <= g["out"] + 0.5) and (a is None or b is None or a < b)), None)
            if not seg:
                sets = ", ".join(f"{g['in']:g}–{g['out']:g} s" for g in segs) or "none"
                not_done.append(f"workout clip {c['file']} {a if a is not None else '…'}–{b if b is not None else '…'} s: "
                                f"not inside one tagged usable set (its sets: {sets}), so it isn't used")
                continue
            a = max(seg["in"], a) if a is not None else seg["in"]
            b = min(seg["out"], b) if b is not None else seg["out"]
            lib[k] = dict(c, segments=[{"in": round(a, 2), "out": round(b, 2),
                                        "kind": f"{seg.get('kind') or 'set'} (requested range)"}])
            first.append((name, round(a, 2), round(b, 2)))
        else:
            first.append((name, None, None))
    for x in sorted(avoid):
        done.append(f"workout: {x} left out, as the notes ask")
    asked = [n for n, _, _ in first]
    named = [n for n in asked + [n for n in named if n not in asked] if n not in avoid]
    return [c for c in lib if clip_stem(c["file"]) not in avoid], named, first


def workout_done(timeline: list, asked: list, done: list, not_done: list) -> None:
    """Each requested workout clip, checked against the finished timeline: used as asked, used in part, or not used."""
    for name, a, b in asked:
        got = [x for x in timeline if x["what"].startswith(("workout", "footage")) and clip_stem(x["clip"]) == name]
        if not got:
            not_done.append(f"workout clip {name}: not used; it isn't footage of the lift those lines are about, or "
                            "the lines were already covered")
            continue
        x = got[0]
        if a is None:
            done.append(f"workout: {x['clip']} {x['in']:g}–{x['out']:g} s, as the notes ask")
        elif abs(x["in"] - a) <= 0.1 and abs(x["out"] - b) <= 0.1:
            done.append(f"workout: {x['clip']} {a:g}–{b:g} s, exactly as the notes ask")
        else:
            done.append(f"workout: {x['clip']} {x['in']:g}–{x['out']:g} s (asked {a:g}–{b:g} s; the lines are shorter, "
                        "so it shows the uninterrupted ending of that range)")


def build_plan(cfg: dict, take: dict, card: dict, lib: list[dict], revision: dict | None = None,
               used: list | None = None) -> dict:
    """One plan: what the review shows and what the renderer uses. Blockers stop it from being posted.
    Shot requests from revisions (the take's saved ones, then this revision's) choose the workout clips and ranges,
    the opener and the cut; what can't be done as asked is named on the plan and the standing rules fill in."""
    m, blockers, notes = take["match"], [], []
    shots = merge_shots(take.get("shots"), (revision or {}).get("shots"))
    shots_done, shots_not_done, questions = [], [], []
    words = json.loads(Path(take["transcript"]).read_text()).get("words") or []
    # transcript words ↔ normalised words: the hook's start as matched against the card
    flat = []
    for i, w in enumerate(words):
        flat += [i] * len(words_of(w["w"]))
    first_i = flat[m["hook_at_word"]] if flat else 0
    # the script is the recording: the hook is the creator's first spoken sentence, wherever he ends it
    hook_last_i = next((i for i in range(first_i, min(len(words), first_i + 45))
                        if re.search(r"[.!?]$", words[i]["w"])), None)
    if hook_last_i is None:
        hook_last_i = flat[min(len(flat) - 1, m["hook_at_word"] + len(words_of(card.get("hook") or "")) - 1)] \
            if card.get("hook") else next((i for i in range(first_i + 1, len(words))
                                           if words[i]["start"] - words[i - 1]["end"] > 0.45), min(len(words) - 1, first_i + 15))
        notes.append("Whisper heard no sentence end in the opening, so the hook ends at the first pause.")
    narr, dur = take["narration"], float(take["duration_s"])
    v0 = round(max(0.0, words[first_i]["start"] - LEAD_IN), 3)
    if first_i > 0:
        v0 = round(max(v0, (words[first_i - 1]["start"] + 0.35 + words[first_i]["start"]) / 2), 3)
        notes.append(f"Words before the hook (\"{' '.join(w['w'] for w in words[:first_i])}\") are not part of the read "
                     "and are left out; the voice starts on the hook.")
    nxt = words[hook_last_i + 1]["start"] if hook_last_i + 1 < len(words) else dur
    hook_end, hook_heard = ear_end(narr, words[hook_last_i]["start"] + 0.35, nxt, words[hook_last_i]["w"])
    if hook_heard is False:  # the voice runs on unbroken; only the picture changes here, so this places the cut
        notes.append(f"The hook's last word (\"{words[hook_last_i]['w']}\") runs straight into the next one; the cut to "
                     "the workout is placed at the first pause after it. The voice isn't cut.")
    signoff = words_of(cfg.get("signoff") or "")
    tw = [(i, x) for i, w in enumerate(words) for x in words_of(w["w"])]
    k = max((j for j in range(len(tw) - len(signoff) + 1) if [x for _, x in tw[j:j + len(signoff)]] == signoff),
            default=None) if signoff else None
    if k is None:
        if signoff:
            blockers.append(f"the recording has no sign-off (\"{cfg['signoff']}\")")
        last_i = len(words) - 1
    else:  # the sign-off line runs to its sentence end ("…journey, guys.")
        last_i = tw[k + len(signoff) - 1][0]
        while last_i + 1 < len(words) and not re.search(r"[.!?]$", words[last_i]["w"]) and \
                words[last_i + 1]["start"] - words[last_i]["start"] < 1.0:
            last_i += 1
    after_end = words[last_i + 1]["start"] if last_i + 1 < len(words) else dur
    end_word, end_heard = ear_end(narr, words[last_i]["start"] + 0.35, min(after_end, dur), words[last_i]["w"])
    if end_heard is False:
        blockers.append(f"the last word (\"{words[last_i]['w']}\") isn't heard in full")
    v1 = round(min(end_word + END_BEAT, after_end - 0.08 if last_i + 1 < len(words) else dur), 3)
    if last_i + 1 < len(words):
        notes.append(f"Words after the sign-off (\"{' '.join(w['w'] for w in words[last_i + 1:])[:80]}\") are left out.")
    D = round(v1 - v0, 3)
    if v1 - end_word < 0.5:
        notes.append(f"The recording stops {max(0.0, v1 - end_word):.1f} s after \"{words[last_i]['w']}\", so there's "
                     "almost no beat after the sign-off; nothing is added to the audio.")
    cut_at = round(hook_end - v0, 3)
    if shots.get("cut_after"):
        j = requested_cut(words, first_i, hook_last_i, last_i, shots["cut_after"])
        if j is None:
            shots_not_done.append(f"cut after \"{shots['cut_after']}\": that word isn't spoken between the end of the "
                                  "hook and the sign-off, so the cut stays at the end of the hook")
        else:
            nx = words[j + 1]["start"] if j + 1 < len(words) else dur
            e, _ = ear_end(narr, words[j]["start"] + 0.35, nx, words[j]["w"])
            longest = max((g["out"] - float(g["in"]) for c in lib if c.get("shirtless") and "#" not in c["file"]
                           for g in (c.get("segments") or [])[:1]), default=0.0)
            if PHYSIQUE_OPENER and round(e - v0, 3) > longest + 0.05:
                shots_not_done.append(f"cut after \"{words[j]['w']}\" at {mmss(e - v0)}: the longest usable front pose "
                                      f"is {longest:.1f} s, so the opener can't last that long; the cut stays at the "
                                      "end of the hook")
                j = None
        if j is not None:
            cut_at = round(e - v0, 3)
            shots_done.append(f"cut to the workout after \"{words[j]['w']}\" at {mmss(cut_at)}, as the notes ask")

    # the card's template, filled from what the creator actually said: hook, the template's beats, sign-off
    tid, beats_out = card.get("template"), []
    sign_i = tw[k][0] if k is not None else last_i + 1
    sign_start = max((a for a, _ in sentences_of(words, first_i, last_i + 1) if a <= sign_i), default=sign_i)
    body = sentences_of(words, hook_last_i + 1, sign_start)
    tx = lambda a, b: " ".join(w["w"] for w in words[a:b + 1])  # noqa: E731
    beats_out.append({"beat": "hook", "from": 0.0, "to": cut_at, "text": tx(first_i, hook_last_i),
                      **({"over": "physique front"} if PHYSIQUE_OPENER else {})})
    # the creator's reads are edited before they reach Notion: production only edits. The middle is one span, not analysed.
    if body:
        a, z = body[0][0], body[-1][1]
        beats_out.append({"beat": "read", "from": round(max(cut_at, words[a]["start"] - v0), 2),
                          "to": round((words[z + 1]["start"] if z + 1 < len(words) else v1) - v0, 2), "text": tx(a, z),
                          **({"over": "physique"} if physique_template(tid) else {})})
    if k is not None:
        beats_out.append({"beat": "sign-off", "from": round(words[sign_start]["start"] - v0, 2), "to": D,
                          "text": tx(sign_start, last_i), "beat_after_s": round(v1 - end_word, 2)})

    gap = None
    # the template's on-screen text from the card (research: the citation during the hook, the approved result)
    tpl, fields = TEMPLATES.get(tid) or {}, card.get("fields") or {}
    subtitle = result = None
    if tpl.get("subtitle"):
        sc = tpl["subtitle"]
        head, most = sc.get("heading") or "Citation", int(sc.get("max_chars") or 70)
        sub = " ".join((fields.get("subtitle") or "").split())
        if not sub:
            if sc.get("required", True):
                questions.append(f"the card's \"{head}\" section is empty. What study citation goes under the title?")
        elif len(sub) > most:
            questions.append(f"the citation in \"{head}\" is {len(sub)} characters (\"{sub[:90]}\"); under the title it "
                             f"fits {most}. What's the short form?")
        else:
            subtitle = sub
            notes.append(f"Subtitle: the card's \"{head}\" (\"{sub}\"), under the title "
                         + (f"until the cut to the demonstration at {mmss(cut_at)}" if sc.get("until", "hook") == "hook"
                            else "for the whole video") + "; separate from the spoken captions.")
    if tpl.get("result"):
        sign_t = round(words[sign_start]["start"] - v0, 2) if k is not None else D
        result = result_overlay(words, v0, cut_at, sign_t, fields.get("result") or "", tpl["result"], notes, questions,
                                common.creator(cfg))
    blockers += questions

    # physique opener (creator, Dec 11 1:11 PM ET): the newest usable MOVING front pose, at normal speed for the whole
    # spoken hook, and the latest confirmed height and weight, whatever day they were measured. No date matching, no
    # photo, freeze frame or still fallback. "Usable" = the front pose lasts the whole hook and that exact range is
    # eligible under the profile rules (mirrors included).
    named = named_clips(card["shots"])
    byfile = {c["file"]: c for c in lib}
    timeline, cap = [], None
    label, lb, mrow = latest_label(cfg) if PHYSIQUE_OPENER and label_cfg(cfg) else ([], [], None)
    blockers += lb
    fronts = sorted((c for c in lib if c.get("shirtless") and "#" not in c["file"] and c.get("segments")
                     and Path(c["file"]).suffix.lower() in VIDEO_EXT),
                    key=lambda c: c.get("captured") or "", reverse=True) if PHYSIQUE_OPENER else []
    why_not = []
    want_op = shots.get("opener") if isinstance(shots.get("opener"), dict) else (
        {"clip": shots["opener"]} if shots.get("opener") else {})
    asked_op = None
    if PHYSIQUE_OPENER and want_op.get("clip"):
        hit = [c for c in fronts if clip_stem(c["file"]) == clip_stem(want_op["clip"])]
        if hit:
            asked_op = hit[0]
            fronts = hit + [c for c in fronts if c is not asked_op]
        else:
            shots_not_done.append(f"opener {want_op['clip']}: not a usable moving front-pose clip in the B-roll "
                                  "library, so the standing rule chose the opener")
    for c in fronts:
        seg = c["segments"][0]
        if c is asked_op and want_op.get("in") is not None:  # the exact start the notes ask for
            try:
                a = float(want_op["in"])
            except (TypeError, ValueError):
                a = None
            if a is None or not (seg["in"] - 0.05 <= a and a + cut_at <= seg["out"] + 0.05):
                shots_not_done.append(f"opener {c['file']} from {want_op['in']} s: the front pose there "
                                      f"({seg['in']:g}–{seg['out']:g} s) doesn't last the whole hook ({cut_at:.1f} s)")
                continue
            ok, where = common.people_clear(cfg, c["file"], a, a + cut_at)
            if ok is not True:
                shots_not_done.append(f"opener {c['file']} {a:.1f}–{a + cut_at:.1f} s: "
                                      + ("another person is in frame" if ok is False else "the people check couldn't run")
                                      + (f" ({where})" if where else ""))
                continue
            fade_op = a + cut_at + FADE_S <= seg["out"] + 0.01 and \
                common.people_clear(cfg, c["file"], a, a + cut_at + FADE_S)[0] is True
        elif seg["out"] - float(seg["in"]) < cut_at:
            why_not.append(f"{c['file']}: its front pose ({seg['out'] - seg['in']:.1f} s) is shorter than the hook "
                           f"({cut_at:.1f} s)")
            if c is asked_op:
                shots_not_done.append(f"opener {c['file']}: its front pose ({seg['out'] - seg['in']:.1f} s) is shorter "
                                      f"than the hook ({cut_at:.1f} s)")
            continue
        # a different stretch than other posts' openers where there's room, eligible under the profile rules (creator, Dec 12);
        # with FADE_S more footage after the hook where the pose allows, for the fade into the next shot
        else:
            a, fade_op = None, False
            if seg["out"] - float(seg["in"]) >= cut_at + FADE_S:
                a = common.clear_start(cfg, c["file"], [(float(seg["in"]), float(seg["out"]))], cut_at + FADE_S,
                                       used or [], [])
                fade_op = a is not None
            if a is None:
                a = common.clear_start(cfg, c["file"], [(float(seg["in"]), float(seg["out"]))], cut_at, used or [],
                                       why_not)
        if a is None:
            if c is asked_op:
                shots_not_done.append(f"opener {c['file']}: no eligible stretch lasts the whole hook")
            continue
        cap = c.get("captured")
        timeline.append({"from": 0.0, "to": cut_at, "what": "physique front (moving, normal speed)", "clip": c["file"],
                         "in": round(a, 2), "out": round(a + cut_at, 2), **({"fade_out": True} if fade_op else {})})
        notes.append(f"Opener: {c['file']} source {a:.2f}–{a + cut_at:.2f} s, "
                     + ("the one the notes ask for" if c is asked_op else "the newest usable moving front pose")
                     + ", at normal speed over the whole spoken hook; eligible under the profile rules.")
        if c is asked_op:
            shots_done.append(f"opener: {c['file']} {a:.1f}–{a + cut_at:.1f} s, as the notes ask")
        if why_not:
            notes.append("Newer physique footage not used: " + "; ".join(why_not))
        break
    else:
        if PHYSIQUE_OPENER:
            blockers.append("no usable moving front-pose footage for the hook: " + ("; ".join(why_not)
                            or "the B-roll library has no shirtless front-pose video"))
    if mrow:
        notes.append(f"Label from the latest confirmed row of the measurements table ({mrow['clip'] or 'no clip'}, "
                     f"{mrow['day'] or 'no day'}), shown large; no date on screen.")
    physique = physique_template(tid)
    if physique and (timeline or not PHYSIQUE_OPENER):
        timeline, gap = physique_cover(cfg, lib, timeline[0] if timeline else None, D,
                                       float(cfg.get("min_clip_s") or 4.0), notes, shots, shots_done, shots_not_done)
        if gap:
            blockers.append(f"physique footage runs out: {gap['seconds']} s of the read ({mmss(gap['from'])}–"
                            f"{mmss(gap['to'])}, through the sign-off) has no usable moving physique footage at normal "
                            "speed. Nothing is slowed, looped or frozen; upload a newer front or back physique clip to "
                            "the B-roll folder")

    # workout footage, classified by exercise: each stretch of the read gets footage of the lift it talks about
    # (the card's named clips first, else the library's sets of that lift); whole working sets when they fit, else the
    # uninterrupted ending through the final rep; no set is used twice
    spoken = " ".join(w["w"] for w in words if v0 <= w["start"] < v1)
    want = families(card["title"] + "\n" + spoken) or families(card["shots"])
    pic_at = cut_at if PHYSIQUE_OPENER else 0.0  # where the workout picture starts
    after = [w for w in words if v0 <= w["start"] < v1 and w["start"] - v0 >= pic_at - 0.05]
    text, starts = "", []
    for w in after:
        starts.append(len(text))
        text += w["w"] + " "
    at = {}  # word → classes named there
    for a, _, f in mentions(text):
        at.setdefault(max(j for j, x in enumerate(starts) if x <= a), []).append(f)
    first = [f for k in sorted(at) for f in at[k]]
    cur = (first or want or [None])[0]
    min_clip = float(cfg.get("min_clip_s") or 4.0)
    spans, shown = [], {cur}
    for k, w in enumerate([] if physique else after):  # a check-in has no workout footage
        if not spans:
            spans.append({"fam": cur, "words": []})
        new = [f for f in at.get(k, []) if f not in shown]
        # a lift not shown yet is named: its footage starts on that word, unless the current shot would be under
        # min_clip; then it waits for the next time that lift is named
        long_enough = bool(spans[-1]["words"]) and w["start"] - max(spans[-1]["words"][0]["start"], v0 + pic_at) >= min_clip
        if new and long_enough:
            cur = new[0]
            shown.add(cur)
            spans.append({"fam": cur, "words": []})
        spans[-1]["words"].append(w)
    for k, sp in enumerate(spans):
        sp["from"] = pic_at if k == 0 else round(sp["words"][0]["start"] - v0, 3)
    for k, sp in enumerate(spans):
        sp["to"] = spans[k + 1]["from"] if k + 1 < len(spans) else D
    asked_work = []
    if not physique and (shots.get("workout") or shots.get("avoid")):
        lib, named, asked_work = requested_workout(lib, named, shots, shots_done, shots_not_done)
        byfile = {c["file"]: c for c in lib}
    named_work = [] if physique else \
        [byfile[f] for n in named for f in byfile if f.rsplit(".", 1)[0] == n and not byfile[f].get("shirtless")]
    for c in named_work:
        fam = families(c.get("exercise") or "", parents=True)
        if want and not set(fam) & set(want) and not {PARENT.get(x) for x in want} & set(fam):
            blockers.append(f"the card names {c['file']} ({c.get('exercise')}), but the read is about "
                            f"{' and '.join(want)}: unrelated footage isn't used")
    used, missing = set(), ([gap] if physique and gap else [])
    min_clip = float(cfg.get("min_clip_s") or 4.0)
    for sp in spans:
        pool = [c for c in named_work if sp["fam"] in families(c.get("exercise") or "", parents=True)]
        more = sorted((c for c in lib if not c.get("shirtless") and c not in pool
                       and sp["fam"] in families(c.get("exercise") or "", parents=True)),
                      key=lambda c: c.get("captured") or "", reverse=True)
        need = sp["to"] - sp["from"] - sum(g["out"] - g["in"] for c in pool for g in c.get("segments") or [])
        if tpl.get("examples_ok") and not any(c.get("segments") for c in pool + more):
            # one side of a comparison isn't filmed (or its clips have no usable stretch yet): show the side that is,
            # as an example, never unrelated footage
            for f in [x for x in dict.fromkeys(first) if x and x != sp["fam"]]:  # only what this read talks about
                ex = sorted((c for c in lib if not c.get("shirtless") and c.get("segments")
                             and f in families(c.get("exercise") or "", parents=True)),
                            key=lambda c: c.get("captured") or "", reverse=True)
                if ex:
                    more = ex
                    notes.append(f"Nothing filmed shows {sp['fam']}; the lines about it show the {f} footage as an "
                                 "example, cut as separate clips (not presented as one session).")
                    break
        if more and (not pool or need > 0.05):
            pool += more
            notes.append(f"For the {sp['fam']} lines the library's {', '.join(c['file'] for c in more)} "
                         f"{'is' if len(more) == 1 else 'are'} also used (not named on the card).")
        t0 = sp["from"]
        cands = [(c, g) for c in pool for g in c.get("segments") or [] if (c["file"], g["in"], g["out"]) not in used]
        if not asked_work:  # clips the notes ask for keep their order; else one continuous set wins
            cands = one_set(cands, sp["to"] - sp["from"])
        # not enough working sets for these lines: show a few seconds of setup before a set (and its set-down after),
        # never footage of him talking to camera, walking off or resting, and never another set's reps
        short = (sp["to"] - sp["from"]) - sum(g["out"] - g["in"] for _, g in cands)
        ext = {}
        for c, g in cands:
            if short <= 0.05:
                break
            lead, tail = spare(c, g)
            a = min(short, lead)
            b = min(short - a, tail)
            if a + b > 0.05:
                ext[(c["file"], g["in"])] = (round(a, 2), round(b, 2))
                short -= a + b
        # still short after that: the footage plays slowed down (evenly, never below SLOW_MIN) to cover the lines
        speed = 1.0
        if cands and short > 0.05:
            avail = (sp["to"] - sp["from"]) - short
            speed = max(SLOW_MIN, math.floor(avail / (sp["to"] - sp["from"]) * 1000) / 1000)
        for j, (c, s) in enumerate(cands):
            left = sp["to"] - t0
            if left <= 0.05:
                break
            used.add((c["file"], s["in"], s["out"]))
            lead, tail = ext.get((c["file"], s["in"]), (0.0, 0.0))
            s_in, s_out = s["in"] - lead, s["out"] + tail
            setlen = (s_out - s_in) / speed  # on screen
            take_s = min(setlen, left)
            if setlen <= left and 0.05 < left - setlen < min_clip and j + 1 < len(cands) and left - min_clip >= min_clip:
                take_s = left - min_clip  # leave the next set a real shot, not a flash: this one shows its ending
            scene = bool(set(families(c.get("exercise") or "")) & SCENES)
            a, part = (s_in, "whole stretch" if scene else "whole working set") if take_s >= setlen - 0.01 else (
                round(s_out - take_s * speed, 2), "steady ending of the stretch" if scene
                else "uninterrupted ending through the final rep")
            if lead and a < s["in"]:
                part = f"{s['in'] - a:.1f} s of setup, then the " + part
            if tail:
                part += f", then {tail:.1f} s of set-down"
            if speed < 1:
                part += f", slowed to {speed:.0%} speed"
            shown_s = min((s_out - a) / speed, left)
            timeline.append({"from": round(t0, 3), "to": round(t0 + shown_s, 3),
                             "what": f"{'footage' if scene else 'workout'}: {part}",
                             "clip": c["file"], "in": round(a, 2), "out": round(s_out, 2), "exercise": c.get("exercise"),
                             "set": s.get("kind"), **({"speed": speed} if speed < 1 else {})})
            t0 += shown_s
        if sp["to"] - t0 > 0.05:
            gap_words = [w["w"] for w in sp["words"] if w["end"] - v0 > t0 + 0.05] or [w["w"] for w in sp["words"][-6:]]
            missing.append({"from": round(t0, 2), "to": round(sp["to"], 2), "seconds": round(sp["to"] - t0, 1),
                            "lines": " ".join(gap_words), "exercise": sp["fam"] or "?"})
            blockers.append(f"footage runs out: {sp['to'] - t0:.1f} s of {sp['fam'] or 'matching'} workout picture is "
                            f"missing for \"{' '.join(gap_words)[:160]}\" ({t0:.1f}–{sp['to']:.1f} s). The read isn't "
                            "cut, and the footage there is already slowed to the {SLOW_MIN:.0%} limit; add a same-exercise clip to the "
                            "B-roll folder")
    timeline.sort(key=lambda x: x["from"])
    for x in timeline:
        if x["to"] - x["from"] < min_clip - 0.05:
            blockers.append(f"{x['clip']} would be on screen only {x['to'] - x['from']:.1f} s at {mmss(x['from'])} "
                            f"(shots are at least {min_clip:g} s)")
    caps = [{"w": w["w"], "start": round(w["start"] - v0, 3), "end": round(min(w["end"], v1) - v0, 3), "i": i}
            for i, w in enumerate(words) if v0 <= w["start"] < v1]
    caps, fixes_done, fix_probs = fix_captions(caps, (revision or {}).get("caption_fixes") or [])
    blockers += fix_probs
    plan = {"mode": "voiceover", "post": f"{take['id']}", "title": card["title"],
            "card": {"url": card["url"], "title": card["title"], "notes_hash": card["notes_hash"], "hook": card["hook"]},
            "template": {"id": tid, "name": (TEMPLATES.get(tid) or {}).get("name"), "mode": "new voiceover",
                         "beats": beats_out},
            "take": {"id": take["id"], "original": take["original"], "kind": take["kind"], "sha": take["sha"],
                     "narration": take["narration"], "duration_s": dur},
            "voice": {"from": v0, "to": v1, "seconds": D, "last_word": words[last_i]["w"], "end_heard": end_heard,
                      "beat_s": round(v1 - end_word, 2)},
            "hook": {"text": " ".join(w["w"] for w in words[first_i:hook_last_i + 1]), "cut_at": cut_at,
                     "heard": hook_heard},
            "overlay": {"title": card["title"], "label": label, "label_until": cut_at, "stamp_px": STAMP_PX,
                        **({"subtitle": subtitle} if subtitle else {}),
                        **({"subtitle_until": cut_at} if subtitle and (tpl.get("subtitle") or {}).get("until", "hook")
                           == "hook" else {}),
                        **({"result": result} if result else {})},
            "captured": cap, "caption_fixes": fixes_done,
            "timeline": timeline, "captions": caps, "missing": missing, "blockers": blockers, "notes": notes}
    workout_done(timeline, asked_work, shots_done, shots_not_done)
    if questions:
        plan["questions"] = questions
    if shots:
        plan.update(shots=shots, shots_done=shots_done, shots_not_done=shots_not_done)
    plan["hash"] = plan_hash(plan)
    return plan


def physique_cover(cfg: dict, lib: list[dict], op: dict | None, D: float, min_clip: float,
                   notes: list, shots: dict | None = None, done: list | None = None,
                   not_done: list | None = None) -> tuple[list[dict], dict | None]:
    """A check-in's picture: moving physique footage at normal speed under the whole read, through the sign-off.
    The newest usable front pose first (continuing on from the opener), then that clip's back pose, then the same
    day's other physique clips, fronts before backs, newest first. Every range is eligible under the profile rules;
    each shot but the last keeps FADE_S more footage for its fade into the next. Never slowed, looped or frozen.
    A revision's requests ("physique": the shots after the opener, in order; "ending": the shot through the final
    frame; "avoid") are checked against the tagged physique footage; only the ending may repeat an earlier shot.
    (timeline, the uncovered stretch or None)."""
    shots = shots or {}
    done, not_done = (done if done is not None else []), (not_done if not_done is not None else [])
    vids = [c for c in lib if c.get("shirtless") and c.get("segments") and Path(c["file"].split("#")[0]).suffix.lower()
            in VIDEO_EXT]
    avoid = {clip_stem(x) for x in shots.get("avoid") or []}
    if avoid:
        keep = [c for c in vids if clip_stem(c["file"]) not in avoid or (op and c["file"] == op["clip"])]
        for x in sorted(avoid):
            done.append(f"physique: {x} left out, as the notes ask")
        vids = keep
    newest = lambda c: c.get("captured") or ""  # noqa: E731
    if op:
        first = next((c for c in vids if c["file"] == op["clip"]), None)
    else:
        first = max((c for c in vids if "#" not in c["file"]), key=newest, default=None)
    if not first:
        return [], {"from": 0.0, "to": round(D, 2), "seconds": round(D, 1), "lines": "", "exercise": "physique"}
    day = local_day(first.get("captured"))
    same = [c for c in vids if c is not first and local_day(c.get("captured")) == day]
    back = [c for c in same if c["file"] == first["file"] + "#back"]
    order = [first] + back + sorted((c for c in same if "#" not in c["file"]), key=newest, reverse=True) + \
        sorted((c for c in same if "#" in c["file"] and c not in back), key=newest, reverse=True)
    asked = []  # the notes' shots after the opener, each checked against its tagged physique range
    for r in shots.get("physique") or []:
        got = physique_request(vids, r, "physique shot", not_done)
        if got:
            asked.append(got)
    if asked:
        order = ([first] if op else []) + [c for c, _, _ in asked]
        rng = {id(c): (a, b) for c, a, b in asked}
    else:
        rng = {}
    tl, t, why = [], 0.0, []
    for k, c in enumerate(order):
        left = round(D - t, 3)
        if left <= 0.05:
            break
        seg = c["segments"][0]
        s_in, s_out = (float(op["in"]) if (op and c is first) else float(seg["in"])), float(seg["out"])
        if id(c) in rng:  # the range the notes ask for; never a stretch already shown
            s_in, s_out = rng[id(c)]
            if any(x["clip"] == c["file"] and x["in"] < s_out and s_in < x["out"] for x in tl):
                not_done.append(f"physique shot {c['file']} {s_in:g}–{s_out:g} s: it repeats footage already shown "
                                "earlier; only the ending may repeat an earlier shot")
                continue
        room = s_out - s_in
        if room >= left:  # the last shot: runs to the end of the video, no fade after it
            length, fade = left, False
        else:
            length, fade = round(room - FADE_S, 3), True
            if 0 < left - length < min_clip and length - (min_clip - (left - length)) >= min_clip:
                length = round(left - min_clip, 3)  # leave the next shot a real shot, not a flash
        if c is first and op:  # the opener's own clip, continued: same start, checked again over the longer range
            ok, where = common.people_clear(cfg, c["file"], s_in, s_in + length + (FADE_S if fade else 0))
            if ok is not True:  # keep the opener as planned, fading out where the pose allows
                length = float(op["to"])
                fade = s_in + length + FADE_S <= s_out + 0.01 and bool(op.get("fade_out"))
                why.append(f"{c['file']} past the hook: " + ("another person is in frame" if ok is False else
                                                             "the people check couldn't run") + (f" ({where})" if where else ""))
            a = s_in
        else:
            if length < min_clip:
                why.append(f"{c['file']}: its pose ({room:.1f} s) is too short for a {min_clip:g} s shot")
                continue
            a = common.clear_start(cfg, c["file"], [(s_in, s_out)], length + (FADE_S if fade else 0), [], why)
            if a is None:
                if id(c) in rng:
                    not_done.append(f"physique shot {c['file']} {s_in:g}–{s_out:g} s: no stretch of it passed the locker-room check")
                continue
            if id(c) in rng:
                done.append(f"physique: {c['file']} {a:.1f}–{a + length:.1f} s at {mmss(t)}–{mmss(t + length)}, as the "
                            "notes ask")
        view = "back" if "#back" in c["file"] or "back" in str(seg.get("kind") or "").lower() else "front"
        tl.append({"from": round(t, 3), "to": round(t + length, 3), "what": f"physique {view} (moving, normal speed)",
                   "clip": c["file"], "in": round(a, 2), "out": round(a + length, 2), **({"fade_out": True} if fade else {})})
        t = round(t + length, 3)
    if shots.get("ending"):  # before the last fade is dropped: the shot before the ending keeps its checked fade
        tl, t = physique_ending(cfg, vids, tl, t, D, min_clip, shots["ending"], done, not_done,
                                float(op["to"]) if op else 0.0)
    if tl:
        tl[-1].pop("fade_out", None)  # nothing follows the last shot
    notes.append("Physique check-in: the whole read plays over moving physique footage at normal speed ("
                 + ", ".join(f"{x['clip']} {x['in']:.1f}–{x['out']:.1f} s" for x in tl) + "); no workout footage."
                 + (" Not used: " + "; ".join(why) if why else ""))
    if D - t > 0.05:
        return tl, {"from": round(t, 2), "to": round(D, 2), "seconds": round(D - t, 1), "lines": "", "exercise": "physique"}
    return tl, None


def physique_request(vids: list[dict], r, what: str, not_done: list) -> tuple[dict, float, float] | None:
    """One requested physique shot ({"clip": "IMG_0293.MOV" or "IMG_0293.MOV#back", "view": "back", "in", "out"}) →
    (its tagged physique clip, start, end), the range inside one tagged physique range; else None, with the reason."""
    r = r if isinstance(r, dict) else {"clip": r}
    name = str(r.get("clip") or "")
    back = "#back" in name.lower() or str(r.get("view") or "").lower() == "back"
    c = next((c for c in vids if clip_stem(c["file"]) == clip_stem(name) and ("#back" in c["file"]) == back), None)
    if c is None:
        tagged = ", ".join(c["file"] for c in vids) or "none"
        not_done.append(f"{what} {name}{' (back)' if back and '#' not in name else ''}: not a tagged moving physique "
                        f"clip (tagged: {tagged})")
        return None
    try:
        a = float(r["in"]) if r.get("in") is not None else None
        b = float(r["out"]) if r.get("out") is not None else None
    except (TypeError, ValueError):
        not_done.append(f"{what} {c['file']}: the requested times aren't numbers")
        return None
    segs = c["segments"]
    seg = next((g for g in segs if (a is None or g["in"] - 0.5 <= a < g["out"]) and (b is None or g["in"] < b <= g["out"] + 0.5)
                and (a is None or b is None or a < b)), None)
    if not seg:
        sets = ", ".join(f"{g['in']:g}–{g['out']:g} s" for g in segs)
        not_done.append(f"{what} {c['file']} {a if a is not None else '…'}–{b if b is not None else '…'} s: outside its "
                        f"tagged physique range ({sets}), so it isn't used")
        return None
    a = max(float(seg["in"]), a) if a is not None else float(seg["in"])
    b = min(float(seg["out"]), b) if b is not None else float(seg["out"])
    return c, round(a, 2), round(b, 2)


def physique_ending(cfg: dict, vids: list[dict], tl: list[dict], t: float, D: float, min_clip: float, want,
                    done: list, not_done: list, hook_end: float = 0.0) -> tuple[list[dict], float]:
    """The notes' ending: one physique shot at normal speed through the final frame (sign-off and beat), which may
    repeat a clip or range shown earlier. It starts at the requested output time ("from"), else where its requested
    range ends on the final frame, else where the current last shot starts. Shots before it are trimmed to meet it
    and fade into it. A range too short is never stretched: the ending stays as it was, with the reason."""
    want = want if isinstance(want, dict) else {"clip": want}
    got = physique_request(vids, want, "ending", not_done)
    if not got or not tl:
        return tl, t
    c, a, b = got
    try:
        S = float(want["from"]) if want.get("from") is not None else (
            D - (b - a) if want.get("out") is not None else tl[-1]["from"])
    except (TypeError, ValueError):
        not_done.append(f"ending {c['file']}: the requested output time isn't a number")
        return tl, t
    S, L = round(S, 3), round(D - S, 3)
    if S < hook_end - 0.05:
        not_done.append(f"ending {c['file']} from {mmss(S)}: that's inside the hook (to {mmss(hook_end)}), which stays "
                        "on the opener")
        return tl, t
    if L < min_clip - 0.05 or S < min_clip - 0.05:
        not_done.append(f"ending {c['file']} from {mmss(S)}: it would leave a shot under {min_clip:g} s")
        return tl, t
    if b - a < L - 0.05:
        not_done.append(f"ending {c['file']} {a:g}–{b:g} s: {b - a:.1f} s of footage for the {L:.1f} s from {mmss(S)} "
                        "through the final frame; footage isn't slowed, looped or frozen, so the ending stays as it was")
        return tl, t
    ok, where = common.people_clear(cfg, c["file"], a, round(a + L, 2))
    if ok is not True:
        not_done.append(f"ending {c['file']} {a:g}–{a + L:.2f} s: " + ("another person is in frame" if ok is False else
                        "the people check couldn't run") + (f" ({where})" if where else ""))
        return tl, t
    keep = []
    for x in tl:
        if x["from"] >= S - 0.05:
            continue
        x = dict(x)
        if x["to"] > S:  # trimmed: its people check already covered the footage after the new end
            x["out"] = round(x["in"] + (S - x["from"]), 2)
            x["to"] = S
            x["trimmed"] = True
        keep.append(x)
    for x in keep[:-1]:
        x.pop("trimmed", None)
    if keep:  # the shot before the ending fades into it where its checked pose has the footage
        x = keep[-1]
        seg = next((v for v in vids if v["file"] == x["clip"]), {"segments": [{"out": x["out"]}]})["segments"][0]
        if (x.pop("trimmed", False) or x.get("fade_out")) and x["out"] + FADE_S <= float(seg["out"]) + 0.01:
            x["fade_out"] = True
        else:
            x.pop("fade_out", None)
    earlier = [x for x in keep if x["clip"] == c["file"]]
    view = "back" if "#back" in c["file"] else "front"
    keep.append({"from": S, "to": round(D, 3), "what": f"physique {view} (moving, normal speed, through the sign-off)",
                 "clip": c["file"], "in": a, "out": round(a + L, 2), "ending": True,
                 **({"repeats": True} if earlier else {})})
    done.append(f"ending: {c['file']} {a:.1f}–{a + L:.1f} s at {mmss(S)}–{mmss(D)}, normal speed, through the final frame"
                + (f" (repeats the earlier shot of {c['file']} at {mmss(earlier[0]['from'])}–{mmss(earlier[0]['to'])})"
                   if earlier else ""))
    return keep, round(D, 3)


def ending_change(old: dict, new: dict, ov: int, nv: int) -> str | None:
    """The last shot's change between two plans, exactly: source clip and range, and its output range."""
    if not old.get("timeline") or not new.get("timeline"):
        return None
    o, n = old["timeline"][-1], new["timeline"][-1]
    key = lambda x: (x["clip"], round(x["in"], 2), round(x["out"], 2), round(x["from"], 2), round(x["to"], 2))  # noqa: E731
    if key(o) == key(n):
        return None
    f = lambda x: (f"{x['clip']} {x['in']:.1f}–{x['out']:.1f} s (output {mmss(x['from'])}–{mmss(x['to'])})")  # noqa: E731
    return (f"Ending: v{ov} {f(o)} → v{nv} {f(n)}, normal speed"
            + (", repeats an earlier shot" if n.get("repeats") else ""))


def plan_hash(plan: dict) -> str:
    keep = {k: plan[k] for k in ("card", "take", "template", "voice", "hook", "overlay", "timeline", "captions")}
    return hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:10]


def mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def to_markdown(plan: dict, version: int, cfg: dict | None = None) -> str:
    """The Notion review, generated only from the plan the renderer uses."""
    who = common.people(cfg or {})
    v, h, o = plan["voice"], plan["hook"], plan["overlay"]
    L = [f"## Voiceover plan v{version} · {plan['take']['id']} · plan {plan['hash']}", "",
         f"Take: {plan['take']['original']} ({plan['take']['kind']}), played as recorded.", "",
         f"### Template: {plan['template']['id'] or 'none'}" + (f" · {plan['template']['name']}"
                                                                 if plan['template']['name'] else "")
         + (" (the whole read over the physique, sign-off with a beat)"
            if any(b.get("over") == "physique" for b in plan["template"]["beats"]) else
            " (hook over the physique, the read over the workout, sign-off with a beat)" if plan["template"]["beats"]
            and plan["template"]["beats"][0].get("over") else " (the read over the workout)"),
         *[f"- {b['beat'][0].upper() + b['beat'][1:]} ({mmss(b['from'])}–{mmss(b['to'])}"
           + (f", over the {b['over']}" if b.get("over") else "")
           + (f", then a {b['beat_after_s']:.1f} s beat" if "beat_after_s" in b else "") + f"): \"{b['text']}\""
           for b in plan["template"]["beats"]], "",
         "### Voice", f"- Plays whole at its natural pace: {mmss(v['from'])}–{mmss(v['to'])} of the take, "
         f"{v['seconds']:.1f} s. No cuts, no pause removal, no speed change, no time cap.",
         f"- Ends on \"{v['last_word']}\" (heard in full: {'yes' if v['end_heard'] else 'NO'}) with a {v['beat_s']:.1f} s "
         "beat after it.", "",
         "### Opener and cut", f"- Hook: \"{h['text']}\"" + (
             " (heard in full by ear)." if h["heard"] else
             f" (by ear its last word runs straight into the next one, so it never ends in silence; the voice isn't cut)."),
         (f"- The hook ends at {mmss(h['cut_at'])} output (source {mmss(v['from'] + h['cut_at'])}); the physique "
          "footage continues (front, then back), no workout footage."
          if any(b.get("over") == "physique" for b in plan["template"]["beats"]) else
          f"- Cut to the workout at {mmss(h['cut_at'])} output (source {mmss(v['from'] + h['cut_at'])}), "
          + ("right after the hook's last word." if h["heard"] else "at the first pause after the hook's last word.")),
         f"- On-screen title: \"{o['title']}\". Label: " + (f"\"{' / '.join(o['label'])}\" until {mmss(o['label_until'])}"
                                                           + (f", large ({o['stamp_px']} px; title 56 px)"
                                                              if o.get("stamp_px") else "")
                                                           if o["label"] else "none") + ".",
         *([f"- Subtitle under the title: \"{o['subtitle']}\""
            + (f" until {mmss(o['subtitle_until'])} (the cut to the demonstration)." if o.get("subtitle_until") is not None
               else " for the whole video.")] if o.get("subtitle") else []),
         *([f"- Result overlay {mmss(o['result']['from'])}–{mmss(o['result']['to'])}, from when {who['creator']} says "
            f"{o['result']['when']}: \"{' / '.join(o['result']['lines'])}\"."] if o.get("result") else []), "",
         "### Timeline (output time → source)"]
    for x in plan["timeline"]:
        L.append(f"- {mmss(x['from'])}–{mmss(x['to'])}: {x['what']} · {x.get('still_of') or x['clip']}"
                 + ("" if x.get("still_of") else f" {mmss(x['in'])}–{mmss(x['out'])}")
                 + (f" ({x['exercise']})" if x.get("exercise") else "")
                 + (", fades out into the next shot" if x.get("fade_out") else ""))
    for g in plan["missing"]:
        L.append(f"- {mmss(g['from'])}–{mmss(g['to'])}: MISSING {g['seconds']} s of {g['exercise']} footage")
    L += ["", f"### Captions (what {who['creator']} says)", " ".join(c["w"] for c in plan["captions"]), ""]
    for f in plan.get("caption_fixes") or []:
        L.insert(-1, f"- Caption spelling fix (audio unchanged): \"{f['heard']}\" → \"{f['correct']}\" ({f['times']}×)")
    rv = plan.get("revision")
    if rv:
        L += [f"### Revision of v{rv['from_version']}",
              f"- {who['notes_heading']} on v{rv['from_version']}: " + (f"\"{rv['notes'][:600]}\"" if rv.get("notes") else "none written"),
              *[f"- Done: {x}" for x in rv.get("done") or []],
              *[f"- Not done in this version: {x}" for x in rv.get("not_done") or []], ""]
    if plan["notes"]:
        L += ["### Notes", *[f"- {n}" for n in plan["notes"]], ""]
    if plan["blockers"]:
        L += ["### Blockers (not renderable)", *[f"- {b}" for b in plan["blockers"]], ""]
    L += [f"### {who['notes_heading']}", "- (write changes requested here)"]
    return "\n".join(L)


# ---------- 4. post, approve, render ----------

def post(cfg: dict, take: dict, plan: dict, version: int) -> None:
    from script import post_script
    md = to_markdown(plan, version, cfg)
    post_script(cfg, {"brief": {"page_url": plan["card"]["url"]}, "version": version, "sid": take["id"]}, md)
    take.update(status="posted", version=version, posted=now(), plan=plan)
    d = Path(take["local"]).parent
    (d / f"plan-v{version}.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    (d / f"plan-v{version}.md").write_text(md)
    log(cfg, take["id"], "Note", f"Voiceover plan v{version} posted for review: {plan['title']}",
        f"Plan {plan['hash']} from {take['original']}. Review it on the card; nothing renders before approval.",
        card=plan["card"]["url"], for_="creator", prod_status="Script posted")


def blocker_on_card(cfg: dict, take: dict, card: dict, blockers: list[str]) -> None:
    """The exact blockers, written on the card itself (once per distinct set), so the card says why nothing is posted."""
    h = hashlib.sha1(json.dumps(blockers).encode()).hexdigest()[:10]
    if take.get("blocker_on_card") == h:
        return
    try:
        notion_api.append_text(cfg, card["url"], f"Production blocker · {take['original']} · "
                               f"{datetime.now():%b %-d %-I:%M %p}",
                               ["No plan is posted for this recording until these are resolved:"]
                               + [f"• {b}" for b in blockers])
        take["blocker_on_card"] = h
    except notion_api.NotionError as e:
        print(f"{take['original']}: couldn't write the blocker on the card ({str(e)[:120]}); it's in the Production log")


def footage_gaps(lifts: list[str], lib: list[dict], examples_ok: bool = False) -> list[str]:
    """The named lifts with no saved range that shows them at normal speed (a full set, or its continuous final reps),
    read from the B-roll library's tags only."""
    from inventory import set_kind
    have = set()
    for c in lib:
        if c.get("shirtless"):
            continue
        fam = set(families(c.get("exercise") or "", parents=True))
        if any((fam & SCENES or set_kind(x.get("kind", "")) in ("full set", "final reps")) and x["out"] - x["in"] >= 2
               for x in c.get("segments") or []):
            have |= fam
    missing = [x for x in lifts if x not in have]
    if examples_ok and len(missing) < len(lifts):
        return []  # a comparison with one side filmed: that side is shown as an example
    return missing


def plan_takes(cfg: dict, st: dict, cards: list[dict], posting: bool) -> None:
    from broll import library_path
    lib, lp = library(cfg), library_path(cfg)
    by_url = {c["url"]: c for c in cards}
    gaps = []
    for tid, t in st["takes"].items():
        if t["status"] not in ("matched", "blocked"):
            continue
        card = by_url.get(t["match"]["card"])
        if not card:
            continue
        t["id"] = tid
        sig = hashlib.sha1(json.dumps([PLAN_RULES, card["notes_hash"], measurements(cfg),
                                       lp.stat().st_mtime if lp.exists() else 0]
                                      ).encode()).hexdigest()[:10]
        if t["status"] == "blocked" and t.get("sig") == sig:
            continue  # nothing changed since the blockers were logged
        missing = [] if physique_template(card.get("template")) else footage_gaps(
            card.get("lifts") or [], lib, (TEMPLATES.get(card.get("template")) or {}).get("examples_ok", False))
        if missing:  # checked before any plan is written; the other recordings keep moving
            t.update(status="blocked", sig=sig, footage_gaps=missing,
                     why="no saved footage shows " + ", ".join(missing) + " at normal speed")
            gaps.append((tid, t, card, missing))
            print(f"{t['original']}: held, no usable footage for {', '.join(missing)}")
            continue
        t.pop("footage_gaps", None)
        try:
            plan = build_plan(cfg, t, card, lib, used=common.used_openers(cfg, st["takes"], tid))
        except Exception as e:  # noqa: BLE001
            t.update(status="blocked", sig=sig, why=str(e)[-300:])
            log(cfg, tid, "Held", f"Voiceover plan failed: {card['title']}", str(e)[-500:], card=card["url"],
                status="Open", for_="creator", contact_class="technical")
            continue
        t["sig"] = sig
        d = Path(t["local"]).parent
        (d / "plan-latest.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))
        (d / "plan-latest.md").write_text(to_markdown(plan, (card.get("version") or 0) + 1, cfg))
        if plan["blockers"]:
            t.update(status="blocked", plan=plan)
            blocker_on_card(cfg, t, card, plan["blockers"])
            asks = set(plan.get("questions") or []) >= set(plan["blockers"])  # only card questions: the reviewer's
            block(cfg, tid, f"{'Question' if asks else 'Voiceover plan not posted'}: {card['title']}",
                  ("Before this plan can be posted:\n- " if asks else "These can't be done as asked:\n- ")
                  + "\n- ".join(plan["blockers"]), card=card["url"], for_="reviewer" if asks else "creator",
                  unblock="fix what's listed (on the card or in the footage). Production plans this again by itself "
                          "whenever the card or the B-roll library changes.", contact_class="operational")
            print(f"{t['original']}: blocked ({len(plan['blockers'])})")
        elif posting:
            post(cfg, t, plan, (card.get("version") or 0) + 1)
            print(f"{t['original']}: plan v{t['version']} posted")
        else:
            t.update(status="planned", plan=plan)
            print(f"{t['original']}: planned (not posted: --no-post)")
    if gaps:  # one question for every gap found in this run
        log(cfg, gaps[0][0], "Question", f"Footage needed before {len(gaps)} voiceover plan(s)",
            "No saved range shows these lifts at normal speed (a full set or its final reps), so these plans weren't "
            "written; the other recordings went ahead:\n" + "\n".join(
                f"- {c['title']} ({t['original']}): {', '.join(m)}" for _, t, c, m in gaps)
            + "\nUpload a set to the B-roll folder, or change the lifts on the card; production plans it on its next run.",
            status="Open", for_="creator", contact_class="owner-relay")


REVISE_PHYSIQUE = """the opener is the newest usable moving front-pose footage at normal speed over the whole spoken hook,
eligible under the profile rules (unless the notes name a different opener); the label is the latest confirmed height and
weight only, in large text in safe space, no date; """
REVISE_OPENER = """
- "opener": the front-pose clip that opens the video, and optionally its start in the source: {{"clip": "IMG_0285.MOV",
  "in": 0.0}}. It still has to last the whole spoken hook and be eligible under the profile rules; production checks that."""
WORKOUT_RULE = """workout footage follows the lifts he names,
a whole set or its uninterrupted ending through the final rep, one continuous set when one is long enough."""
WORKOUT_FIELDS = """- "workout": the workout clips to use, in order, each optionally with an exact source range:
  [{{"clip": "IMG_0279.MOV", "in": 15.6, "out": 44.0}}]. Only clips in the library below.
- "avoid": clips the notes say not to use, e.g. ["IMG_0251.MOV"].{opener_field}
- "cut_after": the spoken word after which the picture cuts from the opener to the workout, e.g. "pull-ups"."""
WORKOUT_SHAPE = """{{"workout": [...] or null, "avoid": [...] or null, "opener": {{...}} or null, "cut_after": "..." or null}}"""
# a check-in (progress-check templates): the whole read plays over physique footage, so its revisions choose physique
# shots, checked against the tagged physique clips, never the workout B-roll
PHYSIQUE_RULE = """this is a check-in: the whole read plays over moving physique
footage at normal speed (the newest front pose, then its back pose), with no workout footage. Posting the new version
for review as Pending, checking the export after it renders and leaving scheduling alone are also already production's
workflow: list those in done_by_rules."""
PHYSIQUE_FIELDS = """- "physique": the shots after the opener, in order, when the notes re-cut them: [{{"clip": "IMG_0293.MOV",
  "view": "front" or "back", "in": 0.0, "out": 10.6}}]. Only clips in the library below, inside their tagged range.
- "ending": the one shot that runs through the final frame (the sign-off and its beat), when the notes change it:
  {{"clip": "IMG_0293.MOV", "view": "front", "in": 0.0, "out": 10.6 or null, "from": the output time it starts, in
  seconds as the current plan gives it (27.25 for "0:27.2" when a shot there starts at 27.25), or null}}. It may repeat a clip or range shown earlier; it plays at normal speed, never slowed or looped.
- "avoid": clips the notes say not to use, e.g. ["IMG_0294.MOV"].{opener_field}"""
PHYSIQUE_SHAPE = """{{"physique": [...] or null, "ending": {{...}} or null, "avoid": [...] or null, "opener": {{...}} or null}}"""
REVISE_PROMPT = """Production made a cut plan for a voiceover video. The reviewer marked it "Changes requested" and wrote
the notes below. Production's standing rules ALREADY apply to the new version, so they are done, not requests to
carry out: {physique_rules}the voice plays whole at its original speed, untouched; {footage_rule}
Besides those, production can make two kinds of change:
1) caption SPELLING fixes (the audio is never changed);
2) FOOTAGE and TIMING changes, rebuilt from this same recording and the footage library below. Fill "shots" ONLY with
what the notes (or the card's current shot notes, where the notes point to them) actually ask for; leave the rest out.
Times are seconds in the source clip (0:15.6 = 15.6).
{shot_fields}
Slow motion, loops, other speeds, new recordings or words that weren't said can't be done: list them in not_done.
Caption lines the notes are about (the rest are unchanged): {captions}
Current plan's opener and footage: {timeline}
Card's current shot notes: {shot_notes}
Footage library (file · lift · usable sets, seconds in the source): {library}
Reviewer's notes: {notes}
Reply with only JSON: {{"caption_fixes": [{{"heard": "words exactly as they appear in the captions", "correct": "..."}}],
"shots": {shots_shape},
"done_by_rules": ["each request the standing rules above already carry out, briefly"],
"not_done": ["each other request this revision does not carry out, briefly, e.g. post copy, slow motion"]}}"""


def library_text(lib: list[dict], card: dict | None) -> str:
    """The clips a revision may pick from: the card's lifts and named clips, and front-pose clips for the opener.
    A check-in's: the tagged moving physique clips, front and back, with what each shows and the day it was filmed."""
    if physique_template((card or {}).get("template")):
        out = [f"{c['file'].split('#')[0]} · physique {'back' if '#back' in c['file'] else 'front'} · filmed "
               f"{local_day(c.get('captured'))} · "
               + ", ".join(f"{g['in']:g}–{g['out']:g} ({g.get('kind') or 'pose'})" for g in c["segments"])
               for c in lib if c.get("shirtless") and c.get("segments")
               and Path(c["file"].split("#")[0]).suffix.lower() in VIDEO_EXT]
        return "\n".join(out[:40]) or "(no tagged physique clips)"
    want = set((card or {}).get("lifts") or [])
    named = set(named_clips((card or {}).get("shots") or ""))
    out = []
    for c in lib:
        if not c.get("segments"):
            continue
        front = c.get("shirtless") and "#" not in c["file"]
        if c.get("shirtless") and not (front and PHYSIQUE_OPENER):
            continue
        fam = set(families(c.get("exercise") or "", parents=True))
        if not front and want and not (fam & want) and clip_stem(c["file"]) not in named:
            continue
        sets = ", ".join(f"{g['in']:g}–{g['out']:g} ({g.get('kind') or 'set'})" for g in c["segments"])
        out.append(f"{c['file']} · {'front pose (opener)' if front else c.get('exercise')} · {sets}")
    return "\n".join(out[:40]) or "(no tagged clips)"


def caption_lines_for(plan: dict, notes: str) -> str:
    """Only the caption lines the notes are about (quoted, or sharing two or more words with them): a spelling fix
    names its words, and the rest of the captions stay as they are. "(none of the captions)" when no line fits."""
    from script import note_words
    lines, cur = [], []
    for c in plan.get("captions") or []:
        cur.append(str(c["w"]))
        if re.search(r"[.?!][\"')]*$", cur[-1]):
            lines.append(" ".join(cur))
            cur = []
    if cur:
        lines.append(" ".join(cur))
    quotes = [q.lower() for q in re.findall(r"[\"“']([^\"“”']{3,})[\"”']", notes or "")]
    nw = note_words(notes)
    need = 1 if len(nw) <= 3 else 2  # a short note ("spell Rogue right") can only share one word
    hit = [ln for ln in lines if any(q in ln.lower() for q in quotes) or len(nw & note_words(ln)) >= need]
    return " / ".join(hit)[:3000] or "(none of the captions: the notes name no caption words)"


def revision_requests(cfg: dict, notes: str, plan: dict, card: dict | None = None, lib: list | None = None) -> dict:
    """the reviewer's notes → what this revision changes: caption fixes (the fast path) and footage or timing changes
    ("shots"), both applied and checked by code."""
    if not notes.strip():
        return {"caption_fixes": [], "shots": {}, "done_by_rules": [], "not_done": []}
    from publish import json_in, run_claude
    phys = physique_template((card or {}).get("template"))
    tl = "; ".join(f"{x['what']} {x['clip']} {x['in']}–{x['out']} s"
                   + (f" at output {x['from']}–{x['to']} s" if phys else "") for x in plan["timeline"])
    template = common.speak(cfg, REVISE_PROMPT.replace("{footage_rule}", PHYSIQUE_RULE if phys else WORKOUT_RULE)
                            .replace("{shot_fields}", PHYSIQUE_FIELDS if phys else WORKOUT_FIELDS)
                            .replace("{shots_shape}", PHYSIQUE_SHAPE if phys else WORKOUT_SHAPE)
                            .replace("{physique_rules}", REVISE_PHYSIQUE if PHYSIQUE_OPENER else "")
                            .replace("{opener_field}", REVISE_OPENER if PHYSIQUE_OPENER else ""))
    res = json_in(run_claude(template.format(captions=caption_lines_for(plan, notes), timeline=tl,
                                             shot_notes=((card or {}).get("shots") or "(none)")[:3000],
                                             library=library_text(lib or [], card), notes=notes[:4000]), timeout=300))
    sh = res.get("shots") if isinstance(res.get("shots"), dict) else {}
    if not PHYSIQUE_OPENER:
        sh.pop("opener", None)
    for k in (("workout", "cut_after") if phys else PHYSIQUE_KEYS):  # a check-in has no workout footage
        sh.pop(k, None)
    return {"caption_fixes": [f for f in res.get("caption_fixes") or [] if isinstance(f, dict)],
            "shots": {k: v for k, v in sh.items() if k in SHOT_KEYS and v},
            "done_by_rules": [str(x)[:200] for x in res.get("done_by_rules") or []],
            "not_done": [str(x)[:200] for x in res.get("not_done") or []]}


def revise_requested(cfg: dict, st: dict, cards: list[dict]) -> None:
    """A voiceover card marked "Changes requested" at the take's current version (rendered or not, unpublished): read
    that version's notes, re-plan the same recording on the same card, and post exactly one new version as Pending.
    The request (version + notes) is remembered, so re-running it never makes another version; a revision that can't
    be made is written on the card as a blocker. Nothing renders here, and no Metricool or publishing field changes."""
    only = {x.lower() for x in vo_cfg(cfg).get("revise_cards") or []}
    by_url = {c["url"]: c for c in cards}
    lib = None
    for tid, t in st["takes"].items():
        if t["status"] not in ("posted", "rendered"):
            continue
        plan, ver = t["plan"], t["version"]
        url = plan["card"]["url"]
        if only and plan["card"]["title"].lower() not in only:
            continue
        c = notion_api.card(cfg, url)
        if c["archived"] or c["decision"] or c["script_version"] != ver or c["review"] != "Changes requested":
            continue
        notes = (notion_api.version_notes(cfg, url, ver) or {}).get("text") or ""
        # the planning rules are part of the request's key: a fix to production's own code tries it again
        key = hashlib.sha1(f"{PLAN_RULES}\nv{ver}\n{notes}".encode()).hexdigest()[:10]
        if (t.get("revision") or {}).get("key") == key:
            continue  # this exact request was handled already (posted or blocked)
        card = by_url.get(url)
        if not card:
            continue
        lib = lib if lib is not None else library(cfg)
        t["id"] = tid
        try:
            used = common.used_openers(cfg, st["takes"], tid)
            first = build_plan(cfg, t, card, lib, used=used)
            req = revision_requests(cfg, notes, first, card, lib)
            new = build_plan(cfg, t, card, lib, revision=req, used=used)
        except Exception as e:  # noqa: BLE001
            req, new = None, {"blockers": [f"re-planning failed: {str(e)[-300:]}"]}
        blockers = list(new.get("blockers") or [])
        if not blockers and new["hash"] == plan["hash"]:
            asked = [x for x in (req or {}).get("not_done") or []] + list(new.get("shots_not_done") or [])
            blockers.append(f"the revised plan would be identical to v{ver}. "
                            + (f"Production couldn't act on: {'; '.join(asked)[:900]}. " if asked else "")
                            + "A voiceover revision can fix caption spelling and change the footage from this "
                            "recording and the B-roll library (clips, exact source ranges inside a tagged set, clips to "
                            "leave out, the opener and the cut point); it can't change the audio, slow footage down or "
                            "use footage that isn't in the library")
        t["revision"] = {"key": key, "from_version": ver, "at": now()}
        if blockers:
            t["revision"]["result"] = "blocked"
            blocker_on_card(cfg, t, card, [f"Revision of v{ver} not made: {b}" for b in blockers])
            block(cfg, tid, f"Revision of v{ver} not made: {card['title']}",
                  "Changes requested on v" + str(ver) + ", but no new version could be made:\n- " + "\n- ".join(blockers),
                  card=url, for_="reviewer",
                  unblock="change the notes to something listed as possible, or tell the creator the planning rules "
                          "need a fix. Production tries this request again by itself after any such fix.")
            print(f"{t['original']}: revision of v{ver} blocked ({len(blockers)})")
            continue
        new["revision"] = {"from_version": ver, "notes": notes,
                           "not_done": list(new.get("shots_not_done") or []) + req["not_done"],
                           "done": list(new.get("shots_done") or []) + req["done_by_rules"]
                           + [f"caption \"{f['heard']}\" → \"{f['correct']}\"" for f in new.get("caption_fixes") or []]}
        ch = ending_change(plan, new, ver, ver + 1)
        if ch:
            new["revision"]["done"].append(ch)
        if new.get("shots"):  # kept with the take, so a later re-plan of this card keeps the requested shots
            t["shots"] = new["shots"]
        new["hash"] = plan_hash(new)
        post(cfg, t, new, ver + 1)
        t["revision"]["result"] = f"v{ver + 1}"
        print(f"{t['original']}: revision v{ver + 1} posted (changes requested on v{ver})")


# The render checks' version. Bump it whenever a check in render() / autoedit.qa_video / verify_export changes: a
# render held by an older version of the checks is rendered again once, by itself (the approval still has to stand).
# 2: the full-take audio match finds the encoder shift to 10 ms (a 70 ms shift failed untouched voices at 50 ms steps).
QA_VERSION = 2


def retry_after_check_fix(st: dict) -> list[str]:
    """Takes held only because an older version of the render checks failed them go back to "posted", so
    check_posted renders them again through every approval check. Once per checks version: a render the current
    checks fail stays held."""
    back = []
    for tid, t in st["takes"].items():
        if t["status"] == "held" and "QA failed" in str(t.get("why") or "") \
                and t.get("qa_version") != QA_VERSION and t.get("version"):
            t.update(status="posted", qa_retry={"from": t.get("why", "")[:300], "at": now(), "qa_version": QA_VERSION})
            t.pop("why", None)
            back.append(tid)
            print(f"{t['original']}: v{t['version']} held by an older render check; rendering it again")
    return back


def text_props(o: dict, props: dict) -> None:
    """The plan's template text for the renderer: the subtitle (leaving at the cut when the plan says so) and the
    approved result card. Plans without them add nothing, so other formats render exactly as before."""
    if o.get("subtitle"):
        props["hook"]["subtitle"] = o["subtitle"]
        if o.get("subtitle_until") is not None:
            props["hook"]["subtitleUntil"] = o["subtitle_until"]
    if o.get("result"):
        props["dataCard"] = {"lines": o["result"]["lines"], "from": o["result"]["from"], "to": o["result"]["to"],
                             "underTitle": True}


def check_posted(cfg: dict, st: dict, rendering: bool, ready_dir: Path | None) -> None:
    for tid, t in st["takes"].items():
        if t["status"] != "posted":
            continue
        plan, ver = t["plan"], t["version"]
        c = notion_api.card(cfg, plan["card"]["url"])
        if c["script_version"] != ver or c["review"] != "Approved":
            continue
        now_card = card_script(cfg, plan["card"]["url"]) or {}
        if now_card.get("notes_hash") != plan["card"]["notes_hash"] or \
                latest_label(cfg)[0] != plan["overlay"]["label"]:
            t["status"] = "matched"  # the template, shot notes or measurements changed: re-plan as a new Pending version
            log(cfg, tid, "Note", f"Voiceover v{ver} not rendered: the card or the measurements changed after posting",
                "A new plan will be posted for review.", card=plan["card"]["url"], for_="creator")
            continue
        page_text = "\n".join(s["heading"] for s in notion_api.sections(cfg, plan["card"]["url"]))
        if f"plan {plan['hash']}" not in page_text:
            t["status"] = "held"
            block(cfg, tid, f"Not rendered: {plan['title']} v{ver}",
                  f"Approved, but the card doesn't show plan {plan['hash']}: its review copy isn't the plan production "
                  "would render, so nothing rendered.", card=plan["card"]["url"], for_="reviewer",
                  unblock=f"put the current plan back on the card, or tell {common.creator(cfg)}.")
            continue
        t["approved"] = ver  # seen approved by this check: the status page shows it waiting in the render queue
        if not rendering:
            print(f"{t['original']}: v{ver} approved; not rendered (--no-render)")
            continue
        try:
            out = render(cfg, t, plan)
        except Exception as e:  # noqa: BLE001
            t.update(status="held", why=str(e)[-300:], qa_version=QA_VERSION)
            block(cfg, tid, f"Render failed its checks: {plan['title']} v{ver}", str(e)[-600:]
                  + "\nNothing went to Drive or Metricool.", card=plan["card"]["url"], for_="reviewer",
                  unblock=f"tell {common.creator(cfg)}: it needs a fix to production's render or its checks. Production "
                          "renders it again by itself after that fix.")
            continue
        link = None
        if ready_dir and not preview_delivery.uploads_itself(cfg):
            ready_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(out, ready_dir / out.name)
            from publish import drive_link
            link = drive_link(ready_dir / out.name, 180)
        from logbook import check_name, playback, queue_update
        try:
            check = json.loads((Path(t["local"]).parent / check_name(cfg, "", ver)).read_text())
        except (OSError, json.JSONDecodeError):
            check = None
        if not preview_delivery.active(cfg):  # delivery is then the only writer of the card's link
            queue_update(cfg, plan["card"]["url"], {"Footage or edit": f"Render v{ver} · {out.name} · "
                         f"{link or 'Drive ready folder'} · {playback(check, cfg)} · awaiting "
                         f"{common.creator(cfg)}'s sign-off on this exact file before any schedule"})
        t.update(status="rendered", output=str(out), link=link, rendered=now())
        log(cfg, tid, "Rendered", f"Voiceover v{ver} rendered: {out.name}",
            "Passed playback checks and the by-ear export check (captions match what's heard, ending heard in full, "
            f"voice untouched). " + (f"{note[0].upper()}{note[1:]}. " if (note := common.privacy_note(cfg)) else "")
            + f"Awaiting {common.creator(cfg)}'s sign-off on this exact file; the Publish decision is separate. "
            "Metricool drafts follow.", card=plan["card"]["url"], for_="creator", prod_status="Rendered")
        if preview_delivery.active(cfg):
            save(cfg, st)  # the render is on record before anything is delivered
            preview_delivery.reconcile(cfg, only=tid)


def draft_meta(t: dict) -> dict:
    """What publish.py and the logbook need about a voiceover render (there is no source row or script record)."""
    plan = t["plan"]
    first = (plan.get("timeline") or [{}])[0]
    return {"mode": "voiceover", "version": t["version"], "card": plan["card"]["url"].split("?")[0],
            "transcript": t.get("transcript"), "expected_s": (plan.get("voice") or {}).get("seconds"),
            "still_until": first.get("to", 0.0) if first.get("still_of") else 0.0}


def queue_for_metricool(cfg: dict, st: dict, ready_dir: Path) -> None:
    """Hand each take's current render to publish.py (drafts table, status ready): it becomes unpublished Metricool
    drafts. When a newer version of a take is already in Metricool as a draft, swap the video in those drafts.
    A swap waits until Drive has the new file (checked without waiting) and is retried on later runs until the
    drafts carry this render."""
    import sqlite3
    if not (cfg.get("metricool") or {}).get("brand_id"):
        return
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("create table if not exists drafts (source_id text primary key, status text, title text, "
                "output text, created_at text, meta text)")
    con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
    for tid, t in st["takes"].items():
        if t["status"] != "rendered" or not t.get("output"):
            continue
        out = Path(t["output"])
        if not (ready_dir / out.name).exists():
            continue
        row = con.execute("select output from drafts where source_id = ?", (tid,)).fetchone()
        if not row or row[0] != str(out):
            con.execute("insert or replace into drafts values (?, 'ready', ?, ?, ?, ?)",
                        (tid, t["plan"]["title"], str(out), now(), json.dumps(draft_meta(t))))
            # an older render's failed send that never reached Metricool doesn't hold this one: it gets a fresh send
            old = con.execute("select meta from publish where source_id = ? and status = 'failed'", (tid,)).fetchone()
            if old and not (json.loads(old[0] or "{}") or {}).get("metricool"):
                con.execute("delete from publish where source_id = ? and status = 'failed'", (tid,))
            con.commit()
            print(f"{t['original']}: v{t['version']} queued for Metricool ({out.name})")
        pub = con.execute("select status, meta from publish where source_id = ?", (tid,)).fetchone()
        if not pub or pub[0] != "draft":
            continue  # not in Metricool yet (publish.py sends it), or scheduled/published/gone: left alone
        pm = json.loads(pub[1] or "{}")
        if (pm.get("render") or {}).get("file") == out.name:
            continue  # the drafts carry this render (their copy is aligned by the release step: sync.align_copy)
        from publish import drive_link
        if not drive_link(ready_dir / out.name, 0):
            print(f"{t['original']}: v{t['version']} waiting for Drive before swapping it into Metricool")
            continue
        from revise import swap_into_metricool
        swap_into_metricool(cfg, con, tid, {"output": str(out), "title": t["plan"]["title"]}, ready_dir)
    con.close()


def render(cfg: dict, take: dict, plan: dict) -> Path:
    """Render exactly the plan: the voice span untouched (one fixed gain), the timeline's shots, the captions."""
    import autoedit as ae
    from logbook import check_name
    rel = f"jobs/{cfg['name']}/{take['id']}"
    job = ae.RENDER / "public" / rel
    job.mkdir(parents=True, exist_ok=True)
    v = plan["voice"]
    narr = plan["take"]["narration"]
    gain = ae.static_gain(Path(narr), v["from"], v["to"])
    for args, name in (([f"volume={gain}dB", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"], "voice.m4a"),
                       (["anull", "-c:a", "pcm_s16le"], "voice_src.wav")):
        r = ae.run([FFMPEG, "-v", "error", "-y", "-ss", f"{v['from']:.3f}", "-to", f"{v['to']:.3f}", "-i", narr,
                    "-map", "0:a:0", "-af", *args, job / name])
        if r.returncode:
            raise RuntimeError("voice cut failed: " + r.stderr[-300:])
    D = v["seconds"]
    ae.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=black:s=1080x1920:r=30:d={D:.3f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", job / "clean.mp4"])
    shots = []
    for k, x in enumerate(plan["timeline"]):
        fade = bool(x.get("fade_out")) and k + 1 < len(plan["timeline"])  # set by the plan: older plans render as before
        L = ae.broll_clip(cfg, x["clip"], x["in"], x["out"] + (FADE_S if fade else 0), job / f"s{k}.mp4",
                          speed=x.get("speed", 1.0)) - (FADE_S if fade else 0)
        shots.append({"src": f"{rel}/s{k}.mp4", "at": x["from"], "startFrom": 0, "dur": round(L, 3),
                      **({"fadeOut": True} if fade else {})})
    lead = float(cfg.get("caption_lead", 0.15))
    words = [{"w": c["w"], "start": round(max(0.0, c["start"] - lead), 3), "end": round(max(0.05, c["end"] - lead), 3)}
             for c in plan["captions"]]
    theme = dict(cfg.get("theme") or {})
    if theme.get("fontFile"):
        src = cfg["dir"] / theme["fontFile"]
        if src.exists():
            shutil.copy2(src, job / src.name)
            theme["fontFile"] = f"{rel}/{src.name}"
        else:
            theme["fontFile"] = ""
    o = plan["overlay"]
    first = shots[0]
    props = {"durationInSeconds": D, "voice": f"{rel}/voice.m4a", "theme": theme,
             "hook": {"src": first["src"], "startFrom": 0, "end": first["dur"], "title": o["title"],
                      "persistTitle": True, **({"fadeOut": True} if first.get("fadeOut") else {})},
             "shots": [{k: s[k] for k in ("src", "at", "startFrom", "fadeOut") if k in s} for s in shots[1:]],
             "words": words,
             "_meta": {"pipeline": cfg["name"], "source_id": take["id"], "voiceover_plan": plan["hash"],
                       "variant": {"music": False}}}
    text_props(o, props)
    if o["label"]:
        win = [{"from": 0.0, "to": o["label_until"]}]
        props["hook"].update(stamp=o["label"], stampWindows=win, **({"stampSize": o["stamp_px"]} if o.get("stamp_px") else {}))
        low = int(((cfg.get("safe_zones") or {}).get("bottom_max") or 1560) - 230)
        props["captionsLow"] = {"windows": win, "top": low}
    short = ae.clips_cover(props)
    if short:
        raise QAError("QA failed: " + "; ".join(short), "unknown")
    out = cfg["out"] / f"{datetime.now():%Y-%m-%d}_{ae.slug(plan['title'])}-vo-v{take['version']}_{take['id'][3:9]}.mp4"
    ae.render(cfg, job, props, out, post=take["id"], title=plan["title"])
    tested = ae.file_sha256(out) if out.is_file() else ""
    still_until = plan["timeline"][0]["to"] if plan["timeline"][0].get("still_of") else 0.0
    probs, locker = ae.qa_video(out, D, still_until=still_until), None
    if not probs:
        probs, locker = locker_room.finished(cfg, out, D)
    check_p = Path(take["local"]).parent / check_name(cfg, "", take["version"])
    if not probs:
        check = ae.verify_export(out, {"mode": "full_take"}, {"path": str(job / "voice_src.wav"), "duration_s": D},
                                 words)
        check_p.write_text(json.dumps(check, indent=1))
        probs = check["problems"]
        if not probs:
            check_p.write_text(json.dumps(ae.qa_evidence(check_p, check, out, tested, locker), indent=1))
    ae.clear_progress()  # the export checks are done: nothing is rendering now
    if probs:
        bad = out.with_name(out.stem + " (FAILED QA).mp4")
        out.rename(bad)
        raise QAError("QA failed: " + "; ".join(probs) + f" (kept as {bad.name})",
                      getattr(probs[0], "qa_code", "unknown"), getattr(probs[0], "qa_facts", None))
    return out


# ---------- runner ----------

def pending(cfg: dict) -> tuple[int, int]:
    """(new: recordings in the folder or takes not matched yet, waiting: takes to re-plan or plans awaiting review).
    Cheap: a folder listing and the state file. (0, 0) for a profile without the voiceover lane."""
    if not enabled(cfg):
        return 0, 0
    configure(cfg)
    st = load(cfg)
    new = len(listing(cfg)) + sum(1 for t in st["takes"].values() if t["status"] in ("received", "prepared"))
    retry = sum(1 for t in st["takes"].values() if t["status"] == "held" and "QA failed" in str(t.get("why") or "")
                and t.get("qa_version") != QA_VERSION and t.get("version"))
    return new, retry + sum(1 for t in st["takes"].values()
                            if t["status"] in ("matched", "blocked", "posted", "rendered") + WAITING)


def recheck(cfg: dict, st: dict, cards: list[dict]) -> None:
    """Whenever the cards change (a new card, a new title or hook, a card removed), every waiting take is matched again,
    for as long as it takes, and takes not rendered yet move if their card no longer fits (rehome)."""
    sig = hashlib.sha1(json.dumps(sorted([c["url"], c["title"], c.get("lifts") or [], c.get("hook") or ""]
                                         for c in cards)).encode()).hexdigest()[:10]
    if st.get("cards_sig") == sig:
        return
    for t in st["takes"].values():
        if t["status"] in WAITING and t.get("transcript"):
            t["status"] = "prepared"
    rehome(cfg, st, cards)
    st["cards_sig"] = sig


def run(cfg: dict, posting: bool = True, rendering: bool = True, ready_dir: Path | None = None) -> dict:
    if not enabled(cfg):
        print("VOICEOVER off (no voiceover.drive_folder or notion.calendar_db in this profile)")
        return {}
    configure(cfg)
    got = receive(cfg)
    st = load(cfg)
    need_cards = any(t["status"] in ("received", "prepared", "matched", "blocked", "posted", "rendered") + WAITING
                     for t in st["takes"].values())
    if need_cards:
        cards = voiceover_cards(cfg)
        recheck(cfg, st, cards)
        match_all(cfg, st, cards)
        save(cfg, st)
        plan_takes(cfg, st, cards, posting)
        save(cfg, st)
        if posting:
            revise_requested(cfg, st, cards)
            save(cfg, st)
    if rendering:
        retry_after_check_fix(st)
    check_posted(cfg, st, rendering, ready_dir)
    save(cfg, st)
    if rendering and ready_dir and (vo_cfg(cfg).get("release") or {}).get("metricool_drafts_after_render"):
        queue_for_metricool(cfg, st, ready_dir)
    counts = {}
    for t in st["takes"].values():
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    print("VOICEOVER " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" RECEIVED={len(got)}")
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["run", "pending"])
    ap.add_argument("--no-post", action="store_true", help="plan, but don't post plans to the cards")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--ready-dir", type=Path)
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if a.cmd == "pending":
        print(*pending(cfg))
    else:
        run(cfg, posting=not a.no_post, rendering=not a.no_render, ready_dir=a.ready_dir)


if __name__ == "__main__":
    main()

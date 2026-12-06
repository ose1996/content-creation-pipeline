#!/usr/bin/env python3
"""Auto-edit stage: turn each newly ingested video of a pipeline into a finished draft, no manual steps.

For every source in workspace/<pipeline>/data/studio.db that has no draft yet:
  1. cut dead air (keeps every spoken word verbatim; only silence between words is removed)
  2. look up the planner's brief for this video in the Notion content calendar (engine/brief.py); then
     ask Claude (headless `claude -p`) for title, subtitle, data card, caption fixes, review flags and tags,
     guided by the pipeline's pipeline.json (creator, CTA rules, sign-off) and style-notes.md
     (falls back to simple rules if Claude is unavailable)
  3. render with the shared template (render/src/Short.tsx) in the pipeline's theme
  4. deliver: copy to --ready-dir (e.g. Google Drive) and/or import into the pipeline's Photos ready album
  5. write workspace/<pipeline>/data/drafts/<source_id>/review.md (what to double-check before posting)

Sources marked "reference" (e.g. past posts used for analysis) are never edited.
Usage: python3 engine/autoedit.py <pipeline> [--only src_xxx] [--ready-dir DIR] [--photos]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, pipeline  # noqa: E402
from brief import as_prompt, get_brief  # noqa: E402

FFMPEG = ROOT / "tools/bin/ffmpeg"
RENDER = ROOT / "render"
CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")


def run(cmd, **kw):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)


def db(cfg: dict) -> sqlite3.Connection:
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("""create table if not exists sources (
        id text primary key, path text, filename text, duration_s real, width int, height int,
        orientation text, has_audio int, created text, cuts_per_min real, sound_ratio real,
        word_count int, transcript text, ingested_at text, manifest text)""")
    con.execute("""create table if not exists drafts (
        source_id text primary key, status text, title text, output text, created_at text, meta text)""")
    return con


# ---------- 1. dead-air cut ----------

def keep_ranges(words: list, dur: float, pad=0.12, max_gap=0.35) -> list:
    rngs = []
    for w in words:
        a, b = max(0.0, w["start"] - pad), min(dur, w["end"] + pad)
        if rngs and a - rngs[-1][1] < max_gap:
            rngs[-1][1] = max(rngs[-1][1], b)
        else:
            rngs.append([a, b])
    return rngs


def remap(words: list, rngs: list) -> list:
    out, offset, j = [], 0.0, 0
    bases = []
    for a, b in rngs:
        bases.append(offset)
        offset += b - a
    for w in words:
        while j + 1 < len(rngs) and w["start"] >= rngs[j + 1][0]:
            j += 1
        a, b = rngs[j]
        s = bases[j] + min(max(w["start"], a), b) - a
        e = bases[j] + min(max(w["end"], a), b) - a
        out.append({"w": w["w"], "start": round(s, 3), "end": round(max(e, s + 0.1), 3)})
    return out


def cut(src: Path, rngs: list, job: Path) -> float:
    expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in rngs)
    vf = (f"select='{expr}',setpts=N/FRAME_RATE/TB,fps=30,"
          "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1")
    af = f"aselect='{expr}',asetpts=N/SR/TB,highpass=f=80,loudnorm=I=-14:TP=-1.5:LRA=11"
    r = run([FFMPEG, "-hide_banner", "-y", "-i", src, "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "18", "-pix_fmt", "yuv420p", job / "clean.mp4"])
    if r.returncode:
        raise RuntimeError("video cut failed: " + r.stderr[-400:])
    r = run([FFMPEG, "-hide_banner", "-y", "-i", src, "-vn", "-af", af, "-ar", "48000", "-c:a", "aac",
             "-b:a", "192k", job / "voice.m4a"])
    if r.returncode:
        raise RuntimeError("audio cut failed: " + r.stderr[-400:])
    return round(sum(b - a for a, b in rngs), 2)


# ---------- 2. director ----------

DIRECTOR_PROMPT = """You are the video editor for {display}. About the creator and audience: {creator}

Below is the verbatim transcript of a new short vertical video, one word per line as "index<TAB>word".
Produce the on-screen text for the template:
- title: the video's core claim as a short hook (max ~{title_max} characters), in the speaker's own words where possible.
- subtitle: optional short second line (max ~24 characters) or null.
- data_card: if concrete numbers/settings worth screenshotting are said, up to 3 short lines (max ~36 chars each)
  restating ONLY numbers actually said, plus from_word = index of the word where they start. Else null.
- fixes: caption corrections for words the speech-to-text clearly mis-transcribed (e.g. "35 times" said as
  "3 to 5 times"). Only fix transcription errors; never reword what was said. List of {{"i": index, "w": "new text"}}.
- flags: short notes to check before posting: any health/science/factual claim that needs a source, any spoken
  number you are unsure of{signoff_check}.
- tags: {{"topic": one or two words, "cta": "none" | "woven" | "explicit"{product_tag},
  "script": "scripted" | "natural" (read from a script, or spoken off the cuff)}}.
{cta_rules}
CREATOR'S STANDING EDITING RULES (follow them; newest win):
{rules}
Return ONLY one JSON object with keys title, subtitle, data_card, fixes, flags, tags. No prose.

TRANSCRIPT:
"""


def prompt_for(cfg: dict) -> str:
    notes = cfg["dir"] / "style-notes.md"
    signoff, product = cfg.get("signoff") or "", cfg.get("product") or ""
    return DIRECTOR_PROMPT.format(
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""),
        title_max=cfg.get("title_max_chars", 38),
        signoff_check=f', and whether the video lacks the sign-off "{signoff}"' if signoff else "",
        product_tag=f" (is {product} mentioned, and how)" if product else " (is there a call to action, and how)",
        cta_rules=f"Product / call-to-action rules: {cfg['cta_rules']}\n" if cfg.get("cta_rules") else "",
        rules=notes.read_text() if notes.exists() else "(none)")


def direct(cfg: dict, words: list, brief: dict | None = None) -> tuple[dict, str]:
    listing = "\n".join(f"{i}\t{w['w']}" for i, w in enumerate(words))
    try:
        r = subprocess.run([CLAUDE, "-p", "--output-format", "text"],
                           input=prompt_for(cfg) + as_prompt(brief or {}) + "\n" + listing,
                           capture_output=True, text=True, timeout=300)
        m = re.search(r"\{.*\}", r.stdout, re.S)
        if r.returncode == 0 and m:
            return json.loads(m.group(0)), "claude"
        err = (r.stderr or r.stdout)[-300:]
    except Exception as e:  # noqa: BLE001 — any failure falls back to rules
        err = str(e)
    first = []
    for w in words:
        first.append(w["w"])
        if re.search(r"[.?!]$", w["w"]) or len(first) >= 7:
            break
    title = " ".join(first).rstrip(".?!,")
    return {"title": title[:1].upper() + title[1:], "subtitle": None, "data_card": None, "fixes": [],
            "flags": [f"Claude director unavailable ({err.strip()[:120]}); title is the first sentence."],
            "tags": {}}, "rules"


# ---------- 3. render ----------

def node_bin(env: dict) -> Path:
    if env.get("NODE_BIN"):
        return Path(env["NODE_BIN"])
    nvm = sorted((Path.home() / ".nvm/versions/node").glob("v22.*"))
    if nvm:
        return nvm[-1] / "bin"
    return Path(shutil.which("node") or "/usr/local/bin/node").parent


def render(cfg: dict, job_dir: Path, props: dict, out: Path) -> None:
    (job_dir / "job.json").write_text(json.dumps(props, indent=1))
    nb = node_bin(cfg["env"])
    env = {**os.environ, "PATH": f"{nb}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    cmd = [str(nb / "npx"), "remotion", "render", "src/index.ts", "Short", str(out),
           f"--props={job_dir / 'job.json'}", "--concurrency=" + cfg["env"].get("RENDER_CONCURRENCY", "1"),
           "--timeout=120000", "--crf=20", "--log=error"]
    if cfg["env"].get("RENDER_BROWSER"):
        cmd.append(f"--browser-executable={cfg['env']['RENDER_BROWSER']}")
    r = subprocess.run(cmd, cwd=RENDER, env=env, capture_output=True, text=True)
    if r.returncode or not out.exists():
        raise RuntimeError("render failed: " + (r.stderr or r.stdout)[-600:])


# ---------- 4. deliver ----------

def to_photos(path: Path, album: str) -> bool:
    script = f'''
    tell application "Photos"
      if not (exists album "{album}") then make new album named "{album}"
      import {{POSIX file "{path}"}} into album "{album}" skip check duplicates true
    end tell'''
    return run(["osascript", "-e", script], timeout=600).returncode == 0


# ---------- pipeline ----------

def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "draft"


def brief_sig(b: dict) -> str:
    """What in a brief changes the rendered video (copy-only changes don't need a re-render)."""
    keep = {k: b.get(k) for k in ("matched", "page_url", "on_screen", "edit_notes")} if b and b.get("matched") else {}
    return hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:8]


def remove_previous(sid: str, keep: str, *dirs: Path | None) -> list[str]:
    """Delete earlier renders of this source (file names end in the source's short id) and their notes,
    except the new render `keep` (a file name)."""
    gone, keep_stem = [], Path(keep).stem
    for d in dirs:
        if d and d.is_dir():
            for f in list(d.glob(f"*_{sid[4:10]}.mp4")) + list(d.glob(f"*_{sid[4:10]} - check before posting.txt")):
                if f.name.startswith(keep_stem):
                    continue
                f.unlink()
                gone.append(f.name)
    return gone


def make_draft(cfg: dict, sid: str, man: dict, photos: bool, ready_dir: Path | None,
               refresh_brief: bool = False) -> dict:
    words = (man.get("transcript") or {}).get("words") or []
    if len(words) < 8:
        return {"status": "skipped", "reason": "no speech to caption"}
    rel = f"jobs/{cfg['name']}/{sid}"
    job = RENDER / "public" / rel
    job.mkdir(parents=True, exist_ok=True)
    rngs = keep_ranges(words, man["duration_s"])
    dur = cut(Path(man["path"]), rngs, job)
    words = remap(words, rngs)

    # The planner's brief in Notion comes first: on-screen text and edit choices follow it when one matches.
    brief = get_brief(cfg, sid, " ".join(w["w"] for w in words), refresh=refresh_brief)
    d, director = direct(cfg, words, brief)
    os_ = (brief.get("on_screen") or {}) if brief.get("matched") else {}
    if os_.get("title"):
        d["title"] = os_["title"]
    if os_.get("subtitle"):
        d["subtitle"] = os_["subtitle"]
    if os_.get("data_card") is False:
        d["data_card"] = None
    applied = []
    for f in d.get("fixes") or []:
        i = f.get("i")
        if isinstance(i, int) and 0 <= i < len(words) and f.get("w"):
            applied.append(f"{words[i]['w']} → {f['w']}")
            words[i] = {**words[i], "w": f["w"]}

    # Whisper's DTW word onsets land ~0.12-0.16 s after the voice (measured against audio onsets on two
    # videos, 2026-12-05), so captions lagged. Shift them earlier by the pipeline's caption_lead.
    lead = float(cfg.get("caption_lead", 0.15))
    words = [{**w, "start": round(max(0.0, w["start"] - lead), 3), "end": round(max(0.05, w["end"] - lead), 3)}
             for w in words]

    # Hook = first sentence over the opening shot; the rest of the footage continues straight on.
    hook_end = next((words[i + 1]["start"] for i, w in enumerate(words[:-1])
                     if re.search(r"[.?!]$", w["w"]) and words[i + 1]["start"] >= 2.0), min(3.5, dur))
    theme = dict(cfg.get("theme") or {})
    if theme.get("fontFile"):  # ship the brand font with the job so the renderer can load it
        src = cfg["dir"] / theme["fontFile"]
        if src.exists():
            shutil.copy2(src, job / src.name)
            theme["fontFile"] = f"{rel}/{src.name}"
        else:
            theme["fontFile"] = ""
    props = {
        "durationInSeconds": dur, "voice": f"{rel}/voice.m4a", "theme": theme,
        "hook": {"src": f"{rel}/clean.mp4", "startFrom": 0, "end": round(hook_end, 2),
                 "title": d.get("title") or "", "subtitle": d.get("subtitle"), "persistTitle": True},
        "shots": [{"src": f"{rel}/clean.mp4", "at": round(hook_end, 2), "startFrom": round(hook_end, 2)}],
        "words": words,
    }
    dc = d.get("data_card")
    if dc and dc.get("lines"):
        fw = dc.get("from_word")
        props["dataCard"] = {"lines": dc["lines"][:3],
                             "from": words[fw]["start"] if isinstance(fw, int) and 0 <= fw < len(words) else hook_end}
    notes = cfg["dir"] / "style-notes.md"
    style_ver = hashlib.sha1((notes.read_bytes() if notes.exists() else b"") +
                             json.dumps([theme, cfg.get("caption_lead")], sort_keys=True).encode() +
                             (RENDER / "src/Short.tsx").read_bytes()).hexdigest()[:8]
    props["_meta"] = {"pipeline": cfg["name"], "source_id": sid, "director": director, "style_version": style_ver,
                      "tags": d.get("tags") or {},
                      "brief": {"page_url": brief.get("page_url"), "name": brief.get("name"),
                                "sig": brief_sig(brief)} if brief.get("matched") else None,
                      "variant": {"music": False, "data_card": bool(props.get("dataCard"))}}

    out = cfg["out"] / f"{datetime.now():%Y-%m-%d}_{slug(d.get('title') or sid)}_{sid[4:10]}.mp4"  # id keeps same-title drafts apart
    render(cfg, job, props, out)
    # An update replaces the earlier version (only once the new render has succeeded).
    replaced = remove_previous(sid, out.name, cfg["out"], ready_dir)
    album = (cfg.get("photos") or {}).get("ready_album")
    imported = to_photos(out, album) if photos and album else False

    flags = list(d.get("flags") or [])
    if not brief.get("matched"):
        flags.insert(0, f"No content-calendar entry matched in Notion ({brief.get('why') or 'unknown'}).")
    signoff = cfg.get("signoff") or ""
    if signoff and signoff.lower() not in " ".join(w["w"] for w in words).lower():
        flags.append(f'No "{signoff}" sign-off detected.')
    rev = cfg["data"] / "drafts" / sid
    rev.mkdir(parents=True, exist_ok=True)
    (rev / "review.md").write_text("\n".join([
        f"# {d.get('title')}", "", f"Draft: {out.name}",
        f"Source: {man['filename']}  ({man['duration_s']}s → {dur}s after cutting dead air)", "",
        "## Check before posting", *([f"- {f}" for f in flags] or ["- nothing flagged"]), "",
        "## Planner brief", (f"- {brief.get('name')} ({brief.get('status')}) {brief.get('page_url')}"
                             if brief.get("matched") else "- none matched"), "",
        "## Caption fixes applied", *([f"- {a}" for a in applied] or ["- none"]), "",
        "## Tags", f"```json\n{json.dumps(props['_meta'], indent=1)}\n```"]))
    if ready_dir:
        ready_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out, ready_dir / out.name)
        shutil.copy2(rev / "review.md", ready_dir / (out.stem + " - check before posting.txt"))
    (rev / "director.json").write_text(json.dumps(d, indent=1, ensure_ascii=False))
    return {"status": "ready", "title": d.get("title"), "output": str(out), "imported": imported, "replaced": replaced,
            "flags": len(flags), "meta": props["_meta"]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline", help="pipeline name (folder under pipelines/)")
    ap.add_argument("--only", help="draft just this source id (even if already drafted)")
    ap.add_argument("--photos", action="store_true", help="also import drafts into the pipeline's Photos ready album")
    ap.add_argument("--ready-dir", type=Path, help="copy each draft and its review notes here, e.g. a Google Drive folder")
    ap.add_argument("--mark-existing-reference", action="store_true",
                    help="mark every source without a draft as reference (never edited)")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    con = db(cfg)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pending = con.execute("select id, manifest from sources where id not in (select source_id from drafts)").fetchall()
    if a.mark_existing_reference:
        con.executemany("insert or ignore into drafts values (?, 'reference', null, null, ?, null)",
                        [(sid, now) for sid, _ in pending])
        con.commit()
        print(f"marked {len(pending)} sources as reference")
        return
    if a.only:
        pending = con.execute("select id, manifest from sources where id = ?", (a.only,)).fetchall()

    ready = 0
    for sid, mpath in pending:
        man = json.loads(Path(mpath).read_text())
        print(f"draft {sid} {man['filename']}", flush=True)
        try:
            res = make_draft(cfg, sid, man, a.photos, a.ready_dir)
        except Exception as e:  # noqa: BLE001 — record and continue
            res = {"status": "failed", "reason": str(e)[-500:]}
        print("  ", res.get("status"), res.get("title") or res.get("reason", ""), flush=True)
        con.execute("insert or replace into drafts values (?,?,?,?,?,?)",
                    (sid, res["status"], res.get("title"), res.get("output"), now, json.dumps(res)))
        con.commit()
        ready += res["status"] == "ready"
    print(f"DRAFTS_READY={ready}")


if __name__ == "__main__":
    main()

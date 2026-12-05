#!/usr/bin/env python3
"""Ingest stage of the content studio.

For every video under the given source folders:
  1. assign a stable source ID (hash of size + first/last 4 MB; originals are never modified)
  2. probe metadata (duration, resolution, orientation, audio, creation time)
  3. measure edit density (scene cuts/min) and silence (speech-vs-dead-air ratio)
  4. build a 4x3 contact sheet of evenly spaced frames for visual review
  5. transcribe audio with whisper.cpp (segment + word timestamps)
  6. write data/sources/<id>/manifest.json and upsert into data/studio.db

Re-running skips work whose outputs already exist (use --force to redo).
Usage: python3 engine/ingest.py <pipeline> [paths…]
Stdlib only; needs tools/bin/ffmpeg and whisper.cpp built under tools/src.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = ROOT / "tools/bin/ffmpeg"
WHISPER_DIR = ROOT / "tools/src/whisper.cpp"
WHISPER = WHISPER_DIR / "build/bin/whisper-cli"
DATA = ROOT / "workspace" / "default" / "data"  # set per pipeline in main()
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".mkv", ".webm"}


def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)


def source_id(path: Path) -> str:
    size = path.stat().st_size
    h = hashlib.sha1(str(size).encode())
    with path.open("rb") as f:
        h.update(f.read(4 << 20))
        if size > 8 << 20:
            f.seek(-(4 << 20), os.SEEK_END)
            h.update(f.read())
    return "src_" + h.hexdigest()[:12]


def probe(path: Path) -> dict:
    err = run([FFMPEG, "-hide_banner", "-i", path]).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    vline = next((l for l in err.splitlines() if "Video:" in l), "")
    wh = re.search(r"\b(\d{3,5})x(\d{3,5})\b", vline)
    w, h = (int(wh[1]), int(wh[2])) if wh else (0, 0)
    rot = re.search(r"rotation of (-?[\d.]+)|rotate\s*:\s*(-?\d+)", err)
    if rot and abs(float(rot[1] or rot[2])) % 180 == 90:
        w, h = h, w
    fps = re.search(r"([\d.]+) fps", vline)
    ct = re.search(r"creation_time\s*:\s*(\S+)", err)
    return {
        "duration_s": round(dur, 2),
        "width": w,
        "height": h,
        "orientation": "vertical" if h > w else "horizontal" if w > h else "square",
        "fps": float(fps[1]) if fps else None,
        "has_audio": "Audio:" in err,
        "created": ct[1] if ct else None,
    }


def edit_density(path: Path, dur: float) -> dict:
    # Scene detection on a downscaled stream keeps 4K files cheap.
    err = run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-an", "-vf",
               "scale=160:-2,select='gt(scene,0.35)',showinfo", "-f", "null", "-"]).stderr
    cuts = [round(float(t), 2) for t in re.findall(r"pts_time:([\d.]+)", err)]
    return {"scene_cuts": len(cuts), "cuts_per_min": round(len(cuts) / max(dur / 60, 1e-6), 1),
            "cut_times": cuts[:200]}


def silence(wav: Path, dur: float) -> dict:
    err = run([FFMPEG, "-hide_banner", "-nostats", "-i", wav, "-af",
               "silencedetect=noise=-35dB:d=0.6", "-f", "null", "-"]).stderr
    total = sum(float(x) for x in re.findall(r"silence_duration: ([\d.]+)", err))
    vol = run([FFMPEG, "-hide_banner", "-nostats", "-i", wav, "-af", "volumedetect", "-f", "null", "-"]).stderr
    mean = re.search(r"mean_volume: (-?[\d.]+)", vol)
    return {"silence_s": round(total, 1), "sound_ratio": round(1 - total / dur, 2) if dur else None,
            "mean_volume_db": float(mean[1]) if mean else None}


def contact_sheet(path: Path, dur: float, out: Path) -> None:
    n = 12
    rate = n / max(dur, 1)
    run([FFMPEG, "-hide_banner", "-y", "-i", path, "-vf",
         f"fps={rate:.5f},scale=320:320:force_original_aspect_ratio=decrease,"
         "pad=320:320:(ow-iw)/2:(oh-ih)/2,tile=4x3", "-frames:v", "1", "-q:v", "4", out])


def transcribe(wav: Path, out_base: Path, model: Path, threads: int) -> dict:
    # -dtw gives per-token onset times (needed for word-by-word captions); DTW requires flash attention off.
    dtw = model.name.removeprefix("ggml-").removesuffix(".bin")
    run([WHISPER, "-m", model, "-f", wav, "-t", threads, "-l", "en", "-ojf", "-of", out_base, "-np",
         "-dtw", dtw, "-nfa"])
    raw = json.loads(Path(str(out_base) + ".json").read_text(errors="replace"))
    segments, words = [], []
    for seg in raw.get("transcription", []):
        off = seg["offsets"]
        text = seg["text"].strip()
        probs = []
        for tok in seg.get("tokens", []):
            t = tok["text"]
            if t.startswith("[_") or t.startswith("<|"):
                continue
            probs.append(tok.get("p", 0))
            o = tok["offsets"]
            onset = tok["t_dtw"] / 100 if tok.get("t_dtw", -1) >= 0 else o["from"] / 1000
            if t.startswith(" ") or not words:
                words.append({"w": t.strip(), "start": onset, "end": o["to"] / 1000})
            else:
                words[-1]["w"] += t
                words[-1]["end"] = o["to"] / 1000
        segments.append({"start": off["from"] / 1000, "end": off["to"] / 1000, "text": text,
                         "avg_p": round(sum(probs) / len(probs), 3) if probs else 0})
    text = " ".join(s["text"] for s in segments).strip()
    words = [w for w in words if w["w"]]
    # DTW onsets are reliable; token end offsets often precede them. A word lasts until the next word
    # starts, unless there's a real pause (>0.6 s) — then it ends ~0.35 s after it started.
    for a, b in zip(words, words[1:]):
        a["end"] = b["start"] if b["start"] - a["start"] <= 0.6 else a["start"] + 0.35
    if words:
        words[-1]["end"] = max(words[-1]["end"], words[-1]["start"] + 0.35)
    return {"model": model.name, "timing": "dtw", "segments": segments, "words": words,
            "text": text, "word_count": len(text.split())}


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DATA / "studio.db")
    con.execute("""create table if not exists sources (
        id text primary key, path text, filename text, duration_s real, width int, height int,
        orientation text, has_audio int, created text, cuts_per_min real, sound_ratio real,
        word_count int, transcript text, ingested_at text, manifest text)""")
    return con


def ingest(path: Path, model: Path, threads: int, force: bool, con: sqlite3.Connection) -> dict:
    sid = source_id(path)
    work = DATA / "sources" / sid
    work.mkdir(parents=True, exist_ok=True)
    mpath = work / "manifest.json"
    if mpath.exists() and not force:
        print(f"  skip {sid} (already ingested)")
        return json.loads(mpath.read_text())

    meta = probe(path)
    print(f"  {sid}  {meta['duration_s']:.0f}s {meta['width']}x{meta['height']} audio={meta['has_audio']}")
    man = {"source_id": sid, "path": str(path), "filename": path.name, **meta,
           "ingested_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    man["edit"] = edit_density(path, meta["duration_s"])
    contact_sheet(path, meta["duration_s"], work / "contact.jpg")
    man["contact_sheet"] = str(work / "contact.jpg")

    if meta["has_audio"]:
        wav = work / "audio.wav"
        run([FFMPEG, "-hide_banner", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
        man["audio"] = silence(wav, meta["duration_s"])
        print("    transcribing…", flush=True)
        man["transcript"] = transcribe(wav, work / "transcript", model, threads)
        wav.unlink()  # audio is re-extractable from the original; keep disk use low
    else:
        man["audio"] = None
        man["transcript"] = None

    mpath.write_text(json.dumps(man, indent=2))
    t = man["transcript"] or {}
    con.execute("insert or replace into sources values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        sid, str(path), path.name, meta["duration_s"], meta["width"], meta["height"], meta["orientation"],
        int(meta["has_audio"]), meta["created"], man["edit"]["cuts_per_min"],
        (man["audio"] or {}).get("sound_ratio"), t.get("word_count", 0), t.get("text", ""),
        man["ingested_at"], str(mpath)))
    con.commit()
    return man


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline", help="pipeline name (folder under pipelines/)")
    ap.add_argument("paths", nargs="*", type=Path, help="video files or folders (default: the pipeline's inbox)")
    ap.add_argument("--model", default="small.en", help="whisper.cpp model name (default small.en)")
    ap.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4) - 1))
    ap.add_argument("--force", action="store_true", help="redo sources already ingested")
    a = ap.parse_args()
    global DATA
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import pipeline
    cfg = pipeline(a.pipeline)
    DATA = cfg["data"]
    a.paths = a.paths or [cfg["inbox"]]

    model = WHISPER_DIR / "models" / f"ggml-{a.model}.bin"
    for need in (FFMPEG, WHISPER, model):
        if not need.exists():
            sys.exit(f"missing {need} — see README.md setup")
    DATA.mkdir(exist_ok=True)

    files = []
    for p in a.paths:
        p = p.expanduser().resolve()
        cands = [p] if p.is_file() else sorted(q for q in p.rglob("*") if q.is_file())
        files += [q for q in cands if q.suffix.lower() in VIDEO_EXT and not q.name.startswith("._")]
    con = db()
    print(f"{len(files)} videos")
    for i, f in enumerate(files, 1):
        print(f"[{i}/{len(files)}] {f.name}")
        try:
            ingest(f, model, a.threads, a.force, con)
        except Exception as e:  # keep going; one bad file should not stop a batch
            print(f"    FAILED: {e}")


if __name__ == "__main__":
    main()

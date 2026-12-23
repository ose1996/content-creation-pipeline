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
The watcher no longer calls this directly: engine/script.py writes a pre-edit script for the reviewer and
renders (with render_plan) only after the reviewer approves it. This command skips that approval (manual use).
Usage: python3 engine/autoedit.py <pipeline> [--only src_xxx] [--ready-dir DIR] [--photos]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import signal
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
import preview_delivery  # noqa: E402
import locker_room  # noqa: E402
import logbook  # noqa: E402
from frame_coverage import QAError  # noqa: E402
import model_policy  # noqa: E402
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

EDGE = 0.03  # seconds kept clear of a left-out word on either side of a cut


def audio_levels(src: str | Path, a: float, b: float, step: float = 0.05) -> list[float]:
    """dBFS of the source's audio in `step`-second windows from a to b."""
    import array
    import math
    r = subprocess.run([str(FFMPEG), "-hide_banner", "-v", "error", "-ss", f"{max(0.0, a):.3f}", "-t", f"{b - a:.3f}",
                        "-i", str(src), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                       capture_output=True)  # first audio track: iPhone clips also carry a spatial one ffmpeg can't decode
    pcm, n = array.array("h", r.stdout), int(16000 * step)
    out = []
    for k in range(len(pcm) // n):
        seg = pcm[k * n:(k + 1) * n]
        rms = math.sqrt(sum(x * x for x in seg) / len(seg)) or 1.0
        out.append(20 * math.log10(rms / 32768))
    return out


def speech_end(levels: list[float], t0: float, after: float, limit: float, step: float = 0.05,
               tail: float = 0.15) -> float | None:
    """Where the word the transcript ends at `after` really stops: the first stretch of quiet (two windows) at or
    after it, then a short natural tail, never past `limit` (the next speech) or into the next sound. `levels` start
    at t0. None if there's no quiet before `limit` (no clean ending there)."""
    if len(levels) < 4:
        return None
    srt = sorted(levels)
    floor, loud = srt[len(srt) // 10], srt[(len(srt) * 9) // 10]
    quiet = floor + 0.35 * (loud - floor)
    # from just before the transcript's word end: its times can be late as well as early
    k0, kmax = max(0, int((after - 0.25 - t0) / step)), min(len(levels), int((limit - t0) / step))
    for k in range(k0, kmax - 1):
        if levels[k] < quiet and levels[k + 1] < quiet:
            start = t0 + k * step
            nxt = next((t0 + j * step for j in range(k, len(levels)) if levels[j] >= quiet), limit)
            return round(min(start + tail, nxt - EDGE, limit), 3)
    if t0 + len(levels) * step < limit - step:  # the take ends right after the word: end with it
        return round(t0 + len(levels) * step, 3)
    return None


def speech_end_candidates(levels: list[float], t0: float, after: float, limit: float, step: float = 0.05,
                          tail: float = 0.15) -> list[float]:
    """Every out-point speech_end could pick before `limit`: the first pause after the word, then the pause after each
    following burst of sound. The transcript's last word can really be one burst later (its times can run early)."""
    out, k = [], after
    while k < limit:
        e = speech_end(levels, t0, k, limit, step, tail)
        if e is None or (out and e <= out[-1]):
            break
        out.append(e)
        srt = sorted(levels)
        quiet = srt[len(srt) // 10] + 0.35 * (srt[(len(srt) * 9) // 10] - srt[len(srt) // 10])
        j = int((e - t0) / step)
        nxt = next((j2 for j2 in range(j, len(levels)) if levels[j2] >= quiet), None)
        if nxt is None:
            break
        loud_to = next((j2 for j2 in range(nxt, len(levels)) if levels[j2] < quiet), len(levels))
        k = t0 + loud_to * step + 0.25  # speech_end searches from 0.25 s before `after`
    return out


def last_word_heard(src, a: float, b: float, word: str) -> bool | None:
    """Played at normal speed, does the clip [a, b] end on `word`? Whisper listens to the last few seconds (padded with
    silence so it doesn't drop the final word). None if whisper isn't installed."""
    import tempfile
    from ingest import WHISPER, WHISPER_DIR
    model = next(iter(sorted((WHISPER_DIR / "models").glob("ggml-*.en.bin"))), None)
    if not WHISPER.exists() or model is None:
        return None
    norm = lambda x: re.sub(r"[^a-z0-9']", "", x.lower())  # noqa: E731
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "end.wav"
        r = run([FFMPEG, "-v", "error", "-y", "-ss", f"{max(0.0, b - 4.0):.3f}", "-to", f"{b:.3f}", "-i", src,
                 "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-af", "apad=pad_dur=1.5", wav])
        if r.returncode:
            return None
        r = run([WHISPER, "-m", model, "-f", wav, "-l", "en", "-np", "-nt"])
        heard = [norm(x) for x in re.findall(r"[\w']+", r.stdout or "")]
    return bool(heard) and heard[-1] == norm(word.split()[-1])


def keep_ranges(words: list, dur: float, pad=0.25, max_gap=1.2, all_words: list | None = None) -> list:
    """Speech to keep. Natural pauses stay (a gap under max_gap + 2*pad, ~1.7 s, is kept whole, so sentences aren't
    chopped); only longer pauses are shortened, to about 2*pad.
    With all_words (the whole transcript; kept words carry their index "i"): never merge across a left-out word, and
    never let the padding reach into one, so no stray speech from a dropped scene or cut word is heard at a join."""
    kept = {w["i"] for w in words} if all_words is not None and all(("i" in w) for w in words) else None
    rngs, prev_i, hard_stop = [], None, False
    for w in words:
        a, b = max(0.0, w["start"] - pad), min(dur, w["end"] + pad)
        joined = (kept is None or prev_i is None or w["i"] == prev_i + 1) and not hard_stop and "hard_start" not in w
        if kept is not None:
            i = w["i"]
            if i > 0 and i - 1 not in kept:  # a left-out word just before: start after it ends
                a = max(a, min(w["start"], all_words[i - 1]["end"] + EDGE))
            if i + 1 < len(all_words) and i + 1 not in kept:  # one just after: stop before it starts
                b = min(b, max(w["end"], all_words[i + 1]["start"] - EDGE))
            prev_i = i
        # exact in/out points the reviewer measured only ever tighten a range, never reach into other speech
        if "hard_start" in w:
            a = max(a, w["hard_start"])
        if "hard_end" in w:  # and nothing after an exact out-point joins this range
            b = min(b, w["hard_end"])
        if "audio_end" in w:  # the out-point measured in the audio sits in the silence after the word: use it as is
            b = w["audio_end"]
            w = {**w, "hard_end": b}
        hard_stop = "hard_end" in w
        if rngs and joined and a - rngs[-1][1] < max_gap:
            rngs[-1][1] = max(rngs[-1][1], b)
        else:
            rngs.append([a, b])
        if hard_stop:  # the padding of earlier words in the range mustn't carry past the exact out-point either
            rngs[-1][1] = min(rngs[-1][1], w["hard_end"])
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
        out.append({**w, "start": round(s, 3), "end": round(max(e, s + 0.1), 3)})
    return out


def stream_seconds(path: Path, kind: str) -> float | None:
    """Length of the first video ('v') or audio ('a') stream, by decoding timestamps (not trusting the header)."""
    r = run([FFMPEG, "-v", "error", "-stats", "-i", path, "-map", f"0:{kind}:0?", "-c", "copy", "-f", "null", "-"])
    m = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr)
    return round(int(m[-1][0]) * 3600 + int(m[-1][1]) * 60 + float(m[-1][2]), 2) if m else None


def qa_video(path: Path, expected_s: float | None = None, still_until: float = 0.0) -> list[str]:
    """Playback checks every finished video must pass before it goes to Drive or Metricool:
    picture and sound the same length (no sped-up / slowed / cut-short picture), the expected length, a steady 30 fps,
    and no frozen picture (a still photo opener before still_until is allowed)."""
    probs = []
    v, a = stream_seconds(path, "v"), stream_seconds(path, "a")
    if v is None or a is None:
        return [f"missing {'picture' if v is None else 'sound'}"]
    if abs(v - a) > 0.25:
        probs.append(f"picture is {v} s but sound is {a} s (speed/sync problem)")
    if expected_s and abs(v - expected_s) > 0.5:
        probs.append(f"video is {v} s, expected {expected_s:.1f} s")
    r = run([FFMPEG, "-v", "info", "-i", path, "-map", "0:v:0", "-vf", "freezedetect=n=-60dB:d=1.5,showinfo",
             "-f", "null", "-"])
    frames = r.stderr.count("pts_time:")
    if v and abs(frames / v - 30) > 1.5:
        probs.append(f"frame rate {frames / v:.1f} fps instead of 30")
    for st, du in re.findall(r"freeze_start: ([\d.]+).*?freeze_duration: ([\d.]+)", r.stderr, re.S):
        if float(st) + float(du) > still_until + 0.2:
            probs.append(f"picture frozen {float(st):.1f}-{float(st) + float(du):.1f} s")
    return probs


def _samples(path, a: float | None = None, b: float | None = None):
    """A file's first audio track decoded at 16 kHz mono (16-bit samples)."""
    import array
    r = subprocess.run([str(FFMPEG), "-v", "error", *(["-ss", f"{a:.3f}", "-to", f"{b:.3f}"] if a is not None else []),
                        "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                       capture_output=True)
    return array.array("h", r.stdout)


def _env(pcm, n: int = 800, start: int = 0) -> list[float]:
    """Loudness (dB) of windows of n samples (800 = 50 ms at 16 kHz), from sample `start`."""
    import math
    return [10 * math.log10(sum(x * x for x in pcm[k:k + n]) / n + 1e-9) for k in range(start, len(pcm) - n + 1, n)]


def _pcm(path, a: float | None = None, b: float | None = None) -> list[float]:
    """Loudness (dB) of 50 ms windows of a file's first audio track, decoded at 16 kHz mono."""
    return _env(_samples(path, a, b))


def _corr(a: list, b: list) -> float:
    m = min(len(a), len(b))
    if m < 2:
        return 0.0
    a, b = a[:m], b[:m]
    ma, mb = sum(a) / m, sum(b) / m
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    return cov / ((sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5 or 1.0)


AUDIO_SHIFT_MAX_MS, AUDIO_SHIFT_STEP_MS = 150, 10


def audio_alike(export, source, a: float, b: float) -> tuple[float, int] | None:
    """(how alike, shift in ms): the export's audio against the source span a–b, in 50 ms loudness windows, at the one
    constant shift (up to 150 ms either way) that lines them up best. The shift is found to 10 ms first: an encoder's
    start delay plus where the cut falls in the source's audio frames shifts every file by its own amount (seen: 50 ms,
    70 ms), and comparing 50 ms windows at a shift 20 ms off scores an untouched voice as altered. A cut, a removed
    pause or a speed change still breaks the match after that point, whatever the shift."""
    es, os_ = _samples(export), _samples(source, a, b)
    if min(len(es), len(os_)) < 21 * 800:  # too short to compare (as before: more than 20 windows)
        return None
    step = 16 * AUDIO_SHIFT_STEP_MS  # samples per 10 ms
    e10, o10 = _env(es, step), _env(os_, step)
    k = AUDIO_SHIFT_MAX_MS // AUDIO_SHIFT_STEP_MS
    shift = max(range(-k, k + 1), key=lambda j: _corr(e10[j:], o10) if j >= 0 else _corr(e10, o10[-j:]))
    e, o = (_env(es, 800, shift * step), _env(os_)) if shift >= 0 else (_env(es), _env(os_, 800, -shift * step))
    return _corr(e, o), shift * AUDIO_SHIFT_STEP_MS


def transcribe_file(path) -> str:
    """Whisper on a file's audio at normal speed (padded so the last word isn't dropped). '' if whisper is missing."""
    import tempfile
    from ingest import WHISPER, WHISPER_DIR
    model = next(iter(sorted((WHISPER_DIR / "models").glob("ggml-*.en.bin"))), None)
    if not WHISPER.exists() or model is None:
        return ""
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "a.wav"
        run([FFMPEG, "-v", "error", "-y", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", "16000",
             "-af", "apad=pad_dur=1.5", wav])
        r = run([WHISPER, "-m", model, "-f", wav, "-l", "en", "-np", "-nt", "-t", "4"])
    return " ".join((r.stdout or "").split())


def verify_export(out: Path, plan: dict, man: dict, caption_words: list, listen=None) -> dict:
    """The finished file, checked at normal speed before it can reach Drive: what is heard (Whisper on the export)
    must match the captions, and the last words must be heard in full. A full take must also be the whole source
    (from its start trim, for a minimal edit), same length, with its audio untouched (loudness envelope matching the
    original window for window)."""
    norm = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())  # noqa: E731
    if not caption_words and is_full(plan):  # nothing said, so no captions to match: only the untouched source
        res = {"file": out.name, "heard": "", "captions": "", "problems": [], "speech": "none"}
        return full_take_check(out, plan, man, res)
    heard = (listen or transcribe_file)(out)  # listen: a stored listen of these same bytes (checked_export)
    caps = " ".join(w["w"] for w in caption_words)
    res = {"file": out.name, "heard": heard, "captions": caps, "problems": []}
    if not heard:
        res["problems"].append("couldn't listen to the export (whisper missing)")
        return res
    import difflib
    ratio = difflib.SequenceMatcher(None, norm(caps), norm(heard), autojunk=False).ratio()
    res["captions_match"] = round(ratio, 3)
    if ratio < 0.85:
        res["problems"].append(f"the captions don't match what the export says ({ratio:.0%} alike)")
    tail = [norm(w["w"]) for w in caption_words[-6:] if norm(w["w"])]
    res["ending_expected"] = " ".join(w["w"] for w in caption_words[-6:])
    res["ending_heard"] = heard[-120:]
    t, h = "".join(tail), norm(heard)[-max(60, len("".join(tail)) + 30):]
    got = sum(b.size for b in difflib.SequenceMatcher(None, t, h, autojunk=False).get_matching_blocks())
    last = tail[-1] if tail else ""
    res["ending_match"] = round(got / max(1, len(t)), 3)
    if got / max(1, len(t)) < 0.85 or last not in h[-(len(last) + 12):]:
        res["problems"].append(f"the ending \"{res['ending_expected']}\" isn't heard in full at the end of the export")
    return full_take_check(out, plan, man, res) if is_full(plan) else res


def full_take_check(out: Path, plan: dict, man: dict, res: dict) -> dict:
    """A full take must be the whole source from its start trim, the same length, with its audio untouched."""
    a0, end = full_start(plan), float(man["duration_s"])
    got, src_d = stream_seconds(out, "a"), round(end - a0, 3)
    res["duration"] = {"export": got, "source": src_d, "start_at": a0}
    if got is None or abs(got - src_d) > 0.15:
        res["problems"].append(f"full take is {got} s but the source from {a0:.2f} s is {src_d} s")
    got_alike = audio_alike(out, man["path"], a0, end)
    if got_alike is not None:
        alike, shift = got_alike
        res["audio_match"], res["audio_offset_ms"] = round(alike, 4), shift
        if alike < 0.97:
            res["problems"].append(f"full take audio differs from the original ({alike:.3f} alike, window by "
                                   f"window, at the best shift {shift} ms): something was cut, sped or filtered")
    return res


EXPORT_V = "1"  # the export checks' version: bump it when what they measure or accept changes


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def checked_export(cfg: dict, out: Path, plan: dict, man: dict, caption_words: list, expected_s, still_until: float) -> dict:
    """The picture and playback checks of one finished file. For a one-pass live highlight a pass is reused for the same
    bytes under the same expectations and checks; other captions, another source range or other check rules run again
    (the listening itself is reused: the same bytes sound the same). A failure is never stored."""
    def picture() -> list:
        return qa_video(out, expected_s, still_until=still_until)
    if not common.one_pass(cfg, plan):
        probs = picture()
        return {"file": out.name, "problems": probs, "picture": True} if probs else verify_export(out, plan, man, caption_words)
    sha = file_sha256(out)
    probs = common.cached(cfg, "picture check", EXPORT_V, [sha, expected_s, still_until], picture, keep=lambda v: not v)
    if probs:
        return {"file": out.name, "problems": probs, "picture": True, "sha256": sha}

    def listen(path) -> str:
        return common.cached(cfg, "export heard", EXPORT_V, [sha], lambda: transcribe_file(path), keep=bool)

    def play() -> dict:
        common.tally("playback checks")
        return verify_export(out, plan, man, caption_words, listen=listen)
    s = Path(man["path"])
    src = [s.stat().st_size, s.stat().st_mtime_ns] if s.is_file() else None
    want = [[w["w"] for w in caption_words], is_full(plan), full_start(plan), man["duration_s"], man.get("source_id"), src]
    return {**common.cached(cfg, "playback", EXPORT_V, [sha, want], play, keep=lambda v: not v["problems"]),
            "file": out.name, "sha256": sha}


def qa_evidence(path: Path, check: dict, out: Path, tested: str, locker: dict | None = None) -> dict:
    """A passed check bound to the exact bytes it passed, with when it did. tested: the file's SHA-256 before the
    picture, playback and privacy checks; a file that changed since, or a check of other bytes, is never bound. The same
    bytes keep their first time."""
    sha = file_sha256(out)
    if sha != tested or check.get("sha256") not in (None, sha) or (locker and locker["sha256"] != sha):
        raise QAError("QA failed: the file changed while it was checked", "unknown")
    old = common.read_json(path, {})
    at = (old.get("qa_passed_at") if old.get("sha256") == sha else None) or check.get("qa_passed_at") \
        or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {**check, "sha256": sha, "bytes": out.stat().st_size, "qa_passed_at": at,
            **({"locker": locker} if locker else {})}


RENDER_KEYS = ("title", "subtitle", "data_card", "fixes", "scenes", "drop", "cuts", "scene_times", "mode", "start_at",
               "broll", "opener", "physique_label", "physique_fade", "cut")
PINNED = ("src/Short.tsx", "src/Root.tsx", "src/index.ts", "package-lock.json")  # what decides how props become pixels


def pins(cfg: dict) -> dict:
    """SHA-256 of the renderer, its locked packages, the theme and the font as they are on disk now (None: missing)."""
    theme = dict(cfg.get("theme") or {})
    font = cfg["dir"] / theme["fontFile"] if theme.get("fontFile") else None
    out = {f: file_sha256(RENDER / f) if (RENDER / f).is_file() else None for f in PINNED}
    out["theme"] = common.digest([theme, cfg.get("caption_lead", 0.15)])
    out["font"] = common.digest(theme.get("font")) if not font else file_sha256(font) if font.is_file() else None
    return out


RENDERS = "live-renders.json"  # data/: what went into a live highlight's render → the checked file


def render_key(cfg: dict, plan: dict, man: dict, sampled: bool = True) -> str:
    s = Path(man["path"]).stat()
    return common.digest([EXPORT_V, {k: plan.get(k) for k in RENDER_KEYS}, man.get("source_id"), s.st_size, s.st_mtime_ns,
                          common.digest(man.get("transcript")), pins(cfg),
                          # a render checked under other sampling rules is never reused as checked
                          *([locker_room.SAMPLER, locker_room.VERSION] if sampled and locker_room.enabled(cfg) else [])],
                         32)


def clips_cover(props: dict) -> list[str]:
    """Every shot's source clip must be long enough for the stretch of the video it covers."""
    total = float(props.get("durationInSeconds") or 0)
    shots = sorted(props.get("shots") or [], key=lambda x: x["at"])
    probs, seen = [], {}
    for k, sh in enumerate(shots):
        until = shots[k + 1]["at"] if k + 1 < len(shots) else total
        need = float(sh.get("startFrom") or 0) + (until - float(sh["at"]))
        f = RENDER / "public" / sh["src"]
        if f.suffix.lower() not in (".mp4", ".mov", ".m4v"):
            continue
        have = seen.setdefault(str(f), stream_seconds(f, "v"))
        if have is not None and have + 0.2 < need:
            probs.append(f"{Path(sh['src']).name} has {have} s of picture but is needed to {need:.1f} s")
    return probs


def static_gain(src: Path, a: float, b: float, target: float = -14.0, peak_max: float = -1.0) -> float:
    """One fixed gain (dB) toward the target loudness that never pushes the true peak over peak_max. A single number:
    the recording's own dynamics, pauses and room sound stay exactly as they were."""
    r = run([FFMPEG, "-hide_banner", "-nostats", "-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", src, "-map", "0:a:0",
             "-af", "ebur128=peak=true", "-f", "null", "-"])
    i = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    pk = re.findall(r"Peak:\s+(-?[\d.]+) dBFS", r.stderr)
    if not i:
        return 0.0
    gain = target - float(i[-1])
    if pk:
        gain = min(gain, peak_max - float(pk[-1]))
    return round(gain, 2)


def cut(src: Path, rngs: list, job: Path, full: bool = False) -> float:
    expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in rngs)
    # fps=30 FIRST: phones record variable frame rate (e.g. 24 → 30 fps, 120 tbr); converting by timestamps before
    # selecting keeps real-time speed. Re-timing by frame count (setpts=N/FRAME_RATE) sped the picture up.
    vf = (f"fps=30,select='{expr}',setpts=N/30/TB,"
          "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1")
    # audio: each kept range gets a 25 ms fade in/out, then they are joined, so cuts don't click or jump
    F = 0.025
    parts = "".join(f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,afade=t=in:d={F},"
                    f"afade=t=out:st={max(0.0, b - a - F):.3f}:d={F}[a{k}];" for k, (a, b) in enumerate(rngs))
    af = (parts + "".join(f"[a{k}]" for k in range(len(rngs))) +
          f"concat=n={len(rngs)}:v=0:a=1,highpass=f=80,loudnorm=I=-14:TP=-1.5:LRA=11,"
          f"afade=t=out:st={max(0.0, sum(b - a for a, b in rngs) - 0.4):.3f}:d=0.4[out]")  # gentle end, never a hard stop
    if full:  # full take: the original audio through the sign-off: no filter, no normalising, no end fade; one fixed gain
        (a0, b0), = rngs
        af = f"[0:a:0]atrim={a0:.3f}:{b0:.3f},asetpts=PTS-STARTPTS,volume={static_gain(src, a0, b0)}dB[out]"
    r = run([FFMPEG, "-hide_banner", "-y", "-i", src, "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "18", "-pix_fmt", "yuv420p", job / "clean.mp4"])
    if r.returncode:
        raise RuntimeError("video cut failed: " + r.stderr[-400:])
    want = sum(b - a for a, b in rngs)
    got = stream_seconds(job / "clean.mp4", "v")
    if got is None or abs(got - want) > 0.25:
        raise RuntimeError(f"QA failed: cut picture is {got} s but the kept speech is {want:.2f} s (speed or frame-rate "
                           "problem); not rendering")
    r = run([FFMPEG, "-hide_banner", "-y", "-i", src, "-vn", "-filter_complex", af, "-map", "[out]", "-ar", "48000", "-c:a", "aac",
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
  number you are unsure of{signoff_check}. Quote the words you mean; never refer to word indexes in flags
  (a human reviewer reads them).
- takeaway: one sentence, what a viewer should leave with, in the speaker's own terms.
- tags: {{"topic": one or two words, "cta": "none" | "woven" | "explicit"{product_tag},
  "script": "scripted" | "natural" (read from a script, or spoken off the cuff)}}.
{cta_rules}
CREATOR'S STANDING EDITING RULES (follow them; newest win):
{rules}
Return ONLY one JSON object with keys title, subtitle, data_card, fixes, flags, tags, takeaway. No prose.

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


def direct(cfg: dict, words: list, brief: dict | None = None, pin=None) -> tuple[dict, str]:
    """pin: a model_policy.Pin from a caller that handles its hold (only a new talking-head Pending draft has one)."""
    listing = "\n".join(f"{i}\t{w['w']}" for i, w in enumerate(words))
    try:
        from common import claude_cli  # records the call's usage for the status page
        cmd = [CLAUDE, "-p", "--output-format", "text"]
        prompt = prompt_for(cfg) + as_prompt(brief or {}) + "\n" + listing
        r = claude_cli(cmd, prompt, 300) if pin is None else claude_cli(cmd, prompt, 300, pin=pin)
        m = re.search(r"\{.*\}", r.stdout, re.S)
        if r.returncode == 0 and m:
            return json.loads(m.group(0)), "claude"
        err = (r.stderr or r.stdout)[-300:]
    except model_policy.ModelPolicyHold:  # never the rules fallback
        raise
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


RENDER_BROWSER_MARK = "puppeteer_dev_chrome_profile"  # the temporary profile every renderer browser runs with


def reap_render_browsers() -> int:
    """End renderer browsers left behind by a render that was killed or crashed: headless browsers on a temporary
    renderer profile whose renderer is gone (parent is launchd). Never touches a normal browser or a live render's."""
    r = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True)
    gone = []
    for line in r.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == "1" and RENDER_BROWSER_MARK in parts[2] and "--headless" in parts[2]:
            gone.append(int(parts[0]))
    for pid in gone:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if gone:
        time.sleep(3)
        for pid in gone:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    return len(gone)


PROGRESS = ROOT / "workspace" / ".render-progress.json"  # the render in progress, for the status page's bar


def set_progress(new: bool = False, **kw) -> None:
    """Record how far the render is (written atomically; read by status.py). new=True starts a fresh record."""
    try:
        cur = {} if new or not PROGRESS.exists() else json.loads(PROGRESS.read_text())
    except (OSError, ValueError):
        cur = {}
    cur.update(kw, updated=time.time(), pid=os.getpid())
    tmp = PROGRESS.with_name(PROGRESS.name + ".tmp")
    tmp.write_text(json.dumps(cur))
    tmp.replace(PROGRESS)


def clear_progress() -> None:
    PROGRESS.unlink(missing_ok=True)


def render(cfg: dict, job_dir: Path, props: dict, out: Path, post: str | None = None, title: str | None = None) -> None:
    """Render with Remotion. Its frame progress ("Rendered N/M", then "Stitched N/M") is read as it prints and kept in
    PROGRESS for the status page; afterwards the record says "checking" until the caller clears it."""
    (job_dir / "job.json").write_text(json.dumps(props, indent=1))
    set_progress(new=True, post=post or (props.get("_meta") or {}).get("source_id"), title=title,
                 video_s=props.get("durationInSeconds"), started=time.time(), stage="starting")
    nb = node_bin(cfg["env"])
    env = {**os.environ, "PATH": f"{nb}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    cmd = [str(nb / "npx"), "remotion", "render", "src/index.ts", "Short", str(out),
           f"--props={job_dir / 'job.json'}", "--concurrency=" + cfg["env"].get("RENDER_CONCURRENCY", "1"),
           "--timeout=120000", "--crf=20", "--log=error"]
    if cfg["env"].get("RENDER_BROWSER"):
        cmd.append(f"--browser-executable={cfg['env']['RENDER_BROWSER']}")
    reap_render_browsers()
    tail, last = [], 0.0
    try:
        with open(job_dir / "render-stderr.log", "w+") as err:
            p = subprocess.Popen(cmd, cwd=RENDER, env=env, stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1)
            for line in p.stdout:
                tail = (tail + [line])[-20:]
                m = re.search(r"\b(Rendered|Stitched) (\d+)/(\d+)", line)
                if m and (time.time() - last >= 1 or m[2] == m[3]):
                    eta = re.search(r"time remaining: ([^,\n]+)", line)
                    set_progress(stage=m[1].lower(), done=int(m[2]), total=int(m[3]), eta=eta[1].strip() if eta else None)
                    last = time.time()
            rc = p.wait()
            err.seek(0)
            stderr = err.read()
    except BaseException:
        clear_progress()
        raise
    finally:  # however the render ends, its browser mustn't outlive it
        reap_render_browsers()
    if rc or not out.exists():
        clear_progress()
        raise RuntimeError("render failed: " + (stderr or "".join(tail))[-600:])
    set_progress(stage="checking")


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


def remove_previous(tag: str, keep: str, *dirs: Path | None) -> list[str]:
    """Delete earlier renders of this post (file names end in its tag: the source's short id, plus the cut number
    when one take makes several posts) and their notes, except the new render `keep` (a file name)."""
    gone, keep_stem = [], Path(keep).stem
    for d in dirs:
        if d and d.is_dir():
            for f in list(d.glob(f"*_{tag}.mp4")) + list(d.glob(f"*_{tag} - check before posting.txt")):
                if f.name.startswith(keep_stem):
                    continue
                f.unlink()
                gone.append(f.name)
    return gone


def split_scenes(words: list, min_s: float = 2.5) -> list:
    """Group the take's words into scenes (one spoken thought each): sentence ends, short ones merged forward."""
    scenes, cur = [], []
    for i, w in enumerate(words):
        cur.append(i)
        last = i == len(words) - 1
        if last or (re.search(r"[.?!]$", w["w"]) and words[cur[-1]]["end"] - words[cur[0]]["start"] >= min_s):
            scenes.append(cur)
            cur = []
    if len(scenes) > 1 and words[scenes[-1][-1]]["end"] - words[scenes[-1][0]]["start"] < min_s:
        scenes[-2] += scenes.pop()
    return [[sc[0], sc[-1]] for sc in scenes]


def plan_draft(cfg: dict, sid: str, man: dict, refresh_brief: bool = False, pin=None) -> dict | None:
    """Everything the edit will do, decided up front and written down (the pre-edit script). Renders nothing."""
    words = (man.get("transcript") or {}).get("words") or []
    if len(words) < 8:
        return None
    brief = get_brief(cfg, sid, " ".join(w["w"] for w in words), refresh=refresh_brief)
    d, director = direct(cfg, words, brief) if pin is None else direct(cfg, words, brief, pin=pin)
    os_ = (brief.get("on_screen") or {}) if brief.get("matched") else {}
    if os_.get("title"):
        d["title"] = os_["title"]
    if os_.get("subtitle"):
        d["subtitle"] = os_["subtitle"]
    if os_.get("data_card") is False:
        d["data_card"] = None
    fixes = [f for f in d.get("fixes") or [] if isinstance(f.get("i"), int) and 0 <= f["i"] < len(words) and f.get("w")]
    fixed = [dict(w) for w in words]
    for f in fixes:
        fixed[f["i"]]["w"] = f["w"]
    rngs = keep_ranges(words, man["duration_s"])
    out_words = remap(words, rngs)
    scenes = []
    for n, (a, b) in enumerate(split_scenes(words), 1):
        scenes.append({"n": n, "words": [a, b],
                       "src_in": round(words[a]["start"], 2), "src_out": round(words[b]["end"], 2),
                       "out_start": round(out_words[a]["start"], 2), "out_end": round(out_words[b]["end"], 2),
                       "spoken": " ".join(w["w"] for w in fixed[a:b + 1])})
    flags = list(d.get("flags") or [])
    if not brief.get("matched"):
        flags.insert(0, f"No content-calendar entry matched in Notion ({brief.get('why') or 'unknown'}).")
    signoff = cfg.get("signoff") or ""
    if signoff and signoff.lower() not in " ".join(w["w"] for w in words).lower():
        flags.append(f'No "{signoff}" sign-off detected.')
    dc = d.get("data_card")
    return {"sid": sid, "title": d.get("title") or "", "subtitle": d.get("subtitle"),
            "data_card": dc if dc and dc.get("lines") else None, "fixes": fixes, "scenes": scenes, "drop": [],
            "takeaway": d.get("takeaway"), "flags": flags, "tags": d.get("tags") or {}, "director": director,
            "brief": {"page_url": brief.get("page_url"), "name": brief.get("name"), "status": brief.get("status"),
                      "sig": brief_sig(brief)} if brief.get("matched") else None,
            "source": {"filename": man["filename"], "duration_s": man["duration_s"], "created": man.get("created")},
            "duration_s": round(sum(b - a for a, b in rngs), 2)}


def render_plan(cfg: dict, sid: str, man: dict, plan: dict, photos: bool, ready_dir: Path | None) -> dict:
    """Render exactly what the (approved) plan says: its scenes, on-screen text and caption fixes. Nothing else."""
    one = common.one_pass(cfg, plan)
    done_p, same = cfg["data"] / RENDERS, render_key(cfg, plan, man) if one else None
    done = common.read_json(done_p, {}) if one else {}
    # a render recorded before the sampler was named is still this edit: reuse_render() checks or holds it, so the
    # upgrade never renders (and asks the model about) a second copy
    made = done.get(same) or (done.get(render_key(cfg, plan, man, sampled=False)) if one else None)
    if made and Path(made["output"]).is_file() and file_sha256(Path(made["output"])) == made["sha256"]:
        return reuse_render(cfg, sid, plan, made, ready_dir)
    words = [dict(w, i=i) for i, w in enumerate((man.get("transcript") or {}).get("words") or [])]
    for f in plan.get("fixes") or []:
        words[f["i"]]["w"] = f["w"]
    kw = kept_words(plan, words)
    if not kw and not is_full(plan):  # a full take with no speech (a live's lift) plays whole, without captions
        raise RuntimeError("the plan keeps no scenes")
    rel = f"jobs/{cfg['name']}/{sid}"
    job = RENDER / "public" / rel
    job.mkdir(parents=True, exist_ok=True)
    rngs = plan_ranges(plan, kw, man["duration_s"], words)
    # if the last set runs past the last word, keep the recording's own sound going (room/road noise) instead of
    # dropping to silence: extend the last range into the source's following pause, then fade out
    est = round(sum(b - a for a, b in rngs), 2)
    _, _, _, _, held = broll_shots(cfg, plan, remap(kw, rngs), est, job, rel, dry=True)
    if held > est and not is_full(plan):
        nxt = next((w["start"] for w in words if w["start"] >= rngs[-1][1]), man["duration_s"])
        rngs[-1][1] = round(min(rngs[-1][1] + (held - est), max(rngs[-1][1], nxt - 0.08), man["duration_s"]), 3)
    dur = cut(Path(man["path"]), rngs, job, full=is_full(plan))
    kw = remap(kw, rngs)
    shots_extra, opener_end, low, physique, dur = broll_shots(cfg, plan, kw, dur, job, rel)
    for x in shots_extra:
        x.pop("from", None)

    # Whisper's DTW word onsets land ~0.12-0.16 s after the voice (measured against audio onsets on two
    # videos, 2026-12-05), so captions lagged. Shift them earlier by the pipeline's caption_lead.
    lead = float(cfg.get("caption_lead", 0.15))
    kw = [{**w, "start": round(max(0.0, w["start"] - lead), 3), "end": round(max(0.05, w["end"] - lead), 3)}
          for w in kw]

    # Hook = first sentence over the opening shot; the rest of the footage continues straight on.
    hook_end = next((kw[i + 1]["start"] for i, w in enumerate(kw[:-1])
                     if re.search(r"[.?!]$", w["w"]) and kw[i + 1]["start"] >= 2.0), min(3.5, dur))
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
                 "title": plan.get("title") or "", "subtitle": plan.get("subtitle"), "persistTitle": True},
        "shots": [{"src": f"{rel}/clean.mp4", "at": round(hook_end, 2), "startFrom": round(hook_end, 2)}],
        "words": [{"w": w["w"], "start": w["start"], "end": w["end"]} for w in kw],
    }
    if opener_end:  # shirtless opener: physique clips first, the voice runs over them, label leaves with them
        first = shots_extra.pop(0)
        props["hook"].update({"src": first["src"], "startFrom": 0, "end": first["dur"],
                              **({"fadeOut": True} if first.get("fadeOut") else {})})
    if physique:  # label + low captions whenever shirtless footage is on screen (opener and physique talk)
        props["hook"]["stamp"] = (plan.get("opener") or {}).get("label") or plan.get("physique_label") or None
        props["hook"]["stampWindows"] = physique
        props["captionsLow"] = {"windows": physique, "top": low}
    if opener_end:
        props["shots"] = [{"src": f"{rel}/clean.mp4", "at": opener_end, "startFrom": opener_end}]
    props["shots"] = sorted(props["shots"] + [{k: v for k, v in s.items() if k != "dur"} for s in shots_extra],
                            key=lambda s: s["at"])
    dc = plan.get("data_card")
    if dc and dc.get("lines"):
        fw = dc.get("from_word")
        pos = next((k for k, w in enumerate(kw) if isinstance(fw, int) and w["i"] >= fw), None)
        props["dataCard"] = {"lines": dc["lines"][:3], "from": kw[pos]["start"] if pos is not None else hook_end}
    notes = cfg["dir"] / "style-notes.md"
    style_ver = hashlib.sha1((notes.read_bytes() if notes.exists() else b"") +
                             json.dumps([theme, cfg.get("caption_lead")], sort_keys=True).encode() +
                             (RENDER / "src/Short.tsx").read_bytes()).hexdigest()[:8]
    props["_meta"] = {"pipeline": cfg["name"], "source_id": sid, "director": plan.get("director"),
                      "style_version": style_ver, "tags": plan.get("tags") or {}, "brief": plan.get("brief"),
                      "script_version": plan.get("version"),
                      "variant": {"music": False, "data_card": bool(props.get("dataCard"))}}

    title = plan.get("title") or sid
    tag = sid[4:10] + (f"c{plan['cut']}" if plan.get("cut") else "")  # one id per post: several posts can come from one take
    # id keeps same-title drafts apart; the version gives every render its own Drive file and link, so nothing that
    # fetched an earlier render (Metricool, Drive caches) can serve it again under the same name
    ver = f"-v{plan['version']}" if plan.get("version") else ""
    out = cfg["out"] / f"{datetime.now():%Y-%m-%d}_{slug(title)}{ver}_{tag}.mp4"
    if one and out.exists():  # another edit's file under this name is never written over
        out = out.with_name(f"{out.stem.rsplit('_', 1)[0]}-{same[:6]}_{tag}.mp4")
    short = clips_cover(props)
    if short:
        raise QAError("QA failed: " + "; ".join(short) + " (a clip would run out: sped-up or frozen picture)",
                      "unknown")
    render(cfg, job, props, out, post=f"{sid}#c{plan['cut']}" if plan.get("cut") else sid, title=title)
    still = opener_end if any((c.get("clip") or "").split("#")[0].lower().endswith((".jpg", ".jpeg", ".png", ".heic"))
                              for c in ((plan.get("opener") or {}).get("clips") or [])) else 0.0
    # the picture, then by ear, on the actual export: the ending, the captions, and for a full take the untouched audio
    tested = file_sha256(out) if out.is_file() else ""
    check = checked_export(cfg, out, plan, man, props["words"], props.get("durationInSeconds"), still or 0.0)
    probs = check["problems"]
    locker = None
    if not probs:
        found, locker = locker_room.finished(cfg, out, props.get("durationInSeconds"))
        probs.extend(found)
    if not check.get("picture"):
        (cfg["data"] / "drafts" / sid).mkdir(parents=True, exist_ok=True)
        check_p = cfg["data"] / "drafts" / sid / logbook.check_name(
            cfg, f"-c{plan['cut']}" if plan.get("cut") else "", plan.get("version"))
        if not probs:
            check = qa_evidence(check_p, check, out, tested, locker)
        logbook.save_export_check(cfg, check_p, check, out, props.get("durationInSeconds"))
    clear_progress()  # the export checks are done: nothing is rendering now
    if probs:  # never let a broken video reach Drive or Metricool
        bad = out.with_name(out.stem + " (FAILED QA).mp4")
        out.rename(bad)
        raise QAError("QA failed: " + "; ".join(probs) + f" (kept as {bad.name})",
                      getattr(probs[0], "qa_code", "unknown"), getattr(probs[0], "qa_facts", None))
    # An update replaces the earlier version (only once the new render has succeeded).
    # A one-pass live highlight's earlier renders stay: a package names each of them.
    # With private preview delivery the Ready folder's copy is delivery's own upload: none is made or removed here.
    own = preview_delivery.uploads_itself(cfg) and plan.get("approved")
    replaced = [] if one else remove_previous(tag, out.name, cfg["out"], None if own else ready_dir,
                                              ready_dir / NOT_FOR_RELEASE if ready_dir and not own else None)
    album = (cfg.get("photos") or {}).get("ready_album")
    imported = to_photos(out, album) if photos and album else False

    flags = list(plan.get("flags") or [])
    rev = cfg["data"] / "drafts" / sid
    rev.mkdir(parents=True, exist_ok=True)
    b = plan.get("brief") or {}
    ctag = f"-c{plan['cut']}" if plan.get("cut") else ""  # several posts from one take keep separate notes
    (rev / f"review{ctag}.md").write_text("\n".join([
        f"# {title}", "", f"Draft: {out.name}",
        f"Source: {man['filename']}  ({man['duration_s']}s → {dur}s after cutting dead air)",
        f"Pre-edit script: v{plan.get('version', '?')}" + (" (approved by the reviewer)" if plan.get("approved") else ""), "",
        "## Check before posting", *([f"- {f}" for f in flags] or ["- nothing flagged"]), "",
        "## Planner brief", (f"- {b.get('name')} ({b.get('status')}) {b.get('page_url')}" if b else "- none matched"), "",
        "## Caption fixes applied", *([f"- {f['w']} (word {f['i']})" for f in plan.get("fixes") or []] or ["- none"]), "",
        "## Tags", f"```json\n{json.dumps(props['_meta'], indent=1)}\n```"]))
    if ready_dir:
        ready_dir.mkdir(parents=True, exist_ok=True)
        if not own:
            shutil.copy2(out, ready_dir / out.name)
        shutil.copy2(rev / f"review{ctag}.md", ready_dir / (out.stem + " - check before posting.txt"))
    (rev / f"plan{ctag}.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    res = {"status": "ready", "title": title, "output": str(out), "imported": imported, "replaced": replaced,
           "flags": len(flags), "meta": props["_meta"], "expected_s": props.get("durationInSeconds"),
           "still_until": still or 0.0}
    if one:
        j = common.read_json(done_p, {})
        j[same] = {"output": str(out), "sha256": check["sha256"], "check": check, "res": res}
        common.write_json(done_p, dict(list(j.items())[-200:]))
    return res


def reuse_render(cfg: dict, sid: str, plan: dict, made: dict, ready_dir: Path | None) -> dict:
    """The same edit of the same source by the same renderer is already made and checked (a run that stopped before
    recording it, or a version that only changed words on the card): that file stands, nothing is rendered or played."""
    problems, locker = locker_room.finished(cfg, Path(made["output"]), (made.get("res") or {}).get("expected_s"))
    if problems:
        raise QAError("Cannot reuse this edit. " + "; ".join(problems), problems[0].qa_code, problems[0].qa_facts)
    if file_sha256(Path(made["output"])) != made["sha256"] or (locker and locker["sha256"] != made["sha256"]):
        raise QAError("QA failed: the file changed while it was checked", "unknown")
    common.tally("renders reused")
    out, d, ctag = Path(made["output"]), cfg["data"] / "drafts" / sid, f"-c{plan['cut']}" if plan.get("cut") else ""
    d.mkdir(parents=True, exist_ok=True)
    check = {**made["check"], "sha256": made["sha256"], "locker": locker} if locker else made["check"]
    if check.get("problems") != []:
        raise QAError("QA failed: the stored check of this edit isn't a pass", "unknown")
    logbook.save_export_check(cfg, d / logbook.check_name(cfg, ctag, plan.get("version")), check, out,
                              made["res"].get("expected_s"))
    (d / f"plan{ctag}.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    own = preview_delivery.uploads_itself(cfg) and plan.get("approved")
    if ready_dir and not own and not (ready_dir / out.name).exists():
        ready_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out, ready_dir / out.name)
    meta = {**made["res"]["meta"], "script_version": plan.get("version"), "brief": plan.get("brief")}
    return {**made["res"], "title": plan.get("title") or sid, "meta": meta, "replaced": []}


def is_full(plan: dict) -> bool:
    return plan.get("mode") == "full_take"


def full_start(plan: dict) -> float:
    """Where a full take starts in the source: 0 for the whole recording, later for a minimal edit (start trimmed,
    the rest untouched)."""
    return max(0.0, float(plan.get("start_at") or 0.0)) if is_full(plan) else 0.0


def full_take_words(words: list) -> list:
    """Every word of the take, for the captions of a full take. Whisper sometimes writes a phrase twice where it was
    said once, marking the copy with a zero-length word ("warming warming up" at 2:03): an immediate repeat with a
    zero-length word is shown once (the earlier timing, the later punctuation). The audio is never touched by this;
    verify_export checks the captions against the export by ear."""
    out = [dict(w) for w in words]
    norm = lambda x: re.sub(r"[^a-z0-9']", "", x.lower())  # noqa: E731
    k = 0
    while k < len(out):
        hit = False
        for n in (4, 3, 2):
            a, b = out[k:k + n], out[k + n:k + 2 * n]
            if len(b) == n and [norm(w["w"]) for w in a] == [norm(w["w"]) for w in b] and \
                    any(w["end"] - w["start"] < 0.02 for w in a + b):
                a[-1]["w"] = b[-1]["w"]
                for w in b:
                    w["repeat_of"] = a[0].get("i", k)
                del out[k + n:k + 2 * n]
                hit = True
                break
        k += 1 if not hit else n
    for j, w in enumerate(out):  # a zero-length word starts where the previous word ended
        if w["end"] - w["start"] < 0.02 and j:
            w["start"] = min(w["start"], out[j - 1]["end"])
    return out


def plan_ranges(plan: dict, kw: list, dur: float, words: list) -> list:
    """The stretches of the take that play: the whole take for a full take, otherwise kept speech (keep_ranges)."""
    if is_full(plan):
        return [[full_start(plan), float(dur)]]
    return keep_ranges(kw, dur, all_words=words)


def kept_words(plan: dict, words: list) -> list:
    """The words render_plan keeps: kept scenes, minus words cut inside them (plan["cuts"]). A scene with an exact
    source start or end (plan["scene_times"]) marks its first or last kept word with hard_start / hard_end.
    A full take keeps every word (full_take_words)."""
    if is_full(plan):  # a minimal edit's trimmed start: only the words after it
        return [w for w in full_take_words(words) if w["end"] > full_start(plan) + 0.02]
    dropped = set(plan.get("drop") or [])
    cut_out = {i for c in plan.get("cuts") or [] for i in range(c["words"][0], c["words"][1] + 1)}
    exact = {t["scene"]: t for t in plan.get("scene_times") or []}
    out = []
    for sc in plan["scenes"]:
        if sc["n"] in dropped:
            continue
        mine = [dict(words[i]) for i in range(sc["words"][0], sc["words"][1] + 1) if i not in cut_out]
        t = exact.get(sc["n"]) or {}
        if mine and t.get("start_at") is not None:
            mine[0]["hard_start"] = float(t["start_at"])
        if mine and t.get("end_at") is not None:  # measured from the audio: the real end, may pass the transcript's
            mine[-1]["audio_end" if t.get("measured") == "audio" else "hard_end"] = float(t["end_at"])
        out += mine
    for a, b in zip(out, out[1:]):  # a cut that took a sentence's end: the word before it ends the sentence on screen
        if b["i"] - a["i"] > 1 if "i" in a and "i" in b else False:
            gone = words[b["i"] - 1]["w"]
            end = re.search(r"[.?!]+$", gone)
            if end and not re.search(r"[.?!,;:]$", a["w"]) and b["w"][:1].isupper():
                a["w"] += end.group(0)
    return out


def scene_times(plan: dict, man: dict) -> dict:
    """Output start/end of each kept scene, computed exactly as render_plan cuts the take."""
    words = [dict(w, i=i) for i, w in enumerate((man.get("transcript") or {}).get("words") or [])]
    kw = kept_words(plan, words)
    if not kw:
        return {}
    kw = remap(kw, plan_ranges(plan, kw, man["duration_s"], words))
    out = {}
    for sc in plan["scenes"]:
        mine = [w for w in kw if sc["words"][0] <= w["i"] <= sc["words"][1]]
        if mine:
            out[sc["n"]] = (mine[0]["start"], mine[-1]["end"])
    return out


def visual_timeline(cfg: dict, plan: dict, man: dict) -> list[dict]:
    """Exactly what is on screen when, computed the way render_plan will cut it (nothing rendered)."""
    words = [dict(w, i=i) for i, w in enumerate((man.get("transcript") or {}).get("words") or [])]
    kw = kept_words(plan, words)
    rngs = plan_ranges(plan, kw, man["duration_s"], words)
    kw = remap(kw, rngs)
    dur = round(sum(b - a for a, b in rngs), 2)
    shots, _, _, phys, dur = broll_shots(cfg, plan, kw, dur, Path("."), "", dry=True)
    seq = sorted([s for s in shots if s.get("from")], key=lambda s: s["at"])
    out, t = [], 0.0
    for s in seq:
        if s["at"] > t + 0.05:
            out.append({"from": t, "to": s["at"], "what": "talking head"})
        out.append({"from": s["at"], "to": round(s["at"] + s["dur"], 2), "what": s["from"]})
        t = round(s["at"] + s["dur"], 2)
    if t < dur - 0.05:
        out.append({"from": t, "to": dur, "what": "talking head"})
    return [dict(x, label=any(w["from"] <= x["from"] + 0.01 and x["to"] <= w["to"] + 0.01 for w in phys)) for x in out]


def broll_dir(cfg: dict) -> Path:
    root = cfg["env"].get("DRIVE_ROOT", "")
    return Path(root) / ((cfg.get("broll") or {}).get("drive_folder") or "B-roll")


def broll_clip(cfg: dict, name: str, a: float, b: float, out: Path, speed: float = 1.0) -> float:
    """Cut [a, b] of a B-roll file (fetched from Drive if needed) to a muted 1080×1920 proxy, played at `speed`
    (below 1 = slowed down). Returns its length on screen."""
    name = name.split("#")[0]  # "IMG_1234.MOV#back" = another tagged view of the same file
    cache = cfg["data"].parent / "broll-cache" / name
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists():
        r = run([sys.executable, Path(__file__).parent / "fetch.py", broll_dir(cfg) / name, cache])
        if r.returncode and cfg["env"].get("RCLONE_REMOTE"):  # launchd can't read most Drive folders: go through rclone
            from broll import remote_path, rclone
            r = run([rclone(), "copyto", remote_path(cfg, name), cache])
        if r.returncode:
            cache.unlink(missing_ok=True)
            raise RuntimeError(f"B-roll {name} not available: {r.stderr[-200:]}")
    still = cache.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic"}  # weekly shirtless photo opener
    src = ["-loop", "1", "-t", f"{b - a:.3f}", "-i", cache] if still else ["-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", cache]
    r = run([FFMPEG, "-hide_banner", "-y", *src, "-vf",
             ("" if still or speed == 1.0 else f"setpts=PTS/{speed:.4f},")
             + "fps=30,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1", "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", out])
    if r.returncode:
        raise RuntimeError("B-roll cut failed: " + r.stderr[-300:])
    return round((b - a) / (1.0 if still else speed), 3)


NOT_FOR_RELEASE = "Not for release"  # ready-folder subfolder for renders of banked, held or superseded posts
OPENER_FADE = 0.5  # seconds (matches FADE = 15 frames in Short.tsx)
END_HOLD_MAX = 2.5  # the video may run this long past the last word so the final set ends on its last rep


def broll_shots(cfg: dict, plan: dict, kw: list, dur: float, job: Path, rel: str, dry: bool = False) -> tuple:
    """Shots for the shirtless opener and B-roll runs, on the output timeline of the kept words `kw`
    (each word carries its original index `i`). A lifting shot is the whole set if the lines it covers are at least
    that long, otherwise the continuous end of the set including the final rep; then back to the speaker."""
    shots, t_open, windows = [], 0.0, []
    op = plan.get("opener") or {}
    used = {}  # how far into each shirtless clip the opener got (later physique shots continue from there)
    clips = op.get("clips") or []
    for k, c in enumerate(clips):
        last = k == len(clips) - 1
        extra = OPENER_FADE if last else 0.0  # the fade-out plays over the next shot, so cut a little more footage
        L = round(c["out"] - c["in"], 3) if dry else \
            round(broll_clip(cfg, c["clip"], c["in"], c["out"] + extra, job / f"opener{k}.mp4") - extra, 3)
        shots.append({"src": f"{rel}/opener{k}.mp4", "at": round(t_open, 2), "startFrom": 0, "dur": L,
                      "from": (c["clip"], c["in"], c["out"]), **({"fadeOut": True} if last else {})})
        used[c["clip"]] = c["out"]
        t_open += L
    if t_open:
        windows.append({"from": 0.0, "to": round(t_open, 2)})
    by_scene = {sc["n"]: sc for sc in plan["scenes"]}
    min_shot = (cfg.get("broll") or {}).get("min_shot_s", 6)
    # pass 1: when each run is on screen
    runs = []
    beat = float(plan.get("on_camera_beat_s") or 0)  # noisy take: show him speaking before any workout B-roll
    for r in plan.get("broll") or []:
        lo, hi = by_scene[r["scenes"][0]]["words"][0], by_scene[r["scenes"][-1]]["words"][1]
        idx = [j for j, w in enumerate(kw) if lo <= w["i"] <= hi]
        if not idx:
            continue
        t0 = max(kw[idx[0]]["start"], t_open + beat)
        if t_open and not beat and t0 - t_open < 0.6:  # no flash of the speaker between the opener and this shot
            t0 = t_open
        t1 = kw[idx[-1] + 1]["start"] if idx[-1] + 1 < len(kw) else dur
        setlen = r["seg_out"] - r["seg_in"]
        if r.get("full_set", True) and not r.get("shirtless") and t1 - t0 < setlen:
            # whole set, no jump cut inside it: start it earlier, under the previous lines, keeping the
            # opener intact and at least min_shot of the previous shot
            floor = max(t_open + beat, runs[-1]["t0"] + min_shot if runs else t_open + beat)
            t0 = max(min(t0, t1 - setlen), floor)
        runs.append({"r": r, "t0": t0, "t1": t1})
    for a, b in zip(runs, runs[1:]):
        a["t1"] = min(a["t1"], b["t0"])  # the next set took over earlier
    if runs and runs[-1]["t1"] >= dur - 0.01:  # last set runs to the end: let it finish (re-rack) after the voice
        x = runs[-1]; r = x["r"]
        short = (r["seg_out"] - r["seg_in"]) - (x["t1"] - x["t0"])
        if r.get("full_set", True) and not r.get("shirtless") and 0 < short <= END_HOLD_MAX:
            dur = round(dur + short, 2); x["t1"] = dur
    # pass 2: cut each run; a lifting set is the whole set or its end through the final rep
    fade = bool(beat) and not (plan.get("talking_head") or {}).get("voice_only")  # noisy talking head: soft transitions
    for k, x in enumerate(runs):
        r, t0, t1 = x["r"], x["t0"], x["t1"]
        span, setlen = t1 - t0, r["seg_out"] - r["seg_in"]
        pf = 0.0  # physique fade-out: FADE more footage from inside the checked pose, when it has room
        if r.get("shirtless"):  # physique talk: continue the shirtless footage after what the opener used
            a0 = max(r["seg_in"], used.get(r["clip"], r["seg_in"]))
            if r["seg_out"] - a0 < 1.0:
                a0 = r["seg_in"]
            b0 = min(r["seg_out"], a0 + span)
            if plan.get("physique_fade") and b0 + OPENER_FADE <= r["seg_out"] + 0.01 and t0 + (b0 - a0) < dur - 0.05:
                pf = OPENER_FADE  # set on new script versions only: approved older plans render as before
            L = round(b0 - a0, 3) if dry else \
                round(broll_clip(cfg, r["clip"], a0, b0 + pf, job / f"broll{k}.mp4") - pf, 3)
            windows.append({"from": round(t0, 2), "to": round(t0 + L, 2)})
            used[r["clip"]] = b0
        else:
            a0, b0 = r["seg_out"] - min(span, setlen), r["seg_out"]
            if fade:  # cross-fade in and out over the talking head: cut OPENER_FADE extra footage on each side
                pa, pb = min(OPENER_FADE, a0), OPENER_FADE
                L = round(b0 - a0, 3) if dry else \
                    round(broll_clip(cfg, r["clip"], a0 - pa, b0 + pb, job / f"broll{k}.mp4") - pa - pb, 3)
            else:
                L = round(b0 - a0, 3) if dry else broll_clip(cfg, r["clip"], a0, b0, job / f"broll{k}.mp4")
        back = round(t0 + L, 2) if L < span - 0.05 else round(t1, 2)
        fx = {}
        if fade and not r.get("shirtless"):
            fx = {"fadeIn": True, "pad": round(pa, 3)}
            if back < dur - 0.05:
                fx["fadeOut"] = True
        elif pf:
            fx = {"fadeOut": True}
        shots.append({"src": f"{rel}/broll{k}.mp4", "at": round(t0, 2), "startFrom": 0, "dur": L,
                      "from": (r["clip"], round(a0, 2), round(b0, 2)), **fx})
        nxt = runs[k + 1]["t0"] if k + 1 < len(runs) else None
        if back < dur - 0.05 and (nxt is None or back < nxt - 0.05):
            shots.append({"src": f"{rel}/clean.mp4", "at": back, "startFrom": back, "dur": 0})
    low = int(((cfg.get("safe_zones") or {}).get("bottom_max") or 1560) - 230)
    return shots, round(t_open, 2), low, windows, dur


def make_draft(cfg: dict, sid: str, man: dict, photos: bool, ready_dir: Path | None,
               refresh_brief: bool = False) -> dict:
    """Plan and render in one go, without the reviewer's approval step (manual use only)."""
    plan = plan_draft(cfg, sid, man, refresh_brief)
    if plan is None:
        return {"status": "skipped", "reason": "no speech to caption"}
    return render_plan(cfg, sid, man, plan, photos, ready_dir)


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

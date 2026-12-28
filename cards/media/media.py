"""Shared media work, without AI: cutting sound, transcribing, measuring, hashing. Originals are only opened for reading.

What was worked out about a video is saved once under its own SHA-256, in store/<sha>/, and read by everyone after that:
  meta.json          size and length        transcript.json   [[start, end, "text"], ...] of the whole video
  words-A-B.json     exact word times and sound stretches for seconds A to B
"""
import array
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from cards.db import server

ROOT = Path(__file__).resolve().parents[2]
STUDIO = Path(os.environ.get("CARDS_STUDIO") or ROOT.parent / "content-studio")  # the older pipeline: its tools are used, nothing is written (ADR-0002)


def tool() -> str:
    """A full ffmpeg, this system's own (ADR-0011): CARDS_FFMPEG, else bin/ffmpeg in the data folder, else the one on the path."""
    for c in (os.environ.get("CARDS_FFMPEG"), server.home() / "bin/ffmpeg", shutil.which("ffmpeg")):
        if c and Path(c).is_file():
            return str(c)
    raise ValueError("no ffmpeg: set CARDS_FFMPEG, link one at bin/ffmpeg in the data folder, or put it on the path")


def store(sha: str) -> Path:
    d = server.home() / "store" / sha
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def save(path: Path, value) -> None:
    """Complete or not at all."""
    part = Path(f"{path}.{os.getpid()}.part")
    part.write_text(json.dumps(value, ensure_ascii=False))
    part.chmod(0o600)
    part.replace(path)


def sha256(path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ffmpeg(*args) -> None:
    p = subprocess.run([tool(), "-v", "error", "-y", "-threads", "2", *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    if p.returncode:
        raise ValueError(f"the media tool failed: {p.stderr[-300:]}")


def about(path) -> str:
    """What the media tool says about a file."""
    return subprocess.run([tool(), "-hide_banner", "-i", str(path)], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace").stderr


def plays(path) -> tuple[bool, str]:
    """Does it play: ffmpeg decodes every picture and all the sound to the end. On a Mac its own player is asked too, if the small
    helper for that was built (ADR-0011)."""
    p = subprocess.run([tool(), "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    if p.returncode or p.stderr.strip():
        return False, f"ffmpeg could not read it to the end: {p.stderr.strip()[-200:]}"
    player = server.home() / "bin/play"
    if sys.platform != "darwin" or not player.exists():
        return True, "ffmpeg reads every track to the end; no Mac player check here"
    try:
        got = json.loads(subprocess.run([str(player), str(path)], capture_output=True, text=True).stdout)
    except ValueError:
        got = {}
    tracks = got.get("tracks", [])
    ok = got.get("playable") and {t["type"] for t in tracks} >= {"vide", "soun"} and all(t["complete"] and t["samples"] for t in tracks)
    return bool(ok), "ffmpeg and the Mac's own player read it to the end" if ok else "the Mac's own player can't read it to the end"


def shape(path) -> dict:
    """Length and size as shown, so a phone video filmed upright is upright here too. A sound recording has size 0."""
    text = about(path)
    length = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
    size = re.search(r"Video:.*? (\d{2,5})x(\d{2,5})", text)
    if not length or not (size or "Audio:" in text):
        raise ValueError(f"{Path(path).name} does not open as a video or a recording")
    w, h = (int(size[1]), int(size[2])) if size else (0, 0)
    turned = re.search(r"rotation of (-?[\d.]+) degrees|rotate\s*:\s*(-?\d+)", text)
    if turned and round(abs(float(turned[1] or turned[2]))) % 180 == 90:
        w, h = h, w
    return {"duration": int(length[1]) * 3600 + int(length[2]) * 60 + float(length[3]), "width": w, "height": h}


def camera_date(sha: str, path) -> str | None:
    """The day the camera itself wrote down, where it was filmed: "2026-12-21". A file's general date can be the day it was exported and
    is in another time zone, so it is never used. Remembered per video."""
    f = store(sha) / "camera-date.json"
    if not f.exists():
        found = re.search(r"com\.apple\.quicktime\.creationdate\s*:\s*(\d{4}-\d\d-\d\d)T", about(path))
        save(f, found and found[1])
    return json.loads(f.read_text())


def meta(sha: str, path) -> dict:
    f = store(sha) / "meta.json"
    if not f.exists():
        save(f, shape(path))
    return json.loads(f.read_text())


def _track(text: str) -> int:
    """Which sound track to use. A video trimmed or cropped on an iPhone names its spatial track as the main one, which this tool can't read;
    the ordinary one is beside it."""
    return next((i for i, kind in enumerate(re.findall(r"Stream #.*?: Audio: (\w+)", text)) if kind != "none"), 0)


def wav(source, start, seconds, out, rate=16000) -> None:
    """A stretch of the sound. A live has holes where the stream dropped; they are filled with silence, or all that follows comes too early."""
    ffmpeg("-ss", start, "-i", source, "-t", seconds, "-vn", "-map", f"0:a:{_track(about(source))}", "-af", "aresample=async=1:first_pts=0", "-ac", 1, "-ar", rate, "-c:a", "pcm_s16le", "-f", "wav", out)


def pcm(path) -> array.array:
    data = Path(path).read_bytes()
    start = data.index(b"data") + 8
    samples = array.array("h")
    samples.frombytes(data[start:start + (len(data) - start) // 2 * 2])
    return samples


SMALL = "small.en"                                              # the speech model that comes with whisper.cpp


def speech_model() -> str:
    """The model that times the words of new clips: the one put in models/ in the private folder, as ggml-<name>.bin, or the small one."""
    own = sorted((server.home() / "models").glob("ggml-*.bin"))
    return own[0].stem.removeprefix("ggml-") if own else SMALL


def _whisper(sound, *options, threads=3, model=SMALL) -> dict:
    tool = STUDIO / "tools/src/whisper.cpp"
    file = tool / "models/ggml-small.en.bin" if model == SMALL else server.home() / f"models/ggml-{model}.bin"
    out = Path(f"{sound}.json")
    done = subprocess.run([str(tool / "build/bin/whisper-cli"), "-m", str(file), "-l", "en",
                           "-t", str(threads), *options, "-of", str(sound), "-f", str(sound)], capture_output=True)
    if done.returncode or not out.exists():
        raise ValueError("transcription failed")
    try:
        return json.loads(out.read_text(errors="replace"))
    finally:
        out.unlink()


def transcribe(sound) -> list:
    """The whole recording in sentences or parts of them: [start, end, text]. Rough times."""
    return [[g["offsets"]["from"] / 1000, g["offsets"]["to"] / 1000, g["text"].strip()]
            for g in _whisper(sound, "-oj", threads=4)["transcription"] if g["text"].strip()]


def words(sound, offset=0.0, model=SMALL) -> list:
    """[start, end, word, confidence]. The starts come from Whisper's own alignment (-dtw) and are close to exact."""
    out = []
    with open(server.home() / "hearing.lock", "w") as turn:       # the large model takes 2 GB: one at a time, however many clips are being made
        fcntl.flock(turn, fcntl.LOCK_EX)
        said = _whisper(sound, "-ml", "1", "-sow", "-dtw", model.replace("-", "."), "-nfa", "-ojf", model=model)["transcription"]
    for s in said:
        tokens = [t for t in s.get("tokens", []) if not t["text"].startswith("[_")]
        text = s["text"].strip()
        if not tokens or text.startswith(("[", "(", ">>", "♪")) or not any(c.isalnum() for c in text):
            continue
        onset = tokens[0].get("t_dtw", -1)
        out.append([offset + (onset / 100 if onset >= 0 else s["offsets"]["from"] / 1000), 0, text, round(min(t["p"] for t in tokens), 2)])
    for i, w in enumerate(out):
        after = out[i + 1][0] if i + 1 < len(out) else w[0] + 0.5
        w[1] = round(max(w[0] + 0.05, min(after, w[0] + 0.8)), 2)
        w[0] = round(w[0], 2)
    return out


def loud(sound, offset=0.0) -> list:
    """Stretches clearly louder than the background: [[start, end], ...]."""
    samples, size = pcm(sound), 800                                              # 50 ms
    level = [20 * math.log10(1 + math.sqrt(sum(v * v for v in samples[i:i + size]) / size))
             for i in range(0, len(samples) - size, size)]
    if not level:
        return []
    floor = sorted(level)[len(level) // 4] + 6
    out, start, last = [], None, 0
    for i, v in enumerate(level + [0] * 8):
        if v > floor:
            start = i if start is None else start
            last = i
        elif start is not None and i - last > 4:
            if last - start > 1:
                out.append([round(offset + start / 20, 2), round(offset + (last + 1) / 20, 2)])
            start = None
    return out

"""Short local MOV-family windows only. No retained media, logs or FFmpeg reports."""
from __future__ import annotations

import array
import math
import os
import re
import selectors
import subprocess
import time
from pathlib import Path

MAX_SECONDS = 120
FPS = 6
MAX_FRAMES = MAX_SECONDS * FPS
TIMEOUT = 45
_MAX_VIDEO = 64 << 20
_MAX_LOG = 4 << 20
_RATE = 8000
_BLOCK = _RATE // 10


def _run(args, deadline, cap, *, audio=False):
    """Drain both pipes concurrently. Never include media diagnostics in an exception."""
    data, log = bytearray(), bytearray()
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={"AV_LOG_FORCE_NOCOLOR": "1", "LC_ALL": "C"})
    except OSError:
        raise ValueError("tool_unavailable") from None
    with proc, selectors.DefaultSelector() as sel:
        try:
            sel.register(proc.stdout, selectors.EVENT_READ, (data, cap))
            sel.register(proc.stderr, selectors.EVENT_READ, (log, _MAX_LOG))
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("probe_limit")
                for key, _ in sel.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    buf, limit = key.data
                    if len(buf) + len(chunk) > limit:
                        raise ValueError("probe_limit")
                    buf.extend(chunk)
            if proc.wait(timeout=deadline - time.monotonic()):
                if audio and b"matches no streams" in log:
                    return None, None
                raise ValueError("decode_failed")
        except subprocess.TimeoutExpired:
            raise ValueError("probe_limit") from None
        finally:
            if proc.poll() is None:
                proc.kill()
    return data, log


def _video(base, duration, start, deadline, issues):
    # Select the first actual frame per time bin. An fps filter could invent
    # frames over holes and make a partial recording look complete.
    filters = (f"trim=start=0:end={duration:.9f},"
               "scale=576:576:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1,"
               "format=yuv420p,freezedetect=n=-50dB:d=1,scdet=threshold=10,"
               f"select='isnan(prev_selected_t)+gt(floor(t*{FPS}),floor(prev_selected_t*{FPS}))',"
               "showinfo=checksum=0")
    args = [*base, "-map", "0:v:0", "-an", "-vf", filters, "-fps_mode", "passthrough",
            "-threads", "1", "-c:v", "mjpeg", "-q:v", "4", "-frames:v", str(MAX_FRAMES),
            "-f", "image2pipe", "pipe:1"]
    data, log = _run(args, deadline, _MAX_VIDEO)
    times = [float(x) for x in re.findall(rb"\[Parsed_showinfo_\d+ @ [^\]]+\]\s+n:\s*\d+\s+pts:\s*-?\d+\s+pts_time:([\d.e+-]+)", log)]
    if not times or len(times) > MAX_FRAMES or times[0] > 1 / FPS or times[-1] >= duration + 1e-5:
        raise ValueError("incomplete_decode")
    if duration - times[-1] > 1 / FPS + 0.001 or any(not 0 < b - a <= 2 / FPS for a, b in zip(times, times[1:])):
        raise ValueError("incomplete_decode")
    if len(times) < math.floor(duration * FPS):
        raise ValueError("incomplete_decode")
    if b"lavfi.freezedetect.freeze_start" in log:
        issues.append("freeze")
    if b"lavfi.scd.score" in log:
        issues.append("scene_change")
    frames, pos = [], 0
    for t in times:
        last = data.find(b"\xff\xd9", pos)
        if last < 0 or data[pos:pos + 2] != b"\xff\xd8":
            raise ValueError("incomplete_decode")
        frames.append((start + t, bytes(memoryview(data)[pos:last + 2])))
        pos = last + 2
    if pos != len(data):
        raise ValueError("incomplete_decode")
    return frames


def _audio(base, duration, start, deadline):
    # Keep the original timestamps. No resampler compensation or silence
    # padding that would conceal missing or interrupted audio.
    filters = f"atrim=start=0:end={duration:.9f},aresample={_RATE},asetnsamples=n={_BLOCK}:p=0,ashowinfo"
    args = [*base, "-map", "0:a:0", "-vn", "-af", filters, "-ac", "1", "-f", "s16le", "pipe:1"]
    data, log = _run(args, deadline, 2 * _RATE * (MAX_SECONDS + 1), audio=True)
    if data is None:
        return []
    samples = array.array("h", data)
    windows = re.findall(rb"\[Parsed_ashowinfo_\d+ @ [^\]]+\]\s+n:\s*\d+\s+pts:\s*(-?\d+) .*?nb_samples:(\d+)", log)
    active, pos, expected = [], 0, 0
    for pts, length in windows:
        pts, length = int(pts), int(length)
        if abs(pts - expected) > _RATE * 0.05 or not 0 < length <= _BLOCK or pos + length > len(samples):
            raise ValueError("incomplete_decode")
        expected = pts + length
        # -40 dBFS RMS is activity, not a classification of speech.
        if sum(x * x for x in samples[pos:pos + length]) >= length * (32768 * 0.01) ** 2:
            a, b = start + max(0, pts / _RATE), start + min(duration, expected / _RATE)
            if b > a:
                if active and a <= active[-1][1] + 0.001:
                    active[-1][1] = b
                else:
                    active.append([a, b])
        pos += length
    if not windows or pos != len(samples) or abs(expected / _RATE - duration) > 0.05:
        raise ValueError("incomplete_decode")
    return active


def probe(source: Path, start, end, ffmpeg: Path) -> dict:
    """Return sampled JPEGs and activity windows in absolute recording seconds."""
    if not all(type(t) in (float, int) and math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
        raise ValueError("invalid_range")
    duration = end - start
    if not 1 / FPS <= duration <= MAX_SECONDS:
        raise ValueError("invalid_range")
    if not source.is_file() or source.suffix.lower() not in (".mov", ".mp4", ".m4v"):
        raise ValueError("decode_failed")
    if not ffmpeg.is_file() or not os.access(ffmpeg, os.X_OK):
        raise ValueError("tool_unavailable")
    deadline = time.monotonic() + TIMEOUT
    base = [str(ffmpeg.resolve()), "-nostdin", "-hide_banner", "-nostats", "-xerror",
            "-max_alloc", str(128 << 20), "-threads", "1", "-filter_threads", "1",
            "-max_pixels", str(4096 * 2304), "-protocol_whitelist", "file", "-f", "mov",
            "-enable_drefs", "0", "-use_absolute_path", "0", "-ss", f"{start:.9f}",
            "-t", f"{duration:.9f}", "-i", str(source.resolve())]
    issues = []
    frames = _video(base, duration, start, deadline, issues)
    audio = _audio(base, duration, start, deadline)
    if not audio:
        issues.append("no_audio_activity")
    return dict(frames=frames, audio=audio, issues=issues)

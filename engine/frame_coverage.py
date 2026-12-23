"""Which decoded picture is on screen at each sample time (docs/playback-coverage.md). FFmpeg only, no ffprobe.

Times are exact rationals relative to the container's start. Anything that can't be proven is a QAError: never a
padded sheet, a lower sample count or a pass taken from an exit status."""
from __future__ import annotations

import bisect
from fractions import Fraction
import math
from pathlib import Path
import re
import subprocess

SAMPLER = "frames2"     # bump when sample selection or timing rules change: cache and QA evidence carry it
RATE, WINDOW_S, SHEET = 4, 12, 48   # samples a second, seconds a sheet covers, pictures a sheet holds
W, H = 288, 512
FRAME_BYTES = W * H * 3

# existing playback tolerances (autoedit.qa_video): picture against sound, and video against the approved length
TAIL_S = Fraction(1, 4)
LENGTH_S = Fraction(1, 2)
ROUNDING_S = Fraction(1, 50)     # container durations are printed and probed in hundredths
AUDIO_END_S = Fraction(1, 20)    # how close decoded sound must reach to explain an audio-only tail

MAX_PACKETS = 2_000_000
TABLE_TIMEOUT_S, DECODE_TIMEOUT_S = 300, 90
NOPTS = -(1 << 63)
DISCARD = 0x4

# stable qa_code values
COVERAGE, EXCLUSION, UNKNOWN = "coverage", "exclusion", "unknown"


class QAError(RuntimeError):
    """A check that did not pass. qa_code: "coverage" (the pictures or timing couldn't be verified), "exclusion" (a
    confirmed excluded shot) or "unknown" (anything else, including an undecided picture)."""

    def __init__(self, message: str, qa_code: str = COVERAGE):
        super().__init__(message)
        self.qa_code = qa_code


def exact(x) -> Fraction:
    return Fraction(f"{float(x):.6f}")


def _run(cmd: list, timeout: int):
    try:
        return subprocess.run([str(c) for c in cmd], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise QAError("frame coverage: decoding took too long") from None


def _text(b) -> str:
    return b.decode(errors="replace") if isinstance(b, bytes) else (b or "")


def _clean(result, what: str) -> str:
    """The output of a run that neither failed nor complained. FFmpeg can exit 0 on a truncated file."""
    err = _text(result.stderr).strip()
    if result.returncode or err:
        raise QAError(f"frame coverage: {what} failed: {err[-160:] or 'no message'}")
    return _text(result.stdout)


def _table(text: str) -> tuple[Fraction, list]:
    """A framecrc listing: (time base, [(dts, pts, duration, flags)])."""
    base, rows = None, []
    try:
        for line in text.splitlines():
            if line.startswith("#tb 0:"):
                base = Fraction(line.split(":", 1)[1].strip())
            elif line and not line.startswith("#"):
                f = [x.strip() for x in line.split(",")]
                flags = next((int(x[2:], 16) for x in f[6:] if x.startswith("F=")), 1)
                rows.append((int(f[1]), int(f[2]), int(f[3]), flags))
                if len(rows) > MAX_PACKETS:
                    raise QAError("frame coverage: too many frames to verify")
    except (ValueError, IndexError, ZeroDivisionError):
        raise QAError("frame coverage: the frame listing can't be read") from None
    if not base or base <= 0 or not rows:
        raise QAError("frame coverage: no timed frames")
    return base, rows


class Timeline:
    """Every picture of the first video stream, from the container's sample table. Decoding is verified per window."""

    def __init__(self, ffmpeg, path: Path):
        self.ffmpeg, self.path = ffmpeg, Path(path)
        info = _text(_run([ffmpeg, "-hide_banner", "-i", path], TABLE_TIMEOUT_S).stderr)
        head = re.search(r"Duration: (\d+):(\d+):([\d.]+), start: (-?[\d.]+)", info)
        if not head:
            raise QAError(f"frame coverage: no container duration: {info.strip()[-160:]}")
        self.origin = Fraction(head[4])
        self.container_end = int(head[1]) * 3600 + int(head[2]) * 60 + Fraction(head[3])  # relative to the start
        self.has_audio = bool(re.search(r"Stream #\S+.*: Audio:", info))
        base, rows = _table(_clean(_run([ffmpeg, "-v", "error", "-nostdin", "-xerror", "-copyts", "-i", path, "-map",
                                         "0:v:0", "-c", "copy", "-f", "framecrc", "-"], TABLE_TIMEOUT_S),
                                   "reading the frame table"))
        for (dts, pts, dur, _), following in zip(rows, rows[1:] + [None]):
            if NOPTS in (dts, pts) or dur <= 0:
                raise QAError("frame coverage: a frame has no timestamp or duration")
            if following and abs(following[0] - dts - dur) > 1:
                raise QAError("frame coverage: unexplained gap or overlap between frames")
        shown = sorted((pts, dur) for _, pts, dur, flags in rows if not flags & DISCARD)
        if not shown:
            raise QAError("frame coverage: no visible frames")
        self.starts = [pts * base - self.origin for pts, _ in shown]
        if any(b <= a for a, b in zip(self.starts, self.starts[1:])):
            raise QAError("frame coverage: two frames share a timestamp")
        self.video_end = self.starts[-1] + shown[-1][1] * base
        self._audio_end = None

    def audio_end(self) -> Fraction | None:
        """Where decoded sound ends, or None without a sound track."""
        if self.has_audio and self._audio_end is None:
            base, rows = _table(_clean(_run([self.ffmpeg, "-v", "error", "-nostdin", "-xerror", "-copyts", "-i",
                                             self.path, "-map", "0:a:0", "-f", "framecrc", "-"], TABLE_TIMEOUT_S),
                                       "decoding the sound"))
            self._audio_end = max(pts + dur for _, pts, dur, _ in rows) * base - self.origin
        return self._audio_end

    def on_screen(self, t: Fraction) -> int:
        """The frame showing at time t (t < video_end). A lead of up to TAIL_S before the first picture shows it."""
        return max(0, bisect.bisect_right(self.starts, t) - 1)

    def decode(self, wanted: list[int]) -> bytes:
        """RGB pictures of the wanted frames (ascending, may repeat). Every frame from the first to the last wanted one
        is decoded and its time compared with the sample table."""
        first, last = wanted[0], wanted[-1]
        seek = []
        if first:  # between the previous frame and this one, so decoding starts exactly here
            seek = ["-ss", f"{float((self.starts[first - 1] + self.starts[first]) / 2):.6f}"]
        head = [self.ffmpeg, "-v", "error", "-nostdin", "-xerror", "-copyts", *seek, "-i", self.path]
        base, rows = _table(_clean(_run([*head, "-map", "0:v:0", "-vf", "scale=16:16", "-fps_mode", "passthrough",
                                         "-enc_time_base", "demux", "-frames:v", last - first + 1, "-f", "framecrc",
                                         "-"], DECODE_TIMEOUT_S), "decoding"))
        got = [pts * base - self.origin for _, pts, _, _ in rows]
        if len(got) != last - first + 1 or any(abs(a - b) > base for a, b in zip(got, self.starts[first:last + 1])):
            raise QAError(f"frame coverage: incomplete frame coverage (expected {last - first + 1} decoded frames, "
                          f"got {len(got)}, or their times differ)")
        unique = sorted(set(wanted))
        pick = "+".join(f"eq(n,{i - first})" for i in unique)
        filters = (f"select='{pick}',scale={W}:{H}:force_original_aspect_ratio=decrease,"
                   f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2")
        result = _run([*head, "-map", "0:v:0", "-vf", filters, "-fps_mode", "passthrough", "-frames:v", len(unique),
                       "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"], DECODE_TIMEOUT_S)
        if result.returncode or _text(result.stderr).strip() or len(result.stdout) != FRAME_BYTES * len(unique):
            raise QAError(f"frame coverage: incomplete frame coverage: {_text(result.stderr).strip()[-160:]}")
        at = {i: result.stdout[k * FRAME_BYTES:(k + 1) * FRAME_BYTES] for k, i in enumerate(unique)}
        return b"".join(at[i] for i in wanted)


def plan(line: Timeline, start: Fraction, end: Fraction, expected_s=None, whole: bool = False) -> list[list[tuple]]:
    """The sheets of the half-open range [start, end): one list per 12 s window, each sample (label, frame index).
    Never more sheets than the range's windows, so never more visual calls than one per 12 s."""
    video_end = line.video_end
    if expected_s and abs(video_end - exact(expected_s)) > LENGTH_S:
        raise QAError(f"frame coverage: the picture is {float(video_end):.2f} s, the approved cut "
                      f"{float(expected_s):.2f} s")
    if line.starts[0] > TAIL_S and start < line.starts[0]:
        raise QAError(f"frame coverage: no picture before {float(line.starts[0]):.2f} s")
    sound = line.audio_end() if whole or end - video_end > ROUNDING_S else None
    streams = video_end
    if line.container_end - streams > TAIL_S:  # only sound can explain a longer container
        streams = max(streams, line.audio_end() or 0)
    if line.container_end - streams > TAIL_S:
        raise QAError(f"frame coverage: the file says {float(line.container_end):.2f} s but its streams end sooner")
    if whole and sound is not None and sound - video_end > TAIL_S:
        raise QAError(f"frame coverage: the picture ends at {float(video_end):.2f} s, the sound at "
                      f"{float(sound):.2f} s")
    excess = end - video_end
    if excess > ROUNDING_S and (excess > TAIL_S or sound is None or sound < end - AUDIO_END_S):
        raise QAError(f"frame coverage: incomplete frame coverage: the picture ends at {float(video_end):.2f} s, "
                      f"before {float(end):.2f} s")
    visible = min(end, video_end)
    if visible <= start:
        raise QAError("frame coverage: no picture in the range")
    sheets = [[] for _ in range(math.ceil((end - start) / WINDOW_S))]
    for k in range(math.ceil((visible - start) * RATE)):
        t = start + Fraction(k, RATE)
        sheets[k // SHEET].append((t, line.on_screen(t)))
    final = bisect.bisect_left(line.starts, visible) - 1  # the last picture that comes on screen before the end
    used = max(i for i, s in enumerate(sheets) if s)
    if final > sheets[used][-1][1]:
        if len(sheets[used]) >= SHEET:
            used += 1
        if used >= len(sheets):
            raise QAError("frame coverage: the final picture needs one more sheet than the authorized visual calls")
        sheets[used].append(("final", final))
    return sheets


class Coverage:
    """The verified sampling of one range, worked out in full before its first sheet is shown to anyone."""

    def __init__(self, ffmpeg, path: Path, start: float, end: float, expected_s=None, whole: bool = False):
        self.args = (ffmpeg, Path(path))
        self.start, self.end, self.expected_s, self.whole = exact(start), exact(end), expected_s, whole
        self.line = self.sheets = None

    def sheet(self, at: float) -> tuple[bytes, int]:
        """(RGB pictures, how many) of the window starting at `at`; (b"", 0) if it holds no picture."""
        if self.sheets is None:
            self.line = Timeline(*self.args)
            self.sheets = plan(self.line, self.start, self.end, self.expected_s, self.whole)
        samples = self.sheets[round((exact(at) - self.start) / WINDOW_S)]
        if not samples:
            return b"", 0
        return self.line.decode([i for _, i in samples]), len(samples)


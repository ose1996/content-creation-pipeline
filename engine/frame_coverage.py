"""Which decoded picture is on screen at each sample time (docs/playback-coverage.md). FFmpeg only, no ffprobe.

Times are exact rationals relative to the container's start. Anything that can't be proven is a QAError: never a
padded sheet, a lower sample count or a pass taken from an exit status."""
from __future__ import annotations

import bisect
from fractions import Fraction
import math
from pathlib import Path
import re
import resource
import signal
import subprocess
import tempfile
import time

SAMPLER = "frames2"     # bump when sample selection or timing rules change: cache and QA evidence carry it
RATE, WINDOW_S, SHEET = 4, 12, 48   # samples a second, seconds a sheet covers, pictures a sheet holds
W, H = 288, 512
FRAME_BYTES = W * H * 3

# existing playback tolerances (autoedit.qa_video): picture against sound, and video against the approved length
TAIL_S = Fraction(1, 4)
LENGTH_S = Fraction(1, 2)
ROUNDING_S = Fraction(1, 50)     # container durations are printed and probed in hundredths

MAX_PACKETS = 2_000_000
MAX_TABLE_BYTES = 128 << 20     # either output stream of a listing run
TABLE_TIMEOUT_S, DECODE_TIMEOUT_S = 300, 90
PREPARE_S = 900                 # decoding and drawing every sheet of one range
NOPTS = -(1 << 63)
DISCARD = 0x4

# stable qa_code values
COVERAGE, EXCLUSION, UNKNOWN = "coverage", "exclusion", "unknown"


class QAError(RuntimeError):
    """A check that did not pass. qa_code: "coverage" (the pictures or timing couldn't be verified), "exclusion" (a
    confirmed excluded shot) or "unknown" (anything else, including an undecided picture). qa_facts: the numbers known
    at the failure, any of expected_samples, decoded_samples, expected_s, decoded_s."""

    def __init__(self, message: str, qa_code: str = COVERAGE, qa_facts: dict | None = None):
        super().__init__(message)
        self.qa_code = qa_code
        self.qa_facts = dict(qa_facts or {})


def facts(**known) -> dict:
    return {k: v if isinstance(v, int) else float(v) for k, v in known.items() if v is not None}


def _simplest(low: Fraction, high: Fraction) -> Fraction:
    """The fraction with the smallest denominator strictly between low and high (0 <= low < high)."""
    whole = math.floor(low)
    if whole + 1 < high:
        return Fraction(whole + 1)
    low, high = low - whole, high - whole
    return whole + (Fraction(1, math.floor(1 / high) + 1) if not low else 1 / _simplest(1 / high, 1 / low))


def exact(x) -> Fraction:
    """A supplied time as an exact rational, never rounded to a number of places. A float stands for the simplest
    fraction it is the nearest float to: 0.1 is 1/10 and 2/30 is 1/15, while the floats either side of them stay on
    their own side of those times."""
    if not isinstance(x, float):
        return Fraction(x)
    if x <= 0:
        return -exact(-x) if x else Fraction(0)
    at = Fraction(x)
    return _simplest((at + Fraction(math.nextafter(x, -math.inf))) / 2, (at + Fraction(math.nextafter(x, math.inf))) / 2)


def _run(cmd: list, timeout: int, limit: int | None = None):
    """Run with each output stream going to a file the kernel stops at `limit` bytes, while the process runs."""
    limit = limit or MAX_TABLE_BYTES

    def cap() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            done = subprocess.run([str(c) for c in cmd], stdout=out, stderr=err, timeout=timeout, preexec_fn=cap)
        except subprocess.TimeoutExpired:
            raise QAError("frame coverage: resource limit: decoding took too long") from None
        out.seek(0, 2)
        err.seek(0, 2)
        if done.returncode == -signal.SIGXFSZ or out.tell() >= limit or err.tell() >= limit:
            raise QAError("frame coverage: resource limit: too much decoder output")
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, done.returncode, done.stdout or out.read(), done.stderr or err.read())


def _text(b) -> str:
    return b.decode(errors="replace") if isinstance(b, bytes) else (b or "")


def _clean(result, what: str, known: dict | None = None) -> str:
    """The output of a run that neither failed nor complained. FFmpeg can exit 0 on a truncated file."""
    err = _text(result.stderr).strip()
    if result.returncode or err:
        raise QAError(f"frame coverage: {what} failed: {err[-160:] or 'no message'}", qa_facts=known)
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
                    raise QAError("frame coverage: resource limit: too many frames to verify")
    except (ValueError, IndexError, ZeroDivisionError):
        raise QAError("frame coverage: the frame listing can't be read") from None
    if not base or base <= 0 or not rows:
        raise QAError("frame coverage: no timed frames")
    return base, rows


def baseline_windows(start, end) -> int:
    """The visual calls the earlier sampler authorized for these supplied values: its own loop, on the values as given
    and in their own arithmetic (ints, floats or fractions). A window that doesn't move on is held, never looped on."""
    at, windows = start, 0
    while at < end:
        until = min(at + WINDOW_S, end)
        if not until > at or windows > 3600 // WINDOW_S:
            raise QAError("frame coverage: resource limit: the range's windows don't advance")
        at, windows = until, windows + 1
    return windows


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
            if following and following[0] - dts != dur:
                raise QAError("frame coverage: unexplained gap or overlap between frames")
        shown = sorted((pts, dur) for _, pts, dur, flags in rows if not flags & DISCARD)
        if not shown:
            raise QAError("frame coverage: no visible frames")
        # FFmpeg prints the container's start to the microsecond: a first picture that close to it is the start itself,
        # and every time below is then exact. Nothing else is rounded away.
        if abs(shown[0][0] * base - self.origin) <= Fraction(1, 1_000_000):
            self.origin = shown[0][0] * base
        self.starts = [pts * base - self.origin for pts, _ in shown]
        # how long each picture is stated to stay: the next one starting later than that is not proven on screen
        self.ends = [(pts + dur) * base - self.origin for pts, dur in shown]
        if any(b <= a for a, b in zip(self.starts, self.starts[1:])):
            raise QAError("frame coverage: two frames share a timestamp")
        self.video_end = self.ends[-1]
        self._audio = None

    def audio_spans(self) -> list[tuple[Fraction, Fraction]]:
        """The stretches of unbroken decoded sound, in order; none without a sound track. One tick without a decoded
        sample starts another stretch."""
        if self._audio is not None:
            return self._audio
        if not self.has_audio:
            self._audio = []
        else:
            base, rows = _table(_clean(_run([self.ffmpeg, "-v", "error", "-nostdin", "-xerror", "-copyts", "-i",
                                             self.path, "-map", "0:a:0", "-f", "framecrc", "-"], TABLE_TIMEOUT_S),
                                       "decoding the sound"))
            spans: list = []
            for pts, dur in sorted((pts, dur) for _, pts, dur, _ in rows):
                a, b = pts * base - self.origin, (pts + dur) * base - self.origin
                if spans and a <= spans[-1][1]:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], b))
                else:
                    spans.append((a, b))
            self._audio = spans
        return self._audio

    def audio_end(self) -> Fraction | None:
        """Where decoded sound ends, or None without a sound track."""
        spans = self.audio_spans()
        return spans[-1][1] if spans else None

    def heard(self, start: Fraction, end: Fraction) -> bool:
        """Whether decoded sound runs without a break from `start` through `end`."""
        return any(a <= start and b >= end for a, b in self.audio_spans())

    def on_screen(self, t: Fraction) -> int:
        """The frame showing at time t (first picture <= t < video_end; plan() holds anything else)."""
        return max(0, bisect.bisect_right(self.starts, t) - 1)

    def verify(self, first: int, last: int, timeout: int = DECODE_TIMEOUT_S) -> list:
        """Decode every frame from `first` to `last` in one run and compare each one's time with the sample table.
        Returns the FFmpeg command start that decodes from `first`."""
        count = last - first + 1
        known = facts(expected_samples=count)
        seek = []
        if first:  # between the previous frame and this one, so decoding starts exactly here
            seek = ["-ss", f"{float((self.starts[first - 1] + self.starts[first]) / 2):.6f}"]
        head = [self.ffmpeg, "-v", "error", "-nostdin", "-xerror", "-copyts", *seek, "-i", self.path]
        base, rows = _table(_clean(_run([*head, "-map", "0:v:0", "-vf", "scale=16:16", "-fps_mode", "passthrough",
                                         "-enc_time_base", "demux", "-frames:v", count, "-f", "framecrc", "-"],
                                        timeout), "decoding", known))
        got = [pts * base - self.origin for _, pts, _, _ in rows]
        if len(got) != count or any(abs(a - b) > base for a, b in zip(got, self.starts[first:last + 1])):
            raise QAError(f"frame coverage: incomplete frame coverage (expected {count} decoded frames, "
                          f"got {len(got)}, or their times differ)",
                          qa_facts=facts(expected_samples=count, decoded_samples=len(got)))
        return head

    def decode(self, wanted: list[int]) -> bytes:
        """RGB pictures of the wanted frames (ascending, may repeat), after verify() of the stretch they span."""
        first, last = wanted[0], wanted[-1]
        head = self.verify(first, last)
        unique = sorted(set(wanted))
        pick = "+".join(f"eq(n,{i - first})" for i in unique)
        filters = (f"select='{pick}',scale={W}:{H}:force_original_aspect_ratio=decrease,"
                   f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2")
        result = _run([*head, "-map", "0:v:0", "-vf", filters, "-fps_mode", "passthrough", "-frames:v", len(unique),
                       "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"], DECODE_TIMEOUT_S,
                      FRAME_BYTES * len(unique) + 1)
        if result.returncode or _text(result.stderr).strip() or len(result.stdout) != FRAME_BYTES * len(unique):
            raise QAError(f"frame coverage: incomplete frame coverage: {_text(result.stderr).strip()[-160:]}",
                          qa_facts=facts(expected_samples=len(unique),
                                         decoded_samples=len(result.stdout) // FRAME_BYTES))
        at = {i: result.stdout[k * FRAME_BYTES:(k + 1) * FRAME_BYTES] for k, i in enumerate(unique)}
        return b"".join(at[i] for i in wanted)


def plan(line: Timeline, start: Fraction, end: Fraction, expected_s=None, whole: bool = False,
         cap: int | None = None) -> list[list[tuple]]:
    """The sheets of the half-open range [start, end): one list per 12 s window, each sample (label, frame index).
    Never more sheets than the range's windows, so never more visual calls than one per 12 s, nor than `cap`
    (baseline_windows); samples that don't fit are held, never moved or dropped. whole: the complete file, whose very
    last picture is shown even where the container's rounded length stops short of it."""
    video_end = line.video_end
    if expected_s and abs(video_end - exact(expected_s)) > LENGTH_S:
        raise QAError(f"frame coverage: the picture is {float(video_end):.2f} s, the approved cut "
                      f"{float(expected_s):.2f} s", qa_facts=facts(expected_s=expected_s, decoded_s=video_end))
    if start < line.starts[0]:
        raise QAError(f"frame coverage: no picture before {float(line.starts[0]):.3f} s")
    sound = line.audio_end() if whole or end - video_end > ROUNDING_S else None
    streams = video_end
    if line.container_end - streams > TAIL_S:  # only sound can explain a longer container
        streams = max(streams, line.audio_end() or 0)
    if line.container_end - streams > TAIL_S:
        raise QAError(f"frame coverage: the file says {float(line.container_end):.2f} s but its streams end sooner",
                      qa_facts=facts(expected_s=line.container_end, decoded_s=streams))
    if line.container_end - video_end > TAIL_S and not line.heard(video_end, line.container_end - TAIL_S):
        raise QAError(f"frame coverage: the sound after the picture ends at {float(video_end):.2f} s has a break, so it "
                      "can't explain the file's length", qa_facts=facts(expected_s=line.container_end, decoded_s=video_end))
    if whole and sound is not None and sound - video_end > TAIL_S:
        raise QAError(f"frame coverage: the picture ends at {float(video_end):.2f} s, the sound at "
                      f"{float(sound):.2f} s", qa_facts=facts(expected_s=sound, decoded_s=video_end))
    if whole and video_end - end > ROUNDING_S:
        raise QAError(f"frame coverage: the picture outlasts the container's length of {float(end):.2f} s",
                      qa_facts=facts(expected_s=end, decoded_s=video_end))
    # a whole export is covered to where its picture really ends, past a container length rounded down
    visible = video_end if whole else min(end, video_end)
    asked, shown = math.ceil((end - start) * RATE), max(0, math.ceil((visible - start) * RATE))
    excess = end - video_end
    if excess > ROUNDING_S and (excess > TAIL_S or not line.heard(video_end, end)):
        raise QAError(f"frame coverage: incomplete frame coverage: the picture ends at {float(video_end):.2f} s, "
                      f"before {float(end):.2f} s", qa_facts=facts(expected_samples=asked, decoded_samples=shown,
                                                                   expected_s=end, decoded_s=video_end))
    if visible <= start:
        raise QAError("frame coverage: no picture in the range",
                      qa_facts=facts(expected_samples=asked, decoded_samples=0, decoded_s=video_end))
    # A target past the picture is left only to a verified audio-only tail: a rounded length alone proves nothing there.
    beyond = start + Fraction(shown, RATE)  # the first target with no picture, if it lies in the range at all
    if beyond < end and not line.heard(video_end, end):  # unbroken to the exact end: every missed target is inside it
        raise QAError(f"frame coverage: no picture is shown to be on screen at {float(beyond):.3f} s",
                      qa_facts=facts(expected_samples=asked, decoded_samples=shown, decoded_s=video_end))
    # the last picture that comes on screen before the end
    final = len(line.starts) - 1 if whole else bisect.bisect_left(line.starts, visible) - 1
    horizon = video_end if whole else visible
    for i in range(line.on_screen(start), min(final + 1, len(line.starts) - 1)):
        if line.starts[i + 1] > line.ends[i] and line.ends[i] < horizon:  # not one tick is assumed
            raise QAError(f"frame coverage: nothing is shown to be on screen from {float(line.ends[i]):.3f} s "
                          f"to {float(line.starts[i + 1]):.3f} s")
    windows = math.ceil((end - start) / WINDOW_S)
    sheets = [[] for _ in range(windows if cap is None else min(cap, windows))]
    for k in range(shown):
        t = start + Fraction(k, RATE)
        if k // SHEET >= len(sheets):  # no target is ever dropped, not even one showing the same picture again
            raise QAError("frame coverage: the last quarter second needs one more sheet than the authorized visual calls",
                          qa_facts=facts(expected_samples=shown, decoded_samples=k))
        sheets[k // SHEET].append((t, line.on_screen(t)))
    used = max(i for i, s in enumerate(sheets) if s)
    if final > sheets[used][-1][1]:
        if len(sheets[used]) >= SHEET:
            used += 1
        if used >= len(sheets):
            raise QAError("frame coverage: the final picture needs one more sheet than the authorized visual calls",
                          qa_facts=facts(expected_samples=shown + 1, decoded_samples=shown))
        sheets[used].append(("final", final))
    return sheets


def contact_sheet(ffmpeg, pictures: bytes, count: int, out: Path) -> None:
    """`count` RGB pictures as one JPEG. Each was counted by byte: the tile filter would fill a short sheet with
    black."""
    tile = f"tile={min(count, 6)}x{(count + 5)//6}:nb_frames={count}"
    done = subprocess.run([str(ffmpeg), "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size",
                           f"{W}x{H}", "-i", "pipe:0", "-vf", tile, "-frames:v", "1", "-q:v", "2", str(out)],
                          input=pictures, capture_output=True, timeout=90)
    if done.returncode or not out.is_file() or not out.stat().st_size:
        raise QAError("frame coverage: Missing contact sheet", qa_facts=facts(expected_samples=count))


def _identity(path: Path) -> tuple:
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


class Coverage:
    """The verified sampling of one range. Every window is planned, decoded and drawn before the first sheet is handed
    out, so a fault late in the file costs no visual call."""

    def __init__(self, ffmpeg, path: Path, start: float, end: float, expected_s=None, whole: bool = False):
        self.ffmpeg, self.path = ffmpeg, Path(path)
        self.start, self.end, self.expected_s, self.whole = exact(start), exact(end), expected_s, whole
        self.cap = baseline_windows(start, end)  # from the values as supplied, before any conversion
        self.line = self.sheets = self.cards = self.folder = None

    def _planned(self) -> None:
        if self.sheets is None:
            self.line = Timeline(self.ffmpeg, self.path)
            sheets = plan(self.line, self.start, self.end, self.expected_s, self.whole, self.cap)
            # Every picture from the first shown to the last, in one run: what lies between two sheets is verified too.
            shown = [i for samples in sheets for _, i in samples]
            if shown:
                self.line.verify(min(shown), max(shown), PREPARE_S)
            self.sheets = sheets

    def picture_s(self) -> float | None:
        """Where the verified picture ends; None when nothing was verified."""
        return float(self.line.video_end) if self.line else None

    def _window(self, at: float) -> int:
        return round((exact(at) - self.start) / WINDOW_S)

    def prepare(self) -> None:
        if self.cards is not None:
            return
        before, begun = _identity(self.path), time.monotonic()
        self._planned()
        self.close()
        self.folder = tempfile.TemporaryDirectory(prefix="sheets-")
        try:
            self.cards = self._draw(begun, before)
        except BaseException:
            self.close()
            raise

    def _draw(self, begun: float, before: tuple) -> list[tuple]:
        cards = []
        for n, samples in enumerate(self.sheets):
            if time.monotonic() - begun > PREPARE_S:
                raise QAError("frame coverage: resource limit: preparing the sheets took too long")
            if not samples:
                cards.append((None, 0))
                continue
            out = Path(self.folder.name) / f"frames-{n}.jpg"
            contact_sheet(self.ffmpeg, self.line.decode([i for _, i in samples]), len(samples), out)
            cards.append((out, len(samples)))
        if _identity(self.path) != before:
            raise QAError("frame coverage: the file changed during the check")
        return cards

    def card(self, at: float) -> tuple[Path | None, int]:
        """(the contact sheet, how many pictures) of the window starting at `at`; (None, 0) if it holds no picture."""
        self.prepare()
        return self.cards[self._window(at)]

    def sheet(self, at: float) -> tuple[bytes, int]:
        """(RGB pictures, how many) of the window starting at `at`, as drawn on its contact sheet."""
        self._planned()
        samples = self.sheets[self._window(at)]
        if not samples:
            return b"", 0
        return self.line.decode([i for _, i in samples]), len(samples)

    def close(self) -> None:
        if self.folder:
            self.folder.cleanup()
            self.folder = self.cards = None

"""Optional visual exclusion for a creator's shirtless locker-room shots."""
import hashlib
import math
from pathlib import Path
import subprocess
import tempfile

import common
import frame_coverage
from frame_coverage import COVERAGE, EXCLUSION, SAMPLER, UNKNOWN as UNDECIDED

PROMPT = """Inspect the chronological contact sheet {sheet} of a creator's footage.
Look for frames where the creator is shirtless AND in a locker room or changing room.
For those frames only, report another person directly visible or visible in a mirror, even partially.
Do not count the creator's own reflection. Ignore people who appear only while the creator is
clothed or outside a locker room. If the combination or identity of a reflection cannot be
resolved, use null for the uncertain field. If there are no shirtless shots, set shirtless to false. If there are no
locker-room shots, set locker_room to false. For a mix of shots, only count other people
or their reflections in frames with BOTH conditions. If the two conditions never coincide,
return false for both other-person fields.
Return only JSON with booleans or null:
{{"shirtless": false, "locker_room": false, "other_person": false, "other_reflection": false}}"""
VERSION = common.digest(PROMPT, 24)
STILLS = {".jpg", ".jpeg", ".png", ".heic"}
UNKNOWN = "Could not verify the locker-room shot"
EXCLUDE = "Another person is visible in shirtless locker-room footage"


def enabled(cfg):
    return (cfg.get("broll") or {}).get("locker_room_exclusion") is True


def verdict(reply):
    """False excludes a shot. Unknown also prevents use, without recording a positive sighting."""
    if not isinstance(reply, dict):
        return None
    shirtless, room = reply.get("shirtless"), reply.get("locker_room")
    if shirtless is False or room is False:
        return True
    if shirtless is not True or room is not True:
        return None
    other = reply.get("other_person"), reply.get("other_reflection")
    if any(flag is True for flag in other):
        return False
    return True if all(flag is False for flag in other) else None


def _still(path) -> bytes:
    """The one picture of a still photo."""
    from ingest import FFMPEG
    filters = "scale=288:512:force_original_aspect_ratio=decrease,pad=288:512:(ow-iw)/2:(oh-ih)/2"
    result = subprocess.run([str(FFMPEG), "-v", "error", "-nostdin", "-xerror", "-i", str(path),
                             "-an", "-vf", filters, "-frames:v", "1", "-pix_fmt", "rgb24",
                             "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=90)
    if result.returncode or len(result.stdout) != frame_coverage.FRAME_BYTES:
        error = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
        raise frame_coverage.QAError(error[-160:] or "incomplete frame coverage")
    return result.stdout


def _sample(path, start, length, still, coverage=None):
    """One sheet and one visual call: the window of `coverage` that starts at `start`."""
    from ingest import FFMPEG
    from publish import json_in, run_claude

    # The byte count of every picture is checked rather than trusting FFmpeg's tile filter, which
    # can silently fill missing frames with black. At most 48 RGB samples per call.
    if still:
        pictures, count = _still(path), 1
    else:
        coverage = coverage or frame_coverage.Coverage(FFMPEG, path, start, start + length)
        pictures, count = coverage.sheet(start)
        if not count:
            return True
    with tempfile.TemporaryDirectory(prefix="shot-") as folder:
        sheet = Path(folder) / "frames.jpg"
        tile = f"tile={min(count, 6)}x{(count + 5)//6}:nb_frames={count}"
        subprocess.run([str(FFMPEG), "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
                        "-video_size", "288x512", "-i", "pipe:0", "-vf", tile, "-frames:v", "1",
                        "-q:v", "2", str(sheet)], input=pictures, capture_output=True, timeout=90, check=True)
        if not sheet.is_file() or not sheet.stat().st_size:
            raise ValueError("Missing contact sheet")
        return verdict(json_in(run_claude(PROMPT.format(sheet=sheet), tools="Read")))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _identity(path: Path) -> tuple:
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def inspect(cfg, path, start=0.0, end=None, expected_s=None):
    """(True, False or None; why; qa_code) for the proposed stretch, or the complete finished file if no end is
    supplied. expected_s: the approved cut length of a finished file."""
    if not enabled(cfg):
        return True, "", None
    try:
        from ingest import FFMPEG, probe

        path = Path(path)
        before = _identity(path)
        still = path.suffix.lower() in STILLS
        whole = end is None and not still
        if still:
            start, end = 0, 1
        elif end is None:
            end = probe(path)["duration_s"]
        if not (0 <= start < end and math.isfinite(end) and end - start <= 3600):
            return None, UNKNOWN, COVERAGE
        # Exact bytes, file identity, interval, approved length, prompt and sampler all participate.
        sha = _sha256(path)
        identity = [str(path.resolve()), *before, sha, start, end, expected_s, whole, VERSION, SAMPLER]
        key = f"locker-{SAMPLER}:" + common.digest(identity, 48)
        store = cfg["data"] / "locker-room-checks.json"
        result = common.read_json(store, {}).get(key)
        if type(result) is not bool:
            coverage = None if still else frame_coverage.Coverage(FFMPEG, path, start, end, expected_s, whole)
            at = start
            while at < end:
                until = min(at + 12, end)
                result = _sample(path, at, until - at, still, coverage=coverage)
                if result is not True:
                    break
                at = until
            if result is None:
                return None, UNKNOWN, UNDECIDED
            if _identity(path) != before or _sha256(path) != sha:
                return None, UNKNOWN, COVERAGE
            seen = common.read_json(store, {})
            seen[key] = result
            common.write_json(store, seen)
        return (True, "", None) if result else (False, EXCLUDE, EXCLUSION)
    except Exception as exc:
        return None, f"{UNKNOWN} ({str(exc)[-160:]})", getattr(exc, "qa_code", UNDECIDED)


def check(cfg, path, start=0.0, end=None):
    """Inspect only the proposed stretch, or the complete finished file if no end is supplied."""
    return inspect(cfg, path, start, end)[:2]


class Reason(str):
    """A problem in words, with its qa_code."""
    qa_code = UNDECIDED


def finished(cfg, path, expected_s=None):
    """(problems, what a pass is bound to) for a finished export. The binding goes into its QA evidence; it is None
    when the rule is off or the file didn't pass."""
    if not enabled(cfg):
        return [], None
    path = Path(path)
    sha = _sha256(path) if path.is_file() else None
    ok, why, code = inspect(cfg, path, expected_s=expected_s)
    if ok is not True:
        reason = Reason(why)
        reason.qa_code = code
        return [reason], None
    return [], {"sampler": SAMPLER, "policy": VERSION, "sha256": sha, "expected_s": expected_s, "interval": "whole"}


def problem(cfg, path, expected_s=None):
    return finished(cfg, path, expected_s)[0]


def bound(check) -> bool:
    """A saved check made under this sampler and policy, for the bytes it names."""
    got = (check or {}).get("locker") or {}
    return (got.get("sampler"), got.get("policy")) == (SAMPLER, VERSION) and got.get("sha256") == check.get("sha256")

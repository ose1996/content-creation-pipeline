"""Optional visual exclusion for a creator's shirtless locker-room shots."""
import math
from pathlib import Path
import subprocess
import tempfile

import common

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


def _sample(path, start, length, still):
    from ingest import FFMPEG
    from publish import json_in, run_claude

    # Check the actual byte count rather than trusting FFmpeg's tile filter, which
    # can silently fill missing frames with black. At most 48 RGB samples per call.
    count = 1 if still else max(1, math.ceil(round(length * 4, 6)))
    inputs = [] if still else ["-ss", str(start), "-t", str(length)]
    rate = "" if still else "fps=4:start_time=0:round=up,"
    filters = rate + "scale=288:512:force_original_aspect_ratio=decrease,pad=288:512:(ow-iw)/2:(oh-ih)/2"
    result = subprocess.run([str(FFMPEG), "-v", "error", "-nostdin", "-xerror", *inputs, "-i", str(path),
                             "-an", "-vf", filters, "-frames:v", str(count), "-pix_fmt", "rgb24",
                             "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=90)
    if result.returncode or len(result.stdout) != 288 * 512 * 3 * count:
        error = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
        raise ValueError(error[-160:] or "incomplete frame coverage")
    with tempfile.TemporaryDirectory(prefix="shot-") as folder:
        sheet = Path(folder) / "frames.jpg"
        tile = f"tile={min(count, 6)}x{(count + 5)//6}:nb_frames={count}"
        subprocess.run([str(FFMPEG), "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
                        "-video_size", "288x512", "-i", "pipe:0", "-vf", tile, "-frames:v", "1",
                        "-q:v", "2", str(sheet)], input=result.stdout, capture_output=True, timeout=90, check=True)
        if not sheet.is_file() or not sheet.stat().st_size:
            raise ValueError("Missing contact sheet")
        return verdict(json_in(run_claude(PROMPT.format(sheet=sheet), tools="Read")))


def check(cfg, path, start=0.0, end=None):
    """Inspect only the proposed stretch, or the complete finished file if no end is supplied."""
    if not enabled(cfg):
        return True, ""
    try:
        from ingest import probe

        path = Path(path)
        before = path.stat()
        still = path.suffix.lower() in STILLS
        if still:
            start, end = 0, 1
        elif end is None:
            end = probe(path)["duration_s"]
        if not (0 <= start < end and math.isfinite(end) and end - start <= 3600):
            return None, UNKNOWN
        # File identity, precise interval and prompt all participate in cache identity.
        identity = [str(path.resolve()), before.st_dev, before.st_ino, before.st_size,
                    before.st_mtime_ns, before.st_ctime_ns, start, end, VERSION]
        key = "locker:" + common.digest(identity, 48)
        store = cfg["data"] / "locker-room-checks.json"
        result = common.read_json(store, {}).get(key)
        if type(result) is not bool:
            at = start
            while at < end:
                until = min(at + 12, end)
                result = _sample(path, at, until - at, still)
                if result is not True:
                    break
                at = until
            if result is None:
                return None, UNKNOWN
            if path.stat().st_ctime_ns != before.st_ctime_ns:
                return None, UNKNOWN
            seen = common.read_json(store, {})
            seen[key] = result
            common.write_json(store, seen)
        return result, "" if result else EXCLUDE
    except Exception as exc:
        return None, f"{UNKNOWN} ({str(exc)[-160:]})"


def problem(cfg, path):
    ok, reason = check(cfg, path)
    return [] if ok is True else [reason]

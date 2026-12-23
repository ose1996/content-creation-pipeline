"""Optional visual exclusion for a creator's shirtless locker-room shots."""
import hashlib
import json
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
EARLIER = "verdicts from the earlier sampler are on record: no new visual check until an authorized migration"
BAD_CACHE = "the saved verdicts can't be read, so nothing new is checked"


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

    def ask(sheet):
        return verdict(json_in(run_claude(PROMPT.format(sheet=sheet), tools="Read")))
    if still:
        with tempfile.TemporaryDirectory(prefix="shot-") as folder:
            sheet = Path(folder) / "frames.jpg"
            frame_coverage.contact_sheet(FFMPEG, _still(path), 1, sheet)
            return ask(sheet)
    own = None
    if coverage is None:
        coverage = own = frame_coverage.Coverage(FFMPEG, path, start, start + length)
    try:  # at most 48 RGB samples per call; every window is prepared before the first is shown
        sheet, count = coverage.card(start)
        return ask(sheet) if count else True
    finally:
        if own:
            own.close()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _identity(path: Path) -> tuple:
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _saved(store: Path) -> dict:
    """The saved verdicts. No file yet is an empty record; a file that can't be read is never taken for one."""
    try:
        got = json.loads(store.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        got = None
    if not isinstance(got, dict):
        raise frame_coverage.QAError(BAD_CACHE)
    return got


def _may_ask(store: Path) -> None:
    """Asked right before visual work. Any verdict not of this sampler stops all of it: a new call for a held range,
    or for whatever a caller tries in its place, would be a call the earlier verdicts already paid for."""
    if any(not k.startswith(f"locker-{SAMPLER}:") for k in _saved(store)):
        raise frame_coverage.QAError(EARLIER)


def inspect(cfg, path, start=0.0, end=None, expected_s=None, known=None):
    """(True, False or None; why; qa_code) for the proposed stretch, or the complete finished file if no end is
    supplied. expected_s: the approved cut length of a finished file. known: a dict that receives the checked "end" and
    the failure's "qa_facts"."""
    if not enabled(cfg):
        return True, "", None
    coverage = None
    known = {} if known is None else known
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
        known["end"] = float(end)
        # Exact bytes, file identity, interval, approved length, prompt and sampler all participate.
        sha = _sha256(path)
        identity = [str(path.resolve()), *before, sha, start, end, expected_s, whole, VERSION, SAMPLER]
        key = f"locker-{SAMPLER}:" + common.digest(identity, 48)
        store = cfg["data"] / "locker-room-checks.json"
        known["sha256"] = sha
        cache = _saved(store)
        result = picture = None
        if key in cache:
            saved = cache[key]
            if not isinstance(saved, dict) or type(saved.get("ok")) is not bool:
                raise frame_coverage.QAError(BAD_CACHE)
            result, picture = saved["ok"], saved.get("picture_s")
        if result is None:
            _may_ask(store)
            # never more calls than the sheets planned from the exact times, nor than the earlier sampler's own loop made
            first, last = frame_coverage.exact(start), frame_coverage.exact(end)
            windows = min(frame_coverage.baseline_windows(start, end),
                          math.ceil((last - first) / frame_coverage.WINDOW_S))
            coverage = None if still else frame_coverage.Coverage(FFMPEG, path, start, end, expected_s, whole)
            for n in range(windows):
                at = first + n * frame_coverage.WINDOW_S
                until = min(at + frame_coverage.WINDOW_S, last)
                _may_ask(store)
                result = _sample(path, float(at), float(until - at), still, coverage=coverage)
                if result is not True:
                    break
            if result is None:
                return None, UNKNOWN, UNDECIDED
            if _identity(path) != before or _sha256(path) != sha:
                return None, UNKNOWN, COVERAGE
            # where the verified timing says the picture of a whole file ends
            picture = coverage.picture_s() if result and whole else None
            seen = _saved(store)
            seen[key] = {"ok": result, "picture_s": picture}
            common.write_json(store, seen)
        known["picture_s"] = picture
        return (True, "", None) if result else (False, EXCLUDE, EXCLUSION)
    except Exception as exc:
        known["qa_facts"] = getattr(exc, "qa_facts", {})
        return None, f"{UNKNOWN} ({str(exc)[-160:]})", getattr(exc, "qa_code", UNDECIDED)
    finally:
        if coverage:
            coverage.close()


def check(cfg, path, start=0.0, end=None):
    """Inspect only the proposed stretch, or the complete finished file if no end is supplied."""
    return inspect(cfg, path, start, end)[:2]


class Reason(str):
    """A problem in words, with its qa_code and qa_facts."""
    qa_code = UNDECIDED
    qa_facts: dict = {}


def _length(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def finished(cfg, path, expected_s=None):
    """(problems, what a pass is bound to) for a finished export. The binding goes into its QA evidence; it is None
    when the rule is off or the file didn't pass. Without an approved cut length nothing is inspected."""
    if not enabled(cfg):
        return [], None

    def held(why, code, facts=None):
        reason = Reason(why)
        reason.qa_code, reason.qa_facts = code, facts or {}
        return [reason], None
    if not _length(expected_s):  # before any visual call or cached verdict
        return held(f"{UNKNOWN} (there is no approved cut length to check the export against)", COVERAGE)
    path = Path(path)
    sha = _sha256(path) if path.is_file() else None
    known: dict = {}
    ok, why, code = inspect(cfg, path, expected_s=expected_s, known=known)
    if ok is not True:
        return held(why, code, known.get("qa_facts"))
    if known.get("sha256") != sha:  # the verdict is for other bytes than the ones this pass would name
        return held(f"{UNKNOWN} (the file changed during the check)", COVERAGE)
    binding = {"sampler": SAMPLER, "policy": VERSION, "sha256": sha, "expected_s": float(expected_s),
               "interval": [0.0, known.get("end")], "picture_s": known.get("picture_s")}
    if not bound({"sha256": sha, "locker": binding}, float(expected_s)):
        return held(f"{UNKNOWN} (the checked stretch isn't the whole export of the approved length)", COVERAGE,
                    frame_coverage.facts(expected_s=expected_s, decoded_s=binding["picture_s"]))
    return [], binding


def problem(cfg, path, expected_s=None):
    return finished(cfg, path, expected_s)[0]


def bound(check, approved_s=None) -> bool:
    """A saved pass of a whole export, made under this sampler and policy for the bytes it names, tied to an approved
    length (approved_s: production's own record of it, which it must equal). The checked interval must reach the
    export's own verified picture end (picture_s): a length near the approved one isn't enough."""
    got = (check or {}).get("locker")
    if not isinstance(got, dict):
        return False
    sha, want, span = check.get("sha256"), got.get("expected_s"), got.get("interval")
    picture = got.get("picture_s")
    return ((got.get("sampler"), got.get("policy")) == (SAMPLER, VERSION) and bool(sha) and got.get("sha256") == sha
            and _length(want) and isinstance(span, list) and len(span) == 2 and span[0] == 0 and _length(span[1])
            # the picture is within LENGTH_S of the cut; the check ran to it, or up to TAIL_S past it for sound
            and _length(picture) and abs(picture - want) <= float(frame_coverage.LENGTH_S)
            and -float(frame_coverage.ROUNDING_S) <= span[1] - picture <= float(frame_coverage.TAIL_S)
            and (approved_s is None or (_length(approved_s) and abs(want - approved_s) < 0.001)))

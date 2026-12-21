"""OF-011 playable source review. Opt-in, default off, local and private.

Builds one bounded excerpt per moment so a reviewer can check it against the original without the
full recording. Reuses OF-008 moment rows and source mappings, OF-009 spoken discovery and privacy
evidence, and OF-010 advisory signals. Rankings are editorial context only. Nothing here approves
an edit, writes copy, schedules, publishes, or touches the watcher, Drive, Notion or the renderer.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import stat

import frame_signals
import moment_index
import source_review_media as media
import viewer_questions as questions
import visual_evidence as visual

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = Path(__file__).with_name("source_review.html")
SCHEMA = 1
CONTEXT_S = 3.0
DECISIONS = "decisions.json"
ROLES = ("creator", "viewer", "other", "unknown")
ATTEMPTS = ("completed", "disputed", "failed")
SET_MARKERS = ("setup", "first_rep", "last_attempt", "rack", "release", "settle")
TALK_MARKERS = ("question", "answer")
_VERSION = re.compile(r"[A-Za-z0-9_.:+-]{1,128}")
_REVIEWER = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SENTENCE = re.compile(r'''[.!?]["'”’)]*$''')
_BLANK = re.compile(r"^\[?(?:inaudible|blank[_ ]audio|unclear|crosstalk|no[_ ]speech)\]?$", re.I)
ANSWER_GAP_S = 1.5       # a pause longer than this ends an answer
SENTENCE_PAUSE_S = 0.9   # a finished sentence followed by this pause completes an answer
MAX_EXTENSION_S = 60.0


# ---------------------------------------------------------------- small helpers

def _num(x):
    return type(x) in (int, float) and math.isfinite(x)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def _file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _overlap(a, b):
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _clock(t):
    m = int(t // 60)
    return f"{m}:{t - 60 * m:05.2f}"


def _interval(value, duration):
    if (isinstance(value, (list, tuple)) and len(value) == 2 and all(map(_num, value))
            and 0 <= value[0] < value[1] <= duration):
        return [float(value[0]), float(value[1])]
    return None


def _merge(intervals):
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1] + 1e-6:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _uncovered(window, covered):
    gaps, cursor = [], window[0]
    for a, b in _merge(covered):
        if b <= cursor or a >= window[1]:
            continue
        if a > cursor + 0.05:
            gaps.append([round(cursor, 3), round(a, 3)])
        cursor = max(cursor, b)
    if window[1] > cursor + 0.05:
        gaps.append([round(cursor, 3), round(window[1], 3)])
    return gaps


def analysis_tools():
    """Decisions bind to the rules that produced the reviewed range, not to page styling."""
    files = [Path(__file__), Path(moment_index.__file__), Path(moment_index.highlights.__file__),
             Path(questions.__file__), Path(visual.__file__)]
    return digest([SCHEMA, [_file_hash(p) for p in files]])


def media_tools():
    return digest([media.SCHEMA, [_file_hash(p) for p in media.tool_files()]])


# ---------------------------------------------------------------- inputs

def settings(bundle):
    """Engine defaults are generic. A creator's rules live in its profile's source_review block."""
    own = (bundle.get("profile") or {}).get("source_review") or {}
    minimum = own.get("min_standalone_reps")
    if minimum is not None and (type(minimum) is not int or minimum < 1):
        raise ValueError("min_standalone_reps must be a positive integer")
    below = own.get("uncertain_below", 0.5)
    if not _num(below) or not 0 <= below <= 1:
        raise ValueError("uncertain_below must be between 0 and 1")
    if not _flag((bundle.get("manifest") or {}).get("has_audio")):
        raise ValueError("manifest.has_audio must be true, false or absent")
    limit = bundle.get("batch_limit")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("batch_limit must be a non-negative integer")
    return dict(min_standalone_reps=minimum, uncertain_below=below, batch_limit=limit)


def check_bundle(bundle):
    if bundle.get("source_review") is not True:
        raise PermissionError("Source review is off. Set source_review to true in a private local snapshot")
    if bundle.get("access") != "private":
        raise PermissionError("Source review requires access: private")
    if type(bundle.get("max_bytes")) is not int or bundle["max_bytes"] <= 0:
        raise ValueError("Set a positive private storage cap in max_bytes")
    for field in ("policy", "analyzer"):
        if not isinstance(bundle.get(field), str) or not _VERSION.fullmatch(bundle[field]):
            raise ValueError("Invalid policy or analyzer version")
    live, manifest = bundle["live"], bundle["manifest"]
    if manifest.get("source_id") != live.get("sid") or manifest.get("duration_s") != live.get("duration_s"):
        raise ValueError("Snapshot identity or duration conflict")
    settings(bundle)


def check_source(bundle, source):
    check_bundle(bundle)
    if not source.is_file() or source.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        raise ValueError("Expected a local recording")
    if not os.access(source, os.R_OK):
        raise PermissionError("Recording is not readable")
    before = source.stat()
    sha = _file_hash(source)
    if sha != str(bundle.get("source_hash", "")).removeprefix("sha256:") or source.stat().st_ctime_ns != before.st_ctime_ns:
        raise ValueError("Recording changed or does not match the snapshot")
    return sha


def words_of(manifest, below):
    """Timed words exactly as transcribed. Nothing is added, corrected or guessed."""
    if manifest.get("has_audio") is False:
        return []
    out = []
    for raw in (manifest.get("transcript") or {}).get("words") or []:
        a, b = raw.get("start"), raw.get("end")
        if not (_num(a) and _num(b) and 0 <= a <= b <= manifest["duration_s"]):
            raise ValueError("Invalid transcript timing")
        text = str(raw.get("w") or raw.get("word") or "").strip()
        confidence = raw.get("confidence")
        if not _flag(raw.get("uncertain")) or not _flag(raw.get("inaudible")):
            raise ValueError("Word uncertain and inaudible flags must be true, false or absent")
        inaudible = raw.get("inaudible") is True or bool(_BLANK.match(text))
        uncertain = (inaudible or raw.get("uncertain") is True
                     or (_num(confidence) and confidence < below))
        out.append(dict(start=a, end=b, w=text, uncertain=uncertain, inaudible=inaudible))
    return sorted(out, key=lambda w: w["start"])


# ---------------------------------------------------------------- private storage
#
# Every storage operation goes through a directory descriptor opened one component at a time without
# following links. Entries are acted on only when they are plain files this user owns with exactly one
# name, so neither a symbolic link nor a hard link can redirect a read, write, chmod or unlink.

PRIVATE = ("workspace", None, "data", "source-review")   # None is the pipeline name
_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _safe(meta):
    return stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_nlink == 1


def _open_dir(pipeline, create):
    """Descriptor for ROOT/workspace/<pipeline>/data/source-review, or None if absent and not creating.

    Each component below ROOT must be a real directory owned by this user and not writable by others.
    """
    if not isinstance(pipeline, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", pipeline):
        raise ValueError("Invalid pipeline name")
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in (pipeline if p is None else p for p in PRIVATE):
            try:
                child = os.open(part, _NOFOLLOW_DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    return None
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, _NOFOLLOW_DIR, dir_fd=fd)
            except OSError:
                raise PermissionError(f"Link or non-directory in the private storage path at {part}") from None
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError(f"Private storage path at {part} is not owned by this user "
                                      "or is writable by others")
        result, fd = fd, -1
        return result
    finally:
        if fd >= 0:
            os.close(fd)


class Store:
    """Owner-only, capped, outside Git. Every write goes through a .pending name and a readback."""

    def __init__(self, path, fd, cap):
        self.path, self.fd, self.cap = path, fd, cap

    def entries(self):
        return [(name, os.stat(name, dir_fd=self.fd, follow_symlinks=False)) for name in sorted(os.listdir(self.fd))]

    def meta(self, name):
        try:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def usage(self):
        return sum(meta.st_size for _, meta in self.entries())

    def check(self):
        """The path other modules use must still name exactly the directory this descriptor holds."""
        here, mine = os.stat(self.path, follow_symlinks=False), os.fstat(self.fd)
        if not stat.S_ISDIR(here.st_mode) or (here.st_dev, here.st_ino) != (mine.st_dev, mine.st_ino):
            raise PermissionError("Private storage path changed during review")

    def read(self, name):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise PermissionError(f"Linked or unreadable private entry: {name}") from None
        with os.fdopen(fd, "rb") as f:
            if not _safe(os.fstat(f.fileno())):
                raise PermissionError(f"Linked or foreign private entry: {name}")
            return f.read()

    def write(self, name, data):
        if self.read(name) == data:
            return
        if self.usage() + len(data) > self.cap:
            raise ValueError(f"Private review storage cap reached before writing {name}")
        pending = name + ".pending"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(pending, flags, 0o600, dir_fd=self.fd), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(pending, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        if self.read(name) != data:
            raise ValueError(f"Readback failed for {name}")

    def unlink(self, name, meta):
        now = self.meta(name)
        if now is None or not _safe(now) or (now.st_dev, now.st_ino) != (meta.st_dev, meta.st_ino):
            raise PermissionError(f"Linked, foreign or replaced private entry not removed: {name}")
        os.unlink(name, dir_fd=self.fd)

    def chmod(self, name, mode):
        """Through a descriptor on the plain file itself, never through a link.

        A readable file (0600, 0400) is opened read-only; a held 0200 file can only be opened write-only.
        """
        meta = self.meta(name)
        access = os.O_RDONLY if meta and meta.st_mode & stat.S_IRUSR else os.O_WRONLY
        try:
            fd = os.open(name, access | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.fd)
        except OSError:
            raise PermissionError(f"Linked or inaccessible private entry not changed: {name}") from None
        try:
            if not _safe(os.fstat(fd)):
                raise PermissionError(f"Linked or foreign private entry not changed: {name}")
            os.fchmod(fd, mode)
        finally:
            os.close(fd)


def _interrupted(name):
    return ".pending" in name


@contextmanager
def private_store(pipeline, cap, *, reconciling=False):
    fd = _open_dir(pipeline, create=True)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise PermissionError("Private review storage must be owner-only (0700)")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Store(ROOT / "workspace" / pipeline / "data" / "source-review", fd, cap)
        store.check()
        for name, meta in store.entries():
            if not _safe(meta):
                raise PermissionError("Unsafe entry in private review storage: " + name)
            if _interrupted(name):
                if not reconciling:
                    raise ValueError("Interrupted private write. Run --reconcile before continuing")
            elif meta.st_mode & 0o077:
                raise PermissionError("Private review file readable by others: " + name)
        if not reconciling and store.usage() > cap:
            raise ValueError("Private review storage already exceeds its cap")
        yield store
    finally:
        os.close(fd)


def load_decisions(store):
    data = store.read(DECISIONS)
    if data is None:
        return []
    doc = json.loads(data)
    if (not isinstance(doc, dict) or doc.keys() != {"schema", "records", "checksum"} or doc["schema"] != SCHEMA
            or not isinstance(doc["records"], list) or doc["checksum"] != digest([SCHEMA, doc["records"]])):
        raise ValueError("Unsupported or damaged review decisions. Reconcile before continuing")
    return doc["records"]


def save_decision(store, records, record):
    after = records + [record]
    store.write(DECISIONS, encoded(dict(schema=SCHEMA, records=after, checksum=digest([SCHEMA, after]))))
    if load_decisions(store) != after:
        raise ValueError("Review decision readback failed")
    return after


def reconcile(store, keep=None):
    """Remove only this tool's uncommitted or unconfirmed files. Committed decisions are never removed."""
    removed = []
    entries = store.entries()
    names = {name for name, _ in entries}
    for name, meta in entries:
        stale_excerpt = (keep is not None and name.startswith("excerpt-")
                         and name.split(".")[0].removeprefix("excerpt-") not in keep)
        orphan = (name.startswith("excerpt-") and name.endswith(".mp4") and not _interrupted(name)
                  and name[:-4] + ".json" not in names)
        broken = (name.startswith("excerpt-") and name.endswith(".json") and name[:-5] + ".mp4" not in names)
        if _interrupted(name) or orphan or broken or stale_excerpt:
            store.unlink(name, meta)
            removed.append(name)
    return removed


# ---------------------------------------------------------------- privacy evidence

def _held(what):
    return ValueError(f"Malformed or unlocatable {what}. All playback held until it is fixed")


def _flag(value):
    """Only a JSON true or false (or absent). 1 and 0 compare equal to booleans and are refused."""
    return value is None or type(value) is bool


def _listed(bundle, field):
    value = bundle.get(field)
    if value is None:
        return []
    if not isinstance(value, list):
        raise _held(field)
    return value


# Phrases and machine codes (private_chat, sensitive_audio, possible_text) that make an advisory item a hold.
_CONCERN = re.compile(r"\b(?:private chats?|privacy|sensitive audio|possible text|on ?screen text|"
                      r"text (?:is )?(?:visible |readable )?on ?screen|readable text)\b")


def _concerns(text):
    text = re.sub(r"[_\-‐‑–—/]", " ", text.casefold().replace("’", "'"))
    return _CONCERN.findall(" ".join(text.split()))


def _advisory_concerns(item):
    """Every privacy concern an advisory item records, whatever its OF-010 status. Malformed fails closed.

    Reads the item, its nested seen, acted, evidence, visual and automatic records: their private_chat and
    sensitive_audio flags, and every reason, why and issues text. A concern blocks; no field ever clears.
    """
    reports = [item]
    for field in ("seen", "acted", "evidence", "visual", "automatic"):
        report = item.get(field)
        if report is None:
            continue
        if not isinstance(report, dict):
            raise _held("advisory privacy signal")
        reports.append(report)
    found = ["private chat"] if visual.privacy_hold(item) else []
    for report in reports:
        for flag in ("private_chat", "sensitive_audio"):
            value = report.get(flag)
            if not _flag(value):
                raise _held("advisory privacy signal")
            if value is True:
                found.append(flag.replace("_", " "))
        for field in ("reason", "why", "issues"):
            value = report.get(field)
            if value is None:
                continue
            texts = [value] if isinstance(value, str) and field != "issues" else value   # issues: always a list
            if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
                raise _held("advisory privacy signal")
            for text in texts:
                found += _concerns(text)
    return sorted(set(found))


def privacy_evidence(bundle, sha, observations):
    """Windows that block playback, and the coverage each kind of evidence gives. Malformed input fails closed.

    Every available record is evaluated automatically. Concerns block: private chat, possible on-screen
    text, sensitive audio and prior holds, including held advisory items whose reasons name privacy.
    Coverage never blocks and never clears: `checked` (a person's visual check for private chat),
    `audio_cleared` (an explicit sensitive_audio false) and `machine` (OF-010 signals, which only flag
    possible text and cannot certify audio). Missing coverage is shown as unverified or unknown.
    """
    live, duration = bundle["live"], bundle["live"]["duration_s"]
    holds, sensitive, chat_checked, audio_cleared, possible, machine = [], [], [], [], [], []
    candidates = []
    for group in ("candidates", "banked"):
        for c in _listed(live, group):
            if not isinstance(c, dict):
                raise _held(f"live.{group} entry")
            candidates.append(c)
            for old in _listed(c, "history"):
                if not isinstance(old, dict):
                    raise _held(f"history of {c.get('id')}")
                candidates.append(old)
    for c in candidates:
        acted = c.get("acted")
        if acted is not None and not isinstance(acted, dict):
            raise _held(f"acted record on {c.get('id')}")
        for report in (c, c.get("seen"), acted, c.get("evidence")):
            if isinstance(report, dict) and not _flag(report.get("private_chat")):
                raise _held(f"private_chat flag on {c.get('id')}")
        reasons = (acted or {}).get("why")
        reasons = [reasons] if isinstance(reasons, str) else reasons
        if reasons is not None and (not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons)):
            raise _held(f"hold reasons on {c.get('id')}")
        if visual.privacy_hold(c) or any(visual.privacy_hold({"reason": r}) for r in reasons or []):
            window = _interval([c.get("start"), c.get("end")], duration)
            if window is None:
                raise _held(f"prior privacy hold on {c.get('id')}")
            holds.append(dict(range=window, by=f"prior privacy hold on {c.get('id')}"))
    for record in observations:
        if (visual.human(*record["range"], record["media"], record["policy"], record["analyzer"],
                         on_camera=record["on_camera"], focus=record["focus"],
                         private_chat=record["private_chat"]) != record):
            raise _held("visual observation")
        if record["media"] != sha:
            continue
        if record["private_chat"]:
            holds.append(dict(range=list(record["range"]), by="OF-009 observation: private chat"))
        elif record["policy"] == bundle["policy"] and record["analyzer"] == bundle["analyzer"]:
            chat_checked.append(list(record["range"]))   # visual only: never clears sensitive audio
    for record in _listed(bundle, "privacy_checks"):
        if not isinstance(record, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("media"))):
            raise _held("privacy check")
        window = _interval(record.get("range"), duration)
        chat, audio = record.get("private_chat"), record.get("sensitive_audio")
        if window is None or not _flag(chat) or not _flag(audio) or (chat is None and audio is None):
            raise _held("privacy check")
        if record["media"] != sha:
            continue
        if chat is True:
            holds.append(dict(range=window, by="privacy check: private chat"))
        elif chat is False:
            chat_checked.append(window)
        if audio is True:
            sensitive.append(dict(range=window, by="privacy check: sensitive audio"))
        elif audio is False:
            audio_cleared.append(window)
    for window in _listed(bundle, "sensitive_audio"):
        located = _interval(window, duration)
        if located is None:
            raise _held("sensitive audio window")
        sensitive.append(dict(range=located, by="sensitive audio"))
    for item in _listed(bundle, "advisory"):
        automatic = item.get("automatic") if isinstance(item, dict) else None
        window = _interval([item.get("start"), item.get("end")], duration) if isinstance(item, dict) else None
        if window is None or not isinstance(automatic, dict):
            raise _held("advisory privacy signal")
        # A prior hold travels with the item whatever OF-010 did with it: read every reason it carries.
        concerns = _advisory_concerns(item)
        if concerns:
            holds.append(dict(range=window, by=f"prior privacy hold on advisory item {item.get('id') or window}: "
                                               f"{', '.join(concerns)}"))
        status = automatic.get("status")
        if "signals" not in automatic:
            if status in ("held", "trusted", "unavailable", "deferred"):
                continue   # OF-010 made no machine assessment here: coverage stays unknown
            raise _held("advisory privacy signal")
        signals = automatic["signals"]
        # Exactly the OF-010 vocabulary: a misspelled or unknown value is never read as "no concern".
        if (status not in (None, "review") or not isinstance(signals, dict) or "privacy" not in signals
                or any(name not in frame_signals.CODES or not isinstance(value, str)
                       or value not in frame_signals.CODES[name] for name, value in signals.items())):
            raise _held("advisory privacy signal")
        if signals["privacy"] == "possible_text":
            possible.append(dict(range=window, by="OF-010 advisory: possible on-screen text"))
        machine.append(window)
    return dict(holds=holds, sensitive=sensitive, checked=chat_checked, audio_cleared=audio_cleared,
                possible=possible, machine=machine)


def observations_for(pipeline, cap):
    """Read OF-009 human observations if that store exists. An interrupted store fails closed."""
    folder = ROOT / "workspace" / pipeline / "data" / "offline-review"
    if not folder.exists():
        return []
    return visual.load(folder, cap)


# ---------------------------------------------------------------- one moment

def _attempts(cand, checked):
    raw = cand.get("attempts")
    if raw is None:
        raw = [dict(at=t, status="completed", by="live.sets") for t in (checked or {}).get("rep_ends") or []]
    out = []
    for item in raw:
        if not _num(item.get("at")) or item.get("status") not in ATTEMPTS:
            raise ValueError(f"Invalid attempt on {cand.get('id')}")
        out.append(dict(at=item["at"], status=item["status"], by=item.get("by") or "candidate"))
    return sorted(out, key=lambda a: a["at"])


def _answer_end(words, end, cue_starts):
    """Follow the transcript past a short detection until the answer is complete."""
    last = max((i for i, w in enumerate(words) if w["start"] < end), default=None)
    if last is None:
        return end, False

    def finished(i):
        nxt = words[i + 1] if i + 1 < len(words) else None
        return _SENTENCE.search(words[i]["w"]) and (
            nxt is None or nxt["start"] - words[i]["end"] >= SENTENCE_PAUSE_S or i + 1 in cue_starts)

    if finished(last):
        return max(end, words[last]["end"]), False
    i = last
    while i + 1 < len(words) and i + 1 not in cue_starts:
        if words[i + 1]["start"] - words[i]["end"] > ANSWER_GAP_S:
            break
        if words[i + 1]["end"] - end > MAX_EXTENSION_S:
            return words[i]["end"], True
        i += 1
        if finished(i):
            break
    return max(end, words[i]["end"]), False


def _corrections(records, mid, binding):
    current, stale = {}, []
    for record in records:
        if record["moment"] != mid or record["type"] != "correct":
            continue
        if record["binding"] == binding:
            current[record["field"]] = record
        else:
            stale.append(record["version"])
    return current, stale


def _history(rng, sha, pubs, others, row):
    """Exact interval matches against local publication evidence. Absence proves nothing."""
    complete = pubs.get("complete") is True
    matches = []
    for record in pubs.get("records") or []:
        verified = (record.get("status") == "published"
                    and all(isinstance(record.get(k), str) and record[k] for k in ("platform", "date", "url")))
        for seg in record.get("segments") or []:
            span = seg.get("range")
            if seg.get("source_hash") != sha or not (isinstance(span, list) and len(span) == 2 and all(map(_num, span))):
                continue
            both = [max(rng[0], span[0]), min(rng[1], span[1])]
            if both[1] - both[0] <= 0:
                continue
            kind = ("unpublished edit" if record.get("status") == "unpublished" else
                    "unverified record" if not verified else
                    "published" if both == rng else "partial reuse")
            match = dict(kind=kind, record=record.get("id"), interval=[round(x, 3) for x in both])
            if verified:
                match.update(platform=record["platform"], date=record["date"], url=record["url"])
                if _num(seg.get("at")):
                    match["post_interval"] = [round(seg["at"] + both[0] - span[0], 3),
                                              round(seg["at"] + both[1] - span[0], 3)]
            matches.append(match)
    for other in others:
        both = _overlap(rng, other["range"])
        if both > 0:
            matches.append(dict(kind="candidate overlap", record=other["id"],
                                interval=[round(max(rng[0], other["range"][0]), 3),
                                          round(min(rng[1], other["range"][1]), 3)]))
    for status, group in (row.get("uses") or {}).items():
        for use in group:
            matches.append(dict(kind=f"recorded use ({status})", record=use.get("id") or use.get("url")))
    if matches:
        freshness = "previously used or overlapping"
    elif complete:
        freshness = "no matching records in a complete local history"
    else:
        freshness = "unknown: publication history is incomplete, so missing records cannot establish freshness"
    return dict(complete=complete, matches=matches, freshness=freshness)


def _moment(row, cand, checked, ctx, position):
    duration, words, conf = ctx["duration"], ctx["words"], ctx["settings"]
    mid = row["id"]
    kind = row["purpose"] if row["purpose"] in ("set", "exchange", "answer") else "other"
    flags, reasons = [], []
    rules = {k: conf[k] for k in ("min_standalone_reps", "uncertain_below")}
    binding = digest([SCHEMA, ctx["sha"], mid, cand, checked, ctx["words_digest"], ctx["policy"],
                      ctx["analyzer"], rules, ctx["tools"]])
    corrected, stale_corrections = _corrections(ctx["records"], mid, binding)
    if stale_corrections:
        flags.append(f"Corrections {stale_corrections} were made on older inputs and are not applied")

    # Proposed ranges with provenance. Conflicts stay visible until a reviewer confirms one range.
    proposals = {}
    for rng, by in ([[row["start"], row["end"]], "live.candidates"],
                    *[([r.get("start"), r.get("end")], r.get("by") or r.get("source") or "reference")
                      for r in cand.get("references") or []],
                    *[(s.get("range"), name) for name, s in (("seen", cand.get("seen")), ("evidence", cand.get("evidence")))
                      if isinstance(s, dict) and s.get("range")]):
        located = _interval(rng, duration)
        if located is None:
            flags.append(f"Ignored out-of-bounds range from {by}")
            continue
        proposals.setdefault(tuple(located), []).append(str(by))
    proposals = [dict(range=list(k), by=v) for k, v in proposals.items()]
    if not proposals:
        flags.append("No usable source range")
        proposals = [dict(range=[0.0, min(duration, 0.1)], by=["placeholder"])]
    conflict = len(proposals) > 1

    markers, counts, required = {}, None, None
    if kind == "set":
        attempts = _attempts(cand, checked)
        for field, record in corrected.items():
            if field.startswith("attempt:"):
                index = int(field.split(":")[1])
                if index < len(attempts):
                    attempts[index] = dict(attempts[index], status=record["value"], by=f"corrected v{record['version']}")
        given = dict(cand.get("markers") or {})
        given.setdefault("setup", (checked or {}).get("setup_at"))
        given.setdefault("rack", cand.get("rack_at"))
        given.setdefault("release", cand.get("release_at", (checked or {}).get("end_at")))
        given.setdefault("settle", cand.get("settle_at"))
        if attempts:
            given.setdefault("first_rep", attempts[0]["at"])
            given.setdefault("last_attempt", attempts[-1]["at"])
        for name in SET_MARKERS:
            if _num(given.get(name)):
                markers[name] = dict(at=float(given[name]), by="detected")
        completed = [a for a in attempts if a["status"] == "completed"]
        disputed = [a for a in attempts if a["status"] == "disputed"]
        reported = []
        if checked and type(checked.get("reps")) is int:
            reported.append(dict(value=checked["reps"], by="live.sets"))
        reported += [dict(value=c.get("value"), by=c.get("by") or "candidate") for c in cand.get("counts") or []
                     if type(c.get("value")) is int]
        values = {r["value"] for r in reported}
        if not attempts:
            status = "unknown: no attempt markers, no count is derived"
        elif disputed:
            status = "unresolved: disputed attempts are not counted as completed"
        elif values - {len(completed)}:
            status = "unresolved: reported counts disagree with the completed attempt markers"
        else:
            status = "consistent"
        counts = dict(completed=len(completed) if attempts else None, disputed=disputed,
                      failed=[a for a in attempts if a["status"] == "failed"], attempts=attempts,
                      reported=reported, status=status)
        if status != "consistent":
            flags.append("Rep count " + status)
        standalone = cand.get("role", "standalone") == "standalone"
        if conf["min_standalone_reps"] and standalone and attempts and len(completed) < conf["min_standalone_reps"]:
            flags.append(f"Standalone set below this profile's minimum: {len(completed)} completed "
                         f"of {conf['min_standalone_reps']}" + (" (disputed attempts pending)" if disputed else ""))
    elif kind in ("exchange", "answer"):
        hit = max((h for h in ctx["hits"] if _overlap([h["start"], h["end"]], [row["start"], row["end"]]) > 0),
                  key=lambda h: _overlap([h["start"], h["end"]], [row["start"], row["end"]]), default=None)
        given = dict(cand.get("markers") or {})
        if hit:
            given.setdefault("question", hit["start"])
            given.setdefault("answer", words[hit["indices"][1] + 1]["start"])
        for name in TALK_MARKERS:
            if _num(given.get(name)):
                markers[name] = dict(at=float(given[name]), by="OF-009 discovery" if hit else "candidate")

    for field, record in corrected.items():
        if field.startswith("marker:"):
            markers[field.split(":")[1]] = dict(at=float(record["value"]), by=f"corrected v{record['version']}")

    hull = [min(p["range"][0] for p in proposals), max(p["range"][1] for p in proposals)]
    if markers:
        required = [min(m["at"] for m in markers.values()), max(m["at"] for m in markers.values())]
    if kind in ("exchange", "answer") and words:
        start = min([hull[0]] + ([required[0]] if required else []))
        end, capped = _answer_end(words, hull[1], ctx["cue_starts"])
        if capped:
            flags.append("Answer continues beyond the bounded search. Range not shortened; review the source")
        if end > hull[1] + 0.05:
            flags.append(f"Extended {end - hull[1]:.2f} s to the end of the complete answer (transcript continuation)")
        required = [start, end if not required else max(end, required[1])]
    if kind == "set" and required and required[1] > hull[1] + 0.05:
        flags.append(f"Extended {required[1] - hull[1]:.2f} s through release and settle")
    provisional = [min(hull[0], required[0]) if required else hull[0],
                   max(hull[1], required[1]) if required else hull[1]]
    if kind == "set" and required and required[1] >= duration - 0.05:
        flags.append("Set may continue past the end of the recording (truncated by source)")

    confirm_binding = digest([binding, {k: v["at"] for k, v in markers.items()},
                              counts and [a["status"] for a in counts["attempts"]]])
    confirmed = [r for r in ctx["records"] if r["moment"] == mid and r["type"] == "confirm"]
    current = confirmed[-1] if confirmed else None
    if current and current["binding"] == confirm_binding:
        span = dict(status="confirmed", value=current["range"], version=current["version"],
                    by=current["reviewer"], at=current["at"])
    else:
        if current:
            flags.append(f"Confirmation v{current['version']} is stale: its inputs changed. Confirm again")
        span = dict(status="provisional", value=[round(x, 3) for x in provisional], version=None)
        if conflict:
            flags.append("Unresolved: proposed ranges conflict")
    rng = span["value"]
    if required and (rng[0] > required[0] + 1e-6 or rng[1] < required[1] - 1e-6):
        flags.append("Range cuts the required span. It will not be shortened silently")

    window = [max(0.0, rng[0] - CONTEXT_S), min(duration, rng[1] + CONTEXT_S)]
    excerpt = dict(start=round(window[0], 3), end=round(window[1], 3),
                   before=round(rng[0] - window[0], 3), after=round(window[1] - rng[1], 3),
                   proposed=[round(rng[0] - window[0], 3), round(rng[1] - window[0], 3)])
    if excerpt["before"] < CONTEXT_S - 1e-6:
        flags.append(f"Context before truncated to {excerpt['before']:.2f} s by the start of the recording")
    if excerpt["after"] < CONTEXT_S - 1e-6:
        flags.append(f"Context after truncated to {excerpt['after']:.2f} s by the end of the recording")
    if ctx["has_audio"] is False:
        flags.append("Recording has no audio track. The excerpt carries silence")
        if kind in ("exchange", "answer"):
            reasons.append(dict(code="unusable_source", evidence=dict(reason="spoken moment without an audio track")))

    marker_list = [dict(name=name, source=round(m["at"], 3), excerpt=round(m["at"] - window[0], 3), by=m["by"],
                        inside=window[0] <= m["at"] <= window[1])
                   for name, m in sorted(markers.items(), key=lambda kv: kv[1]["at"])]

    # Playback is blocked on any privacy concern anywhere in the excerpt, including both margins.
    blockers = []
    parts = (("context before", [window[0], rng[0]]), ("proposed range", rng), ("context after", [rng[1], window[1]]))
    privacy = ctx["privacy"]
    for label, group in (("Possible private chat", privacy["possible"]), ("Prior privacy hold", privacy["holds"]),
                         ("Sensitive audio", privacy["sensitive"])):
        for item in group:
            where = [name for name, part in parts if _overlap(part, item["range"]) > 0]
            if where:
                blockers.append(f"{label} ({item['by']}) in the {', '.join(where)}")
    # Missing coverage never blocks and never counts as clear: it is shown as unverified or unknown.
    warnings = []
    for covered, message in (
            (privacy["checked"], "Unverified: no person has checked for private chat"),
            (privacy["audio_cleared"], "Unverified: no person has checked for sensitive audio. "
                                       "OF-010 signals cannot certify audio"),
            (privacy["machine"], "Unknown: no OF-010 machine signal. Missing evidence is not safe")):
        gaps = _uncovered(window, covered)
        if gaps:
            where = [name for name, part in parts if any(_overlap(part, gap) > 0 for gap in gaps)]
            warnings.append(f"{message} in the {', '.join(where)} {gaps} (source seconds)")
    if window[1] - window[0] > media.MAX_SECONDS:
        blockers.append(f"Excerpt would exceed {media.MAX_SECONDS} s. It is never shortened; review the source")
    if not _interval(rng, duration):
        blockers.append("No valid source range")

    held = bool(blockers)
    spoken = []
    for w in words:
        if w["end"] <= window[0] or w["start"] >= window[1]:
            continue
        roles = {s.get("role") if s.get("role") in ROLES else "unknown"
                 for s in cand.get("speakers") or []
                 if _overlap(s.get("range") or [0, 0], [w["start"], w["end"]]) > 0 or
                 (s.get("range") and s["range"][0] <= w["start"] <= s["range"][1])}
        role = roles.pop() if len(roles) == 1 else "uncertain" if roles else "unknown"
        hidden = held or any(_overlap(item["range"], [w["start"], w["end"]]) > 0 for item in privacy["sensitive"])
        entry = dict(start=w["start"], end=w["end"], role=role, uncertain=w["uncertain"],
                     inaudible=w["inaudible"], region="proposed" if _overlap(rng, [w["start"], w["end"]]) > 0 else "context")
        if hidden:
            entry["withheld"] = True
        elif not w["inaudible"]:
            entry["w"] = w["w"]
        spoken.append(entry)
    if any(s.get("role") not in ROLES for s in cand.get("speakers") or []):
        flags.append("Unrecognized speaker role shown as unknown. Roles never identify a person")
    text_digest = digest([[w["start"], w["end"], w.get("w"), w["uncertain"], w["inaudible"], w.get("withheld")]
                          for w in spoken])
    # The excerpt key binds the media to the exact evidence that allowed it: recording, interval, audio,
    # media tools, the moment's inputs and every privacy record touching the excerpt. Any change makes a new key.
    touching = {name: sorted((item["range"] if isinstance(item, dict) else item for item in group
                              if _overlap(item["range"] if isinstance(item, dict) else item, window) > 0))
                for name, group in privacy.items()}
    has_audio = ctx["has_audio"] is not False
    key = digest([media.SCHEMA, ctx["sha"], excerpt["start"], excerpt["end"], has_audio, ctx["mtools"],
                  binding, touching])
    excerpt["key"] = key
    revision = digest([key, text_digest])[:24]
    verified = [r for r in ctx["records"] if r["moment"] == mid and r["type"] == "verify"
                and r["binding"] == binding and r.get("revision") == revision]
    uncertain = [[w["start"], w["end"]] for w in spoken if w["uncertain"]]
    if not verified:
        label = "machine transcript, not verified against audio"
    elif uncertain or any(w.get("withheld") for w in spoken):
        label = f"verified against audio v{verified[-1]['version']}; uncertain or withheld spans remain"
    else:
        label = f"exact: verified against audio v{verified[-1]['version']}"

    # Independent reasons, each with its own evidence. Original bank reasons and holds are retained.
    if row["banked"]:
        reasons.append(dict(code="banked", evidence=dict(reason=row["reason"])))
    for issue in row["issues"]:
        reasons.append(dict(code="hold", evidence=dict(issue=issue)))
    limit = conf["batch_limit"]
    deferred = limit is not None and position >= limit
    if deferred:
        reasons.append(dict(code="batch_deferred", evidence=dict(position=position + 1, limit=limit)))
    linked = []
    for link in cand.get("links") or []:
        other = ctx["by_id"].get(link.get("id"))
        same = link.get("source_hash", ctx["sha"]) == ctx["sha"] and link.get("sid", ctx["sid"]) == ctx["sid"]
        entry = dict(id=link.get("id"), role=link.get("role") or "linked",
                     session="same recording" if same else "different session",
                     sid=link.get("sid", ctx["sid"]), source_hash=link.get("source_hash", ctx["sha"]))
        if same and other and _overlap(rng, other["range"]) > 0:
            reasons.append(dict(code="linked_overlap", evidence=dict(
                id=other["id"], interval=[round(max(rng[0], other["range"][0]), 3),
                                          round(min(rng[1], other["range"][1]), 3)])))
        if not same:
            entry["note"] = "Supporting footage from a different session. Not part of this excerpt"
        linked.append(entry)
    if isinstance(cand.get("unusable"), str):
        reasons.append(dict(code="unusable_source", evidence=dict(reason=cand["unusable"])))

    others = [m for m in ctx["spans"] if m["id"] != mid]
    tags = list(dict.fromkeys([*row["tags"], kind, *(["deferred"] if deferred else [])]))
    return dict(
        id=mid, kind=kind, title=row["title"], tags=tags, banked=row["banked"],
        ranking=cand.get("ranking"), proposals=proposals, range=span, required=required,
        excerpt=excerpt, markers=marker_list, counts=counts, links=linked,
        transcript=dict(label=label, words=spoken, uncertain=uncertain, digest=text_digest),
        revision=revision, audio=has_audio,
        history=_history(rng, ctx["sha"], ctx["publications"], others, row),
        reasons=reasons, flags=flags, binding=binding, confirm_binding=confirm_binding,
        mapping=row["mapping"],
        # A block replaces the warnings: a held moment is held, not merely unverified.
        playback=dict(status="blocked" if blockers else "deferred" if deferred else "pending", reasons=blockers,
                      warnings=[] if blockers else warnings))


def analyze(bundle, sha, records, observations=(), tools=None, mtools=None):
    """Pure analysis. No files are read or written here."""
    live, manifest = bundle["live"], bundle["manifest"]
    conf = settings(bundle)
    duration = live["duration_s"]
    privacy = privacy_evidence(bundle, sha, observations)   # first: malformed holds stop everything
    words = words_of(manifest, conf["uncertain_below"])
    plain = [dict(start=w["start"], end=w["end"], w=w["w"]) for w in words]
    uses = [dict(u, sid=live["sid"]) for u in bundle.get("uses") or [] if u.get("sid", live["sid"]) == live["sid"]]
    rows = moment_index.build(live, manifest, uses, sha)
    hits = questions.discover(plain, [], [], sha, bundle.get("profile") or {}) if plain else []
    cue_starts = {a for a, _ in questions._cues(plain, questions._pattern(bundle.get("profile") or {}))}
    originals = {c.get("id"): c for group in ("candidates", "banked") for c in live.get(group) or []}
    sets = live.get("sets") or {}
    ordered = sorted(enumerate(rows), key=lambda ir: (
        type(originals.get(ir[1]["id"], {}).get("ranking")) is not int,
        originals.get(ir[1]["id"], {}).get("ranking") or 0, ir[0]))
    spans = [dict(id=r["id"], range=[r["start"], r["end"]]) for r in rows if _interval([r["start"], r["end"]], duration)]
    ctx = dict(duration=duration, words=words, settings=conf, sha=sha, sid=live["sid"], hits=hits,
               cue_starts=cue_starts, records=list(records), policy=bundle["policy"], analyzer=bundle["analyzer"],
               tools=tools or analysis_tools(), mtools=mtools or "unpinned", words_digest=digest(words),
               privacy=privacy, has_audio=manifest.get("has_audio"),
               publications=bundle.get("publications") or {}, spans=spans, by_id={s["id"]: s for s in spans})
    moments = []
    for position, (_, row) in enumerate(ordered):
        cand = originals.get(row["id"]) or {}
        if not cand and re.fullmatch(r"overlooked-\d+", str(row["id"])):
            cand = dict(set=int(row["id"].split("-")[1]))
        checked = sets.get(str(int(cand["set"]) - 1)) if _num(cand.get("set")) else None
        moments.append(_moment(row, cand, checked, ctx, position))
    return moments


# ---------------------------------------------------------------- page

def page(report):
    esc = html.escape
    template = TEMPLATE.read_text(encoding="utf-8")
    script = template.split("<script>", 1)[1].split("</script>", 1)[0]
    script_hash = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    csp = (f"default-src 'none'; media-src 'self'; style-src 'unsafe-inline'; script-src 'sha256-{script_hash}'; "
           "base-uri 'none'; form-action 'none'")
    body = [f"<h1>{esc(report['sid'])} · Private source review</h1>",
            "<p class=note>Local and private. Rankings are editorial context only and grant no sign-off, edit "
            "approval or scheduling. Grey hatched context is outside the proposed range. Buttons and the clock show "
            "source and excerpt time together.</p>"]
    for m in report["moments"]:
        ex, rng = m["excerpt"], m["range"]
        total = max(ex["end"] - ex["start"], 1e-6)
        attrs = (f' data-offset="{ex["start"]}" data-proposed-start="{ex["proposed"][0]}" '
                 f'data-proposed-end="{ex["proposed"][1]}" data-correct="{esc(report["command"])} --correct '
                 f'{esc(m["id"])}"')
        body.append(f'<section class="moment" id="m-{esc(m["id"])}"{attrs} aria-labelledby="h-{esc(m["id"])}">')
        body.append(f'<h2 id="h-{esc(m["id"])}">{esc(m["kind"].title())} · {esc(m["id"])} · {esc(m["title"])}</h2>')
        if m["ranking"] is not None:
            body.append(f"<p class=note>Editorial ranking #{esc(str(m['ranking']))}. Context only, not approval.</p>")
        body.append('<div class="timeline" role="img" aria-label="Context before, proposed range, context after">'
                    f'<span class="ctx" style="flex:{ex["before"] / total:.4f}">Context {ex["before"]:.1f} s</span>'
                    f'<span class="prop" style="flex:{(rng["value"][1] - rng["value"][0]) / total:.4f}">'
                    f'{esc(rng["status"].title())} {_clock(rng["value"][0])}–{_clock(rng["value"][1])}</span>'
                    f'<span class="ctx" style="flex:{ex["after"] / total:.4f}">Context {ex["after"]:.1f} s</span></div>')
        play = m["playback"]
        if play["status"] == "ready":
            body.append(f'<video controls preload="metadata" src="{esc(play["file"])}" '
                        f'aria-label="Excerpt of {esc(m["id"])}"></video><p class="clock" aria-live="off"></p>')
        elif play["status"] == "deferred":
            body.append("<p class=blocked>Deferred by the batch limit. Rerun with a higher batch_limit to make this excerpt.</p>")
        elif play["status"] == "pending":
            body.append("<p class=blocked>No checked excerpt yet.</p>")
        else:
            body.append("<div class=blocked><strong>Playback blocked</strong><ul>" +
                        "".join(f"<li>{esc(r)}</li>" for r in play["reasons"]) + "</ul></div>")
        if play["status"] != "blocked" and play.get("warnings"):
            body.append('<div class=unverified role="note"><strong>Unverified, not cleared</strong> · private '
                        "owner-only review. No blocking concern was found in the available evidence, which "
                        "does not make this excerpt safe.<ul>" +
                        "".join(f"<li>{esc(w)}</li>" for w in play["warnings"]) + "</ul></div>")
        body.append(f'<p>Source {_clock(ex["start"])}–{_clock(ex["end"])} · excerpt 0:00.00–{_clock(total)}</p>')
        if m["markers"]:
            body.append('<div class="markers" role="group" aria-label="Seek to marker">' + "".join(
                f'<button type="button" data-seek="{mk["excerpt"]}"'
                f'{"" if mk["inside"] and play["status"] == "ready" else " disabled"}>'
                f'{esc(mk["name"].replace("_", " ").title())} · source {_clock(mk["source"])} · excerpt '
                f'{_clock(mk["excerpt"])} · {esc(mk["by"])}</button>' for mk in m["markers"]) + "</div>")
            if play["status"] == "ready":
                options = "".join(f'<option value="marker:{esc(mk["name"])}">{esc(mk["name"])}</option>'
                                  for mk in m["markers"])
                body.append(f'<div class="capture"><label>Correct marker <select>{options}</select></label> '
                            '<button type="button">Show command for current time</button>'
                            '<output aria-live="polite"></output></div>')
        body.append(f"<h3>Range · {esc(rng['status'])}" + (f" v{rng['version']}" if rng["version"] else "") + "</h3>")
        body.append("<table><tr><th>Proposed range</th><th>Provenance</th></tr>" + "".join(
            f"<tr><td>{_clock(p['range'][0])}–{_clock(p['range'][1])}</td><td>{esc(', '.join(p['by']))}</td></tr>"
            for p in m["proposals"]) + "</table>")
        if m["counts"]:
            c = m["counts"]
            body.append(f"<h3>Reps</h3><p>Completed: {esc(str(c['completed']))} · Disputed: {len(c['disputed'])} · "
                        f"{esc(c['status'])}</p><table><tr><th>#</th><th>Attempt</th><th>Status</th><th>By</th></tr>" +
                        "".join(f"<tr><td>{i}</td><td>{_clock(a['at'])}</td><td>{esc(a['status'])}</td>"
                                f"<td>{esc(a['by'])}</td></tr>" for i, a in enumerate(c["attempts"])) + "</table>" +
                        "<p>Reported counts: " + (", ".join(f"{r['value']} ({esc(r['by'])})" for r in c["reported"])
                                                  or "none") + "</p>")
        t = m["transcript"]
        rows = []
        for w in t["words"]:
            if w.get("withheld"):
                text = '<span class="withheld">[withheld]</span>'
            elif w["inaudible"]:
                text = '<span class="inaudible">[inaudible]</span>'
            else:
                cls = ' class="uncertain"' if w["uncertain"] else ""
                text = f'<span{cls}>{esc(w["w"])}</span>' + (" (uncertain)" if w["uncertain"] else "")
            rows.append(f'<tr><td>{_clock(w["start"])}–{_clock(w["end"])}</td>'
                        f'<td>{_clock(max(0.0, w["start"] - ex["start"]))}–'
                        f'{_clock(min(total, w["end"] - ex["start"]))}</td>'
                        f'<td>{text}</td><td class="role">{esc(w["role"])}</td><td>{esc(w["region"])}</td></tr>')
        body.append(f"<h3>Transcript · {esc(t['label'])}</h3>")
        body.append("<table><tr><th>Source</th><th>Excerpt</th><th>Word</th><th>Role</th><th>Region</th></tr>"
                    + "".join(rows) + "</table>" if rows else "<p>No timed words.</p>")
        body.append(f"<p class=note>Revision {esc(m['revision'])} · excerpt {_clock(ex['start'])}–{_clock(ex['end'])} "
                    f"({ex['start']}–{ex['end']} s). After listening to this excerpt: "
                    f"<code>{esc(report['command'])} --verify-transcript {esc(m['id'])} {esc(m['revision'])} "
                    f"{ex['start']} {ex['end']} --reviewer YOUR_ID</code></p>")
        h = m["history"]
        body.append(f"<h3>History · {esc(h['freshness'])}</h3><ul>" + "".join(
            f"<li>{esc(x['kind'])} · {esc(str(x.get('record')))}"
            + (f" · source {_clock(x['interval'][0])}–{_clock(x['interval'][1])}" if x.get("interval") else "")
            + (f" · post {_clock(x['post_interval'][0])}–{_clock(x['post_interval'][1])}"
               if x.get("post_interval") else "")
            + "".join(f" · {esc(str(x[k]))}" for k in ("platform", "date", "url") if x.get(k)) + "</li>"
            for x in h["matches"]) + "</ul>")
        for link in m["links"]:
            body.append(f"<p>Linked {esc(link['role'])} {esc(str(link['id']))}: {esc(link['session'])}"
                        + (f". {esc(link['note'])}" if link.get("note") else "") + "</p>")
        if m["reasons"]:
            body.append("<h3>Reasons</h3><ul class=reasons>" + "".join(
                f"<li>{esc(r['code'])}: {esc(json.dumps(r['evidence'], ensure_ascii=False))}</li>"
                for r in m["reasons"]) + "</ul>")
        if m["flags"]:
            body.append("<h3>Flags</h3><ul class=flags>" + "".join(f"<li>{esc(f)}</li>" for f in m["flags"]) + "</ul>")
        body.append("</section>")
    out = (template.replace("{{CSP}}", esc(csp, quote=False)).replace("{{TITLE}}", esc(f"{report['sid']} · Private source review"))
           .replace("{{BODY}}", "\n".join(body)))
    return out.encode()


# ---------------------------------------------------------------- entry points

REVOKED = 0o200   # owner write-only: this tool's mark for a held excerpt. Never readable while held.


def _ours(name):
    return name == "review.html" or (name.startswith("excerpt-") and name.endswith(".mp4"))


def _revoke(store):
    """Unpublish the page and make every readable excerpt unreadable. Nothing else is deleted or changed.

    Every safe entry is attempted even if another fails. A linked or foreign entry under one of these
    names is left untouched; any such entry or failure is reported afterwards and stops the run.
    """
    unsafe, failed = [], []
    for name, meta in store.entries():
        if not _ours(name):
            continue
        if not _safe(meta):
            unsafe.append(name)
            continue
        try:
            if name == "review.html":
                store.unlink(name, meta)
            elif stat.S_IMODE(meta.st_mode) & 0o444:
                store.chmod(name, REVOKED)
        except OSError as exc:
            failed.append(f"{name}: {exc}")
    if unsafe or failed:
        raise PermissionError(f"Playback held. Linked or foreign entries left untouched: {unsafe}. "
                              f"Could not revoke: {failed}")


def revoke(pipeline):
    """Runs before any input is read, so a malformed snapshot or a failure later never leaves media playable."""
    fd = _open_dir(pipeline, create=False)
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _revoke(Store(None, fd, 0))
    finally:
        os.close(fd)


def _grant(store, key):
    """Re-open one held excerpt for checking. Files someone else made unreadable stay unreadable."""
    name = f"excerpt-{key}.mp4"
    meta = store.meta(name)
    if meta and stat.S_IMODE(meta.st_mode) == REVOKED:
        store.chmod(name, 0o600)


def _hold(store, key):
    name = f"excerpt-{key}.mp4"
    meta = store.meta(name)
    if meta and stat.S_IMODE(meta.st_mode) & 0o444:
        store.chmod(name, REVOKED)


def _checked(store, m, source, budget, sha):
    """Grant, make or reuse, then verify one excerpt. Anything not confirmed is held again."""
    key, ex = m["excerpt"]["key"], m["excerpt"]
    store.check()
    _grant(store, key)
    try:
        return media.excerpt(store.path, budget, source, ex["start"], ex["end"], has_audio=m["audio"],
                             source_hash=sha, key=key)
    except BaseException:
        _hold(store, key)
        raise


def run(bundle, source, pipeline, *, action=None, reconciling=False, prune_stale=False):
    """One locked pass: optional decision, analysis, excerpts for unblocked moments, private page.

    The old page is removed and every excerpt is held before the snapshot is read. Only excerpts verified
    in this pass for unblocked moments are made readable again, and any later failure holds them again.
    """
    revoke(pipeline)
    sha = check_source(bundle, source)
    cap = bundle["max_bytes"]
    observations = observations_for(pipeline, cap)
    tools = analysis_tools()
    with private_store(pipeline, cap, reconciling=reconciling) as store:
        try:
            return _run(bundle, source, pipeline, store, sha, cap, observations, tools, action, reconciling,
                        prune_stale)
        except BaseException:
            _revoke(store)
            raise


def _run(bundle, source, pipeline, store, sha, cap, observations, tools, action, reconciling, prune_stale):
    removed = reconcile(store) if reconciling else []
    records = load_decisions(store)
    mtools = media_tools()
    moments = analyze(bundle, sha, records, observations, tools, mtools)
    if action:
        if action.get("type") == "verify":
            # Verification needs the checked excerpt for these exact inputs, with audible synchronized audio.
            target = [m for m in moments if m["id"] == action.get("moment")]
            if len(target) != 1 or target[0]["playback"]["status"] != "pending":
                raise ValueError("Play the current excerpt before verifying its transcript")
            key = target[0]["excerpt"]["key"]
            store.check()
            _grant(store, key)
            try:
                made = media.reuse(store.path, key)
            except media.Unplayable:
                raise ValueError("Play the current excerpt before verifying its transcript") from None
            finally:
                _hold(store, key)
            if made["checks"].get("audio") != "source" or made["checks"].get("sync") != "verified":
                raise ValueError("The current excerpt has no audible, synchronized source audio. "
                                 "A silent excerpt cannot verify a transcript")
        records = save_decision(store, records, decide(moments, records, action, bundle["live"]["duration_s"]))
        moments = analyze(bundle, sha, records, observations, tools, mtools)
    keys = {m["id"]: m["excerpt"]["key"] for m in moments}
    if prune_stale:
        removed += reconcile(store, keep=set(keys.values()))
    for m in moments:
        play = m["playback"]
        if play["status"] != "pending":
            continue
        try:
            made = _checked(store, m, source, cap - store.usage() - 262144, sha)
        except media.Unplayable as exc:
            m["playback"] = dict(status="blocked", reasons=[str(exc)], warnings=[])
            continue
        m["playback"] = dict(status="ready", reasons=[], warnings=play["warnings"], file=made["file"],
                             sha256=made["sha256"], checks=made["checks"])
    if _file_hash(source) != sha:
        raise ValueError("Recording changed during review")
    live_keys = set(keys.values())
    stale = [name for name, _ in store.entries() if name.startswith("excerpt-")
             and name.split(".")[0].removeprefix("excerpt-") not in live_keys]
    report = dict(sid=bundle["live"]["sid"], source_hash=sha, policy=bundle["policy"], analyzer=bundle["analyzer"],
                  command=f"python3 -B engine/source_review.py {pipeline} SNAPSHOT RECORDING",
                  moments=moments, stale_files=stale, removed=removed,
                  metrics=dict(moments=len(moments),
                               playable=sum(m["playback"]["status"] == "ready" for m in moments),
                               unverified=sum(m["playback"]["status"] == "ready" and bool(m["playback"]["warnings"])
                                              for m in moments),
                               blocked=sum(m["playback"]["status"] == "blocked" for m in moments),
                               deferred=sum(m["playback"]["status"] == "deferred" for m in moments)))
    store.write("report.json", encoded(report))
    store.write("review.html", page(report))
    return report


def decide(moments, records, action, duration):
    """Turn a reviewer action into one versioned record bound to the inputs it was made on."""
    kind, mid, reviewer = action["type"], action["moment"], action.get("reviewer")
    if not isinstance(reviewer, str) or not _REVIEWER.fullmatch(reviewer):
        raise ValueError("Reviewer ID required (letters, digits, . _ -)")
    found = [m for m in moments if m["id"] == mid]
    if len(found) != 1:
        raise ValueError("Unknown moment")
    m = found[0]
    version = 1 + sum(r["moment"] == mid and r["type"] == kind for r in records)
    base = dict(type=kind, moment=mid, reviewer=reviewer, version=version,
                at=datetime.now(timezone.utc).isoformat())
    if kind == "confirm":
        rng = _interval(action.get("range"), duration)
        if rng is None or rng[1] - rng[0] < 0.1:
            raise ValueError("Confirm a valid source range")
        need = m["required"]
        if need and (rng[0] > need[0] + 1e-6 or rng[1] < need[1] - 1e-6):
            raise ValueError(f"Range would cut {_clock(need[0])}–{_clock(need[1])}. Correct the markers first")
        return dict(base, range=rng, binding=m["confirm_binding"])
    if kind == "correct":
        field, value = action.get("field", ""), action.get("value")
        if field.startswith("marker:"):
            names = SET_MARKERS if m["kind"] == "set" else TALK_MARKERS
            if field.split(":", 1)[1] not in names:
                raise ValueError(f"Markers for this moment: {', '.join(names)}")
            value = float(value)
            if not 0 <= value <= duration:
                raise ValueError("Marker outside the recording")
        elif field.startswith("attempt:") and m["counts"]:
            index = field.split(":", 1)[1]
            if not index.isdigit() or int(index) >= len(m["counts"]["attempts"]) or value not in ATTEMPTS:
                raise ValueError(f"attempt:<0..{len(m['counts']['attempts']) - 1}> takes {', '.join(ATTEMPTS)}")
        else:
            raise ValueError("Correct marker:<name> or attempt:<index>")
        return dict(base, field=field, value=value, binding=m["binding"])
    if kind == "verify":
        if m["playback"]["status"] in ("blocked", "deferred"):
            raise ValueError("Transcript cannot be verified while playback is blocked or deferred")
        if not m["audio"]:
            raise ValueError("Recording is silent. A transcript cannot be verified without audio")
        if action.get("revision") != m["revision"]:
            raise ValueError("Stale or unknown revision. Verify the revision currently displayed")
        interval = action.get("interval")
        if not (isinstance(interval, (list, tuple)) and len(interval) == 2 and all(map(_num, interval))
                and abs(interval[0] - m["excerpt"]["start"]) < 1e-6 and abs(interval[1] - m["excerpt"]["end"]) < 1e-6):
            raise ValueError("Interval must be exactly the displayed excerpt")
        if not any(w.get("w") for w in m["transcript"]["words"]):
            raise ValueError("Empty transcript. There are no audible transcribed words to verify")
        return dict(base, revision=m["revision"], interval=[m["excerpt"]["start"], m["excerpt"]["end"]],
                    transcript=m["transcript"]["digest"], binding=m["binding"])
    raise ValueError("Unknown action")


def search(report, query):
    """All moments, deferred ones included, regardless of batch limits."""
    rows = [dict(id=m["id"], tags=m["tags"], title=m["title"] or "",
                 transcript=" ".join(w.get("w", "") for w in m["transcript"]["words"]),
                 reasons=m["reasons"], playback=m["playback"]["status"], range=m["range"]) for m in report["moments"]]
    return moment_index.search(rows, query)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pipeline")
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("recording", type=Path)
    parser.add_argument("--confirm", nargs=3, metavar=("MOMENT", "START", "END"))
    parser.add_argument("--correct", nargs=3, metavar=("MOMENT", "FIELD", "VALUE"))
    parser.add_argument("--verify-transcript", nargs=4, metavar=("MOMENT", "REVISION", "START", "END"))
    parser.add_argument("--reviewer")
    parser.add_argument("--search")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--prune-stale", action="store_true")
    args = parser.parse_args()
    # Before any number is parsed or the snapshot is read: a bad argument or file leaves nothing playable.
    revoke(args.pipeline)
    action = None
    if args.confirm:
        action = dict(type="confirm", moment=args.confirm[0], range=[float(args.confirm[1]), float(args.confirm[2])])
    elif args.correct:
        action = dict(type="correct", moment=args.correct[0], field=args.correct[1], value=args.correct[2])
    elif args.verify_transcript:
        moment, revision, start, end = args.verify_transcript
        action = dict(type="verify", moment=moment, revision=revision, interval=[float(start), float(end)])
    if action:
        action["reviewer"] = args.reviewer
    bundle = json.loads(args.snapshot.read_bytes())
    report = run(bundle, args.recording, args.pipeline, action=action,
                 reconciling=args.reconcile, prune_stale=args.prune_stale)
    if args.search is not None:
        print(json.dumps(search(report, args.search), ensure_ascii=False, indent=2))
    else:
        folder = ROOT / "workspace" / args.pipeline / "data" / "source-review"
        print(json.dumps(dict(page=str(folder / "review.html"), metrics=report["metrics"],
                              stale_files=report["stale_files"], removed=report["removed"]), indent=2))


if __name__ == "__main__":
    main()

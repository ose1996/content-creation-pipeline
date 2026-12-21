"""Offline, outcome-only visual observations. This module never opens any media.

The CLI serializes store access. An abandoned pending file is a hold, never an
invitation to resume or to discard a possibly unrecorded privacy observation.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import stat


NAME = "visual-evidence.json"
PENDING = NAME + ".pending"
VERSION = 1


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", value):
        raise ValueError("Unknown source hash")
    return value.split(":")[-1]


def _key(interval, source_hash, policy, analyzer):
    if not (isinstance(interval, list) and len(interval) == 2
            and all(type(t) in (float, int) and 0 <= t < math.inf for t in interval)
            and interval[0] < interval[1]):
        raise ValueError("Invalid source interval")
    if not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.:+-]{1,128}", s) for s in (policy, analyzer)):
        raise ValueError("Unknown visual policy or analyzer version")
    return _sha(source_hash), tuple(interval), policy, analyzer


def human(start, end, source_hash, policy, analyzer, *, on_camera, focus, private_chat):
    """Closed vocabulary only. No free text, names, images, or chat content."""
    digest, interval, _, _ = _key([start, end], source_hash, policy, analyzer)
    if type(on_camera) is not bool or type(private_chat) is not bool or focus not in ("him", "exchange", "other"):
        raise ValueError("Incomplete visual observation")
    return dict(origin="human", media=digest, range=list(interval), policy=policy, analyzer=analyzer,
                on_camera=on_camera, focus=focus, private_chat=private_chat)


def _validate(record):
    if not isinstance(record, dict):
        raise ValueError("Invalid visual observation")
    key = _key(record.get("range"), record.get("media"), record.get("policy"), record.get("analyzer"))
    canonical = human(*key[1], key[0], *key[2:], on_camera=record.get("on_camera"),
                      focus=record.get("focus"), private_chat=record.get("private_chat"))
    if record != canonical:
        raise ValueError("Unrecognized visual observation fields or provenance")
    return key


def _reports(candidate):
    yield candidate
    for field in ("seen", "acted", "evidence"):
        report = candidate.get(field)
        if isinstance(report, dict):
            yield report


def _reasons(report):
    for field in ("reason", "why"):
        text = report.get(field)
        if isinstance(text, str):
            yield " ".join(text.casefold().replace("’", "'").split())


def privacy_hold(candidate):
    """Recognize native live.py bank reasons even when no seen record was stored."""
    return any(report.get("private_chat") is True or
               any("private chat is readable on screen" in reason for reason in _reasons(report))
               for report in _reports(candidate))


def evaluate(candidate, source_hash, policy, analyzer, observations):
    """Classify one visual check, never the candidate's eligibility or approval."""
    def result(status, reason):
        return {"status": status, "reason": reason}

    try:
        key = _key([candidate.get("start"), candidate.get("end")], source_hash, policy, analyzer)
    except ValueError as exc:
        return result("unknown", str(exc))

    if privacy_hold(candidate):
        return result("failed", "Readable private chat reported. Hold for privacy review.")
    for report in _reports(candidate):
        if (report.get("on_camera") is False or report.get("focus") == "other"
                or any("the focus on camera here" in reason or "the focus on camera there" in reason
                       for reason in _reasons(report))):
            return result("failed", "Historical visibility concern. Hold for review.")
    seen = candidate.get("seen")
    passed = failed = stale = unknown = False
    if seen is not None:
        if not isinstance(seen, dict):
            return result("unknown", "Unrecognized historical evidence")
        failed = seen.get("ok") is False
        try:
            prior = _key(seen.get("range"), seen.get("media"), seen.get("policy"), seen.get("analyzer"))
        except ValueError:
            unknown = True
        else:
            stale = prior != key
            unknown = (type(seen.get("ok")) is not bool or
                       seen.keys() != {"range", "media", "policy", "analyzer", "ok"})
            passed = prior == key and seen.get("ok") is True and not unknown

    outcomes = set()
    privacy = False
    for observation in observations:
        prior = _validate(observation)
        if prior != key:
            # The store includes other recordings and windows, not necessarily
            # observations of this candidate. Only compare identical intervals.
            a, b = prior[1]
            if prior[0] == key[0] and observation["private_chat"] and max(a, key[1][0]) < min(b, key[1][1]):
                return result("failed", "Overlapping privacy concern. Hold for review.")
            stale |= prior[1] == key[1]
            continue
        visible = observation["on_camera"]
        focus = observation["focus"]
        chat = observation["private_chat"]
        outcomes.add((visible, focus, chat))
        privacy |= chat
        ok = visible and focus != "other" and not chat
        passed |= ok
        failed |= not ok
    if len(outcomes) > 1 or (failed and passed):
        return result("conflict", "Conflicting visual observations. Hold for privacy review.")
    if privacy:
        return result("failed", "Readable private chat. Hold for privacy review.")
    if failed:
        return result("failed", "Failed visual check. Resolve before reuse.")
    if passed:
        return result("verified", "Matching visual check for these bytes, interval, policy and analyzer.")
    if stale:
        return result("stale", "Recording, interval, policy or analyzer changed. Recheck locally.")
    if unknown:
        return result("unknown", "Historical check lacks trusted provenance. Recheck locally.")
    return result("missing", "No exact visual check. Recheck locally.")


def _directory(directory, cap):
    if type(cap) is not int or cap <= 0:
        raise ValueError("Invalid private storage capacity")
    folder = Path(directory)
    if (len(folder.parts) < 4 or folder.parts[-4] != "workspace" or ".." in folder.parts
            or folder.parts[-2:] != ("data", "offline-review")):
        raise ValueError("Expected workspace/<pipeline>/data/offline-review")
    for item in [*reversed(folder.parents[:3]), folder]:
        if item.is_symlink():
            raise ValueError("Symlink in private storage path")
    if folder.exists():
        info = folder.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Expected owner-only private storage directory")
    return folder


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous visual evidence JSON")
    return obj


def _read(folder, cap):
    path = folder / NAME
    if not path.exists() and not path.is_symlink():
        return []
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > cap):
        raise ValueError("Unsafe or oversized visual evidence file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        data = stream.read()
    doc = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != VERSION:
        raise ValueError("Unsupported visual evidence version. Explicit migration required.")
    if doc.keys() != {"version", "observations"} or not isinstance(doc["observations"], list):
        raise ValueError("Invalid visual evidence schema")
    for record in doc["observations"]:
        _validate(record)
    return doc["observations"]


def load(directory, cap):
    folder = _directory(directory, cap)
    pending = folder / PENDING
    if pending.exists() or pending.is_symlink():
        raise ValueError("Interrupted visual evidence save. Reconcile before continuing.")
    return _read(folder, cap)


def append(directory, cap, record):
    """Append one outcome, retaining conflicting observations for manual review."""
    _validate(record)
    folder = _directory(directory, cap)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    before = load(folder, cap)
    if record in before:
        return False
    after = before + [record]
    data = json.dumps(dict(version=VERSION, observations=after), allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode()
    used = 0
    for item in folder.iterdir():
        info = item.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Unexpected private storage entry")
        used += info.st_size
    if used + len(data) > cap:
        raise ValueError(f"Visual evidence capacity exceeded: {used} used, {len(data)} needed, {cap} limit")
    pending = folder / PENDING
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if pending.read_bytes() != data or _read(folder, cap) != before:
        raise ValueError("Ambiguous visual evidence save")
    os.replace(pending, folder / NAME)
    if load(folder, cap) != after:
        raise ValueError("Visual evidence readback failed")
    return True

"""Offline consistency checks for explicitly fictional decision evidence (OF-023).

This module opens no media, file or network connection. A record is a set of claims: the checks here can find that
the claims agree with each other ("consistent"), never that they match real footage. Evidence is advice only; it
approves and edits nothing. Errors carry a fixed code and never echo input.
"""
from __future__ import annotations

from datetime import datetime, timezone
from difflib import SequenceMatcher
from fractions import Fraction
import hashlib
import json
import re

SCHEMA_VERSION = 1
MAX_TEXT = 512
MAX_ITEMS = 200
MAX_INT = 2 ** 63 - 1
MAX_DEPTH = 8

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*")
_UNSAFE = (
    re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]"),                   # binary / control bytes
    re.compile(r"\bdata:[^\s,]*,", re.I),                           # data URI
    re.compile(r"\bfile:", re.I),
    re.compile(r"[A-Za-z0-9+/=]{200,}"),                            # inline encoded blob
    re.compile(r"-----BEGIN|\bbearer\s+\S|\b(?:password|passwd|secret|api[_-]?key|token)\s*[=:]\s*\S", re.I),
)
_PATH = re.compile(r"""(?:^|[\s"'(=:,\[<])(?:/|~/|\\\\|[A-Za-z]:[\\/])[^\s/]""")


class EvidenceError(ValueError):
    """A rejected value. The message is a fixed code."""


def safe_text(value):
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise EvidenceError("bad-text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise EvidenceError("bad-text") from None
    if any(p.search(value) for p in _UNSAFE):
        raise EvidenceError("unsafe-text")
    for url in _URL.findall(value):
        authority = re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]
        if "@" in authority or "?" in url:
            raise EvidenceError("unsafe-text")
    if _PATH.search(_URL.sub(" ", value)):
        raise EvidenceError("unsafe-text")
    return value


def _check(value, depth=0):
    """Only JSON objects, arrays, safe strings, bounded integers, booleans and null."""
    if depth > MAX_DEPTH:
        raise EvidenceError("too-deep")
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if abs(value) > MAX_INT:
            raise EvidenceError("bad-number")
    elif type(value) is str:
        safe_text(value)
    elif type(value) in (list, dict):
        if len(value) > MAX_ITEMS:
            raise EvidenceError("too-large")
        if type(value) is dict:
            for key in value:
                if type(key) is not str:
                    raise EvidenceError("bad-key")
                safe_text(key)
            value = value.values()
        for item in value:
            _check(item, depth + 1)
    else:
        raise EvidenceError("bad-type")


def canonical(value):
    """Canonical UTF-8 JSON: sorted keys, no spaces, no floats or NaN."""
    _check(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise EvidenceError("duplicate-field")
    return out


def _no_float(_):
    raise EvidenceError("bad-number")


def parse(text):
    """Strict JSON reader: rejects duplicate fields, floats, NaN and unsafe values."""
    try:
        value = json.loads(text, object_pairs_hook=_unique, parse_float=_no_float, parse_constant=_no_float)
    except EvidenceError:
        raise
    except (TypeError, ValueError, RecursionError):
        raise EvidenceError("bad-json") from None
    _check(value)
    return value


def fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= set(value) <= set(required) | set(optional):
        raise EvidenceError("bad-fields")
    return value


def token(value):
    if type(value) is not str or not _TOKEN.fullmatch(value):
        raise EvidenceError("bad-token")
    return value


def sha256_hex(value):
    if type(value) is not str or not _SHA256.fullmatch(value):
        raise EvidenceError("bad-hash")
    return value


def integer(value, low=0, high=MAX_INT):
    if type(value) is not int or not low <= value <= high:
        raise EvidenceError("bad-number")
    return value


def items(value):
    if type(value) is not list or len(value) > MAX_ITEMS:
        raise EvidenceError("bad-list")
    return value


def utc(value):
    if type(value) is not str or not _UTC.fullmatch(value):
        raise EvidenceError("bad-time")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise EvidenceError("bad-time") from None


def _ratio(value, low, high):
    fields(value, ("num", "den"))
    out = Fraction(integer(value["num"], 1, 10 ** 6), integer(value["den"], 1, 10 ** 6))
    if not low <= out <= high:
        raise EvidenceError("bad-rate")
    return out


def _interval(value):
    if type(value) is not list or len(value) != 2:
        raise EvidenceError("bad-interval")
    start, end = integer(value[0]), integer(value[1])
    if start >= end:
        raise EvidenceError("bad-interval")
    return start, end


def token_changes(before, after):
    """Exact changed tokens, split on single spaces only. Case, punctuation and spacing are never normalized."""
    old, new = safe_text(before).split(" "), safe_text(after).split(" ")
    return [{"op": op, "before": [i1, i2], "after": [j1, j2], "before_tokens": old[i1:i2], "after_tokens": new[j1:j2]}
            for op, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if op != "equal"]


def _identity(value):
    fields(value, ("id", "sha256"))
    token(value["id"])
    sha256_hex(value["sha256"])


def validate_evidence(record, now):
    """Return the computed status of a fictional record at `now` (an aware datetime).

    Times are integer frames at `timebase.fps`; intervals are half-open. `speed` is source frames per edit frame.
    A `claimed_status` in the record is ignored. Status, worst first: expired, conflicting, ambiguous, missing,
    consistent. There is no "verified".
    """
    _check(record)
    fields(record, ("schema_version", "fictional", "evidence_id", "asset", "revision", "capture", "access",
                    "expires_at", "timebase", "segments", "points", "comparisons", "waveform"), ("claimed_status",))
    if type(record["schema_version"]) is not int or record["schema_version"] != SCHEMA_VERSION:
        raise EvidenceError("bad-schema")
    if record["fictional"] is not True:
        raise EvidenceError("not-fictional")
    token(record["evidence_id"])
    _identity(record["asset"])
    _identity(record["revision"])
    capture = fields(record["capture"], ("version", "captured_at", "captured_by", "environment", "handoff"))
    for name in ("version", "captured_by", "environment", "handoff"):
        token(capture[name])
    captured = utc(capture["captured_at"])
    token(record["access"])  # a label only; nothing here grants or enforces access
    expires = utc(record["expires_at"])
    if captured > now:
        raise EvidenceError("future-capture")
    if captured >= expires:
        raise EvidenceError("bad-capture-time")
    if record["waveform"] not in ("none", "illustrative"):
        raise EvidenceError("bad-waveform")
    timebase = fields(record["timebase"], ("fps", "speed", "tolerance_frames"))
    fps = _ratio(timebase["fps"], 1, 240)
    speed = _ratio(timebase["speed"], Fraction(1, 16), 16)
    tolerance = integer(timebase["tolerance_frames"], 0, 1)

    findings = set()
    segments = []
    for segment in items(record["segments"]):
        fields(segment, ("source", "edit"))
        source, edit = _interval(segment["source"]), _interval(segment["edit"])
        if abs((edit[1] - edit[0]) - (source[1] - source[0]) / speed) > tolerance:
            findings.add("duration-mismatch")
        segments.append((source, edit))
    edits = sorted(edit for _, edit in segments)
    if any(left[1] > right[0] for left, right in zip(edits, edits[1:])):
        findings.add("edit-overlap")

    def locate(frame):
        """Status, mapped (edit frame, exact position, edit interval) rows, and every edit interval retaining it."""
        found, retained = [], []
        for (start, end), (edit_start, edit_end) in segments:
            if start <= frame < end:
                retained.append((edit_start, edit_end))
                exact = edit_start + (frame - start) / speed
                if int(exact) < edit_end:  # a position past a shortened segment is absent, never clamped into it
                    found.append((int(exact), exact, (edit_start, edit_end)))
        if len(retained) > 1:
            findings.add("ambiguous")
            return "ambiguous", found, retained
        if not found:
            findings.add("missing")
            return "missing", found, retained
        return "mapped", found, retained

    def mapped(status, found):
        frames = [frame for frame, _, _ in found]
        times = [Fraction(frame) / fps for frame in frames]
        return {"status": status, "edit_frames": frames,
                "edit_seconds": [{"num": t.numerator, "den": t.denominator} for t in times]}

    points, seen = [], set()
    for point in items(record["points"]):
        fields(point, ("id", "source_frame", "edit_frame"))
        if token(point["id"]) in seen:
            raise EvidenceError("duplicate-id")
        seen.add(point["id"])
        status, found, retained = locate(integer(point["source_frame"]))
        claimed = point["edit_frame"]
        if claimed is not None:
            integer(claimed)
            # The claim must lie inside a segment retaining the source frame and within tolerance of that mapping.
            inside = any(start <= claimed < end for start, end in retained)
            near = not found or any(start <= claimed < end and abs(claimed - exact) <= tolerance
                                    for _, exact, (start, end) in found)
            if retained and not (inside and near):
                findings.add("timestamp-conflict")
                status = "conflicting"
        points.append(dict(mapped(status, found), id=point["id"]))

    comparisons, seen = [], set()
    for item in items(record["comparisons"]):
        fields(item, ("id", "field", "source_frame", "before", "after"))
        if token(item["id"]) in seen:
            raise EvidenceError("duplicate-id")
        seen.add(item["id"])
        if item["field"] not in ("transcript", "caption"):
            raise EvidenceError("bad-comparison")
        status, found, _ = locate(integer(item["source_frame"]))
        comparisons.append(dict(mapped(status, found), id=item["id"], field=item["field"],
                                changes=token_changes(item["before"], item["after"])))

    if not segments or not (points or comparisons):
        findings.add("missing")
    if now >= expires:
        findings.add("expired")
    if "expired" in findings:
        status = "expired"
    elif findings & {"duration-mismatch", "edit-overlap", "timestamp-conflict"}:
        status = "conflicting"
    elif "ambiguous" in findings:
        status = "ambiguous"
    elif findings:
        status = "missing"
    else:
        status = "consistent"
    return {"fictional": True, "evidence_id": record["evidence_id"], "digest": digest(record), "status": status,
            "proof": "internal-consistency-only", "findings": sorted(findings), "access": record["access"],
            "waveform": record["waveform"], "points": points, "comparisons": comparisons}


def coverage_entry(record, now):
    """The `(evidence_id, entry)` a current state lists for a record. Only consistent records can be listed."""
    result = validate_evidence(record, now)
    if result["status"] != "consistent":
        raise EvidenceError("not-consistent")
    capture = record["capture"]
    return result["evidence_id"], {"digest": result["digest"], "revision": record["revision"]["id"],
                                   "environment": capture["environment"], "handoff": capture["handoff"],
                                   "captured_at": capture["captured_at"], "expires_at": record["expires_at"]}

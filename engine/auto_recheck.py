"""Advisory local visual checks. Never create or change a trusted visual observation."""
from __future__ import annotations

import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

import frame_probe
import frame_signals
import visual_evidence

SCHEMA = 2   # 2: no privacy signal (OF-013). Version 1 receipts are left in place and never read.
MAX_NEW = 64


def installed_ffmpeg():
    local = Path(__file__).resolve().parents[1] / "tools/bin/ffmpeg"
    if local.exists():
        return local.resolve()
    # Isolated worktrees can share the environment installed by setup.sh.
    try:
        binaries = [f.locate() for f in metadata.files("imageio-ffmpeg") or []
                    if f.parent.name == "binaries" and f.name.startswith("ffmpeg-")]
    except metadata.PackageNotFoundError:
        return local
    return binaries[0].resolve() if len(binaries) == 1 else local


FFMPEG = installed_ffmpeg()
PROBE_CODES = {"freeze", "scene_change", "no_audio_activity"}
FAILURES = {"invalid_range", "decode_failed", "incomplete_decode", "probe_limit", "tool_unavailable",
            "vision_unavailable", "vision_timeout", "analysis_failed"}


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fingerprint():
    """Pin the executable, operating system Vision build, bindings and all local rules."""
    if not FFMPEG.is_file() or not os.access(FFMPEG, os.X_OK):
        return None
    try:
        versions = [metadata.version(dep) for dep in ("pyobjc-core", "pyobjc-framework-Vision")]
    except metadata.PackageNotFoundError:
        return None
    paths = [FFMPEG, Path(__file__), Path(frame_probe.__file__), Path(frame_signals.__file__)]
    return digest([SCHEMA, sys.version, platform.version(), platform.machine(), versions,
                   [file_hash(p) for p in paths]])


def _worker():
    # stdin is a bounded header followed by length-delimited JPEGs. No pickle or disk spool.
    header = json.loads(sys.stdin.buffer.readline(1048576))
    frames = [(at, sys.stdin.buffer.read(size)) for at, size in header["frames"]]
    result = frame_signals.assess(frames, header["audio"], header["words"], header["role"])
    sys.stdout.buffer.write(encode(result))


def assess(probe, words, role):
    header = dict(frames=[[t, len(jpeg)] for t, jpeg in probe["frames"]],
                  audio=probe["audio"], words=words, role=role)
    # Bound native framework work, including initialization or unavailable services.
    data = b"".join([encode(header), b"\n", *(jpeg for _, jpeg in probe["frames"])])
    try:
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--assess"],
                              input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=75)
    except subprocess.TimeoutExpired:
        raise ValueError("vision_timeout") from None
    if proc.returncode:
        raise ValueError("vision_unavailable")
    return json.loads(proc.stdout)


def valid(result):
    if not isinstance(result, dict) or result.keys() != {"signals", "issues"}:
        return False
    signals, issues = result["signals"], result["issues"]
    return (isinstance(issues, list) and all(isinstance(x, str) and x in PROBE_CODES for x in issues)
            and isinstance(signals, dict) and signals.keys() == frame_signals.CODES.keys()
            and all(isinstance(v, str) and v in frame_signals.CODES[k] for k, v in signals.items()))


def receipt(key, result):
    return encode(dict(version=SCHEMA, key=key, result=result, checksum=digest([key, result])))


def read(path, key):
    data = path.read_bytes()
    doc = json.loads(data)
    if not isinstance(doc, dict) or not valid(doc.get("result")) or data != receipt(key, doc["result"]):
        raise ValueError("Invalid automatic visual cache. Hold for reconciliation")
    return doc["result"]


def persist(directory, cap, key, result):
    # Called only while discovery.private_directory holds the pipeline lock.
    path = directory / f"visual-{key}.json"
    data = receipt(key, result)
    if sum(p.stat().st_size for p in directory.iterdir()) + len(data) > cap:
        return False
    pending = directory / ".visual.pending"
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if pending.read_bytes() != data or path.exists():
        raise ValueError("Ambiguous automatic visual cache write")
    os.replace(pending, path)
    if read(path, key) != result:
        raise ValueError("Visual cache readback failed")
    return True


def eligibility(item, original):
    check = item["visual"]
    if check["status"] == "verified":
        return "trusted"
    if check["status"] not in ("missing", "stale") or not check.get("recheck"):
        return "held"
    allowed = {"missing visual check", "speech or visual evidence missing", check["reason"]}
    # OF-008 combines failures and source drift in one message. Prove the
    # old check actually passed on this exact interval before relaxing it.
    seen = original.get("seen")
    if check["status"] == "stale" and seen:
        prior = visual_evidence.evaluate(original, seen.get("media"), seen.get("policy"), seen.get("analyzer"), [])
        if prior["status"] != "verified":
            return "held"
        allowed.add("failed or stale visual check")
    return "held" if any(issue not in allowed for issue in item["issues"]) else None


def priority(result):
    signals = result["signals"]
    if result["issues"]:
        return "inspect_playback"
    if (signals["visibility"] != "face_visible" or signals["framing"] != "framed"
            or signals["focus"] != "central_subject" or signals["obstruction"] != "landmarks_visible"):
        return "inspect_picture"
    if signals["speech"] != "likely_speaking" or signals["role"] == "role_uncertain":
        return "inspect_speaker"
    return "inspect_context"


def _identity(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def apply(report, bundle, source, directory, words, initial_identity):
    """Attach machine findings only. Never feed them to the OF-009 visual gate."""
    counts = dict(fresh=0, reused=0, held=0, trusted=0, unavailable=0, deferred=0)
    sha = bundle["source_hash"]
    pending = {}
    tools = fingerprint()
    attempts = 0
    live = bundle["live"]
    originals = {row.get("id"): row for group in ("candidates", "banked") for row in live.get(group) or []}
    for item in report["historical"] + report["suggestions"]:
        status = eligibility(item, originals.get(item["id"], {}))
        if status:
            counts[status] += 1
            item["automatic"] = {"status": status}
            continue
        a, b = item["start"], item["end"]
        timing = [dict(start=w["start"], end=w["end"]) for w in words
                  if a <= w["start"] < w["end"] <= b and w["w"].strip()
                  and not w["w"].strip().startswith("[")]
        role = "exchange" if "exchange" in item["tags"] or "question" in item else "talking"
        key = digest([sha, a, b, timing, role, bundle["policy"], bundle["analyzer"], tools])
        path = directory / f"visual-{key}.json"
        if not timing or not tools:
            counts["unavailable"] += 1
            item["automatic"] = dict(status="unavailable", reason="no_timed_speech" if not timing else "tool_unavailable")
            continue
        if key in pending or path.exists():
            result = pending[key] if key in pending else read(path, key)
            counts["reused"] += 1
        elif attempts >= MAX_NEW:
            counts["deferred"] += 1
            item["automatic"] = dict(status="deferred", reason="batch_limit")
            continue
        else:
            attempts += 1
            try:
                sample = frame_probe.probe(source, a, b, FFMPEG)
                try:
                    result = dict(signals=assess(sample, timing, role), issues=sample["issues"])
                finally:
                    del sample
                if not valid(result):
                    raise ValueError("analysis_failed")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                reason = str(exc) if str(exc) in FAILURES else "analysis_failed"
                counts["unavailable"] += 1
                item["automatic"] = dict(status="unavailable", reason=reason)
                continue
            pending[key] = result
            counts["fresh"] += 1
        item["automatic"] = dict(status="review", priority=priority(result), **result)

    if ((pending and file_hash(source) != sha) or _identity(source) != initial_identity or fingerprint() != tools):
        raise ValueError("Source or tool changed during visual recheck. No new assessments saved")
    if pending:
        for key, result in pending.items():
            if not persist(directory, bundle["max_bytes"], key, result):
                raise ValueError("Automatic visual cache capacity exceeded. No eviction")
    report["metrics"]["automatic"] = counts
    return report


if __name__ == "__main__" and sys.argv[1:] == ["--assess"]:
    _worker()

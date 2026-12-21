"""OF-009 local snapshot discovery. No media generation or production state changes."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

import moment_index
import viewer_questions as questions
import visual_evidence as visual

ROOT = Path(__file__).resolve().parents[1]
CACHE_SCHEMA = 1


def encoded(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def checked_source(bundle, source):
    if bundle.get("offline_discovery") is not True:
        raise ValueError("Explicit offline_discovery opt-in required")
    if type(bundle["max_bytes"]) is not int or bundle["max_bytes"] <= 0:
        raise ValueError("Set a positive private storage cap")
    for field in ("policy", "analyzer"):
        if not re.fullmatch(r"[A-Za-z0-9_.:+-]{1,128}", bundle[field]):
            raise ValueError("Invalid evidence version")
    live, manifest = bundle["live"], bundle["manifest"]
    if not source.is_file():
        raise ValueError("Local recording required")
    before = source.stat()
    sha = moment_index.highlights.file_digest(source)
    if before.st_ctime_ns != source.stat().st_ctime_ns or sha != bundle["source_hash"]:
        raise ValueError("Recording changed or does not match snapshot")
    if manifest.get("source_id") != live["sid"] or manifest.get("duration_s") != live["duration_s"]:
        raise ValueError("Snapshot identity or duration conflict")
    for data in (live, manifest):
        if str(data.get("source_hash", sha)).removeprefix("sha256:") != sha:
            raise ValueError("Snapshot recording conflict")
    return sha


@contextmanager
def private_directory(pipeline, cap):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", pipeline):
        raise ValueError("Invalid pipeline name")
    path = ROOT
    for part in ("workspace", pipeline, "data", "offline-review"):
        path /= part
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Unexpected storage path")
    if path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise PermissionError("Require owner-only review directory")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for entry in path.iterdir():
            meta = entry.lstat()
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or
                    meta.st_nlink != 1 or meta.st_mode & 0o077 or "pending" in entry.name):
                raise ValueError("Unsafe or interrupted private storage. Reconcile before proceeding")
        if usage(path) > cap:
            raise ValueError("Private storage already exceeds capacity")
        yield path
    finally:
        os.close(fd)


def usage(directory):
    return sum(p.stat().st_size for p in directory.iterdir())


def scan(directory, cap, words, rows, uses, sha, profile):
    """Persist offsets and opaque references only. Reconstitute text from this exact snapshot."""
    # A visual recheck or hold update cannot change question detection.
    fields = ("id", "url", "start", "end", "ranges", "title", "transcript", "question", "answer")
    texts = [{k: item.get(k) for k in fields} for item in rows]
    dependencies = [sha, words, texts, uses, profile, hashlib.sha256(Path(questions.__file__).read_bytes()).hexdigest()]
    identity = digest(dependencies)
    path = directory / f"questions-{identity}.json"

    def read():
        raw = json.loads(path.read_bytes())
        if (not isinstance(raw, dict) or set(raw) != {"schema", "key", "checksum", "hits"}
                or type(raw["schema"]) is not int or raw["schema"] != CACHE_SCHEMA or raw.get("key") != identity or
                raw.get("checksum") != digest([identity, raw["hits"]])):
            raise ValueError("Unsupported or damaged question cache")
        return questions.restore(raw["hits"], words)

    if path.exists():
        return read(), True
    hits = questions.discover(words, rows, uses, sha, profile)
    compact = questions.compact(hits, words)
    data = encoded(dict(schema=CACHE_SCHEMA, key=identity, hits=compact, checksum=digest([identity, compact])))
    if len(data) + usage(directory) > cap:
        raise ValueError("Insufficient private storage capacity for question cache")
    pending = directory / ".questions.pending"
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(pending, path)
    restored = read()
    if restored != hits:
        raise ValueError("Question cache readback mismatch")
    return restored, False


def timed_words(manifest):
    if manifest.get("has_audio") is False:
        return []
    words = []
    for w in (manifest.get("transcript") or {}).get("words") or []:
        a, b = w.get("start"), w.get("end")
        if (not all(type(x) in (int, float) and math.isfinite(x) for x in (a, b))
                or not 0 <= a <= b <= manifest["duration_s"]):
            raise ValueError("Invalid transcript timing")
        words.append(dict(start=a, end=b, w=w.get("w") or w.get("word") or ""))
    return sorted(words, key=lambda w: w["start"])


def project(bundle, sha, directory, observations):
    live, manifest = bundle["live"], bundle["manifest"]
    policy, analyzer = bundle["policy"], bundle["analyzer"]
    uses = [item for item in bundle.get("uses", []) if item.get("sid", live["sid"]) == live["sid"]]
    uses = [dict(item, sid=live["sid"]) for item in uses]
    words = timed_words(manifest)
    rows = moment_index.build(live, manifest, uses, sha)
    candidates = (live.get("candidates") or []) + (live.get("banked") or [])
    history = [dict(old, id=c.get("id")) for c in candidates for old in c.get("history") or []]
    hits, cached = scan(directory, bundle["max_bytes"], words, rows + history, uses, sha, bundle.get("profile", {}))
    references = {questions.reference(r): r.get("id") or r.get("url") for r in [*rows, *uses]}
    historical, suggestions, overlaps = [], [], []
    statuses = Counter()

    privacy_windows = []
    for c in candidates + history:
        warnings = (c.get("acted") or {}).get("why")
        reasons = warnings if isinstance(warnings, list) else []
        if visual.privacy_hold(c) or any(visual.privacy_hold({"reason": w}) for w in reasons):
            a, b = c.get("start"), c.get("end")
            if not (all(type(x) in (int, float) for x in (a, b)) and 0 <= a < b <= live["duration_s"]):
                raise ValueError("Cannot locate a recorded privacy hold")
            privacy_windows.append((a, b))

    def evidence(c):
        a, b = c.get("start"), c.get("end")
        if (all(type(x) in (int, float) for x in (a, b))
                and any(max(a, x) < min(b, y) for x, y in privacy_windows)):
            return dict(status="failed", reason="Overlaps a recorded privacy hold")
        result = visual.evaluate(c, sha, policy, analyzer, observations)
        if result["status"] in ("missing", "stale", "unknown"):
            if (c.get("id") and all(type(x) in (int, float) for x in (a, b)) and 0 <= a < b <= live["duration_s"]):
                result["recheck"] = digest([sha, live["sid"], c["id"], a, b, policy, analyzer])
        return result

    for c, row in zip(candidates, rows):
        if c.get("kind") in ("Lift", "Voiceover idea"):
            continue
        check = evidence(c)
        statuses[check["status"]] += 1
        issues = list(row["issues"])
        # Keep every nonvisual hold. Discovery never sets a production-ready flag.
        if check["status"] == "verified" and manifest.get("has_audio") is not False and row["transcript"]:
            issues = [i for i in issues if i != "speech or visual evidence missing"]
        elif check["status"] != "verified":
            issues.append(check["reason"])
        if "conflicting timestamps" in issues or "missing or ambiguous candidate ID" in issues:
            check.pop("recheck", None)
        historical.append(dict(id=row["id"], title=row["title"], start=row["start"], end=row["end"],
                               banked=row["banked"], reason=row["reason"], uses=row["uses"], visual=check,
                               issues=issues, tags=row["tags"]))

    for hit in hits:
        check = evidence(hit)
        item = dict(hit, visual=check)
        if check["status"] != "missing":
            item["issues"] = [i for i in hit["issues"] if i != "missing visual check"]
            if check["status"] != "verified":
                item["issues"].append(check["reason"])
        start, _, end = hit["indices"]
        item["context"] = dict(before=[w["w"] for w in words[max(0, start-6):start]],
                               after=[w["w"] for w in words[end+1:end+7]])
        if hit["references"]:
            check.pop("recheck", None)
            item["references"] = [references.get(ref) or ref for ref in hit["references"]]
            overlaps.append(item)
        else:
            suggestions.append(item)
    metrics = dict(historical_spoken=len(historical), checks=dict(statuses),
                   new_questions=len(suggestions), overlaps=len(overlaps), cache_hit=cached)
    return dict(sid=live["sid"], historical=historical, suggestions=suggestions, overlaps=overlaps, metrics=metrics)


def discover(bundle, source, pipeline, observation=None):
    """An optional observation must target the exact recheck previously shown to the reviewer."""
    automatic = bundle.get("automatic_visual_recheck") is True
    if automatic:
        import auto_recheck
        identity = auto_recheck._identity(source)
    sha = checked_source(bundle, source)
    cap = bundle["max_bytes"]
    with private_directory(pipeline, cap) as directory:
        report = project(bundle, sha, directory, visual.load(directory, cap))
        if observation is None:
            if automatic:
                return auto_recheck.apply(report, bundle, source, directory, timed_words(bundle["manifest"]), identity)
            return report
        token = observation.get("recheck")
        matches = [item for group in ("historical", "suggestions") for item in report[group]
                   if token and item["visual"].get("recheck") == token]
        if len(matches) != 1:
            raise ValueError("Unknown, resolved, or ambiguous recheck")
        row = matches[0]
        record = visual.human(row["start"], row["end"], sha, bundle["policy"], bundle["analyzer"],
                              on_camera=observation["on_camera"], focus=observation["focus"],
                              private_chat=observation["private_chat"])
        visual.append(directory, cap, record)
        return project(bundle, sha, directory, visual.load(directory, cap))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pipeline")
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("recording", type=Path)
    parser.add_argument("--recheck")
    parser.add_argument("--on-camera", choices=("yes", "no"))
    parser.add_argument("--focus", choices=("him", "exchange", "other"))
    parser.add_argument("--private-chat", choices=("yes", "no"))
    args = parser.parse_args()
    answers = (args.recheck, args.on_camera, args.focus, args.private_chat)
    if any(answers) and not all(answers):
        parser.error("Supply the exact recheck and all three visual outcomes together")
    observation = None
    if all(answers):
        observation = dict(recheck=args.recheck, on_camera=args.on_camera == "yes", focus=args.focus,
                           private_chat=args.private_chat == "yes")
    snapshot = json.loads(args.snapshot.read_bytes())
    report = discover(snapshot, args.recording, args.pipeline, observation)
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()

"""One immutable private proof option. Inputs and outputs are JSON, with no service calls.

The caller owns trusted packet history, reviewer identity and simulated comment provenance.
A private proof can never stand in for release approval.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import math
import re

import common
import script


CHECK_VERSION = 1


def _time(x):
    return type(x) in (int, float) and math.isfinite(x)


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and chr(0) not in value


def _validate(row, plan):
    if not isinstance(plan, dict):
        raise ValueError("Expected an edit object")
    out = dict(format=row["purpose"], audio="source", crop="source", transition="cut",
               ranges=row.get("ranges", [[row["start"], row["end"]]]), overlays=[], captions=[])
    extra = plan.keys() - out.keys() - {"context", "payoff", "framing_ok", "freeze_free", "caption_ok", "copy"}
    if extra:
        raise ValueError(f"Unsupported edit fields: {sorted(extra)}")
    out.update({k: v for k, v in plan.items() if k != "copy"})
    if out["audio"] not in ("source", "mute") or out["crop"] != "source" or out["transition"] != "cut":
        raise ValueError("Unsupported audio, crop or transition")
    if out["format"] not in ("set", "exchange", "answer", "voiceover"):
        raise ValueError("Unsupported format")
    if out["format"] != row["purpose"] and out["format"] != "voiceover":
        raise ValueError("Format does not match selected moment")
    if not isinstance(out["ranges"], list) or not out["ranges"]:
        raise ValueError("Missing ranges")
    duration, last = 0, row["start"]
    for pair in out["ranges"]:
        if not (isinstance(pair, list) and len(pair) == 2 and all(map(_time, pair))
                and last <= pair[0] < pair[1] <= row["end"] and pair[1] - pair[0] >= 0.1):
            raise ValueError("Invalid or overlapping source ranges")
        if not any(a <= pair[0] and pair[1] <= b for a, b in row.get("ranges", [[row["start"], row["end"]]])):
            raise ValueError("Range includes footage outside reviewed excerpts")
        duration += pair[1] - pair[0]
        last = pair[1]
    for lane in ("overlays", "captions"):
        last = 0
        if not isinstance(out[lane], list):
            raise ValueError(f"Invalid {lane}")
        for item in out[lane]:
            if not (isinstance(item, dict) and item.keys() == {"start", "end", "text"}
                    and _text(item["text"]) and _time(item["start"]) and _time(item["end"])
                    and last <= item["start"] < item["end"] <= round(duration, 9)):
                raise ValueError(f"Invalid or overlapping {lane}")
            last = item["end"]
    return deepcopy(out)


def _words(text):
    return re.findall(r"\w+", text.casefold())


def _caption_error(captions, speech):
    for item in captions:
        heard = " ".join(w for start, end, w in speech if start < item["end"] and end > item["start"])
        if not _words(heard) or _words(heard) != _words(item["text"]):
            return "Check caption against timed words or supply a corrected transcript"
    return None


def _checks(row, p, cache):
    """One cache entry per independent question. Reuse neighboring joins across revisions."""
    results = {}

    def check(name, dependencies, run):
        key = common.digest([CHECK_VERSION, row.get("tools"), row.get("source_hash"), name, dependencies])
        if key not in cache:
            cache[key] = run()
        results[name] = cache[key]

    ranges = p["ranges"]
    words = row.get("words") or []
    elapsed = 0
    speech = []
    for i, (start, end) in enumerate(ranges):
        # A single source shot has no opener or b-roll. Use the existing full-take
        # preflight and render_plan timeline on its bounded, zero-based interval.
        length = end - start
        check(f"shot {i}", length, lambda: script.preflight(
            {"min_clip_s": 0.1}, {"mode": "full_take", "scenes": []}, {"duration_s": length})[0])
        speech.extend([elapsed + w["start"] - start, elapsed + w["end"] - start, w["w"]]
                      for w in words if w["start"] >= start and w["end"] <= end)
        elapsed += length

    for i in range(len(ranges) + 1):
        sides = ranges[max(0, i - 1):i + 1]
        edges = ([ranges[i-1][1]] if i else []) + ([ranges[i][0]] if i < len(ranges) else [])
        near = [w for w in words if any(w["start"] <= t <= w["end"] for t in edges)]
        check(f"word boundary {i}", [sides, near, p["audio"]], lambda:
              "Cut inside a spoken word" if p["audio"] != "mute" and any(
                  w["start"] < t < w["end"] for w in near for t in edges) else None)

    check("framing", [ranges, p["crop"], p["overlays"], p["captions"], p.get("framing_ok")],
          lambda: None if p.get("framing_ok") is True else "Confirm framing and visibility")
    check("freeze", [ranges, p.get("freeze_free")],
          lambda: None if p.get("freeze_free") is True else "Confirm continuous motion")
    if p["captions"]:
        check("captions", [p["captions"], speech, p.get("caption_ok")],
              lambda: _caption_error(p["captions"], speech) or (
                  None if p.get("caption_ok") is True else "Confirm caption accuracy"))

    if row["purpose"] == "set" and (row.get("full_set") is not True or ranges != [[row["start"], row["end"]]]):
        results["set"] = "Keep one verified uninterrupted full set"
    if p["format"] != "set" and (not speech or p["audio"] != "source"):
        results["audio"] = "Retain audible speech"
    if p["format"] == "exchange" and not _text(p.get("context")):
        results["context"] = "Confirm the exchange retains context"
    if p["format"] == "voiceover" and not _text(p.get("payoff")):
        results["payoff"] = "Identify the instructional payoff"
    return results


def _seal(body):
    digest = common.digest(body)
    return dict(body, digest=digest, code=script.approval_code(body["id"], body["version"], digest))


def prepare(row, plan, previous, cache):
    """Create a new version only when the reviewed inputs or outcomes changed."""
    if previous is not None and (previous.get("id") != row["id"] or
                                 _seal({k: v for k, v in previous.items() if k not in ("digest", "code")}) != previous):
        raise ValueError("Invalid prior version")
    p = _validate(row, {} if plan is None else plan)
    checks = _checks(row, p, cache)
    issues = [v for k, v in checks.items() if v and not k.startswith("shot ")]
    if plan is None:
        issues.append("Awaiting reviewer edit plan")
    if row.get("ready") is not True or row.get("banked") is not False:
        issues.append("Moment is not ready")
    if not all(row.get(k) for k in ("source_hash", "preview_hash", "tools")):
        issues.append("Missing media or tool evidence")
    body = dict(id=row["id"], candidate=deepcopy(row), plan=p, checks=checks, issues=issues,
                check_version=CHECK_VERSION)
    if previous and all(common.digest(previous[k]) == common.digest(v) for k, v in body.items()):
        return deepcopy(previous)
    changes = {}
    if previous:
        for group in ("candidate", "plan", "checks"):
            before, after = previous[group], body[group]
            for field in sorted(before.keys() | after.keys()):
                if common.digest(before.get(field)) != common.digest(after.get(field)):
                    changes[f"{group}.{field}"] = dict(before=before.get(field), after=after.get(field))
    body.update(changes=deepcopy(changes), version=previous["version"] + 1 if previous else 1,
                posted_at=datetime.now(timezone.utc).isoformat())
    return _seal(body)


def _stamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing approval timing")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Approval requires timezone")
    return dt


def authorize(packet, row, plan, approval, reviewer, cache):
    """Require the current stored option and a later exact simulated reviewer comment."""
    if prepare(row, plan, packet, cache) != packet or packet["issues"]:
        raise ValueError("Blocked or changed option requires review")
    if not (_text(reviewer) and isinstance(approval, dict) and approval.get("account") == reviewer
            and approval.get("digest") == packet["digest"]
            and approval.get("text") == script.approval_line(packet["version"], packet["code"])
            and _stamp(packet["posted_at"]) < _stamp(approval.get("created_at")) <= datetime.now(timezone.utc)):
        raise ValueError("Missing, stale or unauthorized approval")
    return deepcopy(packet["plan"])

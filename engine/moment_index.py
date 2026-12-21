"""Read-only index over one snapshot of live.step_find and its cached observations.

Seconds are absolute on the original live. A reference is another proposed
start/end for this same candidate version. Uses are separately recorded
editorial history (sid plus id or interval, status and url), never approvals.
"""
from __future__ import annotations

import itertools
import math
import re
from collections import Counter

import live as highlights


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _ranges(c, duration, issues):
    a, b = c.get("start"), c.get("end")
    if not (_number(a) and _number(b) and 0 <= a < b <= duration):
        issues.append("missing or out-of-bounds source interval")
        return []
    cursor = a
    for trim in c.get("trims") or []:
        x, y = trim.get("from"), trim.get("to")
        if not (_number(x) and _number(y) and cursor < x < y < b):
            issues.append("invalid or overlapping trims")
            return []
        cursor = y
    kept = highlights.keep_ranges(c)
    if len(kept) != len(c.get("trims") or []) + 1:
        issues.append("trim would drop a source fragment")
        return []
    if any(y - x < 0.1 for x, y in kept):
        issues.append("segment shorter than review minimum")
    return [list(pair) for pair in kept]


def _complete(c, checked):
    if not checked or c.get("trims") or type(checked.get("reps")) is not int:
        return False
    if checked.get("continuous") is not True or checked.get("in_frame") is not True:
        return False
    if highlights.set_verdict(checked, 1):
        return False
    start = checked["setup_at"]
    reps = checked.get("rep_ends") or []
    if not _number(start) or not all(map(_number, reps)):
        return False
    end = checked.get("end_at")
    if end is None:
        end = max(reps)
    return (_number(end) and c["start"] <= start < end <= c["end"]
            and all(start < t <= end for t in reps))


def _uses(c, ranges, history):
    result = {"confirmed": [], "proposed": [], "unknown": []}
    for item in history:
        a, b = item.get("start"), item.get("end")
        overlap = (_number(a) and _number(b) and
                   any(max(a, x) < min(b, y) for x, y in ranges))
        if overlap or (item.get("id") and c.get("id") == item["id"]):
            status = item.get("status")
            result[status if status in result else "unknown"].append(dict(item))
    # Rework preserves handled records across versions. A card proves a proposal only.
    cards = [(f"handled.{key}", record.get("card")) for key, record in (c.get("handled") or {}).items()]
    cards.append(("acted", (c.get("acted") or {}).get("card")))
    for source, card in cards:
        if card and not any(x.get("url") == card for group in result.values() for x in group):
            result["proposed"].append({"url": card, "source": source + ".card"})
    return result


def _bank(c, listed):
    """live.rework retains both acted and handled, but only handled is versioned."""
    version = c.get("version") or 1
    act = c.get("acted") or {}
    decisions = {k: v for k, v in (c.get("handled") or {}).items()
                 if v.get("result") in ("banked", "banked by production")}
    current = [decisions[k] for k in (f"{version}:Bank", f"{version}:Keep") if k in decisions]
    # Use acted alone when the original decision ledger is absent.
    if act.get("result") == "banked" and (current or not decisions):
        current.append(act)
    reason = c.get("reason") or next((v.get("reason") or v.get("why") for v in current
                                      if v.get("reason") or v.get("why")), None)
    return listed or bool(current or reason), reason


def _hash(value):
    return str(value).removeprefix("sha256:")


def build(live: dict, manifest: dict, uses: list, source_hash: str) -> list[dict]:
    sid, duration = live["sid"], live["duration_s"]
    if not sid or not _number(duration) or duration <= 0 or not source_hash:
        raise ValueError("missing source identity or duration")
    common = []
    if manifest.get("source_id", sid) != sid or manifest.get("duration_s", duration) != duration:
        common.append("manifest identity or duration conflict")
    if any(_hash(src.get("source_hash", source_hash)) != _hash(source_hash) for src in (live, manifest)):
        common.append("recording hash conflict")
    words = []
    for w in (manifest.get("transcript") or {}).get("words") or []:
        start, end = w.get("start"), w.get("end")
        if not (_number(start) and _number(end) and 0 <= start <= end <= duration):
            common.append("invalid transcript timestamp")
            break
        words.append(dict(start=start, end=end, w=w.get("w") or w.get("word") or ""))
    words.sort(key=lambda w: w["start"])
    history = [u for u in uses if u.get("sid") == sid]
    candidates = [(c, False) for c in live.get("candidates") or []]
    candidates.extend((c, True) for c in live.get("banked") or [])
    # Partial imports can omit a checked stretch. Keep it discoverable, never promote it.
    known = {c.get("set") for c, _ in candidates}
    sets = live.get("sets") or {}
    for s in sets.values():
        n = s.get("n")
        if n and n not in known:
            candidates.append((dict(id=f"overlooked-{n}", set=n, kind="Lift", overlooked=True,
                                    start=s.get("from"), end=s.get("to"), title=s.get("exercise")), False))
    ids = Counter(c.get("id") for c, _ in candidates)
    rows = []
    for c, banked in candidates:
        issues = common.copy()
        cid, a, b = c.get("id"), c.get("start"), c.get("end")
        if not isinstance(cid, str) or not cid.strip() or ids[cid] != 1:
            issues.append("missing or ambiguous candidate ID")
        ranges = _ranges(c, duration, issues)
        seen, evidence = c.get("seen") or {}, c.get("evidence") or {}
        if evidence.get("why"):
            issues.append(str(evidence["why"]))
        refs = [[r.get("start"), r.get("end")] for r in c.get("references") or []]
        refs.extend(s.get("range") for s in (seen, evidence) if s)
        if any(ref != [a, b] for ref in refs):
            issues.append("conflicting timestamps")
        if seen and (seen.get("ok") is not True or _hash(seen.get("media")) != _hash(source_hash)):
            issues.append("failed or stale visual check")
        act = c.get("acted") or {}
        banked, reason = _bank(c, banked)
        if act.get("result") == "blocked" or c.get("overlooked"):
            issues.append("needs human review")
        # A later revision can restore an interior trim. Keep its words for caption QA.
        source_words = [w for w in words if ranges and w["start"] < b and w["end"] > a]
        selected = [w for w in source_words if any(w["start"] < y and w["end"] > x for x, y in ranges)]
        transcript = " ".join(w["w"] for w in selected).strip()
        if any(w["start"] < t < w["end"] for w in selected for pair in ranges for t in pair):
            issues.append("word crosses cut")
        kind = c.get("kind")
        purpose = c.get("purpose") or {"Lift": "set", "Q&A": "exchange", "Insight": "answer"}.get(kind, "other")
        checked = sets.get(str(int(c["set"]) - 1)) if _number(c.get("set")) else None
        full = bool(kind == "Lift" and ranges and _complete(c, checked))
        if checked and _hash(checked.get("source_hash", source_hash)) != _hash(source_hash):
            issues.append("stale set evidence")
        if kind == "Lift" or purpose == "set":
            if not full or purpose != "set" or checked.get("n", c["set"]) != c["set"]:
                issues.append("complete continuous set not verified")
        elif not transcript or not seen or manifest.get("has_audio") is False:
            issues.append("speech or visual evidence missing")
        uses_for_row = _uses(c, ranges, history)
        title = c.get("title") or ""
        reaction = c.get("reaction")
        tags = [purpose, kind, c.get("topic"), c.get("exercise") or (checked or {}).get("exercise")]
        if full:
            tags.append("full set")
        if reaction is True or (isinstance(reaction, str) and reaction.casefold() not in ("unknown", "none", "no", "")):
            tags.append("reaction")
        if banked:
            tags.append("banked")
        if c.get("overlooked"):
            tags.append("overlooked")
        tags.extend(c.get("tags") or [])
        # Keep absolute boundaries alongside offsets into the proposed joined cut.
        mapping = []
        offset = 0.0
        for x, y in ranges:
            mapping.append({"source": [x, y], "cut": [offset, offset + (y - x)]})
            offset += y - x
        visible = not issues and (full or (seen and seen.get("ok") is True))
        rows.append(dict(mapping=mapping, inventory_id=live.get("drive_id"), sid=sid, id=cid,
                         version=c.get("version", 1), source_hash=source_hash,
                         title=title, start=a, end=b, ranges=ranges, references=refs, words=source_words,
                         transcript=transcript, tags=list(dict.fromkeys(t for t in tags if t)),
                         purpose=purpose, full_set=full, banked=banked, reason=reason,
                         uses=uses_for_row, ready=not banked and not issues, issues=issues,
                         evidence=dict(provenance={"speech": "manifest.transcript.words", "topic": "candidate",
                                                   "noise": "candidate", "reaction": "candidate"},
                                       visible=["creator"] if visible else ["unknown"],
                                       others="other" if c.get("others") else "unknown",
                                       speech="transcribed" if transcript else "unknown",
                                       noise=c.get("noise", "unknown"), reaction=c.get("reaction", "unknown"),
                                       topic=c.get("topic") or title or "unknown",
                                       source="live.sets" if checked else "live.candidates.seen" if seen else "unverified",
                                       confidence="review" if issues else "checked",
                                       digest=evidence.get("digest"))))
    return rows


# Small, explicit vocabulary. Never infer a reaction from the subject alone.
_GROUPS = ("exchange conversation discussion dialogue", "answer reply response",
           "choose choosing pick picking select selecting", "weight weights load",
           "full complete continuous", "reaction reactions laugh laughing smile smiling")
_ALIAS = {word: group.split()[0] for group in _GROUPS for word in group.split()}
_STOP = set("a an the with about on for of to in and good actual".split())


def _terms(text):
    return {_ALIAS.get(t, t) for t in re.findall(r"\w+", text.casefold()) if t not in _STOP}


def search(rows: list, query: str) -> list:
    """AND across meaningful terms. Include held hits with their reasons."""
    terms = _terms(query)
    return [r for r in rows if terms <= _terms(" ".join([*r["tags"], r["title"], r["transcript"]]))]


def select(rows: list) -> list:
    """Maximize distinct purposes first; prefer fresh material when coverage ties."""
    groups = [[r for r in rows if r["purpose"] == p and r["ready"]]
              for p in ("set", "exchange", "answer")]
    best, score = [], (0, 0)
    for options in itertools.product(*(group + [None] for group in groups)):
        picks = [r for r in options if r]
        rank = len(picks), -sum(bool(r["uses"]["confirmed"]) for r in picks)
        if rank > score and not any(highlights.overlap(a, b) > 0 for a, b in itertools.combinations(picks, 2)):
            best, score = picks, rank
    return best

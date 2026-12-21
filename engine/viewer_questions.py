"""Offline spoken question discovery. Input words are in original recording time.

No speaker diarization is inferred. A viewer attribution and a recognizable
question boundary are required. A hit is a review suggestion, never a clip.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from bisect import bisect_right

_CUE = (r"(?:one of you(?: guys| all)?|you(?: guys)?|some(?:one|body)(?: in (?:the )?(?:chat|comments))?|"
        r"(?:a |the )?(?:viewer|follower)|chat) (?:just )?(?:asked|asks|is asking)(?: me)?"
        r"|i (?:get|got) asked(?: a lot)?|(?:a |another )?question (?:from|in) (?:the )?(?:chat|a viewer)")
_QUESTION = re.compile(r"^(?:how|what|when|where|why|who|which|is|are|can|could|do|did|does|should|would|if|whether|will|have)\b")
_INTERRUPT = re.compile(r"\b(?:hold on|hang on|wait a (?:second|minute)|gotta go|next question|be right back|one second)\b")
_BLANK = re.compile(r"\b(?:blank[_ ]audio|silence|inaudible|no[_ ]speech)\b|\[(?:music|noise)\]", re.I)
_END = re.compile(r'''[.!?？。！]["'”’)]*$''')
_Q = re.compile(r'''[?？]["'”’)]*$''')
_ALIAS = {"weights": "weight", "load": "weight", "choose": "pick", "choosing": "pick", "picking": "pick",
          "select": "pick", "selecting": "pick", "sets": "set", "reps": "rep", "exercises": "exercise"}
_STOP = set("a an the of to about i do did does you your me my it is are can if should would on with for".split())
_FLAGS = ("uncertain question boundary", "uncertain ending", "possible interruption")
_ID = re.compile(r"Q-[a-f0-9]{24}")
_REF = re.compile(r"(?:Q|ref)-[a-f0-9]{24}")


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def reference(record):
    """Stable opaque alias for a snapshot record, including records without IDs."""
    identity = record.get("id") or record.get("url") or json.dumps(record, sort_keys=True)
    return "ref-" + _digest(str(identity))


def _norm(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def _text(word):
    return (word.get("w") or word.get("word") or "").strip()


def _time(n):
    return type(n) in (int, float) and math.isfinite(n)


def _pattern(profile):
    extra = [_norm(c) for c in profile.get("viewer_cues", []) if _norm(c)]
    return r"\b(?:" + "|".join([_CUE, *map(re.escape, extra)]) + r")\b"


def _cues(words, pattern):
    # Locate multi-word cues even when the transcript splits off punctuation.
    pieces, offsets = [], []
    pos = 0
    for word in words:
        token = _norm(_text(word))
        offsets.append(pos)
        if token:
            pieces.append(token)
            pos += len(token) + 1
    return [(bisect_right(offsets, match.start()) - 1, bisect_right(offsets, match.end() - 1) - 1)
            for match in re.finditer(pattern, " ".join(pieces))]


def _question_end(words, cue_end, stop):
    # Prefer actual punctuation. In unpunctuated speech accept a pause only
    # after a question-shaped clause. Never split inside a timed word.
    for i in range(cue_end, stop):
        token = _text(words[i])
        phrase = _norm(" ".join(_text(w) for w in words[cue_end + 1:i + 1]))
        if _Q.search(token):
            if len(phrase.split()) >= 2 or (i == cue_end and "?" in token and len(_norm(token).split()) >= 5):
                return i
            return None
        gap = words[i + 1]["start"] - words[i]["end"] if i + 1 < stop else 0
        if gap > 3:
            return None
        if phrase and (_END.search(token) or gap >= 0.65):
            if _QUESTION.match(phrase) and len(phrase.split()) >= 3:
                return i
            if _END.search(token):
                return None
    return None


def _span(words, start, cue_end, stop):
    stop = min(stop, start + 140)
    end = _question_end(words, cue_end, min(stop, cue_end + 36))
    if end is None or end + 1 >= stop:
        return None
    answer_start = end + 1
    flags = set()
    if not _Q.search(_text(words[end])):
        flags.add(0)
    last, complete, sentences = end, end, 0
    for i in range(answer_start, stop):
        token = _text(words[i])
        if words[i]["start"] - words[i - 1]["end"] > 3 or words[i]["end"] - words[start]["start"] > 75:
            break
        answer = _norm(" ".join(_text(w) for w in words[answer_start:i + 1]))
        if _INTERRUPT.search(answer) or _Q.search(token):
            last = complete
            flags.add(2)
            break
        last = i
        if _END.search(token):
            complete = i
            sentences += 1
            if sentences >= 2:
                break
    if last == end:
        return None
    answer = _norm(" ".join(_text(w) for w in words[answer_start:last + 1]))
    if answer in {"hold on", "next question", "wait", "nevermind", "never mind", "inaudible", "music", "silence"}:
        return None
    if not answer or not (set(answer.split()) - {"uh", "um", "hmm", "you", "know", "i", "well", "so", "yeah"}):
        return None
    if not _END.search(_text(words[last])) or _text(words[last]).endswith(("...", "…")):
        flags.add(1)
    if 2 in flags and (1 in flags or len(answer.split()) < 3):
        return None
    if _BLANK.search(" ".join(_text(w) for w in words[start:last + 1])):
        return None
    return [start, end, last], sorted(flags)


def _format(words, indices, flags, uid, refs):
    start, middle, last = indices
    question = " ".join(_text(w) for w in words[start:middle + 1])
    answer = " ".join(_text(w) for w in words[middle + 1:last + 1])
    tags = ["viewer question", "answer"]
    tags.extend(t for t in _norm(question).split() if t not in _STOP and t not in
                {"one", "asked", "asks", "asking", "guys", "someone", "somebody", "viewer", "chat"})
    return dict(id=uid, start=words[start]["start"], end=words[last]["end"], indices=indices,
                question=question, answer=answer, tags=list(dict.fromkeys(tags)),
                issues=["missing visual check", *(_FLAGS[i] for i in flags)],
                references=refs, ready=False)


def _overlaps(hit, rec, aliases, cues):
    if hit["id"] == rec.get("id"):
        return True
    for a, b in [[rec.get("start"), rec.get("end")], *(rec.get("ranges") or [])]:
        if _time(a) and _time(b) and max(hit["start"], a) < min(hit["end"], b):
            return True

    def wording(text):
        # Preserve the shape of short questions, e.g. "do I do X" vs "I do X".
        stripped = re.sub(cues, " ", _norm(text))
        return ["i" if t == "you" else aliases.get(t, t) for t in stripped.split()]

    def terms(text):
        return [t for t in wording(text) if t not in _STOP]

    def contains(tokens, phrase):
        return any(tokens[i:i + len(phrase)] == phrase for i in range(len(tokens) - len(phrase) + 1))

    phrase = wording(hit["question"])
    query = terms(hit["question"])
    body = terms(hit["answer"])
    for key in ("question", "title", "transcript", "answer"):
        text = rec.get(key) or ""
        other = terms(text)
        if len(query) >= 2 and set(query) == set(other):
            return True
        if query and key == "question" and phrase == wording(text):
            return True
        if query and len(phrase) >= 3 and contains(wording(text), phrase):
            return True
        # Disjoint intervals require local wording, not a bag of common words
        # scattered across a long transcript mentioning the same topic.
        if len(query) >= 2 and contains(other, query) and len(set(body) & set(other)) >= 2:
            return True
        if len(body) >= 5 and contains(other, body):
            return True
    return False


def discover(words, rows, uses, source_hash, profile):
    """One live per call. Rows and uses must be scoped to that recording."""
    if not source_hash:
        raise ValueError("missing recording hash")
    if any(not (_time(w.get("start")) and _time(w.get("end")) and 0 <= w["start"] <= w["end"])
           for w in words) or any(a["end"] > b["start"] + 1e-6 for a, b in zip(words, words[1:])):
        raise ValueError("invalid or overlapping transcript timing")
    aliases = _ALIAS.copy()
    for term, variants in profile.get("synonyms", {}).items():
        for alias in variants:
            aliases[_norm(alias)] = _norm(term)
    pattern = _pattern(profile)
    cues = _cues(words, pattern)
    hits = []
    for n, (start, cue_end) in enumerate(cues):
        stop = cues[n + 1][0] if n + 1 < len(cues) else len(words)
        span = _span(words, start, cue_end, stop)
        if not span:
            continue
        indices, flags = span
        a, b = words[start]["start"], words[indices[-1]]["end"]
        if b <= a:
            continue
        uid = "Q-" + _digest(f"{source_hash}:{float(a)}:{float(b)}")
        hit = _format(words, indices, flags, uid, [])
        refs = [reference(r) for r in itertools.chain(rows, uses) if _overlaps(hit, r, aliases, pattern)]
        refs.extend(r["id"] for r in hits if _overlaps(hit, r, aliases, pattern))
        hit["references"] = list(dict.fromkeys(refs))
        hits.append(hit)
    return hits


def compact(hits, words):
    """Only offsets, opaque IDs and fixed codes enter the caller's digest-bound cache."""
    records = [dict(id=h["id"], indices=h["indices"], flags=[_FLAGS.index(x) for x in h["issues"][1:]],
                    references=h["references"]) for h in hits]
    if restore(records, words) != hits:
        raise ValueError("inconsistent question metadata")
    return records


def restore(compact_hits, words):
    hits = []
    if not isinstance(compact_hits, list):
        raise ValueError("invalid question list")
    for rec in compact_hits:
        if not isinstance(rec, dict) or set(rec) != {"id", "indices", "flags", "references"}:
            raise ValueError("invalid question record")
        indices, flags, uid, refs = (rec[k] for k in ("indices", "flags", "id", "references"))
        if not (isinstance(indices, list) and len(indices) == 3 and all(type(i) is int for i in indices)
                and 0 <= indices[0] <= indices[1] < indices[2] < len(words)
                and isinstance(flags, list) and all(type(f) is int and 0 <= f < len(_FLAGS) for f in flags)
                and isinstance(uid, str) and _ID.fullmatch(uid) and isinstance(refs, list)
                and all(isinstance(r, str) and _REF.fullmatch(r) for r in refs)):
            raise ValueError("invalid question metadata")
        hits.append(_format(words, indices, flags, uid, refs))
    return hits

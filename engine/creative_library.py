#!/usr/bin/env python3
"""OF-032: a private, per-pipeline library of the reviewer's creative hypotheses and the outcome evidence behind them.

It validates, versions and summarizes records. It scores nothing, judges nothing and calls no model or service: what a
pattern says, and whether to reuse or retire it, is the reviewer's. Requests reach it through dot_requests.py only.

Evidence: <data>/creative-learning/initial-review-YYYY-MM-DD.json (reviewed snapshots; only read, never changed).
Versions: <data>/creative-learning/patterns.db (only added to).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
from datetime import date
from pathlib import Path

OPERATIONS = ("creative-patterns", "creative-pattern-review")
READ, REVIEW = OPERATIONS
ACTIONS = {"propose": "proposed", "revise": "proposed", "reuse": "reuse", "observe": "observe", "retire": "retired"}
CONFIDENCE = ("low", "medium", "high")
TEXT = {"Hypothesis": "hypothesis", "Audience": "audience", "Format": "format", "Suggestion": "suggestion",
        "Confounders": "confounders", "Checks": "quality_checks", "Cost": "cost"}
FIELDS = {READ: ("Pattern", "Version", "Evidence"),
          REVIEW: ("Pattern", "Action", "Version", "Reason", "Confidence", "Evidence", "Untested", *TEXT)}
LINE = re.compile(r"^([A-Za-z]+):[ ]*(.*?)[ ]*$")
PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,80}")
REF = re.compile(r"([A-Za-z0-9_.#-]{1,80})@([A-Za-z0-9_.-]{1,40})(?::([0-9a-f]{12,64}))?")
EVIDENCE_FILE = re.compile(r"initial-review-\d{4}-\d{2}-\d{2}\.json")
MAX_FILES, MAX_BYTES, MAX_REFS = 20, 2_000_000, 30
INPUT_MAX, STORED_MAX = 800, 1500
METRICS = {"tiktok": ("duration_s", "views", "likes", "comments", "shares", "saves", "reach", "completion_raw",
                      "watch_total_s", "average_watch_s", "for_you_raw"),
           "youtube": ("views", "likes", "comments", "shares", "watch_minutes", "average_watch_s")}
CAVEAT = ("Totals are accumulated over unequal windows and different view counts: not a controlled comparison, and no "
          "verified or predicted performance.")


class Refused(Exception):
    """Something the reviewer has to change before this can be read or recorded. The words are safe for the row."""


class Unreadable(Exception):
    """The private evidence or store can't be trusted as it is."""


# ---------- the request's fields ----------

def fields(kind: str, details: str, reply: str, marker: re.Pattern) -> tuple[dict, list[str]]:
    """The explicit "Key: value" lines. Details may hold only those (and the request line); a Reply may say anything,
    and only its field lines count, correcting the Details."""
    got, bad = {}, []
    for block, where in ((details, "Details"), (reply, "Reply")):
        seen: dict = {}
        for line in block.split("\n"):
            text = line.strip(" ")
            m = LINE.match(text)
            if m and m[1] in FIELDS[kind]:
                seen.setdefault(m[1], []).append(m[2])
            elif text and where == "Details" and not marker.match(text):
                bad.append(f"Details may hold only these lines: {', '.join(f'{k}:' for k in FIELDS[kind])}")
        for k, values in seen.items():
            if len(values) > 1:
                bad.append(f"{where} has more than one {k} line")
            elif not values[0]:
                bad.append(f"{k} is empty")
            elif len(values[0]) > INPUT_MAX:
                bad.append(f"{k} is longer than {INPUT_MAX} characters")
            else:
                got[k] = values[0]
    return got, list(dict.fromkeys(bad))


# ---------- evidence (read only) ----------

def _clean(value, limit: int = STORED_MAX) -> str:
    """One bounded printable line from whatever a record holds."""
    if isinstance(value, dict):
        value = "; ".join(f"{k}: {_clean(v)}" for k, v in value.items())
    elif isinstance(value, list):
        value = "; ".join(_clean(v) for v in value)
    elif value is None:
        value = ""
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in str(value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def folder(cfg: dict) -> Path:
    return cfg["data"] / "creative-learning"


def _snapshots(cfg: dict) -> list[dict]:
    d = folder(cfg)
    if d.is_symlink():
        raise Unreadable()
    if not d.is_dir():
        return []
    out = []
    for p in sorted(x for x in d.iterdir() if EVIDENCE_FILE.fullmatch(x.name))[-MAX_FILES:]:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_BYTES:
            raise Unreadable()
        try:
            v = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            raise Unreadable() from None
        if not (isinstance(v, dict) and v.get("schema") == 1 and isinstance(v.get("records"), list)
                and isinstance(v.get("patterns", []), list) and isinstance(v.get("limits", []), list)):
            raise Unreadable()
        out.append(v)
    return sorted(out, key=lambda v: str(v.get("retrieved_at") or ""))


def evidence(cfg: dict) -> tuple[dict, dict]:
    """({(source, version): record} from its latest snapshot, {pattern ID: its highest recorded version})."""
    records, patterns = {}, {}
    for snap in _snapshots(cfg):
        for r in snap["records"]:
            if not isinstance(r, dict) or not r.get("source_id") or r.get("render_version") in (None, ""):
                continue  # without an exact version it can't be cited
            records[str(r["source_id"]), str(r["render_version"])] = {
                **r, "retrieved_at": snap.get("retrieved_at"), "limits": snap.get("limits", [])}
        for p in snap.get("patterns", []):
            try:
                pid, version = str(p["id"]), int(p["version"])
                refs = [{"source_id": str(x["source_id"]), "render_version": str(x["render_version"]),
                         "plan_sha256": x.get("plan_sha256")} for x in p.get("evidence_refs") or []]
            except (KeyError, TypeError, ValueError):
                raise Unreadable() from None
            if not PATTERN.fullmatch(pid) or version < 1:
                raise Unreadable()
            if pid not in patterns or version >= patterns[pid]["version"]:
                patterns[pid] = {
                    "id": pid, "version": version, "status": _clean(p.get("status")) or "proposed",
                    "audience": _clean(p.get("target_audience")), "hypothesis": _clean(p.get("hypothesis")),
                    "format": _clean(p.get("format_context")), "suggestion": _clean(p.get("suggestion")),
                    "confounders": _clean(p.get("confounders")), "quality_checks": _clean(p.get("quality_checks")),
                    "cost": _clean(p.get("cost_and_workload")), "confidence": _clean(p.get("confidence")),
                    "evidence_refs": refs[:MAX_REFS], "reason": "", "at": _clean(p.get("reviewed_at")),
                    "origin": "evidence file"}
    return records, patterns


def _value(v):
    """A recorded metric as stored: a finite number, or short text holding one (raw values may be text). Else None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v if math.isfinite(v) else None
    if isinstance(v, str) and any(c.isdigit() for c in v):
        return _clean(v, 40)
    return None


def _outcome(record: dict, platform: str) -> dict:
    o = record.get("outcomes")
    o = o.get(platform) if isinstance(o, dict) else None
    return o if isinstance(o, dict) else {}


def has_outcomes(record: dict) -> bool:
    return any(_value(_outcome(record, p).get(k)) is not None for p, keys in METRICS.items() for k in keys if k != "duration_s")


def _plan_sha(record: dict) -> str | None:
    plan = record.get("plan")
    return str(plan.get("plan_sha256") or "") or None if isinstance(plan, dict) else None


def resolve(records: dict, source: str, version: str, sha: str | None = None) -> tuple[dict, dict]:
    """(the exact reference, its record); refused when it isn't recorded or the plan differs."""
    r = records.get((source, version))
    if r is None or (sha and not (_plan_sha(r) or "").startswith(sha)):
        raise Refused(f"Evidence {source}@{version} isn't a recorded version{' with that plan' if sha else ''}")
    return {"source_id": source, "render_version": version, "plan_sha256": _plan_sha(r)}, r


def basis(records: dict, refs: list[dict]) -> str:
    for x in refs:
        r = records.get((x["source_id"], x["render_version"]))
        if r is not None and (not x.get("plan_sha256") or x["plan_sha256"] == _plan_sha(r)) and has_outcomes(r):
            return "hypothesis; cites recorded outcomes, not verified performance"
    return "untested"


def _refs(text: str, records: dict) -> list[dict]:
    out = []
    for part in text.split(","):
        m = REF.fullmatch(part.strip(" "))
        if not m:
            raise Refused("Evidence must be <source ID>@<version> entries, separated by commas")
        ref, _ = resolve(records, m[1], m[2], m[3])
        if ref not in out:
            out.append(ref)
    if len(out) > MAX_REFS:
        raise Refused(f"Evidence may hold at most {MAX_REFS} entries")
    return out


# ---------- the store (only added to) ----------

def history(cfg: dict) -> dict[str, list[dict]]:
    """{pattern ID: its stored versions, oldest first}, read without creating anything."""
    p = folder(cfg) / "patterns.db"
    if not p.exists():
        return {}
    con = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        out: dict = {}
        for pid, data in con.execute("select pattern, data from versions order by pattern, version"):
            out.setdefault(pid, []).append(json.loads(data))
    finally:
        con.close()
    return out


def library(cfg: dict) -> tuple[dict, dict[str, list[dict]]]:
    """(evidence records, every pattern's versions). A stored pattern is authoritative over the evidence file."""
    records, seeds = evidence(cfg)
    return records, {**{k: [v] for k, v in seeds.items()}, **history(cfg)}


def _version(text: str | None) -> int:
    if text is None or not re.fullmatch(r"\d{1,6}", text):
        raise Refused("Add \"Version: <the current version number>\" (0 for a new pattern)")
    return int(text)


def _next(records: dict, f: dict, current: dict | None) -> dict:
    """The new version these fields describe."""
    action = f["Action"]
    given = [k for k in TEXT if k in f]
    if "Untested" in f and (f["Untested"] != "yes" or "Evidence" in f):
        raise Refused("Use either \"Evidence: …\" or \"Untested: yes\"")
    if action in ("propose", "revise"):
        if "Evidence" not in f and "Untested" not in f:
            raise Refused("Add \"Evidence: <source ID>@<version>\", or \"Untested: yes\" for an idea without evidence")
        if action == "propose":
            missing = [k for k in ("Hypothesis", "Audience", "Format") if k not in f]
            if missing:
                raise Refused(f"A new pattern also needs: {', '.join(missing)}")
        elif not given:
            raise Refused(f"A revision changes at least one of: {', '.join(TEXT)}")
    elif given:
        raise Refused(f"{action} records a choice; use \"Action: revise\" to change {', '.join(given)}")
    new = {k: "" for k in TEXT.values()} if current is None else {k: current.get(k, "") for k in TEXT.values()}
    new.update({TEXT[k]: f[k] for k in given})
    if "Evidence" in f:
        refs = _refs(f["Evidence"], records)
    elif "Untested" in f:
        refs = []
    else:
        refs = current["evidence_refs"]
        if action != "retire":  # what a choice carries forward must still be there
            refs = [resolve(records, x["source_id"], x["render_version"], x.get("plan_sha256"))[0] for x in refs]
    found = basis(records, refs)
    confidence = f.get("Confidence")
    if confidence is not None and confidence not in (*CONFIDENCE, "untested"):
        raise Refused(f"Confidence must be one of: {', '.join(CONFIDENCE)}, untested")
    if found == "untested":
        if confidence in CONFIDENCE:
            raise Refused("Without recorded outcomes the confidence can only be untested: leave Confidence out")
        confidence = "untested"
    elif confidence is None:
        if action in ("propose", "revise"):
            raise Refused(f"Add \"Confidence: {' | '.join(CONFIDENCE)}\"")
        confidence = current.get("confidence", "")
    new.update(status=ACTIONS[action], action=action, evidence_refs=refs, basis=found, confidence=confidence,
               reason=f["Reason"])
    return new


def record(cfg: dict, f: dict, row: str, request: str, by: str, at: str) -> tuple[dict, bool]:
    """Append one version: (the version, whether it was added now). The same row saying the same thing again returns
    what it already added. Anything else must name the current version, checked in the same transaction."""
    missing = [k for k in ("Pattern", "Action", "Version", "Reason") if k not in f]
    if missing:
        raise Refused(f"Add these lines: {', '.join(f'{k}:' for k in missing)}")
    pid, action = f["Pattern"], f["Action"]
    if not PATTERN.fullmatch(pid):
        raise Refused("Pattern must be a plain ID")
    if action not in ACTIONS:
        raise Refused(f"Action must be one of: {', '.join(ACTIONS)}")
    expected = _version(f["Version"])
    payload = hashlib.sha256(json.dumps(f, sort_keys=True).encode()).hexdigest()
    records, seeds = evidence(cfg)
    d = folder(cfg)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    p = d / "patterns.db"
    con = sqlite3.connect(p, timeout=30, isolation_level=None)
    try:
        os.chmod(p, 0o600)
        con.execute("create table if not exists versions (pattern text, version int, row text, payload text, "
                    "data text, primary key (pattern, version), unique (row, payload))")
        con.execute("begin immediate")  # closing without a commit rolls everything back
        done = con.execute("select data from versions where row = ? and payload = ?", (row, payload)).fetchone()
        if done:
            return json.loads(done[0]), False
        last = con.execute("select data from versions where pattern = ? order by version desc limit 1",
                           (pid,)).fetchone()
        current = json.loads(last[0]) if last else seeds.get(pid)
        now = current["version"] if current else 0
        if action == "propose" and current:
            raise Refused(f"Pattern {pid} already exists at version {now}; read it, or propose another ID")
        if action != "propose" and not current:
            raise Refused(f"No pattern {pid} is recorded")
        if expected != now:
            raise Refused(f"Pattern {pid} is at version {now}, not {expected}; read it, then send \"Version: {now}\"")
        new = {**_next(records, f, current), "id": pid, "version": now + 1, "at": at, "by": by, "request": request,
               "origin": "request"}
        if current and not last:  # keep the evidence file's version beside the ones that follow it
            con.execute("insert into versions values (?, ?, null, null, ?)",
                        (pid, now, json.dumps(current, ensure_ascii=False)))
        con.execute("insert into versions values (?, ?, ?, ?, ?)",
                    (pid, now + 1, row, payload, json.dumps(new, ensure_ascii=False)))
        con.execute("commit")
    finally:
        con.close()
    return new, True


# ---------- what the reviewer reads ----------

def _listing(records: dict, patterns: dict) -> str:
    if not patterns:
        return "No creative patterns are recorded yet."
    out = [f"Creative patterns ({len(patterns)}); read one with \"Pattern: <ID>\":"]
    for pid in sorted(patterns)[:20]:
        v = patterns[pid][-1]
        said = v.get("basis") or basis(records, v["evidence_refs"])
        out.append(f"{pid} v{v['version']} · {v['status']} · {said.split(';')[0]} · {_clean(v['hypothesis'], 140)}")
    if len(patterns) > 20:
        out.append(f"(+{len(patterns) - 20} more not listed)")
    return "\n".join(out)


def _pattern(records: dict, versions: list[dict], want: int | None) -> str:
    v = versions[-1] if want is None else next((x for x in versions if x["version"] == want), None)
    if v is None:
        raise Refused(f"Version {want} of {versions[-1]['id']} isn't recorded")
    out = [f"Pattern {v['id']} version {v['version']} (current {versions[-1]['version']}) · status {v['status']} · "
           f"confidence {v.get('confidence') or 'not recorded'}",
           f"Basis: {v.get('basis') or basis(records, v['evidence_refs'])}"]
    for label, key in (*TEXT.items(), ("Reason for this version", "reason")):
        if v.get(key):
            out.append(f"{label}: {v[key]}")
    refs = ", ".join(f"{x['source_id']}@{x['render_version']}" for x in v["evidence_refs"])
    out.append(f"Evidence ({len(v['evidence_refs'])}): {refs or 'none'}"
               + (". Read one with \"Evidence: <source ID>@<version>\"." if refs else ""))
    out.append("History: " + "; ".join(f"v{x['version']} {x.get('action') or x['status']} ({x['origin']}"
                                       f"{', ' + x['at'][:10] if x.get('at') else ''})" for x in versions[-10:]))
    out.append(CAVEAT)
    return "\n".join(out)


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _record(records: dict, text: str) -> str:
    m = REF.fullmatch(text)
    if not m:
        raise Refused("Read one record with \"Evidence: <source ID>@<version>\"")
    ref, r = resolve(records, m[1], m[2], m[3])
    out = [f"Evidence {m[1]}@{m[2]} · {_clean(r.get('format'), 80) or 'format not recorded'} · retrieved "
           f"{_clean(r.get('retrieved_at'), 40) or 'not recorded'}",
           f"Render sha256: {_clean(r.get('render_sha256'), 64) or 'not recorded'}",
           f"Plan sha256: {_clean(ref['plan_sha256'], 64) or 'none recorded'}"]
    plan = r.get("plan") if isinstance(r.get("plan"), dict) else {}
    for label, key in (("Title", "title"), ("Hook", "hook")):
        if plan.get(key):
            out.append(f"{label}: {_clean(plan[key], 300)}")
    for platform, keys in METRICS.items():
        o = _outcome(r, platform)
        if not o:
            out.append(f"{platform}: not recorded")
            continue
        posted, got = _day(o.get("published")), _day(r.get("retrieved_at"))
        seen = f"{(got - posted).days} days observed" if posted and got and got >= posted else "window unknown"
        have = [f"{k} {_value(o.get(k))}" for k in keys if _value(o.get(k)) is not None]
        gone = [k for k in keys if _value(o.get(k)) is None]
        out.append(f"{platform}: published {posted or 'not recorded'}, {seen} · {', '.join(have) or 'no metrics'}"
                   + (f" · not recorded: {', '.join(gone)}" if gone else ""))
    out += [f"Limit: {_clean(x, 300)}" for x in r["limits"][:5]]
    out.append(CAVEAT)
    return "\n".join(out)


def read(cfg: dict, f: dict) -> str:
    records, patterns = library(cfg)
    if "Evidence" in f:
        if "Pattern" in f or "Version" in f:
            raise Refused("Read either a pattern or one evidence record")
        return _record(records, f["Evidence"])
    if "Pattern" not in f:
        if "Version" in f:
            raise Refused("Add \"Pattern: <ID>\" with the version")
        return _listing(records, patterns)
    if f["Pattern"] not in patterns:
        raise Refused(f"No pattern {_clean(f['Pattern'], 80)} is recorded")
    return _pattern(records, patterns[f["Pattern"]], _version(f["Version"]) if "Version" in f else None)

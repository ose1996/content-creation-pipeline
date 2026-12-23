#!/usr/bin/env python3
"""OF-032: a private, per-pipeline library of the reviewer's creative hypotheses and the outcome evidence behind them.

It validates, versions and summarizes records. It scores nothing, judges nothing and calls no model or service: what a
pattern says, and whether to reuse or retire it, is the reviewer's. Requests reach it through dot_requests.py only.

Evidence: <data>/creative-learning/initial-review-YYYY-MM-DD.json (reviewed snapshots; only read, never changed).
Versions: <data>/creative-learning/patterns.db (only added to). Each version carries its own copy of the cited records,
as sanitized from the snapshot it names, so it never moves to a later one.

The folder is 0700 and its files 0600, this user's own, never links. Nothing here changes a mode: what isn't private
is refused.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
from datetime import datetime, timezone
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
SHA = re.compile(r"[0-9a-f]{12,64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
RAW = re.compile(r"\d{1,12}(\.\d{1,6})?%?")
MAX_FILES, MAX_BYTES, MAX_REFS, MAX_LIMITS = 200, 2_000_000, 30, 5
INPUT_MAX, STORED_MAX, REPLY_MAX = 800, 1500, 20000
METRICS = {"tiktok": ("duration_s", "views", "likes", "comments", "shares", "saves", "reach", "completion_raw",
                      "watch_total_s", "average_watch_s", "for_you_raw"),
           "youtube": ("views", "likes", "comments", "shares", "watch_minutes", "average_watch_s")}
CAVEAT = ("Totals are accumulated over unequal windows and different view counts: not a controlled comparison, and no "
          "verified or predicted performance.")
SCHEMA, MODE = 1, "private-creative-library"
STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), schema integer not null, profile text not null, "
    "mode text not null)",
    "create table versions (pattern text not null, version integer not null, row text unique, payload text, "
    "data text not null, primary key (pattern, version))",
    "create trigger meta_fixed before insert on meta when exists (select 1 from meta) "
    "begin select raise(abort, 'immutable'); end",
    "create trigger meta_no_update before update on meta begin select raise(abort, 'immutable'); end",
    "create trigger meta_no_delete before delete on meta begin select raise(abort, 'immutable'); end",
    "create trigger versions_no_replace before insert on versions when exists (select 1 from versions where "
    "(pattern = new.pattern and version = new.version) or row = new.row) begin select raise(abort, 'append-only'); end",
    "create trigger versions_no_update before update on versions begin select raise(abort, 'append-only'); end",
    "create trigger versions_no_delete before delete on versions begin select raise(abort, 'append-only'); end",
)
KEYS = {"id", "version", "status", "action", *TEXT.values(), "confidence", "evidence_refs", "basis", "reason", "at",
        "by", "request", "origin"}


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


# ---------- private files ----------

def _private(path: Path, folder: bool = False) -> None:
    """A real folder, or a real file with one name (no link), of this user's that no one else can use."""
    try:
        st = os.lstat(path)
    except OSError:
        raise Unreadable() from None
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or (not folder and st.st_nlink != 1):
        raise Unreadable()


def folder(cfg: dict, create: bool = False) -> Path | None:
    """The pipeline's private folder, every folder above it checked from the root down: no link, and nothing another
    account can swap. None when it doesn't exist and create is False."""
    leaf = Path(cfg["data"]).absolute() / "creative-learning"
    for path in [*reversed(leaf.parents), leaf]:
        if path == leaf and not os.path.lexists(path):
            if not create:
                return None
            with contextlib.suppress(FileExistsError):
                os.mkdir(path, 0o700)
        try:
            st = os.lstat(path)
        except OSError:
            raise Unreadable() from None
        shared = st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.getuid()) or shared:
            raise Unreadable()
    _private(leaf, folder=True)
    return leaf


def _bytes(path: Path) -> bytes:
    _private(path)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError:
        raise Unreadable() from None
    if len(data) > MAX_BYTES:
        raise Unreadable()
    return data


# ---------- evidence (read only) ----------

def _clean(value, limit: int = STORED_MAX) -> str:
    """One bounded printable line from whatever a record holds. A shortened one ends in "…"."""
    if isinstance(value, dict):
        value = "; ".join(f"{k}: {_clean(v)}" for k, v in value.items())
    elif isinstance(value, list):
        value = "; ".join(_clean(v) for v in value)
    elif value is None:
        value = ""
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in str(value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _whole(value) -> str:
    """A pattern's own words are kept whole or refused, never cut."""
    text = _clean(value, MAX_BYTES)
    if len(text) > STORED_MAX:
        raise Unreadable()
    return text


def _when(value) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _value(key: str, v):
    """A recorded metric: a finite number that isn't negative, or for a "_raw" one its plain decimal or percentage."""
    if type(v) in (int, float) and 0 <= v <= 1e15:
        return v
    if key.endswith("_raw") and type(v) is str and RAW.fullmatch(v):
        return v
    return None


def _sha(value, rx: re.Pattern = SHA) -> str | None:
    return value if type(value) is str and rx.fullmatch(value) else None


def _sanitized(r: dict, limits: list) -> dict:
    """The part of one evidence record that is kept and shown."""
    plan = r.get("plan") if isinstance(r.get("plan"), dict) else {}
    outcomes = r.get("outcomes") if isinstance(r.get("outcomes"), dict) else {}
    kept = {}
    for platform, keys in METRICS.items():
        o = outcomes.get(platform)
        if not isinstance(o, dict) or not o:
            continue
        posted = _when(o.get("published"))
        kept[platform] = {"published": posted.date().isoformat() if posted else None,
                          "metrics": {k: _value(k, o.get(k)) for k in keys if _value(k, o.get(k)) is not None}}
    return {"format": _clean(r.get("format"), 80), "render_sha256": _sha(r.get("render_sha256"), SHA256),
            "title": _clean(plan.get("title"), 300), "hook": _clean(plan.get("hook"), 300), "outcomes": kept,
            "limits": [_clean(x, 300) for x in limits[:MAX_LIMITS]],
            "limits_omitted": max(0, len(limits) - MAX_LIMITS)}


def _snapshots(cfg: dict) -> list[dict]:
    """Every snapshot, oldest retrieval first (an unreadable date counts as oldest). Too many is refused, not cut."""
    d = folder(cfg)
    if d is None:
        return []
    names = sorted(x.name for x in d.iterdir() if EVIDENCE_FILE.fullmatch(x.name))
    if len(names) > MAX_FILES:
        raise Unreadable()
    out = []
    for name in names:
        raw = _bytes(d / name)
        try:
            v = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise Unreadable() from None
        if not (isinstance(v, dict) and v.get("schema") == 1 and isinstance(v.get("records"), list)
                and isinstance(v.get("patterns", []), list) and isinstance(v.get("limits", []), list)):
            raise Unreadable()
        when = _when(v.get("retrieved_at"))
        out.append({"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "data": v,
                    "retrieved_at": when.isoformat() if when else "unknown",
                    "order": (when.timestamp() if when else float("-inf"), name)})
    return sorted(out, key=lambda x: x["order"])


def _index(snap: dict, omitted: set) -> dict:
    """{(source, version): a reference pinned to this snapshot}. A record without a citable ID and version is counted,
    never given one."""
    out: dict = {}
    for n, r in enumerate(snap["data"]["records"]):
        source, version = (str(r.get("source_id") or ""), str(r.get("render_version") if r.get("render_version")
                           is not None else "")) if isinstance(r, dict) else ("", "")
        if not REF.fullmatch(f"{source}@{version}"):
            omitted.add(source or (snap["name"], n))
            continue
        plan = r.get("plan") if isinstance(r.get("plan"), dict) else {}
        ref = {"source_id": source, "render_version": version, "plan_sha256": _sha(plan.get("plan_sha256")),
               "pin": {"snapshot": snap["name"], "sha256": snap["sha256"], "retrieved_at": snap["retrieved_at"],
                       "record": _sanitized(r, snap["data"].get("limits", []))}}
        if out.setdefault((source, version), ref) != ref:
            raise Unreadable()  # one snapshot saying two things about one version
    return out


def basis(refs: list[dict]) -> str:
    for x in refs:
        outcomes = x["pin"]["record"]["outcomes"] if x["pin"] else {}
        if any(k != "duration_s" for o in outcomes.values() for k in o["metrics"]):
            return "hypothesis; cites recorded outcomes, not verified performance"
    return "untested"


def _seed(p: dict, records: dict) -> dict:
    """A snapshot's pattern, its references pinned to that same snapshot. It is a proposal until the reviewer says."""
    if not isinstance(p, dict) or not isinstance(p.get("evidence_refs") or [], list):
        raise Unreadable()
    pid, version = p.get("id"), p.get("version")
    if type(version) is str and re.fullmatch(r"\d{1,6}", version):
        version = int(version)
    if type(pid) is not str or not PATTERN.fullmatch(pid) or type(version) is not int or version < 1 \
            or p.get("status") not in (None, "", "proposed") \
            or p.get("confidence") not in (None, "", *CONFIDENCE, "untested") \
            or len(p.get("evidence_refs") or []) > MAX_REFS:
        raise Unreadable()
    refs = []
    for x in p.get("evidence_refs") or []:
        if not isinstance(x, dict):
            raise Unreadable()
        source = _clean(x.get("source_id"), 200) or "unknown"
        cited = None if x.get("render_version") in (None, "") else _clean(x["render_version"], 40)
        plan = _sha(x.get("plan_sha256"))
        found = records.get((source, cited))
        if found is None or (x.get("plan_sha256") and found["plan_sha256"] != plan):
            found = {"source_id": source, "render_version": cited, "plan_sha256": plan, "pin": None}
        refs.append(found)
    said = basis(refs)
    return {"id": pid, "version": version, "status": "proposed", "action": None,
            "audience": _whole(p.get("target_audience")), "hypothesis": _whole(p.get("hypothesis")),
            "format": _whole(p.get("format_context")), "suggestion": _whole(p.get("suggestion")),
            "confounders": _whole(p.get("confounders")), "quality_checks": _whole(p.get("quality_checks")),
            "cost": _whole(p.get("cost_and_workload")),
            "confidence": "untested" if said == "untested" else p.get("confidence") or "untested",
            "evidence_refs": refs, "basis": said, "reason": "", "at": _clean(p.get("reviewed_at"), 40), "by": None,
            "request": None, "origin": "evidence file"}


def evidence(cfg: dict) -> tuple[dict, dict, int]:
    """({(source, version): reference pinned to its latest snapshot}, {pattern ID: its highest version, as the first
    snapshot that holds it says it}, how many records can't be cited)."""
    records, patterns, omitted = {}, {}, set()
    for snap in _snapshots(cfg):
        own = _index(snap, omitted)
        records.update(own)
        for p in snap["data"].get("patterns", []):
            seed = _seed(p, own)
            if seed["id"] not in patterns or seed["version"] > patterns[seed["id"]]["version"]:
                patterns[seed["id"]] = seed
    return records, patterns, len(omitted)


def resolve(records: dict, source: str, version: str, sha: str | None = None) -> dict:
    """The exact reference; refused when it isn't recorded or the plan differs."""
    ref = records.get((source, version))
    if ref is None or (sha and not (ref["plan_sha256"] or "").startswith(sha)):
        raise Refused(f"Evidence {source}@{version} isn't a recorded version{' with that plan' if sha else ''}")
    return ref


def _refs(text: str, records: dict) -> list[dict]:
    out = []
    for part in text.split(","):
        m = REF.fullmatch(part.strip(" "))
        if not m:
            raise Refused("Evidence must be <source ID>@<version> entries, separated by commas")
        ref = resolve(records, m[1], m[2], m[3])
        if ref not in out:
            out.append(ref)
    if len(out) > MAX_REFS:
        raise Refused(f"Evidence may hold at most {MAX_REFS} entries")
    return out


# ---------- the store (only added to) ----------

def _text(v, limit: int = STORED_MAX) -> bool:
    return type(v) is str and len(v) <= limit and v == _clean(v, limit)


def _valid_record(r) -> bool:
    if not (isinstance(r, dict) and set(r) == {"format", "render_sha256", "title", "hook", "outcomes", "limits",
                                               "limits_omitted"}):
        return False
    day = re.compile(r"\d{4}-\d{2}-\d{2}")
    return (_text(r["format"], 80) and _text(r["title"], 300) and _text(r["hook"], 300)
            and r["render_sha256"] == _sha(r["render_sha256"], SHA256)
            and type(r["limits"]) is list and len(r["limits"]) <= MAX_LIMITS and all(_text(x, 300) for x in r["limits"])
            and type(r["limits_omitted"]) is int and r["limits_omitted"] >= 0 and type(r["outcomes"]) is dict
            and all(p in METRICS and set(o) == {"published", "metrics"}
                    and (o["published"] is None or (type(o["published"]) is str and day.fullmatch(o["published"])))
                    and all(k in METRICS[p] and _value(k, v) is not None for k, v in o["metrics"].items())
                    for p, o in r["outcomes"].items()))


def _valid_ref(x) -> bool:
    if not (isinstance(x, dict) and set(x) == {"source_id", "render_version", "plan_sha256", "pin"}):
        return False
    pin = x["pin"]
    if not (_text(x["source_id"], 200) and (x["render_version"] is None or _text(x["render_version"], 40))
            and x["plan_sha256"] == _sha(x["plan_sha256"])):
        return False
    return pin is None or (set(pin) == {"snapshot", "sha256", "retrieved_at", "record"}
                           and bool(EVIDENCE_FILE.fullmatch(pin["snapshot"])) and bool(_sha(pin["sha256"], SHA256))
                           and _text(pin["retrieved_at"], 40) and _valid_record(pin["record"]))


def _valid(v, pid: str, version: int, row, payload) -> bool:
    if not (isinstance(v, dict) and set(v) == KEYS and v["id"] == pid and PATTERN.fullmatch(pid)
            and type(v["version"]) is int and v["version"] == version
            and all(_text(v[k]) for k in (*TEXT.values(), "reason")) and _text(v["at"], 40)
            and type(v["evidence_refs"]) is list and len(v["evidence_refs"]) <= MAX_REFS
            and all(_valid_ref(x) for x in v["evidence_refs"]) and v["basis"] == basis(v["evidence_refs"])
            and v["confidence"] in (*CONFIDENCE, "untested")
            and (v["basis"] != "untested" or v["confidence"] == "untested")):
        return False
    if row is None:
        return (payload is None and v["origin"] == "evidence file" and v["status"] == "proposed"
                and v["action"] is None and v["by"] is None and v["request"] is None)
    return (type(row) is str and bool(row) and bool(_sha(payload, SHA256)) and v["origin"] == "request"
            and v["action"] in ACTIONS and v["status"] == ACTIONS[v["action"]] and _text(v["by"], 200)
            and _text(v["request"], 200))


def _validate(con: sqlite3.Connection, profile: str) -> tuple[dict, dict]:
    """The whole store, or nothing: ({pattern: versions}, {row: (payload, version)})."""
    got = {tuple(sql.lower().split()) for (sql,) in con.execute("select sql from sqlite_master where sql is not null")}
    if got != {tuple(s.lower().split()) for s in STATEMENTS} \
            or con.execute("select * from meta").fetchall() != [(1, SCHEMA, profile, MODE)]:
        raise Unreadable()
    patterns, rows = {}, {}
    for pid, version, row, payload, data in con.execute("select * from versions order by pattern, version"):
        try:
            v = json.loads(data)
            ok = _valid(v, pid, version, row, payload) \
                and (pid not in patterns or version == patterns[pid][-1]["version"] + 1)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            ok = False
        if not ok:
            raise Unreadable()
        patterns.setdefault(pid, []).append(v)
        if row is not None:
            rows[row] = (payload, v)
    return patterns, rows


@contextlib.contextmanager
def _store(cfg: dict, path: Path, write: bool):
    """The validated store in one transaction. mode=ro and mode=rw never create a file."""
    _private(path)
    for extra in ("-journal", "-wal", "-shm"):
        side = path.with_name(path.name + extra)
        if os.path.lexists(side):
            try:
                _private(side)
            except Unreadable:
                if os.path.lexists(side):  # not a journal that was just finished with
                    raise
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=10,
                              isolation_level=None)
        if con.execute("pragma journal_mode").fetchone()[0] != "delete":
            raise Unreadable()
        if write:
            con.execute("pragma synchronous = full")
        con.execute("begin immediate" if write else "begin")
        yield (con, *_validate(con, str(cfg["name"])))
        con.execute("commit")
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise  # tried again by the request's own retry
        raise Unreadable() from None
    except sqlite3.Error:
        raise Unreadable() from None
    finally:
        if con is not None:
            con.close()  # an open transaction is rolled back


def _initialize(cfg: dict) -> Path:
    """The store, made whole under a temporary 0600 name and linked into place; an existing one is never replaced."""
    d = folder(cfg, create=True)
    path = d / "patterns.db"
    if os.path.lexists(path):
        return path
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".new-", suffix=".db")
    os.close(fd)
    try:
        with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
            con.execute("pragma journal_mode = delete")
            con.execute("pragma synchronous = full")
            con.execute("begin")
            for s in STATEMENTS:
                con.execute(s)
            con.execute("insert into meta values (1, ?, ?, ?)", (SCHEMA, str(cfg["name"]), MODE))
            con.execute("commit")
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        os.unlink(tmp)
    return path


def _existing(cfg: dict) -> Path | None:
    d = folder(cfg)
    return d / "patterns.db" if d is not None and os.path.lexists(d / "patterns.db") else None


def history(cfg: dict) -> dict[str, list[dict]]:
    """{pattern ID: its stored versions, oldest first}, read without creating anything."""
    path = _existing(cfg)
    if path is None:
        return {}
    with _store(cfg, path, write=False) as (_, patterns, _rows):
        return patterns


def _version(text: str | None) -> int:
    if text is None or not re.fullmatch(r"\d{1,6}", text):
        raise Refused("Add \"Version: <the current version number>\" (0 for a new pattern)")
    return int(text)


def _next(records: dict, f: dict, current: dict | None) -> dict:
    """The new version these fields describe. References carried forward are the ones already pinned."""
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
    new = {k: "" for k in TEXT.values()} if current is None else {k: current[k] for k in TEXT.values()}
    new.update({TEXT[k]: _clean(f[k]) for k in given})
    if "Evidence" in f:
        refs = _refs(f["Evidence"], records)
    else:
        refs = [] if "Untested" in f else current["evidence_refs"]
    found = basis(refs)
    confidence = f.get("Confidence")
    if confidence == "verified":
        raise Refused("Nothing here can be recorded as a verified outcome; Confidence is low, medium, high or untested")
    if confidence is not None and confidence not in (*CONFIDENCE, "untested"):
        raise Refused(f"Confidence must be one of: {', '.join(CONFIDENCE)}, untested")
    if found == "untested":
        if confidence in CONFIDENCE:
            raise Refused("Without recorded outcomes the confidence can only be untested: leave Confidence out")
        confidence = "untested"
    elif confidence is None:
        if action in ("propose", "revise"):
            raise Refused(f"Add \"Confidence: {' | '.join(CONFIDENCE)}\"")
        confidence = current["confidence"]
    new.update(status=ACTIONS[action], action=action, evidence_refs=refs, basis=found, confidence=confidence,
               reason=_clean(f["Reason"]))
    return new


def _replayed(rows: dict, row: str, payload: str) -> dict | None:
    """What this row already recorded. A row records once: anything else on it is refused."""
    if row not in rows:
        return None
    was, v = rows[row]
    if was != payload:
        raise Refused(f"This row already recorded {v['id']} version {v['version']}; send another choice on a new row")
    return v


def record(cfg: dict, f: dict, row: str, request: str, by: str, at: str,
           authorize=lambda: None) -> tuple[dict, bool]:
    """Append one version: (the version, whether it was added now). A replay of the row's own choice is answered from
    the store alone, before any evidence is read. The current version is checked in the appending transaction, and
    authorize() is asked there, after every slow read and wait, right before adding: whatever it raises rolls back."""
    missing = [k for k in ("Pattern", "Action", "Version", "Reason") if k not in f]
    if missing:
        raise Refused(f"Add these lines: {', '.join(f'{k}:' for k in missing)}")
    pid, action = f["Pattern"], f["Action"]
    if not PATTERN.fullmatch(pid):
        raise Refused("Pattern must be a plain ID")
    if action not in ACTIONS:
        raise Refused(f"Action must be one of: {', '.join(ACTIONS)}")
    expected = _version(f["Version"])
    payload = hashlib.sha256(json.dumps(f, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    path = _existing(cfg)
    if path is not None:
        with _store(cfg, path, write=True) as (_, _patterns, rows):
            done = _replayed(rows, row, payload)
        if done:
            return done, False
    records, seeds, _ = evidence(cfg)

    def build(stored: list) -> tuple[dict | None, dict]:
        current = stored[-1] if stored else seeds.get(pid)
        now = current["version"] if current else 0
        if action == "propose" and current:
            raise Refused(f"Pattern {pid} already exists at version {now}; read it, or propose another ID")
        if action != "propose" and not current:
            raise Refused(f"No pattern {pid} is recorded")
        if expected != now:
            raise Refused(f"Pattern {pid} is at version {now}, not {expected}; read it, then send \"Version: {now}\"")
        new = {**_next(records, f, current), "id": pid, "version": now + 1, "at": at, "by": by, "request": request,
               "origin": "request"}
        return current, new

    if path is None:
        build([])  # a refused request creates no store
    path = _initialize(cfg)
    with _store(cfg, path, write=True) as (con, patterns, rows):
        done = _replayed(rows, row, payload)
        if done:
            return done, False
        current, new = build(patterns.get(pid, []))
        authorize()
        if current and pid not in patterns:  # keep the snapshot's version beside the ones that follow it
            con.execute("insert into versions values (?, ?, null, null, ?)",
                        (pid, current["version"], json.dumps(current, ensure_ascii=False)))
        con.execute("insert into versions values (?, ?, ?, ?, ?)",
                    (pid, new["version"], row, payload, json.dumps(new, ensure_ascii=False)))
    return new, True


# ---------- what the reviewer reads ----------

def bounded(text: str) -> str:
    """Never cut silently: a reply too long for a row says so and keeps the caveat."""
    if len(text) <= REPLY_MAX:
        return text
    kept = text[:REPLY_MAX - len(CAVEAT) - 80]
    return f"{kept}\n[shortened: {len(text) - len(kept)} characters are not shown]\n{CAVEAT}"


def cited(ref: dict) -> str:
    name = f"{ref['source_id']}@{ref['render_version'] or '(no version)'}"
    pin = ref["pin"]
    return f"{name} (retrieved {pin['retrieved_at'][:10]}, snapshot {pin['sha256'][:12]})" if pin else \
        f"{name} (unlinked)"


def _listing(patterns: dict, omitted: int) -> str:
    note = f"\n{omitted} evidence record(s) have no citable ID and version." if omitted else ""
    if not patterns:
        return "No creative patterns are recorded yet." + note
    ids = sorted(patterns)
    out = [f"Creative patterns ({len(ids)}); read one with \"Pattern: <ID>\":"]
    for pid in ids[:20]:
        v = patterns[pid][-1]
        out.append(f"{pid} v{v['version']} · {v['status']} · {v['basis'].split(';')[0]} · "
                   f"{_clean(v['hypothesis'], 140)}")
    if len(ids) > 20:
        out.append(f"(+{len(ids) - 20} more not listed: {_clean(', '.join(ids[20:]), 1000)})")
    return "\n".join(out) + note


def _wanted(versions: list[dict], want: int | None) -> dict:
    v = versions[-1] if want is None else next((x for x in versions if x["version"] == want), None)
    if v is None:
        raise Refused(f"Version {want} of {versions[-1]['id']} isn't recorded")
    return v


def _pattern(versions: list[dict], v: dict, omitted: int) -> str:
    out = [f"Pattern {v['id']} version {v['version']} (current {versions[-1]['version']}) · status {v['status']} · "
           f"confidence {v['confidence']}", f"Basis: {v['basis']}"]
    for label, key in (*TEXT.items(), ("Reason for this version", "reason")):
        if v[key]:
            out.append(f"{label}: {v[key]}")
    refs = v["evidence_refs"]
    out.append(f"Evidence ({len(refs)}, {sum(not x['pin'] for x in refs)} unlinked): "
               f"{', '.join(cited(x) for x in refs) or 'none'}")
    if any(x["pin"] for x in refs):
        out.append(f"Read one as cited with \"Pattern: {v['id']}\", \"Version: {v['version']}\" and "
                   "\"Evidence: <source ID>@<version>\".")
    if omitted:
        out.append(f"{omitted} evidence record(s) have no citable ID and version.")
    earlier = f"({len(versions) - 10} earlier not shown); " if len(versions) > 10 else ""
    out.append("History: " + earlier + "; ".join(
        f"v{x['version']} {x['action'] or x['status']} ({x['origin']}{', ' + x['at'][:10] if x['at'] else ''})"
        for x in versions[-10:]))
    out.append(CAVEAT)
    return "\n".join(out)


def _record(ref: dict, which: str) -> str:
    pin = ref["pin"]
    r = pin["record"]
    out = [f"Evidence {ref['source_id']}@{ref['render_version']} ({which}) · {r['format'] or 'format not recorded'} · "
           f"retrieved {pin['retrieved_at']}",
           f"Snapshot: {pin['snapshot']} sha256 {pin['sha256']}",
           f"Render sha256: {r['render_sha256'] or 'not recorded'}",
           f"Plan sha256: {ref['plan_sha256'] or 'none recorded'}"]
    out += [f"{label}: {r[key]}" for label, key in (("Title", "title"), ("Hook", "hook")) if r[key]]
    got = _when(pin["retrieved_at"])
    for platform, keys in METRICS.items():
        o = r["outcomes"].get(platform)
        if not o:
            out.append(f"{platform}: not recorded")
            continue
        posted = _when(o["published"])
        days = (got.date() - posted.date()).days if got and posted else -1
        seen = f"{days} days observed" if days >= 0 else "window unknown"
        have = [f"{k} {o['metrics'][k]}" for k in keys if k in o["metrics"]]
        gone = [k for k in keys if k not in o["metrics"]]
        out.append(f"{platform}: published {o['published'] or 'unknown'}, {seen} · {', '.join(have) or 'no metrics'}"
                   + (f" · not recorded or not a valid number: {', '.join(gone)}" if gone else ""))
    out += [f"Limit: {x}" for x in r["limits"]]
    if r["limits_omitted"]:
        out.append(f"({r['limits_omitted']} more limits not shown)")
    out.append(CAVEAT)
    return "\n".join(out)


def read(cfg: dict, f: dict) -> str:
    records, seeds, omitted = evidence(cfg)
    patterns = {**{k: [v] for k, v in seeds.items()}, **history(cfg)}  # a stored pattern is authoritative
    if "Version" in f and "Pattern" not in f:
        raise Refused("Add \"Pattern: <ID>\" with the version")
    if "Pattern" in f and f["Pattern"] not in patterns:
        raise Refused(f"No pattern {_clean(f['Pattern'], 80)} is recorded")
    versions = patterns.get(f.get("Pattern"))
    v = _wanted(versions, _version(f["Version"]) if "Version" in f else None) if versions else None
    if "Evidence" not in f:
        return _pattern(versions, v, omitted) if v else _listing(patterns, omitted)
    m = REF.fullmatch(f["Evidence"])
    if not m:
        raise Refused("Read one record with \"Evidence: <source ID>@<version>\"")
    if v is None:
        return _record(resolve(records, m[1], m[2], m[3]), "latest snapshot")
    found = {(x["source_id"], x["render_version"]): x for x in v["evidence_refs"] if x["pin"]}
    return _record(resolve(found, m[1], m[2], m[3]), f"as cited by {v['id']} version {v['version']}")

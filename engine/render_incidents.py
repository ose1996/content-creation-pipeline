#!/usr/bin/env python3
"""Bounded diagnosis of held renders and stalled render jobs (docs/render-incidents.md). Off unless a profile sets
"render_diagnosis": {"enabled": true}; its one delayed read retry needs "retries": true as well.

Local records only (data/render-incidents.db, owner-only). It reads production's records and writes its own: no
content, card, service or model call, render, restart, lock removal or message. An exception's text is never read
or kept.

Usage: python3 engine/render_incidents.py <pipeline> cycle | list | ack <id>
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

CODES = ("coverage", "exclusion", "unknown")  # an exception's qa_code; anything else it says is "unknown"
STORE, SCHEMA = "render-incidents.db", 1
# Seconds a frame count may stand still before one progress interval is missed. A stage that isn't listed counts
# nothing while it runs ("starting", "checking"): it is unknown, never stalled.
INTERVALS = {"rendered": 300, "stitched": 300}
MISSED, DELAY_S, DAY_S, PER_DAY = 2, 300, 86400, 3
TRANSIENT_ERRNO = frozenset({errno.EAGAIN, errno.EINTR, errno.EBUSY, errno.EDEADLK, errno.ETIMEDOUT})
TRANSIENT_SQLITE = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED
JOB = re.compile(r"[A-Za-z0-9_.-]{1,80}(#[A-Za-z0-9_-]{1,20})?")
FACTS = ("expected_samples", "decoded_samples", "expected_s", "decoded_s")  # numbers only, when the check gives them

# class → (who acts next, the next step, what it blocks)
ROUTES = {
    "coverage": ("engineering", "Fix the frame sampler; this cut isn't rendered again meanwhile",
                 "held: the finished video isn't fully checked, so it isn't delivered"),
    "exclusion": ("reviewer", "Review the held cut; only {reviewer} changes approved material",
                  "held: not delivered, nothing shared or published"),
    "unknown": ("technical", "Reconcile the existing evidence; the hold stays",
                "held: not delivered, nothing shared or published"),
    "stalled": ("technical", "Check the render process and its last checkpoint; nothing is restarted or unlocked",
                "the render hasn't advanced, so its video isn't ready"),
}
WHAT = {"coverage": "incomplete frame coverage", "exclusion": "a footage exclusion", "unknown": "a check without a "
        "recorded reason", "stalled": "render progress stopped"}


class StoreError(Exception):
    pass


def enabled(cfg: dict) -> bool:
    s = cfg.get("render_diagnosis")
    return isinstance(s, dict) and s.get("enabled") is True


def retries_enabled(cfg: dict) -> bool:
    return enabled(cfg) and cfg["render_diagnosis"].get("retries") is True


def qa_code(error: BaseException) -> str | None:
    """The structured reason set where the check failed; None when there is none. Never taken from the message."""
    v = getattr(error, "qa_code", None)
    if v is None:
        return None
    return v if isinstance(v, str) and v in CODES else "unknown"


def clock() -> tuple[float, float]:
    """(wall time, seconds the Mac has been awake): a delay or a stall needs both, so neither a clock change nor
    sleep counts as time passed."""
    return time.time(), time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC))


def transient(e: BaseException) -> bool:
    """The only failures a read is ever retried for."""
    if isinstance(e, OSError):
        return e.errno in TRANSIENT_ERRNO
    return isinstance(e, sqlite3.OperationalError) and (getattr(e, "sqlite_errorcode", 0) or 0) & 0xff in TRANSIENT_SQLITE


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


@contextlib.contextmanager
def store(cfg: dict):
    """One transaction on data/render-incidents.db. A store written by another version is left alone."""
    p = cfg["data"] / STORE
    os.close(os.open(p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    con = sqlite3.connect(p, timeout=10, isolation_level=None)
    try:
        con.execute("begin immediate")
        version = con.execute("pragma user_version").fetchone()[0]
        if version not in (0, SCHEMA):
            raise StoreError("unsupported incident store version")
        if not version:
            con.execute("create table incidents (id text primary key, data text not null)")
            con.execute("create table claims (effect text primary key, kind text, at real, outcome text)")
            con.execute("create table progress (one integer primary key check (one = 1), data text not null)")
            con.execute(f"pragma user_version = {SCHEMA}")
        yield con
        con.execute("commit")
    finally:
        if con.in_transaction:
            con.execute("rollback")
        con.close()


def _get(con, ident: str) -> dict | None:
    row = con.execute("select data from incidents where id = ?", (ident,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(con, rec: dict) -> None:
    con.execute("insert or replace into incidents values (?, ?)", (rec["id"], json.dumps(rec)))


def _open(con) -> list[dict]:
    recs = [json.loads(r[0]) for r in con.execute("select data from incidents")]
    return sorted((r for r in recs if r["state"] == "open"), key=lambda r: (r["first"], r["id"]))


def _record(cfg: dict, con, job: str, revision: int, artifact: str, klass: str, evidence: dict, wall: float) -> str:
    """Repeats are one incident. New evidence, or seeing it again after it was resolved, needs a new acknowledgement."""
    job = job if JOB.fullmatch(job) else "job-" + digest(job)
    ident = digest(cfg["name"], job, revision, artifact, klass)
    rec = _get(con, ident)
    if rec is None:
        rec = {"id": ident, "job": job, "revision": revision, "artifact": artifact, "class": klass, "first": wall,
               "seen": 0, "state": "open", "evidence": evidence, "acknowledged": None, "note": "", "retry": None,
               "outcome": ""}
    elif rec["state"] != "open" or rec["evidence"] != evidence:
        rec.update(state="open", evidence=evidence, acknowledged=None, outcome="")
    rec.update(last=wall, seen=rec["seen"] + 1)
    _put(con, rec)
    return ident


def render_failed(cfg: dict, job: str, revision: int, plan: dict, error: BaseException, now=None) -> str | None:
    """Note a render that was just held. The hold is the caller's and stands whatever happens here."""
    if not enabled(cfg):
        return None
    try:
        klass = qa_code(error) or "unknown"
        facts = getattr(error, "qa_facts", None)
        counts = {k: facts[k] for k in FACTS if isinstance(facts, dict) and type(facts.get(k)) in (int, float)
                  and math.isfinite(facts[k])}
        with store(cfg) as con:
            return _record(cfg, con, job, int(revision), "plan:" + digest(plan), klass, counts, (now or clock())[0])
    except Exception as e:  # noqa: BLE001  (diagnosis never changes what happens to a render)
        print(f"render diagnosis unavailable ({type(e).__name__})")
        return None


def job_row(cfg: dict, job: str) -> dict | None:
    """Production's own record of one post, read only. None: this pipeline has no such post."""
    con = sqlite3.connect((cfg["data"] / "studio.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        row = con.execute("select status, version from scripts where source_id = ?", (job,)).fetchone()
        if not row:
            return None
        out = None
        if con.execute("select 1 from sqlite_master where name = 'drafts'").fetchone():
            out = con.execute("select output from drafts where source_id = ?", (job,)).fetchone()
        return {"status": row[0], "version": row[1], "output": out[0] if out else None}
    finally:
        con.close()


def inspect(cfg: dict, rec: dict) -> str:
    """The one local look at an incident's evidence, in fixed words. It verifies only that the record was read."""
    row = job_row(cfg, rec["job"])
    if row is None:
        return "no record of this post was found"
    if row["version"] != rec["revision"]:
        return f"the post is now at v{row['version']}"
    return "the record still shows this version held" if row["status"] == "held" else "the record shows this version not held"


def resolve(cfg: dict, wall: float) -> None:
    """Close only on the intended outcome, read back from production's records: a render of this version or a later
    one, with its file present."""
    with store(cfg) as con:
        recs = _open(con)
    for rec in recs:
        try:
            row = job_row(cfg, rec["job"])
            done = bool(row and row["status"] == "rendered" and row["version"] >= rec["revision"] and row["output"]
                        and Path(row["output"]).is_file() and Path(row["output"]).stat().st_size)
        except (OSError, sqlite3.Error):
            continue
        if done:
            with store(cfg) as con:
                cur = _get(con, rec["id"])
                cur.update(state="resolved", retry=None, last=wall,
                           outcome=f"v{row['version']} is recorded as rendered and its file is present")
                _put(con, cur)


def checkpoint(cfg: dict) -> dict | None:
    """The live render's frame count, only when its lock, record and process all agree. None: unknown."""
    workspace = cfg["data"].parents[1]
    try:
        lock = (workspace / ".render.lock").stat()
        p = json.loads((workspace / ".render-progress.json").read_text())
        pid, stage, done, total, post = p["pid"], p["stage"], p["done"], p["total"], p["post"]
        if not (type(pid) is int and pid > 0 and float(p["updated"]) >= lock.st_mtime - 1 and stage in INTERVALS
                and type(done) is int and type(total) is int and 0 <= done <= total and total > 0
                and isinstance(post, str) and JOB.fullmatch(post)):
            return None
        os.kill(pid, 0)  # looks only
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    return {"pid": pid, "lock": lock.st_ino, "post": post, "stage": stage, "done": done, "total": total}


def observe(cfg: dict, now: tuple[float, float]) -> None:
    """A frame count unchanged for two expected intervals is checked once. A heartbeat alone proves no progress."""
    wall, up = now
    cp = checkpoint(cfg)
    try:
        row = job_row(cfg, cp["post"]) if cp else None
    except (OSError, sqlite3.Error):
        row = None
    with store(cfg) as con:
        if not row or row["status"] == "rendered":  # not provably this pipeline's unfinished render
            con.execute("delete from progress")
            return
        got = con.execute("select data from progress").fetchone()
        prev = json.loads(got[0]) if got else None
        if not prev or prev["checkpoint"] != cp or up < prev["since"]:
            if prev and prev["checkpoint"]["post"] == cp["post"] and prev["checkpoint"] != cp:
                for rec in _open(con):
                    if rec["class"] == "stalled" and rec["job"] == cp["post"]:
                        rec["note"] = "progress is advancing again; waiting for the finished render"
                        _put(con, rec)
            prev = {"checkpoint": cp, "since": up, "checked": False}
        elif not prev["checked"] and up - prev["since"] >= MISSED * INTERVALS[cp["stage"]]:
            prev["checked"] = True
            _record(cfg, con, cp["post"], row["version"], "render-process", "stalled",
                    {"stage": cp["stage"], "done": cp["done"], "total": cp["total"]}, wall)
        con.execute("insert or replace into progress values (1, ?)", (json.dumps(prev),))


def _claim(con, effect: str, kind: str, wall: float) -> bool:
    """Committed before the work runs, so a run that stops partway has still spent it."""
    return con.execute("insert or ignore into claims values (?, ?, ?, null)", (effect, kind, wall)).rowcount == 1


def _run(cfg: dict, rec: dict, effect: str, now: tuple[float, float], reader, again: bool) -> None:
    retry = None
    try:
        note, outcome = reader(cfg, rec), "read"
    except Exception as e:  # noqa: BLE001  (the failure's words are never kept)
        outcome = "failed"
        note = "the local record couldn't be read"
        if not again and transient(e):
            retry = {"wall": now[0], "up": now[1]}
    with store(cfg) as con:
        con.execute("update claims set outcome = ? where effect = ?", (outcome, effect))
        cur = _get(con, rec["id"])
        cur.update(note=note, retry=retry)
        _put(con, cur)


def _retry(cfg: dict, now: tuple[float, float], reader, fresh) -> bool:
    """At most one due retry. Switch, revision and limits are checked again here, then it is claimed."""
    wall, up = now
    with store(cfg) as con:
        waiting = [r for r in _open(con) if r["retry"]]
    for rec in waiting:
        since = rec["retry"]
        if wall < since["wall"] or up < since["up"]:  # a clock change or restart: wait the whole delay again
            with store(cfg) as con:
                cur = _get(con, rec["id"])
                cur["retry"] = {"wall": wall, "up": up}
                _put(con, cur)
            continue
        if wall - since["wall"] < DELAY_S or up - since["up"] < DELAY_S:
            continue
        try:
            row = job_row(cfg, rec["job"])
        except (OSError, sqlite3.Error):
            continue  # the revision can't be rechecked: nothing runs
        effect = "retry:" + digest(cfg["name"], rec["job"], rec["revision"], rec["artifact"])
        with store(cfg) as con:
            if not retries_enabled(fresh()):
                return False
            used = con.execute("select count(*) from claims where kind = 'retry' and at > ?", (wall - DAY_S,)).fetchone()[0]
            why = ""
            if row is None or row["version"] != rec["revision"]:
                why = "not retried: the post changed"
            elif used >= PER_DAY:
                why = "not retried: the daily limit is used up"
            elif not _claim(con, effect, "retry", wall):
                why = "not retried: this one's retry is already spent"
            if why:
                cur = _get(con, rec["id"])
                cur.update(note=why, retry=None)
                _put(con, cur)
                continue
        if retries_enabled(fresh()):
            _run(cfg, rec, effect, now, reader, again=True)
        return True
    return False


def cycle(cfg: dict, now: tuple[float, float] | None = None, reader=None, fresh=None) -> None:
    """One pass, run by watch.sh. fresh: the profile as it is now, read again right before a retry."""
    if not enabled(cfg):
        return
    now, reader = now or clock(), reader or inspect
    fresh = fresh or (lambda: common.pipeline(cfg["name"], create=False))
    resolve(cfg, now[0])
    observe(cfg, now)
    if retries_enabled(cfg) and _retry(cfg, now, reader, fresh):
        return
    with store(cfg) as con:
        for rec in _open(con):
            effect = "inspect:" + rec["id"]
            if _claim(con, effect, "inspect", now[0]):
                break
        else:
            return
    _run(cfg, rec, effect, now, reader, again=False)


def view(cfg: dict) -> list[dict]:
    """Open incidents for the status page. Reads only; raises when the store is there but can't be read."""
    p = cfg["data"] / STORE
    if not enabled(cfg) or not p.exists():
        return []
    con = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        if con.execute("pragma user_version").fetchone()[0] != SCHEMA:
            raise StoreError("unsupported incident store version")
        recs = _open(con)
    finally:
        con.close()
    reviewer = common.reviewer(cfg)
    owners = {"engineering": "Engineering", "technical": "Technical queue", "reviewer": reviewer}
    out = []
    for r in recs:
        route, step, impact = ROUTES[r["class"]]
        facts = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in r["evidence"].items())
        said = [impact, "evidence: " + (facts or "the recorded reason only, no counts"), r["note"],
                "handoff acknowledged" if r["acknowledged"] else f"handoff to {owners[route]} not acknowledged"]
        out.append({"id": r["id"], "job": r["job"], "revision": r["revision"], "class": r["class"], "route": route,
                    "owner": owners[route], "next": step.format(reviewer=reviewer), "what": WHAT[r["class"]],
                    "detail": ". ".join(x for x in said if x) + ".", "first": r["first"], "seen": r["seen"]})
    return out


def acknowledge(cfg: dict, ident: str, now: float | None = None) -> bool:
    """The named owner has the handoff. The incident and its hold stay open."""
    if not enabled(cfg):
        return False
    with store(cfg) as con:
        rec = _get(con, ident)
        if not rec or rec["state"] != "open":
            return False
        rec["acknowledged"] = time.time() if now is None else now
        _put(con, rec)
    return True


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[2] not in ("cycle", "list", "ack"):
        sys.exit(__doc__)
    cfg = common.pipeline(sys.argv[1], create=False)
    if not enabled(cfg):
        return
    try:
        if sys.argv[2] == "cycle":
            cycle(cfg)
        elif sys.argv[2] == "list":
            for i in view(cfg):
                print(i["id"], i["job"], f"v{i['revision']}", i["what"], "→", i["owner"] + ".", i["detail"])
        elif not acknowledge(cfg, " ".join(sys.argv[3:])):
            sys.exit("no such open incident; see `list`")
    except (OSError, sqlite3.Error, StoreError, ValueError) as e:
        sys.exit(f"render diagnosis unavailable ({type(e).__name__}); nothing was retried")


if __name__ == "__main__":
    main()

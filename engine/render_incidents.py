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
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

CODES = ("coverage", "exclusion", "unknown")  # an exception's qa_code; anything else it says is "unknown"
HOLDS = ("permission", "budget", "conflict")  # an exception's hold_code, or a hold production itself decided
STORE, SCHEMA = "render-incidents.db", 3
OWNER = "render-owner.json"
PASS_LOCK = "render-incidents.lock"  # this mechanism's own: held by one pass, never removed  # data/: which process is running which render of this pipeline, while it runs
# Seconds a frame count may stand still before one progress interval is missed. A stage that isn't listed counts
# nothing while it runs ("starting", "checking"): it is unknown, never stalled.
INTERVALS = {"rendered": 300, "stitched": 300}
MISSED, DELAY_S, DAY_S, PER_DAY = 2, 300, 86400, 3
TRANSIENT_ERRNO = frozenset({errno.EAGAIN, errno.EINTR, errno.EBUSY, errno.EDEADLK, errno.ETIMEDOUT})
TRANSIENT_SQLITE = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED
JOB = re.compile(r"[A-Za-z0-9_.-]{1,80}(#[A-Za-z0-9_-]{1,20})?")
FACTS = ("expected_samples", "decoded_samples", "expected_s", "decoded_s")  # a coverage failure's qa_facts
ADVANCING = "progress is advancing again; waiting for the finished render"
QA_SAID = {"coverage": "the pictures or timing couldn't be verified",
           "exclusion": "a shot the footage rules exclude was found", "unknown": "a playback check didn't pass"}
_NUMBER = f"(?:{'|'.join(k.replace('_', ' ') for k in FACTS)}) [0-9][0-9.e+-]*"
QA_FIXED = re.compile(f"(?:{'|'.join(map(re.escape, QA_SAID.values()))})(?: \\({_NUMBER}(?:, {_NUMBER})*\\))?")
DRIFTED = "not retried: the post, its approval or its owner changed"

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
    "permission": ("owner", "Decide whether to restore the access that was refused",
                   "blocked: access was refused, so this render didn't finish"),
    "budget": ("owner", "Decide whether to allow more budget; nothing is spent meanwhile",
               "blocked: a budget limit stopped this render"),
    "conflict": ("reviewer", "Choose between the two instructions; only {reviewer} changes approved material",
                 "held: not rendered until one instruction is chosen"),
}
WHAT = {"coverage": "incomplete frame coverage", "exclusion": "a footage exclusion", "unknown": "a check without a "
        "recorded reason", "stalled": "render progress stopped", "permission": "an access refusal",
        "budget": "a budget limit", "conflict": "conflicting instructions"}


class StoreError(Exception):
    pass


class Disabled(Exception):
    """The switch went off: nothing more is written."""


def enabled(cfg: dict) -> bool:
    s = cfg.get("render_diagnosis")
    return isinstance(s, dict) and s.get("enabled") is True


def retries_enabled(cfg: dict) -> bool:
    return enabled(cfg) and cfg["render_diagnosis"].get("retries") is True


def switch(cfg: dict) -> dict:
    """The switches as the profile's pipeline.json has them now; off when it can't be read. A config with no profile
    folder was built in memory and has nothing to read again."""
    if "dir" not in cfg:
        return cfg
    try:
        return {"render_diagnosis": json.loads((Path(cfg["dir"]) / "pipeline.json").read_text()).get("render_diagnosis")}
    except (OSError, ValueError, AttributeError):
        return {}


def _profile(cfg: dict) -> list | None:
    """The pipeline.json a retry was scheduled under. Switching anything off and on rewrites the file, even when no
    pass ran in between to see it."""
    if "dir" not in cfg:
        return None
    try:
        st = (Path(cfg["dir"]) / "pipeline.json").stat()
    except OSError:
        return None
    return [st.st_ino, st.st_mtime_ns, st.st_ctime_ns]


def _attribute(error: BaseException, name: str):
    try:
        return getattr(error, name, None)
    except Exception:  # noqa: BLE001  (a malformed error carries nothing)
        return None


def qa_code(error: BaseException) -> str | None:
    """The structured reason set where the check failed; None when there is none. Never taken from the message."""
    v = _attribute(error, "qa_code")
    if v is None:
        return None
    return next((code for code in CODES if type(v) is str and v == code), "unknown")


def qa_numbers(error: BaseException) -> dict:
    """The counts and timings a failed check supplied: only the listed names, only plain numbers of a sane size."""
    facts = _attribute(error, "qa_facts")
    if type(facts) is not dict:
        return {}
    return {k: facts[k] for k in FACTS if type(facts.get(k)) in (int, float) and 0 <= facts[k] <= 1e9}


def said(error: BaseException) -> str:
    """An error's words, for telling what kind it is. Never for a report."""
    try:
        return str(str(error))
    except Exception:  # noqa: BLE001
        return ""


def qa_report(error: BaseException) -> str:
    """All that is ever written about a failed playback check: fixed words for its qa_code, and its numbers."""
    numbers = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in qa_numbers(error).items())
    return QA_SAID[qa_code(error) or "unknown"] + (f" ({numbers})" if numbers else "")


def qa_known(text) -> str:
    """Stored words about a failed check, kept only when they are ones qa_report writes."""
    return text if type(text) is str and QA_FIXED.fullmatch(text) else QA_SAID["unknown"]


def clock() -> tuple[float, float, float]:
    """(wall time, seconds awake, seconds since boot with sleep). A delay or a stall needs the first two, so neither a
    clock change nor sleep counts as time passed; the daily limit needs the first and last."""
    return (time.time(), time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC)),
            time.clock_gettime(getattr(time, "CLOCK_MONOTONIC_RAW", time.CLOCK_MONOTONIC)))


def transient(e: BaseException) -> bool:
    """The only failures a read is ever retried for."""
    if isinstance(e, OSError):
        return e.errno in TRANSIENT_ERRNO
    return isinstance(e, sqlite3.OperationalError) and (getattr(e, "sqlite_errorcode", 0) or 0) & 0xff in TRANSIENT_SQLITE


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


@contextlib.contextmanager
def store(cfg: dict, fresh=None):
    """One transaction on data/render-incidents.db. A store written by another version is left alone. The switch is read
    before the file is touched, inside the transaction and again right before the commit; off raises Disabled."""
    def check() -> None:
        if not enabled(fresh() if fresh else switch(cfg)):
            raise Disabled
    check()
    p = cfg["data"] / STORE
    os.close(os.open(p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    con = sqlite3.connect(p, timeout=10, isolation_level=None)
    try:
        con.execute("begin immediate")
        check()
        version = con.execute("pragma user_version").fetchone()[0]
        if version not in (0, SCHEMA):
            raise StoreError("unsupported incident store version")
        if not version:
            con.execute("create table incidents (id text primary key, data text not null)")
            con.execute("create table claims (effect text primary key, kind text, at real, mono real, outcome text)")
            con.execute("create table progress (one integer primary key check (one = 1), data text not null)")
            con.execute("create table counter (n integer not null)")  # the order of renders and failures, not a clock
            con.execute("insert into counter values (0)")
            con.execute(f"pragma user_version = {SCHEMA}")
        yield con
        check()  # otherwise everything above is rolled back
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


def _next(con) -> int:
    con.execute("update counter set n = n + 1")
    return con.execute("select n from counter").fetchone()[0]


def _record(cfg: dict, con, job: str, revision: int, artifact: str, klass: str, evidence: dict, wall: float,
            inputs: str | None, execution: str | None = None) -> str:
    """Repeats are one incident. New evidence, or seeing it again after it was resolved, needs a new acknowledgement.
    What a retry rests on is what was recorded first: a repeat that finds it changed ends any retry for good."""
    job = job if JOB.fullmatch(job) else "job-" + digest(job)
    ident = digest(cfg["name"], job, revision, artifact, klass)
    authority = {"inputs": inputs, "execution": execution}
    rec = _get(con, ident)
    if rec is None:
        rec = {"id": ident, "job": job, "revision": revision, "artifact": artifact, "class": klass, "first": wall,
               "seen": 0, "state": "open", "evidence": evidence, "acknowledged": None, "note": "", "retry": None,
               "outcome": "", "authority": authority, "drifted": False}
    else:
        if rec["state"] != "open" or rec["evidence"] != evidence:
            rec.update(state="open", evidence=evidence, acknowledged=None, outcome="")
        if authority != rec["authority"]:
            rec["drifted"] = True
            if rec["retry"]:
                rec.update(retry=None, note=DRIFTED)
    if rec["note"] == ADVANCING:
        rec["note"] = ""  # what was true before this was seen again
    rec.update(last=wall, seen=rec["seen"] + 1, execution=execution, seq=_next(con))
    _put(con, rec)
    return ident


def artifact_of(plan: dict) -> str:
    """What is rendered: the parts of the approved plan that decide the pictures and sound."""
    from autoedit import RENDER_KEYS
    return "plan:" + digest({k: plan.get(k) for k in RENDER_KEYS})


def _allow(check) -> None:
    if not check():
        raise Disabled


def fingerprint(cfg: dict, job: str, con=None, allowed=None, found: dict | None = None) -> str | None:
    """Everything local that a post's approval and state rest on: its whole record and the approval the card check saw.
    None: no such post. Raises when it can't be read, and Disabled when allowed() says no before either read.
    found: given the record's version, from that same read."""
    allowed = allowed or (lambda: enabled(switch(cfg)))
    _allow(allowed)
    own = con is None
    if own:
        con = _studio(cfg)
    try:
        _allow(allowed)
        cursor = con.execute("select * from scripts where source_id = ?", (job,))
        row = cursor.fetchone()
        if found is not None and row is not None:
            found["version"] = row[[c[0] for c in cursor.description].index("version")]
    finally:
        if own:
            con.close()
    if row is None:
        return None
    _allow(allowed)
    try:
        queued = json.loads((cfg["data"] / "render-queue.json").read_text()).get(job)
    except FileNotFoundError:
        queued = None
    return digest(list(row), queued)


def _note(cfg: dict, job: str, revision: int, plan: dict, klass: str, evidence: dict, con, now) -> str | None:
    """The hold or block is the caller's and stands whatever happens here."""
    try:
        try:
            inputs = fingerprint(cfg, job, con)
        except (OSError, ValueError, AttributeError, sqlite3.Error):
            inputs = None  # nothing to compare with later: never retried
        with store(cfg) as db:
            return _record(cfg, db, job, int(revision), artifact_of(plan), klass, evidence, (now or clock())[0], inputs)
    except Disabled:
        return None
    except Exception as e:  # noqa: BLE001  (diagnosis never changes what happens to a render)
        print(f"render diagnosis unavailable ({type(e).__name__})")
        return None


def render_failed(cfg: dict, job: str, revision: int, plan: dict, error: BaseException, con=None, now=None) -> str | None:
    """Note a render that was just held after its checks. con: the caller's own studio.db connection."""
    if not enabled(cfg):
        return None
    return _note(cfg, job, revision, plan, qa_code(error) or "unknown", qa_numbers(error), con, now)


def hold_reason(error: BaseException) -> str | None:
    """A structured permission, budget or instruction-conflict reason; None when the error says none."""
    v = _attribute(error, "hold_code")
    if type(v) is str and v in HOLDS:
        return v
    return "permission" if isinstance(error, PermissionError) else None


def render_blocked(cfg: dict, job: str, revision: int, plan: dict, reason: BaseException | str, con=None,
                   now=None) -> str | None:
    """Hand a structured block to who decides it. Changes nothing about the hold or the existing retries."""
    if not enabled(cfg):
        return None
    klass = reason if isinstance(reason, str) else hold_reason(reason)
    return _note(cfg, job, revision, plan, klass, {}, con, now) if klass in HOLDS else None


def _evidence(cfg: dict, source: str, plan: dict) -> Path:
    """Where the renderer keeps the evidence of this plan's check (autoedit.render_plan), named as it names it: with
    the locker-room rule on, for the current sampler."""
    from logbook import check_name
    cut = f"-c{plan['cut']}" if plan.get("cut") else ""
    return cfg["data"] / "drafts" / source / check_name(cfg, cut, plan.get("version"))


def _prior(path: Path):
    """The pass already on file as a render starts: [bytes, stamp], None when there is none, False when unreadable."""
    try:
        check = json.loads(path.read_text())
        return [check.get("sha256"), check.get("qa_passed_at")]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        return False


def _current_check(cfg: dict, path: Path, job: str, revision: int, allowed) -> dict | None:
    """The saved check as it stands now. With the locker-room rule on it counts only as a release would take it: this
    sampler and policy, the whole checked interval, these bytes and production's own record of the approved length."""
    import locker_room
    from logbook import approved_length
    _allow(allowed)
    check = json.loads(path.read_text())
    if locker_room.enabled(cfg):
        _allow(allowed)
        approved = approved_length(cfg, job, revision)
        if approved is None or not locker_room.bound(check, approved):
            return None
    return check


def _file_identity(path: Path) -> tuple:
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def render_verified(cfg: dict, source: str, job: str, revision: int, plan: dict, res: dict, now=None,
                    proof: dict | None = None) -> int:
    """The one way an incident closes: script.py reports a render that just passed its checks. proof: what owned() gave
    for that very run. Closes only the same post, revision and rendered plan, when
    - the incident is this run's own, or was recorded before this run started (by order, not by clock),
    - the pass was stamped during this run: it isn't the one already on file, and is strictly later than both the
      run's start and the incident (an earlier or equal second proves nothing), and
    - it is bound to the very bytes of the file, and with the locker-room rule on to the current sampler, policy,
      interval and approved length, and
    - the profile, the evidence's name, the evidence and the file are the same from the render's start to the close.
    Returns how many closed. source: the take the render was made from (where its evidence is)."""
    if not enabled(cfg) or not proof or proof["prior"] is False:
        return 0
    def on() -> bool:
        return enabled(switch(cfg))
    try:
        _allow(on)
        path = _evidence(cfg, source, plan)
        if path != proof["evidence"] or _profile(cfg) != proof["profile"]:
            return 0  # the rule or the profile changed while it rendered
        check = _current_check(cfg, path, job, revision, on)
        if check is None:
            return 0
        out = Path(res["output"])
        _allow(on)
        identity = _file_identity(out)
        sha = hashlib.sha256()
        _allow(on)
        with open(out, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                sha.update(chunk)
        passed = datetime.fromisoformat(check["qa_passed_at"])
        if (check.get("problems") != [] or check.get("sha256") != sha.hexdigest() or passed.tzinfo is None
                or check.get("bytes") != out.stat().st_size or not check["bytes"]
                or [check["sha256"], check["qa_passed_at"]] == proof["prior"]
                or passed.timestamp() <= proof["started"]):
            return 0
        artifact, closed = artifact_of(plan), 0
        with store(cfg) as con:
            # again, after the hashing and any wait for the store
            if (_profile(cfg) != proof["profile"] or _current_check(cfg, path, job, revision, on) != check
                    or _file_identity(out) != identity):
                return 0
            for rec in _open(con):
                if (rec["job"], rec["revision"], rec["artifact"]) != (job, revision, artifact) \
                        or not (rec["execution"] == proof["execution"] or rec["seq"] < proof["seq"]) \
                        or passed.timestamp() <= rec["last"]:
                    continue
                rec.update(state="resolved", retry=None, last=(now or clock())[0],
                           outcome=f"v{revision} passed its checks as file {check['sha256'][:16]}")
                _put(con, rec)
                closed += 1
        return closed
    except Disabled:
        return 0
    except Exception as e:  # noqa: BLE001  (unproven: the incident stays open)
        print(f"render diagnosis couldn't verify the render ({type(e).__name__})")
        return 0


def _studio(cfg: dict) -> sqlite3.Connection:
    return sqlite3.connect((cfg["data"] / "studio.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def job_row(cfg: dict, job: str) -> dict | None:
    """Production's own record of one post, read only. None: this pipeline has no such post."""
    con = _studio(cfg)
    try:
        row = con.execute("select status, version from scripts where source_id = ?", (job,)).fetchone()
        return {"status": row[0], "version": row[1]} if row else None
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


def process_identity(pid: int) -> str | None:
    """When a process started, so a reused process number is never taken for the same process."""
    try:
        # fixed locale and zone: the renderer and the watcher must print one start time the same way
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                           env=dict(os.environ, LC_ALL="C", TZ="UTC0"))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def lock_identity(cfg: dict) -> list | None:
    try:
        st = (cfg["data"].parents[1] / ".render.lock").stat()
    except OSError:
        return None
    return [st.st_dev, st.st_ino, st.st_mtime_ns]


def _owner_record(cfg: dict, raw: str) -> dict | None:
    """A readable, complete ownership record of this pipeline; None for anything else."""
    try:
        o = json.loads(raw)
        ok = (o["pipeline"] == cfg["name"] and type(o["pid"]) is int and o["pid"] > 0 and type(o["revision"]) is int
              and isinstance(o["job"], str) and JOB.fullmatch(o["job"]) and isinstance(o["process"], str)
              and isinstance(o["execution"], str) and isinstance(o["artifact"], str)
              and type(o["started"]) in (int, float))
    except (ValueError, KeyError, TypeError):
        return None
    return o if ok else None


def owner(cfg: dict) -> dict | None:
    try:
        return _owner_record(cfg, (cfg["data"] / OWNER).read_text())
    except (OSError, ValueError):
        return None


def _unlocked(cfg: dict) -> bool:
    """True only when there is provably no render lock."""
    try:
        (cfg["data"].parents[1] / ".render.lock").lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _gone(o: dict) -> bool | None:
    """Whether the recorded process has ended. None: that can't be told."""
    try:
        os.kill(o["pid"], 0)  # looks only
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    found = process_identity(o["pid"])
    return None if found is None else found != o["process"]


def ownership_clear(cfg: dict, rec: dict) -> bool:
    """For a retry: nobody else can be working on this post. Anything that can't be verified counts as somebody."""
    try:
        raw = (cfg["data"] / OWNER).read_text()
    except FileNotFoundError:
        return _unlocked(cfg)  # a lock without a record: someone renders, and it isn't known who
    except (OSError, ValueError):
        return False
    o = _owner_record(cfg, raw)
    if o is None:
        return False
    gone = _gone(o)
    if gone is None:
        return False
    if gone:
        return _unlocked(cfg)  # a lock held now isn't that record's: it can't be explained
    lock = lock_identity(cfg)
    same_lock = lock is not None and lock == o.get("lock")
    if o["execution"] == rec["authority"]["execution"]:
        return same_lock  # the very run this incident was recorded from, still holding its own lock
    return o["job"] != rec["job"] and (same_lock or _unlocked(cfg))


def _held(cfg: dict) -> tuple:
    """The ownership record and lock as they are this instant, to see that neither moved during a slower check."""
    try:
        raw = (cfg["data"] / OWNER).read_text()
    except FileNotFoundError:
        raw = None
    except (OSError, ValueError) as e:
        raw = type(e)  # unreadable: ownership_clear says it isn't clear
    return raw, _unlocked(cfg), lock_identity(cfg)


def _bound(lock: list) -> bool:
    """Whether the watcher that started this process made this very lock itself (watch.sh bind_lock)."""
    return os.environ.get("RENDER_LOCK_BINDING") == ":".join(map(str, lock))


@contextlib.contextmanager
def owned(cfg: dict, job: str, revision: int, plan: dict):
    """script.py holds this around each of its renders. It gives that run's proof for render_verified (None when the
    store can't say where the run sits), and records who renders the exact revision: process, run, lock and pipeline.
    Without that record a render is never called stalled, and none is made unless the watcher that started this process
    made the lock itself: one found held, or taken over as stale, is nobody's here. It never affects the render. The record carries a digest of
    the post's record as the render started: what a retry of its stall would rest on."""
    run = None
    if enabled(cfg):
        try:
            with store(cfg) as con:
                seq = _next(con)
            evidence = _evidence(cfg, job.split("#")[0], plan)
            run = {"execution": uuid.uuid4().hex, "seq": seq, "started": time.time(), "evidence": evidence,
                   "profile": _profile(cfg), "prior": _prior(evidence) if enabled(switch(cfg)) else False}
        except Disabled:
            run = None
        except Exception as e:  # noqa: BLE001  (unrecorded: nothing closes and nothing is called stalled)
            print(f"render diagnosis unavailable ({type(e).__name__})")
    if run:
        try:
            lock = lock_identity(cfg)
            process = lock and _bound(lock) and process_identity(os.getpid())
            if process and enabled(switch(cfg)):
                found = {}
                try:
                    inputs = fingerprint(cfg, job, found=found)
                except (OSError, ValueError, AttributeError, sqlite3.Error):
                    inputs = None  # nothing to compare with later: never retried
                rec = {"pipeline": cfg["name"], "job": job, "revision": int(revision), "artifact": artifact_of(plan),
                       "pid": os.getpid(), "process": process, "execution": run["execution"], "lock": lock,
                       "started": run["started"], "inputs": inputs}
                p = cfg["data"] / OWNER
                _allow(lambda: enabled(switch(cfg)))  # reading the record took time: nothing is written once off
                if found.get("version", int(revision)) == int(revision):  # another revision than the post's: unknown
                    with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as f:
                        json.dump(rec, f)
        except Disabled:
            pass
        except Exception as e:  # noqa: BLE001
            print(f"render diagnosis unavailable ({type(e).__name__})")
    try:
        yield run
    finally:
        # the render took a long time: once off, even this run's own record is left where it is (it names a process
        # and lock that will be gone, so it proves nothing)
        if run and enabled(switch(cfg)) and (owner(cfg) or {}).get("execution") == run["execution"]:
            with contextlib.suppress(OSError):
                (cfg["data"] / OWNER).unlink()  # only this run's own record


def checkpoint(cfg: dict) -> tuple[dict, dict] | None:
    """(owner, frame count) of this pipeline's live render, only when the ownership record, progress record, process
    and lock are all one execution. None: unknown."""
    o = owner(cfg)
    if not o or not o.get("lock") or lock_identity(cfg) != o["lock"]:
        return None
    try:
        p = json.loads((cfg["data"].parents[1] / ".render-progress.json").read_text())
        pid, stage, done, total = p["pid"], p["stage"], p["done"], p["total"]
        if not (pid == o["pid"] and p["post"] == o["job"] and stage in INTERVALS and type(done) is int
                and type(total) is int and 0 <= done <= total and total > 0
                and float(p["started"]) >= o["started"] and float(p["updated"]) >= float(p["started"])):
            return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    if process_identity(pid) != o["process"] or owner(cfg) != o or lock_identity(cfg) != o["lock"]:
        return None  # asking takes a moment: the record and lock must still be the ones read
    return o, {"execution": o["execution"], "stage": stage, "done": done, "total": total}


def observe(cfg: dict, timer, fresh=None) -> None:
    """A frame count unchanged for two expected intervals is checked once. A heartbeat alone proves no progress."""
    on = fresh or (lambda: switch(cfg))
    got = checkpoint(cfg) if enabled(on()) else None
    with store(cfg, fresh) as con:
        wall, up = timer()[:2]  # after the count was read, and after any wait for the store
        if not got:
            con.execute("delete from progress")
            return
        o, cp = got
        row = con.execute("select data from progress").fetchone()
        prev = json.loads(row[0]) if row else None
        if not prev or prev["checkpoint"] != cp or up < prev["since"]:
            if prev and prev["checkpoint"]["execution"] == cp["execution"] and prev["checkpoint"] != cp:
                for rec in _open(con):
                    if rec["class"] == "stalled" and rec["execution"] == cp["execution"]:
                        rec["note"] = ADVANCING
                        _put(con, rec)
            prev = {"checkpoint": cp, "since": up, "checked": False}
        elif (not prev["checked"] and up - prev["since"] >= MISSED * INTERVALS[cp["stage"]]
              and enabled(on()) and checkpoint(cfg) == got):  # still the same run at the same count
            prev["checked"] = True  # recorded once, from the run's own record: production is read by the inspection
            inputs = o.get("inputs")
            _record(cfg, con, o["job"], o["revision"], o["artifact"], "stalled",
                    {k: cp[k] for k in ("stage", "done", "total")}, wall,
                    inputs if isinstance(inputs, str) else None, o["execution"])
        con.execute("insert or replace into progress values (1, ?)", (json.dumps(prev),))


def _claim(con, effect: str, kind: str, now: tuple) -> bool:
    """Committed before the work runs, so a run that stops partway has still spent it."""
    return con.execute("insert or ignore into claims values (?, ?, ?, ?, null)",
                       (effect, kind, now[0], now[2])).rowcount == 1


def _used_today(con, now: tuple) -> int:
    """Retries not proven a day old: both the wall clock and the time since boot must say so. After a restart a claim's
    boot time starts again, so it counts for up to a day of uptime more."""
    con.execute("update claims set mono = ? where mono > ?", (now[2], now[2]))
    return con.execute("select count(*) from claims where kind = 'retry' and not (? - at >= ? and ? - mono >= ?)",
                       (now[0], DAY_S, now[2], DAY_S)).fetchone()[0]


def _finish(cfg: dict, fresh, rec: dict, effect: str, timer, outcome: str, note: str,
            retry: dict | None = None) -> None:
    with store(cfg, fresh) as con:
        done = timer()  # a retry counts for a day from when it ended, not from when it was claimed
        con.execute("update claims set outcome = ?, at = case kind when 'retry' then ? else at end, "
                    "mono = case kind when 'retry' then ? else mono end where effect = ?",
                    (outcome, done[0], done[2], effect))
        cur = _get(con, rec["id"])
        keep = retry and not cur["drifted"] and cur["state"] == "open" and retries_enabled(fresh())
        cur.update(note=note, retry=retry if keep else None)
        _put(con, cur)


def _run(cfg: dict, fresh, rec: dict, effect: str, timer, reader, profile, again: bool) -> None:
    """The one read behind a claim. profile: the pipeline.json that authorized it."""
    switched_on = retries_enabled if again else enabled
    if not switched_on(fresh()) or _profile(cfg) != profile:  # nothing comes between this and the read
        _finish(cfg, fresh, rec, effect, timer, "skipped", "not read: switched off or the profile changed")
        return
    retry = None
    try:
        note, outcome = reader(cfg, rec), "read"
    except Exception as e:  # noqa: BLE001  (the failure's words are never kept)
        failed = timer()  # the delay starts when the read failed, however long it took
        note, outcome = "the local record couldn't be read", "failed"
        if not again and transient(e):
            retry = {"wall": failed[0], "up": failed[1], "profile": profile}
    _finish(cfg, fresh, rec, effect, timer, outcome, note, retry)


def _drop_retry(cfg: dict, fresh, ident: str, note: str) -> None:
    with store(cfg, fresh) as con:
        cur = _get(con, ident)
        cur.update(note=note, retry=None)
        _put(con, cur)


def _retry(cfg: dict, timer, reader, fresh) -> bool:
    """At most one due retry. It is claimed first; then the owner and the post's whole record (revision and approval,
    against what was recorded first) are checked, and right before the read the switches and the profile. Nothing of
    production's is read for one that isn't due."""
    with store(cfg, fresh) as con:
        seen = timer()  # a claim with no outcome ended at some unknown later time: count it from now
        con.execute("update claims set at = ?, mono = ?, outcome = 'unfinished' where kind = 'retry' "
                    "and outcome is null", (seen[0], seen[2]))
        waiting = [r for r in _open(con) if r["retry"]]
    for rec in waiting:
        since = rec["retry"]
        profile = since.get("profile")
        if profile != _profile(cfg):
            _drop_retry(cfg, fresh, rec["id"], "not retried: the profile changed after it was scheduled")
            continue
        wall, up = timer()[:2]
        if wall < since["wall"] or up < since["up"]:  # a clock change or restart: wait the whole delay again
            with store(cfg, fresh) as con:
                cur = _get(con, rec["id"])
                cur["retry"] = dict(since, wall=wall, up=up)
                _put(con, cur)
            continue
        if wall - since["wall"] < DELAY_S or up - since["up"] < DELAY_S:
            continue
        effect = "retry:" + digest(cfg["name"], rec["job"], rec["revision"], rec["artifact"])
        with store(cfg, fresh) as con:
            if not retries_enabled(fresh()):
                return False
            now = timer()
            rec, why = _get(con, rec["id"]), ""
            if not rec["retry"]:
                continue  # ended since it was listed
            if not rec["authority"]["inputs"]:
                why = "not retried: there is no record of its inputs to compare"
            elif _used_today(con, now) >= PER_DAY:
                why = "not retried: the daily limit is used up"
            elif not _claim(con, effect, "retry", now):
                why = "not retried: this one's retry is already spent"
            if why:
                cur = _get(con, rec["id"])
                cur.update(note=why, retry=None)
                _put(con, cur)
                continue
        def allowed() -> bool:
            return retries_enabled(fresh()) and _profile(cfg) == profile
        try:
            with store(cfg, fresh) as con:
                rec = _get(con, rec["id"])
            _allow(allowed)
            held = _held(cfg)
            same = (ownership_clear(cfg, rec)
                    and fingerprint(cfg, rec["job"], allowed=allowed) == rec["authority"]["inputs"])
            with store(cfg, fresh) as con:  # the incident itself, after the slower checks
                rec = _get(con, rec["id"])
            # last, after any wait for the store: the record and lock haven't moved since they were judged
            same = (same and rec["state"] == "open" and not rec["drifted"] and bool(rec["retry"])
                    and _held(cfg) == held)
        except Disabled:
            if not enabled(fresh()):
                raise  # all of diagnosis is off: not even this is written
            _finish(cfg, fresh, rec, effect, timer, "skipped", "not read: switched off or the profile changed")
            return True
        except Exception:  # noqa: BLE001  (spent: it isn't tried a third time)
            _finish(cfg, fresh, rec, effect, timer, "failed", "the inputs couldn't be rechecked; the retry is spent")
            return True
        if not same:
            _finish(cfg, fresh, rec, effect, timer, "skipped", DRIFTED)
        else:
            _run(cfg, fresh, rec, effect, timer, reader, profile, again=True)
        return True
    return False


@contextlib.contextmanager
def _alone(cfg: dict, fresh):
    """Whether this is the only pass over this pipeline; another one just leaves. So no pass judges a claim or a retry
    that a live one is working on. The system drops the lock with the process: a dead pass leaves nothing to remove."""
    _allow(lambda: enabled(fresh()))
    fd = os.open(cfg["data"] / PASS_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def cycle(cfg: dict, now=None, reader=None, fresh=None) -> None:
    """One pass, run by watch.sh. fresh: the switches as they are now, read again before every read and write. now: a
    fixed clock() triple or a function giving one; the time is taken again at each event, never once per pass."""
    if not enabled(cfg):
        return
    fresh = fresh or (lambda: switch(cfg))
    try:
        timer = now if callable(now) else (lambda: now) if now else clock
        with _alone(cfg, fresh) as alone:
            if alone:
                _pass(cfg, timer, reader or inspect, fresh)
    except Disabled:
        return


def _pass(cfg: dict, timer, reader, fresh) -> None:
    if not enabled(fresh()):
        return
    observe(cfg, timer, fresh)
    if retries_enabled(fresh()):
        if _retry(cfg, timer, reader, fresh):
            return
    else:
        with store(cfg, fresh) as con:
            waiting = [r["id"] for r in _open(con) if r["retry"]]
        for ident in waiting:
            _drop_retry(cfg, fresh, ident, "not retried: switched off")
    profile = _profile(cfg)  # what authorizes the claim and the read
    with store(cfg, fresh) as con:
        for rec in _open(con):
            effect = "inspect:" + rec["id"]
            if _claim(con, effect, "inspect", timer()):
                break
        else:
            return
    _run(cfg, fresh, rec, effect, timer, reader, profile, again=False)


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
    owners = {"engineering": "Engineering", "technical": "Technical queue", "reviewer": reviewer,
              "owner": common.creator(cfg)}
    out = []
    for r in recs:
        route, step, impact = ROUTES[r["class"]]
        facts = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in r["evidence"].items())
        missing = [k.replace("_", " ") for k in FACTS if r["class"] == "coverage" and k not in r["evidence"]]
        said = [impact, "evidence: " + (facts or "the recorded reason only, no counts"),
                "the check did not supply: " + ", ".join(missing) if missing else "", r["note"],
                "handoff acknowledged" if r["acknowledged"] else f"handoff to {owners[route]} not acknowledged"]
        out.append({"id": r["id"], "job": r["job"], "revision": r["revision"], "class": r["class"], "route": route,
                    "owner": owners[route], "next": step.format(reviewer=reviewer), "what": WHAT[r["class"]],
                    "detail": ". ".join(x for x in said if x) + ".", "first": r["first"], "seen": r["seen"]})
    return out


def acknowledge(cfg: dict, ident: str, now: float | None = None) -> bool:
    """The named owner has the handoff. The incident and its hold stay open."""
    if not enabled(cfg):
        return False
    try:
        with store(cfg) as con:
            rec = _get(con, ident)
            if not rec or rec["state"] != "open":
                return False
            rec["acknowledged"] = time.time() if now is None else now
            _put(con, rec)
    except Disabled:
        return False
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

#!/usr/bin/env python3
"""Applies an approved automatic deployment with no chat open (docs/owner-decisions.md, "Automatic deployment"): one
exact local fast-forward per receipt, then it records what happened and exits. It calls no model and no network, pushes
and restarts nothing, and reads only the automatic store (engineering_approvals.AUTO_BOOK), the trusted checkpoint and
the selector. launchd runs it (engine/install-approved-deploy.sh).

  python3 engine/approved_deploy.py init <pipeline>     create the job store (never overwrites one)
  python3 engine/approved_deploy.py run <pipeline>      apply or settle what is eligible, then exit
  python3 engine/approved_deploy.py status <pipeline>   the recorded jobs
  python3 engine/approved_deploy.py probe <pipeline>    read the pinned checkpoint and selector, and record whether that
                                                        worked (run under launchd by the installer)
  python3 engine/approved_deploy.py probed|plist|probe-plist <pipeline>   used by the installer

Each job is one receipt: intent → waiting → applying → applied | blocked | present. Only waiting is tried again, and only
while the receipt lasts. applying is written before Git starts and is never retried, only read back."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# everything this needs is imported here, before any merge can change it
import deployment_guard as guard  # noqa: E402
import engineering_approvals as ea  # noqa: E402
import model_controls as mc  # noqa: E402
import owner_approvals as oa  # noqa: E402

JOBS, JOBS_MODE, PROBE = "auto-deploy-jobs-v1.sqlite3", "auto-deploy-jobs-v1", "auto-deploy-probe.json"
WAIT_S, INTERVAL_S = 90, 60
FINAL = ("applied", "blocked", "present")
KINDS = ("intent", "waiting", "applying", *FINAL)
# eligible code the owner's service may already have loaded: it needs the separately authorized refresh
SERVICE_CODE = tuple(f"engine/{m}.py" for m in (
    "status", "publish", "learning_metrics", "brief", "logbook", "release", "notion_api"))
MANUAL = "This approval can't be used again. The lead can queue the existing manual deployment."
NEXT = {"waiting": "Nothing to do: it is tried again until the approval expires.",
        "blocked": MANUAL,
        "mixed": "Production recovery needed: the lead restores the recorded paths to HEAD. The Watcher stays paused "
                 "until then.",
        "applied": "Nothing to do.", "present": "Nothing to do.", "intent": "Nothing to do.",
        "applying": "Nothing to do: the worker reads the result back."}
STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), mode text not null, profile text not null)",
    "create table events (seq integer primary key autoincrement, job text not null, kind text not null, "
    "at text not null, detail text not null)",
    "create unique index once on events (job, kind) where kind != 'waiting'",
    *(f"create trigger {t}_no_{verb} before {verb} on {t} begin select raise(abort, 'append-only'); end"
      for t in ("meta", "events") for verb in ("update", "delete")),
)


class Blocked(Exception):
    """This receipt will not be applied. The message is fixed words."""


class Waiting(Exception):
    """Not now; tried again while the receipt lasts. The message is fixed words."""


# ---------- the job store ----------

def jobs_path(name: str) -> Path:
    return mc.auth_dir(name) / JOBS


def _ever_approved(name: str) -> bool:
    """Whether the automatic store holds any approval, however old. Its jobs are the only record that it was used."""
    if not os.path.lexists(oa.store_path(name, ea.AUTO_BOOK)):
        return False
    with oa._store(name, timeout=10, book=ea.AUTO_BOOK) as con:
        return any(i["receipt"] and i["receipt"]["choice"] == "approved" for i in ea._items(con, name, auto=True))


def init(name: str) -> None:
    """Creates the job store only before the first approval: a lost one is never made again, since an empty one would
    let an applied receipt run a second time."""
    folder = mc._folder(name, create=True)
    path = jobs_path(name)
    if not os.path.lexists(path):
        if _ever_approved(name):
            raise mc.Unavailable("approvals exist but their job store is gone; it isn't recreated, so none can run "
                                 "again. Use the manual deployment")
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
                con.execute("pragma journal_mode = delete")
                con.execute("begin")
                for statement in STATEMENTS:
                    con.execute(statement)
                con.execute("insert into meta values (1, ?, ?)", (JOBS_MODE, name))
                con.execute("commit")
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
    with _jobs(name):
        pass


@contextlib.contextmanager
def _jobs(name: str, write: bool = False):
    path = jobs_path(name)
    mc._folder(name)
    if not os.path.lexists(path):
        raise mc.Unavailable("the deployment job store isn't initialized")
    mc._private(path)
    mc._sidecars(path)
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=10,
                              isolation_level=None)
        if write:
            con.execute("pragma synchronous = full")
        con.execute("begin immediate" if write else "begin")
        got = {tuple(sql.lower().split()) for (sql,) in con.execute("select sql from sqlite_master where sql is not null")
               if not sql.lower().startswith("create table sqlite_")}
        if (got != {tuple(s.lower().split()) for s in STATEMENTS}
                or con.execute("select id, mode, profile from meta").fetchall() != [(1, JOBS_MODE, name)]):
            raise mc.Unavailable("the deployment job store isn't valid")
        yield con
        con.execute("commit")
    except sqlite3.Error:
        raise mc.Unavailable("the deployment job store can't be read or written") from None
    finally:
        if con is not None:
            con.close()


def _read_jobs(con) -> dict:
    """{job: its identity and latest event}."""
    out: dict = {}
    for job, kind, at, detail in con.execute("select job, kind, at, detail from events order by seq"):
        try:
            got = json.loads(detail)
            if kind not in KINDS or type(got) is not dict or (job not in out) != (kind == "intent"):
                raise ValueError
        except ValueError:
            raise mc.Unavailable("the deployment job store isn't valid") from None
        base = out.get(job) or {"job": job, **got, "reason": "", "next": NEXT["intent"]}
        out[job] = {**base, **got, "state": kind, "at": at}
    return out


def jobs(name: str) -> list:
    with _jobs(name) as con:
        return list(_read_jobs(con).values())


def _move(name: str, job: str, kind: str, now: float, detail: dict, start: tuple) -> bool:
    """One transition, only from the states in start. The same waiting reason is recorded once."""
    with _jobs(name, write=True) as con:
        now_at = _read_jobs(con).get(job)
        if not now_at or now_at["state"] not in start:
            return False
        if kind == "waiting" and now_at["state"] == "waiting" and now_at["reason"] == detail["reason"]:
            return False
        con.execute("insert into events (job, kind, at, detail) values (?, ?, ?, ?)",
                    (job, kind, oa._at(now), oa._json({"next": NEXT[kind], **detail})))
    return True


def job_id(receipt: dict) -> str:
    """One receipt, its proposal and binding; never a date."""
    return oa._sha(oa._json([oa._sha(oa._json(receipt).encode()), receipt["proposal"], receipt["binding"]]).encode())


def _derive(name: str, now: float) -> None:
    """An intent for each approved, unexpired automatic receipt that has none. Only the automatic store is read."""
    if not os.path.lexists(oa.store_path(name, ea.AUTO_BOOK)):
        return
    with oa._store(name, timeout=10, book=ea.AUTO_BOOK) as con:
        items = ea._items(con, name, auto=True)
    for item in items:
        receipt = item["receipt"]
        if not receipt or receipt["choice"] != "approved" or now >= receipt["binding"]["expires"]:
            continue
        job = job_id(receipt)
        checkout, branch = json.loads(item["target"])
        detail = {"proposal": item["id"], "receipt": oa._sha(oa._json(receipt).encode()), "checkout": checkout,
                  "candidate": item["revision"], "base": item["evidence"]["bound"]["base"], "branch": branch,
                  "paths": item["evidence"]["bound"]["paths"]}
        with _jobs(name, write=True) as con:
            if job not in _read_jobs(con):
                con.execute("insert into events (job, kind, at, detail) values (?, 'intent', ?, ?)",
                            (job, oa._at(now), oa._json(detail)))


# ---------- the checks ----------

def authority(name: str, job: dict, now: float) -> dict:
    """The switch, the stored receipt, the recorded lead, the trusted checkpoint and the selector all still say this
    exact thing may be applied, and no manual request for it was declined → the proposal. Nothing is renewed, and no
    session variable is read."""
    cfg = mc.load_profile(name)
    if not ea.auto_enabled(cfg):
        raise Blocked("Automatic deployment is off for this pipeline.")
    try:
        with oa._store(name, timeout=10, book=ea.AUTO_BOOK) as con:
            item = ea.AUTO_BOOK.item(con, name, job["proposal"])
            lead = oa._recorded_lead(con, name, now, lapsed=True)
    except mc.Unavailable:
        raise Blocked("The automatic approval store can't be read or isn't valid.") from None
    receipt = item and item["receipt"]
    if not receipt or receipt["choice"] != "approved" or job_id(receipt) != job["job"]:
        raise Blocked("The approval receipt is missing, declined or not the one recorded.")
    if ea._standing(item) in ("held", "superseded") or receipt["binding"] != item["binding"]:
        raise Blocked("The request or its evidence changed after the approval.")
    binding = receipt["binding"]
    if now >= binding["expires"]:
        raise Blocked("The approval expired.")
    try:
        role, session, handoff = oa.read_checkpoint(Path(oa.pinned(cfg)))
    except mc.Unavailable:
        raise Blocked("The trusted checkpoint can't be read.") from None
    try:
        selector = oa.read_selector()
    except mc.Unavailable:
        raise Blocked("The orchestrator selector can't be read.") from None
    if role != selector:
        raise Blocked("The selector and the checkpoint name different leads.")
    if (session, handoff) != (binding["session"], binding["handoff"]):
        raise Blocked("Another lead or handoff has taken over since this was queued.")
    if lead != {"role": role, "session": session, "handoff": handoff}:
        raise Blocked("The recorded lead no longer matches the checkpoint.")
    try:  # last, with no store held: the automatic store is closed before the manual one is read
        ea._deployment_not_declined(item)
    except mc.Unavailable as e:
        raise Blocked(f"The manual requests don't allow it: {e}.") from None
    return item


def _environment() -> dict:
    """What the merge runs with: this user's own Git configuration, honestly, but no redirection, replacement objects,
    prompt or transport."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PATH=ea.GIT_PATH, LC_ALL="C", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1")
    return env


def _git_bin() -> str:
    return shutil.which("git", path=ea.GIT_PATH) or "/usr/bin/git"


def _configured(root: Path, *args: str, data: bytes = b"") -> bytes:
    """A read with the merge's own configuration."""
    try:
        done = subprocess.run([_git_bin(), *args], cwd=root, env=_environment(), input=data, capture_output=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise Blocked("Git's configuration can't be checked.") from None
    if done.returncode:
        raise Blocked("Git's configuration can't be checked.")
    return done.stdout


def merge_safe(root: Path, branch: str, paths: list) -> None:
    """No hook would run and nothing would transform a file, whether configured here or for this user. Nothing is
    switched off to get past one."""
    for record in _configured(root, "config", "--includes", "--list", "-z").split(b"\0"):
        key, _, value = record.decode("utf-8", "replace").partition("\n")
        key, value = key.lower(), value.strip().lower()
        if (key in ("core.hookspath", "core.worktree")
                or (key in ("core.autocrlf", "core.fsmonitor", "core.sparsecheckout") and value != "false")
                or (key == "core.symlinks" and value != "true")
                or (key.startswith("branch.") and key.endswith(".mergeoptions"))):
            raise Blocked("Git is configured with a hook path or option that could change the merge.")
    hooks = root / ".git" / "hooks"
    try:
        if hooks.is_dir() and any(not f.name.endswith(".sample") and os.access(f, os.X_OK) for f in hooks.iterdir()):
            raise Blocked("A Git hook would run.")
    except OSError:
        raise Blocked("The Git hooks can't be checked.") from None
    names = b"".join(os.fsencode(p) + b"\0" for p in paths)
    fields = _configured(root, "check-attr", "-z", "--stdin", "filter", "text", "eol", "crlf", "ident",
                         "working-tree-encoding", "merge", data=names).split(b"\0")
    if any(value not in (b"unspecified", b"unset") for value in fields[2::3]):
        raise Blocked("A Git attribute would filter or convert an affected file.")
    for record in _configured(root, "--literal-pathspecs", "ls-files", "-v", "-z", "--", *paths).split(b"\0"):
        if record and not record.startswith(b"H "):
            raise Blocked("An affected file is hidden from Git's own checks.")


def _exact(root: Path, job: dict, item: dict) -> None:
    bound = item["evidence"]["bound"]
    checkout, branch = json.loads(item["target"])
    if checkout != str(root) or (branch, bound["base"], item["revision"], bound["paths"]) != (
            job["branch"], job["base"], job["candidate"], job["paths"]):
        raise Blocked("The request is for another checkout or differs from what was approved.")


def preflight(root: Path, job: dict, item: dict) -> None:
    _exact(root, job, item)
    try:
        if ea.checkout_facts(root, job["branch"], job["base"], job["candidate"]) != job["paths"]:
            raise Blocked("The changed paths differ from what was approved.")
        failed = ea.auto_problem(root, job["base"], job["candidate"])
    except mc.Unavailable as e:
        raise Blocked(f"The checkout can't take it: {e}.") from None
    if failed:
        raise Blocked(f"The lead has to release this one: {failed}.")
    merge_safe(root, job["branch"], job["paths"])


def _ready(root: Path) -> None:
    """Reasons to wait. The render lock is only looked at."""
    if any(os.path.lexists(root / ".git" / n) for n in guard.BUSY):
        raise Waiting("A Git operation is in progress in the checkout.")
    if os.path.lexists(root / "workspace" / ".render.lock"):
        raise Waiting("An edit is still rendering.")
    if guard.paused(root):
        raise Waiting("An earlier deployment needs recovery.")


# ---------- applying ----------

def fast_forward(root: Path, candidate: str, lock: int) -> None:
    """The one change. No timeout, no output pipe to break, its own process group, and it keeps the lock until it ends.
    What happened is read from the checkout afterwards, never from here."""
    subprocess.run([_git_bin(), "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "protocol.allow=never",
                    "merge", "--ff-only", "--no-stat", "--no-autostash", "--no-overwrite-ignore", candidate],
                   cwd=root, env=_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, pass_fds=(lock,), start_new_session=True)


def _state(root: Path, job: dict) -> str:
    """"applied", "unchanged" or "mixed", from HEAD, the branch, the index and the affected files."""
    try:
        head = ea._head(root, job["branch"])
        if head in (job["base"], job["candidate"]) and guard.matches_head(root, job["paths"]):
            return "applied" if head == job["candidate"] else "unchanged"
    except (mc.Unavailable, guard.GuardError, OSError):
        pass
    return "mixed"


def _marker(root: Path, name: str, job: dict, state: str) -> None:
    guard.write_marker(root, {"state": state, "pipeline": name, "job": job["job"], "base": job["base"],
                              "candidate": job["candidate"], "branch": job["branch"], "paths": job["paths"]})


def _verified(root: Path, paths: list) -> bool:
    """The recorded paths are the same in the current HEAD, the index and the worktree."""
    try:
        return guard.matches_head(root, paths)
    except (guard.GuardError, OSError):
        return False


def _settle_record(root: Path, name: str) -> None:
    """A guard record left "applying" with no applying job: the run ended before the job was marked (so Git never
    started) or after it was finished. It is cleared only against a verified checkout; otherwise it becomes "mixed"."""
    marker = guard.read_marker(root)
    if not marker or marker["state"] != "applying" or marker.get("pipeline") != name:
        return
    if any(j["job"] == marker.get("job") and j["state"] == "applying" for j in jobs(name)):
        return  # reading that job back settles it
    if _verified(root, marker["paths"]):
        guard.clear_marker(root)
    else:
        guard.write_marker(root, {**marker, "state": "mixed"})


def _finish(root: Path, name: str, job: dict, now: float, recovered: bool) -> None:
    """Record what an applying job actually did. It is never tried again."""
    got = _state(root, job)
    if got == "applied":
        kind, detail = "applied", {"reason": "Recovered: the checkout is at the approved commit." if recovered else "",
                                   "head": job["candidate"],
                                   "refresh": any(p in SERVICE_CODE for p in job["paths"])}
    else:
        reason = ("The fast-forward was interrupted or refused; the affected files are unchanged, and it isn't retried."
                  if got == "unchanged" else "The checkout is uncertain after the fast-forward.")
        kind, detail = "blocked", {"reason": reason, "next": MANUAL if got == "unchanged" else NEXT["mixed"]}
    marker = guard.read_marker(root)
    ours = marker and marker.get("job") == job["job"]
    if got == "mixed":
        _marker(root, name, job, "mixed")  # before the job is final: a crash between leaves the Watcher paused
    _move(name, job["job"], kind, now, detail, ("applying",))
    if got != "mixed" and ours:
        guard.clear_marker(root)


def _execute(root: Path, name: str, job: dict, lock: int, clock) -> None:
    def end(kind: str, reason: str, **more) -> None:
        _move(name, job["job"], kind, clock(), {"reason": reason, **more}, ("intent", "waiting"))

    try:
        item = authority(name, job, clock())
        _ready(root)
        try:
            if ea._head(root, job["branch"]) == job["candidate"]:
                return end("present", "Already present, not applied by the worker.")
        except mc.Unavailable as e:
            raise Blocked(f"The checkout can't take it: {e}.") from None
        preflight(root, job, item)
    except Waiting as e:
        return end("waiting", str(e))
    except Blocked as e:
        return end("blocked", str(e))
    _marker(root, name, job, "applying")  # first: the Watcher is paused before the job can ever read "applying"
    if not _move(name, job["job"], "applying", clock(), {"reason": ""}, ("intent", "waiting")):
        return _settle_record(root, name)
    try:  # the checkout again, then the authority once more: the checks take time and nothing may change unseen
        preflight(root, job, authority(name, job, clock()))
        _exact(root, job, authority(name, job, clock()))
    except Blocked as e:
        clean = _verified(root, job["paths"])
        if not clean:
            _marker(root, name, job, "mixed")
        _move(name, job["job"], "blocked", clock(), {"reason": str(e), "next": MANUAL if clean else NEXT["mixed"]},
              ("applying",))
        if clean:
            guard.clear_marker(root)
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        fast_forward(root, job["candidate"], lock)
    _finish(root, name, job, clock(), recovered=False)


def run(name: str, clock=time.time, wait: float = WAIT_S) -> None:
    cfg = mc.load_profile(name)
    on = ea.auto_enabled(cfg)
    if not os.path.lexists(jobs_path(name)):
        if on:
            raise mc.Unavailable("the deployment job store isn't initialized")
        return
    if on:
        with contextlib.suppress(mc.Unavailable):  # an unreadable store must not stop an applying job being settled
            _derive(name, clock())
    todo = [j for j in jobs(name) if j["state"] not in FINAL]
    root = oa.canonical_root()
    left = os.path.lexists(root.joinpath(*guard.FOLDER, "state.json"))
    if not todo and not left:
        return
    with guard.exclusive(root, wait) as lock:
        if lock is None:
            for job in todo:
                reason = "A Watcher run or another deployment is still going."
                if clock() >= _expiry(name, job):
                    _move(name, job["job"], "blocked", clock(), {"reason": "The approval expired."},
                          ("intent", "waiting"))
                else:
                    _move(name, job["job"], "waiting", clock(), {"reason": reason}, ("intent", "waiting"))
            return
        _settle_record(root, name)
        for job in [j for j in jobs(name) if j["state"] == "applying"]:  # settled whatever the switch says now
            _finish(root, name, job, clock(), recovered=True)
        for job in [j for j in jobs(name) if j["state"] in ("intent", "waiting")]:
            _execute(root, name, job, lock, clock)


def _expiry(name: str, job: dict) -> float:
    """When this job's receipt runs out; unknown: not yet (the next locked check blocks it)."""
    try:
        with oa._store(name, book=ea.AUTO_BOOK) as con:
            item = ea.AUTO_BOOK.item(con, name, job["proposal"])
        return item["receipt"]["binding"]["expires"]
    except (mc.Unavailable, TypeError, KeyError):
        return float("inf")


# ---------- for the pages (read-only) ----------

def ready(name: str) -> bool:
    """A new owner approval is only useful while its existing, private job store can record an outcome."""
    try:
        jobs(name)
        return True
    except (mc.Unavailable, OSError, ValueError, TypeError):
        return False


def guard_status() -> dict:
    """Global, passive and independent of the per-pipeline job store or switch. Never clear a marker here."""
    try:
        marker = guard.read_marker(oa.canonical_root())
        reason = guard.PAUSED[marker["state"]] if marker else ""
    except (mc.Unavailable, guard.GuardError, KeyError, OSError, ValueError, TypeError):
        reason = guard.PAUSED["unsafe"]
    return {"paused": bool(reason), "reason": reason}


def decisions(name: str, now: float) -> list:
    """Every automatic request (ea.auto_listing) with its job under "job", or None. A job's state, once there is one,
    is what stands: an applied request reads as "held" by the live checks, since the checkout has moved."""
    items = ea.auto_listing(name, now)
    by_proposal = {j["proposal"]: j for j in jobs(name)} if os.path.lexists(jobs_path(name)) else {}
    for item in items:
        item["job"] = by_proposal.get(item["id"])
    return items


def summary(cfg: dict, now: float) -> dict | None:
    """For the passive status page: the pending count, the jobs and whether the Watcher is paused, from the stores and
    the guard's record alone. No Git, selector, checkpoint or plan is read. None when off and nothing is recorded."""
    try:
        name = cfg["name"]
        on = ea.auto_enabled(cfg)
        recorded = os.path.lexists(jobs_path(name))
        if not on and not recorded:
            return None
        found = jobs(name) if recorded else []
        pending = None
        if on and not recorded:
            raise mc.Unavailable("the deployment job store isn't initialized")
        if on:
            with oa._store(name, book=ea.AUTO_BOOK) as con:
                lead = oa._recorded_lead(con, name, now, lapsed=True)
                items = ea._items(con, name, auto=True)
            pending = sum(ea.auto_effective(i, lead, now, lambda _: "")[0] == "pending" for i in items)
        keys = ("state", "candidate", "head", "at", "reason", "next", "refresh")
        return {"pending": pending, "paused": guard_status()["reason"],
                "jobs": [{k: j.get(k) for k in keys} for j in found], "problem": None}
    except Exception:  # noqa: BLE001  (never breaks the page)
        return {"pending": None, "paused": guard_status()["reason"], "jobs": [], "problem": "unavailable"}


# ---------- launchd and the command line ----------

def label(name: str, probe: bool = False) -> str:
    return f"com.contentstudio.{mc.profile_name(name)}.approved-deploy" + ("-probe" if probe else "")


def plist(name: str, probe: bool = False) -> bytes:
    """The job, and the one-time probe with the same interpreter and environment."""
    log = str(mc.auth_dir(name) / "auto-deploy.log")
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "probe" if probe else "run", name]
    job = {"Label": label(name, probe), "ProgramArguments": command, "RunAtLoad": True, "ProcessType": "Background",
           "AbandonProcessGroup": True, "Umask": 0o077, "StandardOutPath": log, "StandardErrorPath": log}
    if not probe:
        job["StartInterval"] = INTERVAL_S
    return plistlib.dumps(job)


def probe(name: str) -> bool:
    """Whether this process, as launchd starts it, can read the pinned checkpoint and the selector. Nothing of either
    is recorded."""
    pinned = oa.pinned(mc.load_profile(name))
    try:
        role = oa.read_checkpoint(Path(pinned))[0]
        ok = role == oa.read_selector()
    except mc.Unavailable:
        ok = False
    mc._folder(name, create=True)
    mc._write(mc.auth_dir(name) / PROBE, json.dumps({"ok": ok, "checkpoint": pinned, "python": sys.executable}))
    return ok


def probed(name: str) -> bool:
    """Whether the recorded probe passed for this checkpoint and interpreter."""
    try:
        got = json.loads((mc.auth_dir(name) / PROBE).read_text(encoding="utf-8"))
        return got == {"ok": True, "checkpoint": oa.pinned(mc.load_profile(name)), "python": sys.executable}
    except (OSError, ValueError):
        return False


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="approved_deploy.py", allow_abbrev=False)
    parser.add_argument("command", choices=("init", "run", "status", "probe", "probed", "plist", "probe-plist"))
    parser.add_argument("pipeline")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)
    try:
        name = mc.profile_name(args.pipeline)
        if args.command == "init":
            init(name)
        elif args.command == "run":
            run(name)
        elif args.command == "status":
            keys = ("state", "proposal", "candidate", "head", "at", "reason", "next", "refresh")
            print(json.dumps([{k: j.get(k) for k in keys} for j in jobs(name)]))
        elif args.command == "probe":
            ok = probe(name)
            print("deployment probe: " + ("the checkpoint is readable" if ok else "refused"))
            return 0 if ok else 1
        elif args.command == "probed":
            return 0 if probed(name) else 1
        else:
            if args.command == "probe-plist":  # an earlier probe's answer never stands for the next one
                (mc.auth_dir(name) / PROBE).unlink(missing_ok=True)
            sys.stdout.buffer.write(plist(name, args.command == "probe-plist"))
        return 0
    except ValueError:
        print("approved deploy: not a pipeline name", file=sys.stderr)
    except (mc.Unavailable, guard.GuardError) as e:
        print(f"approved deploy: {e}", file=sys.stderr)
    except OSError:
        print("approved deploy: a local file couldn't be used", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

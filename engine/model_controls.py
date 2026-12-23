#!/usr/bin/env python3
"""The owner's local page for the manual model choices (docs/model-controls.md, "The owner's page"). One profile per
service, on 127.0.0.1:8765 only, behind a password the owner chooses in the browser, or, with "owner_auth_mode":
"local-link", a one-time pairing link in a private local file and no password. It reads and writes the model
settings store through model_policy and launches nothing: a choice applies to the task's next natural run.

  python3 engine/model_controls.py init <pipeline>     create the sign-in and settings stores (never overwrites one)
  python3 engine/model_controls.py serve <pipeline>    the service (launchd runs it: engine/install-model-controls.sh)
  python3 engine/model_controls.py reset <pipeline>    forgotten password: sign everyone out and open setup again
  python3 engine/model_controls.py port|health|plist|check-plist <pipeline>   used by the installer

One dashboard, in tabs: Overview (the status page's recorded data, read-only), Engineering approvals, Skill approvals and
Models, each only while the profile has it on.

With "owner_approvals_enabled" on, the same page and sign-in also record the owner's skill approvals
(owner_approvals.py, docs/owner-decisions.md). Off, that page, its link and its store don't exist.
"engineering_approvals_enabled" does the same, separately, for engineering approvals (engineering_approvals.py).

No password, token, request or raw error is ever printed or logged."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import http.client
import json
import os
import plistlib
import re
import secrets
import signal
import socket
import socketserver
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

sys.path.insert(0, str(Path(__file__).resolve().parent))
if __name__ == "__main__":  # owner_approvals imports this module by name: it must get this one, not a second copy
    sys.modules.setdefault("model_controls", sys.modules[__name__])
import common  # noqa: E402
import model_policy as mp  # noqa: E402

HOST, PORT = "127.0.0.1", 8765
SERVICE = "content-studio-model-controls"
# local to this user: outside the repo, Drive and any synced folder, and nothing here is served
BASE = Path.home() / "Library" / "Application Support" / "ContentStudio" / "ModelControls"
RECEIPTS = "planner-read-receipts.sqlite3"  # routine_planner.RECEIPTS
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 5, "dklen": 32}
MAXMEM = 64 * 1024 * 1024
PASSWORD_MIN, PASSWORD_MAX = 12, 128
TOKEN_TTL, TOKEN_ROTATE, TOKEN_KEPT = 600, 300, 3
NONCE_TTL, NONCE_KEPT = 600, 500
IDLE_S, ABSOLUTE_S, SESSIONS_KEPT = 3600, 8 * 3600, 20
ATTEMPTS, ATTEMPT_WINDOW = 10, 300
BODY_MAX, SOCKET_TIMEOUT, CONNECTIONS = 4096, 10, 16
TICK_S = 5
NAMES = dict(zip(mp.MODELS, ("Sonnet 5.6", "Opus 5.6", "Haiku 4.5")))
PASSWORD_MODE, LINK_MODE = "password", "local-link"  # dashboard.owner_auth_mode
SIGNED_IN_BY = {PASSWORD_MODE: "password", LINK_MODE: "private local link"}  # a receipt's auth_method, in words
LINK_NOTE = ("You're signed in by the private local link, with no password. A recorded decision shows that such a "
             "session made it, not that you personally clicked: any program running as your macOS user could get one.")


class Unavailable(Exception):
    """Something this needs can't be used. The message is fixed words."""


def profile_name(name) -> str:
    """A single pipeline folder name: no separators, dots or anything a path could use."""
    if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)):
        raise ValueError("not a pipeline name")
    return name


def label(name: str) -> str:
    return f"com.contentstudio.{profile_name(name)}.model-controls"


def auth_dir(name: str) -> Path:
    return BASE / profile_name(name)


def open_page(name: str) -> Path:
    """The stable local file the status page links to. Its path is the only thing the link holds."""
    return auth_dir(name) / "open.html"


def load_profile(name: str) -> dict:
    try:
        return common.pipeline(profile_name(name), create=False)
    except (SystemExit, Exception):  # noqa: BLE001  (never echo the profile or what loading it said)
        raise Unavailable("the profile can't be loaded") from None


def auth_mode(cfg: dict) -> str:
    """How the owner signs in. Only a missing setting or dashboard section means the password; anything else
    unexpected, null included, is refused."""
    refused = Unavailable("dashboard.owner_auth_mode or the dashboard section is malformed")
    if not isinstance(cfg, dict):
        raise refused
    section = cfg.get("dashboard", {})
    if not isinstance(section, dict):
        raise refused
    mode = section.get("owner_auth_mode", PASSWORD_MODE)
    if mode not in (PASSWORD_MODE, LINK_MODE):
        raise refused
    return mode


def executable() -> str:
    import publish
    return publish.CLAUDE


# ---------- the private folder and the sign-in store ----------

def _private(path: Path, folder: bool = False) -> None:
    try:
        st = os.lstat(path)
    except OSError:
        raise Unavailable("the sign-in store is missing or unreadable") from None
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Unavailable("the sign-in folder or a file in it isn't private to this user")


def _ancestry(leaf: Path, create: bool = False, partial: bool = False) -> None:
    """Every folder from the root down to leaf is a real folder (no link) that no other account can swap: this user's or
    root's, and writable by others only when it is root's sticky folder. create: make the missing ones, 0700, each under
    parents already checked. partial: check the ones that exist and stop at the first that doesn't."""
    for path in [*reversed(leaf.parents), leaf]:
        if partial and not os.path.lexists(path):
            return
        try:
            if create and not os.path.lexists(path):
                with contextlib.suppress(FileExistsError):
                    os.mkdir(path, 0o700)
            st = os.lstat(path)
        except OSError:
            raise Unavailable("a needed folder is missing or unreadable") from None
        shared = st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.getuid()) or shared:
            raise Unavailable("a needed folder is a link, or another account can change it")


def _folder(name: str, create: bool = False) -> Path:
    """The pipeline's private folder, checked from the root down."""
    leaf = auth_dir(name)
    if leaf.is_relative_to(common.ROOT):
        raise Unavailable("the sign-in folder must be outside the repository")
    _ancestry(leaf, create)
    _private(BASE, folder=True)
    _private(leaf, folder=True)
    return leaf


def log_path(name: str) -> Path:
    return auth_dir(name) / "service.log"


def check_log(name: str, create: bool = False) -> None:
    """The service's log is this user's own regular 0600 file, never a link. create: make an absent one."""
    _folder(name)
    path = log_path(name)
    if create and not os.path.lexists(path):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.fchmod(fd, 0o600)
            os.close(fd)
    try:
        st = os.lstat(path)
    except OSError:
        raise Unavailable("the service log is missing or unreadable") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise Unavailable("the service log isn't a private file of this user's")


def plist_path(name: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label(name)}.plist"


def check_plist(name: str) -> None:
    """A launchd file already at this service's path must be its own: a private regular file of this user's with
    exactly this label and command. An absent one passes. Anything else is left alone."""
    path = plist_path(name)
    _ancestry(path.parent, partial=True)  # also before the installer makes a missing LaunchAgents folder
    if not os.path.lexists(path):
        return
    refused = Unavailable("a launchd file at this service's path isn't this service's; it was left alone")
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise refused
        got, want = plistlib.loads(path.read_bytes()), plistlib.loads(plist(name))
        if any(got.get(k) != want[k] for k in ("Label", "ProgramArguments")) or "Program" in got:
            raise refused
    except Unavailable:
        raise
    except Exception:  # noqa: BLE001  (unreadable or not a property list)
        raise refused from None


STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), schema integer not null, profile text not null, "
    "state text not null check (state in ('uninitialized', 'initialized')), epoch integer not null)",
    "create table credential (id integer primary key check (id = 1), salt blob not null, hash blob not null, "
    "n integer not null, r integer not null, p integer not null, dklen integer not null)",
    "create table audit (seq integer primary key autoincrement, at text not null, event text not null)",
    "create trigger audit_no_update before update on audit begin select raise(abort, 'append-only'); end",
    "create trigger audit_no_delete before delete on audit begin select raise(abort, 'append-only'); end",
)


def approvals():
    """owner_approvals, imported when asked for, because it imports this module. Importing it opens nothing."""
    import owner_approvals
    return owner_approvals


def engineering():
    """engineering_approvals, imported the same way."""
    import engineering_approvals
    return engineering_approvals


def automatic_deploy():
    """The opted-in deployment job records; importing this module starts nothing."""
    import approved_deploy
    return approved_deploy


def _sidecars(path: Path) -> None:
    """A database's journal files, when present, are this user's own private regular files."""
    for extra in ("-journal", "-wal", "-shm"):
        side = path.with_name(path.name + extra)
        try:
            st = os.lstat(side)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Unavailable("the sign-in folder or a file in it isn't private to this user")


def auth_path(name: str) -> Path:
    return auth_dir(name) / "auth.sqlite3"


def _audit(con, event: str) -> None:
    con.execute("insert into audit (at, event) values (?, ?)", (time.strftime("%Y-%m-%dT%H:%M:%S%z"), event))


def _read_auth(con, name: str) -> tuple[str, int, tuple | None]:
    """(state, epoch, (salt, hash) or None), from a store that is exactly as written here."""
    got = {tuple(sql.lower().split()) for (sql,) in con.execute("select sql from sqlite_master where sql is not null")
           if not sql.lower().startswith("create table sqlite_")}
    meta = None
    if got == {tuple(s.lower().split()) for s in STATEMENTS}:
        meta = con.execute("select schema, profile, state, epoch from meta").fetchall()
    if not meta or len(meta) != 1 or meta[0][:2] != (1, name) or type(meta[0][3]) is not int or meta[0][3] < 1:
        raise Unavailable("the sign-in store isn't valid")
    state, epoch = meta[0][2], meta[0][3]
    creds = con.execute("select salt, hash, n, r, p, dklen from credential").fetchall()
    if state == "uninitialized" and not creds:
        return state, epoch, None
    if state == "initialized" and len(creds) == 1:
        salt, digest, *params = creds[0]
        if (type(salt) is bytes and len(salt) == 16 and type(digest) is bytes and len(digest) == SCRYPT["dklen"]
                and params == [SCRYPT[k] for k in ("n", "r", "p", "dklen")]):
            return state, epoch, (salt, digest)
    raise Unavailable("the sign-in store isn't valid")


@contextlib.contextmanager
def _auth(name: str, write: bool = False, timeout: float = 1):
    """The validated store in one transaction → (connection, state, epoch, credential). Never creates a file."""
    path = auth_path(name)
    _folder(name)
    _private(path)
    _sidecars(path)
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=timeout,
                              isolation_level=None)
        # only a rollback journal makes an open read hold a reset back (authorized()); WAL wouldn't
        if con.execute("pragma journal_mode").fetchone()[0] != "delete":
            raise Unavailable("the sign-in store isn't valid")
        if write:
            con.execute("pragma synchronous = full")
        con.execute("begin immediate" if write else "begin")
        yield (con, *_read_auth(con, name))
        con.execute("commit")
    except sqlite3.Error:
        raise Unavailable("the sign-in store can't be read or written") from None
    finally:
        if con is not None:
            con.close()


def auth_state(name: str) -> tuple[str, int, tuple | None]:
    with _auth(name) as (_, state, epoch, cred):
        return state, epoch, cred


def init_auth(name: str) -> None:
    """For an authorized install: an absent store is created with the explicit uninitialized marker. One that exists is
    only validated."""
    folder = _folder(name, create=True)
    path = auth_path(name)
    if not os.path.lexists(path):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
                con.execute("pragma journal_mode = delete")
                con.execute("begin")
                for s in STATEMENTS:
                    con.execute(s)
                con.execute("insert into meta values (1, 1, ?, 'uninitialized', 1)", (name,))
                _audit(con, "initialized")
                con.execute("commit")
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
    auth_state(name)


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, maxmem=MAXMEM, **SCRYPT)


def set_password(name: str, password: str, expected_epoch: int, check=None) -> bool:
    """Only from the uninitialized marker of exactly expected_epoch → True, checked inside the write transaction; False
    when a password is already set or a reset came in between. check: called there, before anything is written;
    raising refuses."""
    salt = secrets.token_bytes(16)
    digest = _hash(password, salt)
    with _auth(name, write=True) as (con, state, epoch, _):
        if state != "uninitialized" or epoch != expected_epoch:
            return False
        if check:
            check()
        con.execute("insert into credential values (1, ?, ?, ?, ?, ?, ?)",
                    (salt, digest, SCRYPT["n"], SCRYPT["r"], SCRYPT["p"], SCRYPT["dklen"]))
        con.execute("update meta set state = 'initialized'")
        _audit(con, "password set")
    return True


def reset(name: str) -> None:
    """The owner's explicit local reset of a valid store: the password goes, every session ends and setup opens. A
    missing or damaged store is not reset. It waits for a change the service is in the middle of saving."""
    with _auth(name, write=True, timeout=10) as (con, *_):
        con.execute("delete from credential")
        con.execute("update meta set state = 'uninitialized', epoch = epoch + 1")
        _audit(con, "reset")


def init(name: str) -> None:
    cfg = load_profile(name)
    _folder(name, create=True)
    check_log(name, create=True)  # an unsafe one is refused before any store is made
    init_auth(name)
    mp.initialize(cfg)


def _write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".page-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _local_page(title: str, url: str, refresh: bool) -> str:
    """A private local file that only navigates: it never posts."""
    meta = f'<meta http-equiv="refresh" content="0;url={url}">' if refresh else ""
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
            f'{meta}<title>Model settings</title></head><body style="font:16px system-ui,sans-serif;padding:32px">'
            f'<p><a href="{url}">{html.escape(title)}</a></p></body></html>\n')


def _script_hash(script: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"


def _redirect_page(title: str, url: str) -> str:
    """The local-link mode's private local file: it replaces itself with url, and only that script may run."""
    script = f"location.replace({json.dumps(url)});"
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src {_script_hash(script)}">'
            '<meta name="referrer" content="no-referrer"><title>Model settings</title></head><body>'
            f'<p><a href="{html.escape(url)}">{html.escape(title)}</a></p><script>{script}</script></body></html>\n')


# ---------- history: the usage log and this profile's planner receipts ----------

def _receipt(r: dict) -> dict | None:
    """A planner receipt whose every field is of its own kind and agrees with its status, else None."""
    action, status, reason = common.ident(r.get("action")), r.get("status"), r.get("reason")
    requested, actual = common.model_name(r.get("requested_model")), r.get("actual_model")
    latency, cost, revision = r.get("latency_ms"), r.get("estimated_cost_usd"), r.get("selection_revision")
    ok = (action and requested and status in ("started", "verified", "unknown")
          and (actual is None or common.model_name(actual))
          and (latency is None or common.amount(latency, whole=True) is not None)
          and (cost is None or common.amount(cost) is not None)
          and (revision is None or common.amount(revision, whole=True) is not None))
    if not ok:
        return None
    if status == "verified":
        ok = actual == requested and requested in mp.MODELS and reason is None and latency is not None
    elif status == "started":
        ok = actual is None and reason is None and latency is None and cost is None
    else:
        ok = bool(common.ident(reason))
    return {"action": action, "status": status, "requested": requested, "actual": actual,
            "revision": revision} if ok else None


def receipts(cfg: dict) -> tuple[dict, int] | None:
    """(action → valid receipt, or None for a malformed one; how many are malformed), read-only. Empty with no file;
    None when the file can't be read."""
    path = Path(cfg["data"]).absolute() / RECEIPTS
    if not os.path.lexists(path):
        return {}, 0
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as con:
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute("select * from planner_read")]
    except (OSError, sqlite3.Error, ValueError):
        return None
    out, bad = {}, 0
    for r in rows:
        action = common.ident(r.get("action"))
        receipt = _receipt(r) if action not in out else None
        bad += receipt is None
        if action:
            out[action] = receipt
    return out, bad


_REPORTED = (("models", common.clean_models), ("requested_model", common.model_name), ("main_model", common.model_name),
             ("selection_revision", lambda v: common.amount(v, whole=True)))


def _instant(at) -> datetime | None:
    """A usage row's time as written by the engine, offset included, in UTC; None for anything else."""
    try:
        t = datetime.strptime(at, "%Y-%m-%dT%H:%M:%S%z")
        return t.astimezone(timezone.utc) if t.tzinfo else None  # some Pythons read %z as optional
    except (TypeError, ValueError, OverflowError):
        return None


def _garbled() -> set:
    """Attempt IDs whose row reports a model or revision that can't be read. The loader leaves such a field out, which
    must not pass for not reported."""
    out = set()
    for line in common.USAGE_LOG.read_bytes().split(b"\n"):
        try:
            r = json.loads(line.decode("utf-8"))
            if any(r.get(k) is not None and read(r[k]) is None for k, read in _REPORTED):
                out.add(common.ident(r.get("attempt_id")))
        except (ValueError, RecursionError, AttributeError):
            continue
    return out - {None}


def _contradicts(a: dict, receipt: dict) -> bool:
    """Whether what a usage row reports disagrees with its receipt. A verified read reports exactly one model."""
    if a["requested_model"] not in (None, receipt["requested"]):
        return True
    if receipt["status"] != "verified":
        return False
    return (a["main_model"] not in (None, receipt["actual"])
            or (a["models"] is not None and set(a["models"]) != {receipt["actual"]})
            or (receipt["revision"] is not None and a["selection_revision"] not in (None, receipt["revision"])))


def history(cfg: dict, now: float | None = None) -> dict:
    """This profile's attempts: rows that name it, and planner reads joined to its receipts by action ID. A planner read
    is "ok" only with a valid verified receipt that agrees with its own row. A receipt is joined to one row at most; an
    action that several rows claim is ambiguous and attributes nothing. A row with no pipeline and no join is never
    attributed. Each usage row counts once; nothing is ranked or compared."""
    import learning_metrics as lm
    out = {"rows": [], "recent": [], "observed": {}, "last": {}, "unattributed": 0, "problem": None, "receipts_problem": False,
           "without_usage": {}, "malformed": 0, "ambiguous": 0}
    got = receipts(cfg)
    if got is None:
        out["receipts_problem"] = True
    known, out["malformed"] = got or ({}, 0)
    try:
        data, garbled = {"attempt": {}, "legacy": []}, set()
        if common.USAGE_LOG.exists():
            data, garbled = lm.load([common.USAGE_LOG]), _garbled()
    except (OSError, ValueError):
        out["problem"] = "the usage log can't be read"
        return out
    today = datetime.fromtimestamp(now or time.time())
    until, since = f"{today:%Y-%m-%d}", f"{today - timedelta(days=6):%Y-%m-%d}"
    rows = [{**a, "garbled": aid in garbled} for aid, a in data["attempt"].items()] + data["legacy"]

    def planner(a) -> bool:
        return a["task"] == "planner-read" or a["policy_task"] == mp.PLANNER

    claims: dict = {}
    for a in rows:
        if planner(a) and a["job_id"]:
            claims[a["job_id"]] = claims.get(a["job_id"], 0) + 1
    name, mine, joined = cfg.get("name"), [], set()
    for a in rows:
        action = a["job_id"] if planner(a) else None
        ambiguous = claims.get(action, 0) > 1
        receipt = None if ambiguous or a["pipeline"] not in (None, name) else known.get(action)
        day = common.log_day(a["at"])
        if not (a["pipeline"] == name or (a["pipeline"] is None and receipt)):
            out["unattributed"] += bool(a["pipeline"] is None and day and since <= day <= until)
            continue
        status = None
        if planner(a):
            status = ("unreadable" if got is None else "ambiguous" if ambiguous else
                      "missing" if action not in known else "malformed" if receipt is None else receipt["status"])
            if receipt:
                joined.add(action)
                if a.get("garbled") or _contradicts(a, receipt):
                    status, receipt = "mismatch", None
        task = mp.PLANNER if planner(a) else a["policy_task"]
        main = a["main_model"] or (receipt["actual"] if receipt else None)
        revision = a["selection_revision"]
        if revision is None and receipt:
            revision = receipt["revision"]
        result = ("failed" if a["error"] is True else
                  "ok" if a["error"] is False and a["outcome"] == "ok" and status in (None, "verified") else "unknown")
        mine.append({**a, "day": day, "key": task if task in mp.TASKS else None, "main": main, "result": result,
                     "receipt": status, "selection_revision": revision,
                     "requested": a["requested_model"] or (receipt["requested"] if receipt else None)})
    for a in mine:
        if a["result"] == "ok" and a["key"] and a["main"] and a["day"]:
            key = (a["key"], a["main"])
            out["observed"][key] = max(a["day"], out["observed"].get(key, ""))
    # last actual: (model, day, behind). A planner read proves a model only through a receipt that verified it; any
    # other call by its main assistant's own report, held or not. behind: a later attempt, or one whose time can't be
    # read, proves none.
    attempts: dict = {}
    for a in mine:
        if a["key"]:
            proven = bool(a["main"]) and (not planner(a) or a["receipt"] == "verified")
            attempts.setdefault(a["key"], []).append((_instant(a["at"]), proven, a["main"], a["day"]))
    for key, tried in attempts.items():
        good = sorted((x for x in tried if x[0] and x[1]), key=lambda x: x[0])
        if not good:
            out["last"][key] = (None, None, True)
            continue
        when, _, model, day = good[-1]
        behind = any(at is None or (not proven and at > when) for at, proven, _, _ in tried)
        out["last"][key] = (model, day, behind)
    groups: dict = {}
    for a in mine:
        if a["day"] and since <= a["day"] <= until:
            groups.setdefault((a["key"] or "", a["requested"] or "", a["main"] or ""), []).append(a)
    for (task, requested, main), group in sorted(groups.items()):
        s = lm._summary(group)
        out["rows"].append({"key": task, "requested": requested, "main": main, "n": len(group),
                            **{k: sum(1 for a in group if a["result"] == k) for k in ("ok", "failed", "unknown")},
                            "models": sorted({m for a in group for m in a["models"] or {}}),
                            "cost": s["cost_usd_estimate"]["known_total"],
                            "cost_unknown": s["cost_usd_estimate"]["unknown"],
                            "seconds": s["seconds"]["median"], "seconds_n": s["seconds"]["n"],
                            "receipts": lm._count(a["receipt"] for a in group if a["receipt"]),
                            "last": max(a["at"] for a in group)})
    out["recent"] = sorted((a for a in mine if a["at"]), key=lambda a: a["at"], reverse=True)[:5]
    ambiguous = {action for action in known if claims.get(action, 0) > 1}
    out["ambiguous"] = len(ambiguous)
    out["without_usage"] = lm._count(r["status"] for action, r in known.items()
                                     if r and action not in joined and action not in ambiguous)
    return out


# ---------- the pages ----------

CSS = """
:root{color-scheme:light dark;--page:light-dark(#f3f5fb,#090c16);--card:light-dark(#fff,#11162a);--ink:light-dark(#0d1020,#e9ecf5);
--mute:light-dark(#4a4f5c,#a9b0c6);--zone:light-dark(#e9eeff,#1a2142);--line:light-dark(#d5dcf3,#2a3360);--rule:light-dark(#e8ebf6,#1e2644);
--cob:light-dark(#1240e0,#8aa2ff);--oncob:light-dark(#fff,#090c16);--bad:light-dark(#b8130b,#ff7a70);--wait:light-dark(#8a5200,#ffb84d)}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 -apple-system,system-ui,sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
a{color:var(--cob);text-underline-offset:3px}:focus-visible{outline:2px solid var(--cob);outline-offset:2px}
header{background:#1240e0;color:#fff;padding:16px 20px}header>div{max-width:1040px;margin:0 auto;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px 24px}
h1{margin:0;font-size:24px;letter-spacing:-.02em;line-height:1.2}header p{margin:0;color:#dfe6ff;font-size:13px}
h2{font-size:19px;margin:0 0 10px;letter-spacing:-.015em}h3{font-size:15px;margin:0}
main{max-width:1080px;margin:0 auto;padding:20px 20px 40px;display:grid;grid-template-columns:minmax(0,1fr);gap:24px}
main.narrow{max-width:460px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px}
.note{background:var(--zone);border-radius:8px;padding:10px 14px}.alert{border:1px solid var(--bad);border-radius:8px;padding:10px 14px}
p{margin:8px 0 0}small,.mute{color:var(--mute);font-size:13px}.bad{color:var(--bad)}.wait{color:var(--wait)}
.task{padding:14px 0;border-bottom:1px solid var(--rule)}.task:last-child{border:0}
.pick{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;margin-top:8px}.pick label{flex:1 1 260px;font-size:13px;color:var(--mute)}
label{display:block;margin-top:10px}
button,input,select{font:inherit;color:var(--ink);border:1px solid var(--line);background:var(--card);border-radius:8px;min-height:36px;padding:4px 12px}
input,select{width:100%;display:block}button{cursor:pointer}button:hover{border-color:var(--cob);color:var(--cob)}
button.primary{background:#1240e0;color:#fff;border-color:#1240e0}button:disabled,select:disabled{opacity:.55;cursor:default}
header button{background:transparent;color:#fff;border-color:#9fb0f5}header form{margin:0}
ul{margin:6px 0 0;padding-left:18px}summary{cursor:pointer;min-height:32px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:8px 10px 8px 0;border-bottom:1px solid var(--rule);vertical-align:top;font-size:13px}
th{color:var(--mute);font-size:12px}
@media(max-width:700px){main{padding:12px;gap:16px}header{padding:12px}.panel{padding:14px}button,input,select,summary{min-height:44px}
thead{display:none}tbody tr{display:block;padding:8px 0;border-bottom:1px solid var(--rule)}td{display:flex;justify-content:space-between;gap:12px;border:0;padding:2px 0;text-align:right}
td::before{content:attr(data-l);color:var(--mute);text-align:left}}
header a{color:#fff}
pre{white-space:pre-wrap;max-height:360px;overflow:auto;background:var(--zone);border-radius:8px;padding:10px;font-size:12px}
code{font-size:12px}
"""

# the signed-in shell, added after a page's own CSS (the overview's is the status page's)
TAB_CSS = """
header{background:#1240e0;color:#fff;padding:16px 20px 0}header :focus-visible{outline-color:#fff}
header>div,header>nav{max-width:1280px;margin:0 auto}header>div{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px 24px}
header form{margin:0;flex:none}header>div{flex-wrap:nowrap}.brand{flex:0 1 auto}header button{background:transparent;color:#fff;border-color:#9fb0f5}header button:hover{color:#fff;border-color:#fff}
.brand{display:flex;align-items:center;gap:12px}.brand svg{flex:none}
.tabs{display:flex;flex-wrap:wrap;gap:4px;margin-top:12px}
header .tabs a{display:flex;align-items:center;gap:8px;min-height:40px;padding:6px 16px;border-radius:8px 8px 0 0;color:#fff;font-weight:600;text-decoration:none}
header .tabs a:hover{background:#2b55e6}
header .tabs a[aria-current]{background:var(--page);color:var(--ink)}
header .tabs a:focus-visible{outline-offset:-4px}header .tabs a[aria-current]:focus-visible{outline-color:var(--cob)}
.badge{min-width:20px;padding:0 6px;border-radius:10px;background:#fff;color:#1240e0;font-size:12px;line-height:20px;text-align:center}
header .tabs a[aria-current] .badge{background:#1240e0;color:#fff}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
main:not(.narrow){max-width:1320px}.panel>p,.panel li{max-width:90ch}.pick label{max-width:520px}
@media(max-width:700px){header{padding:12px}.tabs{display:grid;grid-template-columns:1fr 1fr}
header .tabs a{justify-content:center;text-align:center;min-height:44px;padding:4px 8px;border:1px solid #9fb0f5;border-radius:8px}
header .tabs a[aria-current]{border-color:var(--page)}header button{min-height:44px}}
"""
ICON = ('<svg width="34" height="30" viewBox="0 0 34 30" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="30" height="20" '
        'rx="4"/><path d="M7 13h4l3-6 5 12 3-6h5M12 27h10"/></svg>')
# the dashboard's only pages: a fixed local path each, with no query
TABS = (("overview", "/", "Overview"), ("engineering", "/engineering", "Engineering approvals"),
        ("skills", "/approvals", "Skill approvals"), ("models", "/models", "Models"))
BACK = {"/save": "/models", "/retry": "/models", "/models": "/models", "/decide": "/approvals",
        "/approvals": "/approvals", "/decide-engineering": "/engineering", "/decide-auto-deploy": "/engineering",
    "/engineering": "/engineering"}
SHORTCUT = "Open the Watcher Dashboard shortcut on your Desktop again."

esc = html.escape


def waiting(cfg: dict, now: float) -> dict:
    """Each approval tab that is on → how many requests its store records as pending, or unavailable (never zero). The
    stores only: no Git, plan file or process."""
    out = {}
    for key, module in (("engineering", engineering), ("skills", approvals)):
        if module().enabled(cfg):
            try:
                out[key] = module().summary(cfg, now)
            except Exception:  # noqa: BLE001
                out[key] = None
            out[key] = out[key] or {"pending": None, "problem": "unavailable"}
            if key == "engineering" and module().auto_enabled(cfg):
                try:
                    auto = automatic_deploy().summary(cfg, now)
                except Exception:  # noqa: BLE001
                    auto = None
                counts = (out[key], auto)
                if all(isinstance(c, dict) and not c.get("problem") and type(c.get("pending")) is int
                       and c["pending"] >= 0 for c in counts):
                    out[key] = {"pending": sum(c["pending"] for c in counts), "problem": None}
                else:
                    out[key] = {"pending": None, "problem": "unavailable"}
    return out


def tab_links(cfg: dict, here: str, now: float) -> str:
    counts, out = waiting(cfg, now), []
    shown = {"overview": True, "models": mp.enabled(cfg) is not False or here == "models",
             **{key: True for key in counts}}
    for key, to, text in TABS:
        if not shown.get(key):
            continue
        badge = ""
        if key in counts:
            n = counts[key]["pending"]
            said = ("" if n == 0 else "?<span class=sr> count unavailable</span>" if n is None else
                    f"{int(n)}<span class=sr> waiting</span>")
            badge = f'<b class="badge" id="n-{key}"{"" if said else " hidden"}>{said}</b>'
        current = ' aria-current="page"' if key == here else ""
        out.append(f'<a href="{to}"{current}>{text}{badge}</a>')
    return f'<nav class="tabs" aria-label="Dashboard">{"".join(out)}</nav>'


def shell(title: str, sub: str, csrf: str, tabs: str) -> str:
    """The header every signed-in page shares. title and sub are markup."""
    return (f'<header><div><div class="brand">{ICON}<div>{title}{sub}</div></div><form method="post" action="/logout">'
            f'{_hidden(csrf=csrf)}<button>Sign out</button></form></div>{tabs}</header>')


def document(title: str, body: str, nonce: str, top: str = "", script: str = "", narrow: bool = False) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)}</title>'
            f'<style nonce="{nonce}">{CSS}{TAB_CSS if top else ""}</style></head><body>'
            + (top or f'<header><div><h1>{esc(title)}</h1></div></header>') +
            f'<main{" class=narrow" if narrow else ""}>{body}</main>'
            + (f'<script nonce="{nonce}">{script}</script>' if script else "") + "</body></html>")


def _hidden(**fields) -> str:
    return "".join(f'<input type="hidden" name="{k}" value="{esc(str(v))}">' for k, v in fields.items())


def _password(field: str, text: str, auto: str, uid: str = "") -> str:
    uid = uid or field
    return (f'<label for="{uid}">{text}</label><input id="{uid}" name="{field}" type="password" required '
            f'maxlength="{PASSWORD_MAX}" autocomplete="{auto}">')


PAIR_SCRIPT = """
const token = location.hash.slice(1);
history.replaceState(null, "", location.pathname);
if (/^[A-Za-z0-9_-]{43}$/.test(token)) {
  const form = document.getElementById("pair");
  form.elements.token.value = token;
  form.submit();
}
"""

SETUP_SCRIPT = """
const token = location.hash.slice(1);
if (token) document.getElementById("token").value = token;
history.replaceState(null, "", location.pathname);
"""


def last_actual(hist: dict, task: str) -> str:
    """The model last proven to have answered this task, from attributable records only; never the choice or default."""
    if hist.get("problem"):
        return "unknown, the usage log can't be read"
    if task not in hist["last"]:
        return "not recorded"
    model, day, behind = hist["last"][task]
    if not model:
        return "unavailable, no trustworthy record of which model answered"
    said = f"{model} ({day})"
    return f"latest unavailable; last trustworthy: {said}" if behind else said


def _labels(a: dict) -> str:
    return f'Complexity: {a["complexity"]}' + (" · control-sensitive, fixed" if a["control"] else "")


def _offered(model: str, exe: str) -> str:
    """The model ID, with a warning when this Claude Code's catalog can't be shown to list it. Nothing is substituted."""
    if model in mp.MODELS and mp.supported(model, exe):
        return model
    return f"{model} (unavailable: not in this Claude Code version's catalog)"


def _idle_choice(t: dict, snap: dict, exe: str) -> str:
    """What an inactive selectable task is configured to use, should it become active."""
    if snap["problem"]:
        return "Current choice can't be read"
    chosen, base = t["selected"], t["baseline"]
    lead = "Settings off, saved choice not read; " if snap["enabled"] is False else ""
    if chosen:
        return f"Chosen: {_offered(chosen, exe)}"
    if base:
        return f"{lead}Nothing chosen: profile baseline {_offered(base, exe)}"
    if t["key"] == mp.PLANNER:
        return f"{lead}Nothing chosen and no usable profile baseline"
    return f"{lead}Nothing chosen: Claude Code default (availability not checked)"


def settings_body(cfg: dict, snap: dict, hist: dict, csrf: str, draft: dict, message: str, exe: str,
                  generated: str) -> str:
    on = snap["enabled"]
    writable = on is True and not snap["problem"]
    parts = [f'<p class="note" role="status">{esc(message)}</p>' if message else ""]
    if on is False:
        parts.append('<p class="note">Configured, not active: model settings are off in this profile, so engine tasks '
                     "run as before and nothing here can be saved.</p>")
    elif snap["problem"]:
        parts.append(f'<p class="alert">Held: {esc(mp.REASONS[snap["problem"]])}. Nothing can be saved.</p>')
    parts.append('<p class="mute">Model choices apply on the next run.</p>'
                 '<details><summary>About model choices</summary><p>Saving starts nothing, schedules nothing and compares '
                 'nothing. Complexity and suggestions are fixed guidance, not measured quality or savings.</p></details>')
    eligible = [t for t in snap["tasks"] if t["eligible"]]
    active = "".join(_task_form(t, snap, hist, csrf, draft, writable, exe) for t in eligible if t["active"])
    parts.append(f'<section class="panel"><h2>Task models</h2>'
                 f'{active or "<p>No task with a selectable model runs in this profile.</p>"}</section>')
    section = cfg.get("routine_planner")
    cap = section.get("max_cost") if isinstance(section, dict) else None
    if type(cap) is int:
        parts.append(f'<details><summary>Planner budget · ${cap / 100:.2f} per read</summary>'
                     '<p>Checked against the command line estimate (not a bill). An over-budget read is not used. '
                     'Read-only here.</p></details>')
    def labelled(t, extra="") -> str:
        a = t["advice"]
        said = f' Suggested: {_offered(a["recommended"], exe)}.' if a["recommended"] else ""
        choice = f'<br><small>{esc(_idle_choice(t, snap, exe))}</small>' if t["eligible"] else ""
        return (f'<li><b>{esc(t["title"])}</b>{extra}{choice}<br><small>{esc(_labels(a) + "." + said)} {esc(a["note"])} '
                f'Last recorded actual: {esc(last_actual(hist, t["key"]))}.</small></li>')

    inactive = "".join(labelled(t, f': inactive, {esc(t["inactive_reason"])}') for t in eligible if not t["active"])
    fixed: dict = {}
    for t in snap["tasks"]:
        if not t["eligible"]:
            fixed.setdefault(t["reason"], []).append(t)
    locked = "".join(f"<li><b>{esc(reason)}</b><ul>{''.join(map(labelled, tasks))}</ul></li>"
                     for reason, tasks in fixed.items())
    parts.append('<details class="panel"><summary>Fixed and inactive tasks</summary>'
                 + (f"<ul>{inactive}</ul>" if inactive else "")
                 + f"<ul>{locked}</ul><p class=mute>No model at all: {esc(', '.join(snap['no_model']))}.</p></details>")
    parts.append('<details class="panel"><summary>Model usage and history</summary>' + _history(hist)
                 + f'<p class="mute">Generated {esc(generated)}.</p></details>')
    return "".join(parts)


def _evidence(task: str, model: str, hist: dict) -> str:
    day = hist["observed"].get((task, model))
    return f"observed on this task in local history, {day}" if day else mp.access(task, model)


def _task_form(t: dict, snap: dict, hist: dict, csrf: str, draft: dict, writable: bool, exe: str) -> str:
    key, chosen, base = t["key"], t["selected"], t["baseline"]
    want = draft.get(key, chosen or "")
    default = f"Profile baseline: {base}" if base else "Claude Code default"
    options = [f'<option value=""{" selected" if not want else ""}>{esc(default)}</option>']
    evidence = []
    for m in mp.MODELS:
        ok = mp.supported(m, exe)
        note = _evidence(key, m, hist) if ok else "not in this Claude Code version's catalog"
        evidence.append(f"<li>{esc(NAMES[m])}: {esc(note)}</li>")
        options.append(f'<option value="{m}"{" selected" if want == m else ""}{"" if ok else " disabled"}>'
                       f"{esc(NAMES[m])}{'' if ok else ' · unavailable'}</option>")
    options.append("<option disabled>Haiku 5.5 · unavailable</option>")
    now = (f"Chosen: {chosen}" if chosen else f"Nothing chosen: verified planner baseline {base}" if base
           else "Nothing chosen: Claude Code default")
    if snap["problem"]:
        now = "Current choice can't be read"
    elif snap["enabled"] is False:
        now = "Settings off: runs as before"
    state = ""
    if t["hold"]:
        state = f'<p class="bad">Held: {esc(mp.REASONS[t["hold"]["reason"]])} (since {esc(t["hold"]["at"])}).</p>'
    elif t["marker"]:
        kind = "Uncertain" if t["marker"]["reason"] == "uncertain" else "Running"
        state = (f'<p class="wait">{kind}: {esc(t["marker"]["message"])} (started {t["marker"]["age_s"] // 60} min '
                 "ago).</p>")
    off = "" if writable else " disabled"
    retry = ""
    if state and writable:
        keep = _hidden(csrf=csrf, task=key, revision=t["revision"])
        retry = (f'<form method="post" action="/retry" class="pick">{keep}'
                 f"<button>Retry {esc(t['title'])}</button><small>Keeps the choice and lets the next ordinary run try. "
                 "A call still running is not stopped.</small></form>")
    a = t["advice"]
    model = a["recommended"] and _offered(a["recommended"], exe)
    said = (f'<p><b>{esc(_labels(a))}</b> · Suggested: {esc(model or "none")}<br>'
            f'<small>Last recorded actual: {esc(last_actual(hist, key))}</small></p>')
    guidance = (f'<details><summary>Model guidance</summary><p>{esc(a["note"])}</p><ul>{"".join(evidence)}</ul>'
                '<p>Haiku 5.5: unavailable, not in the installed catalog.</p></details>')
    uid = f"m-{key}"
    return (f'<div class="task" id="{key}"><h3>{esc(t["title"])}</h3>{said}<p>{esc(now)}</p>{state}'
            f'<form method="post" action="/save" class="pick">{_hidden(csrf=csrf, task=key, revision=t["revision"])}'
            f'<label for="{uid}">Model<select aria-label="Model for {esc(t["title"])}" id="{uid}" name="model"{off}>{"".join(options)}'
            f'</select></label><button class="primary"{off}>Save</button></form>{retry}{guidance}</div>')


def _history(hist: dict) -> str:
    def title(key):
        return mp.TASKS[key].title if key else "Unclassified"

    def row(cells):
        return "<tr>" + "".join(f'<td data-l="{h}">{v}</td>' for h, v in cells) + "</tr>"

    def table(heads, rows):
        return ("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead><tbody>"
                + "".join(row(zip(heads, r)) for r in rows) + "</tbody></table>")

    def cost(known, unknown):
        return "unknown" if known is None else ("at least " if unknown else "") + f"${known:.2f}"

    def counts(d):
        return ", ".join(f"{esc(k)} {v}" for k, v in d.items())

    week = table(["Task", "Requested", "Main model", "Other models used", "Attempts", "OK / failed / unknown",
                  "Est. cost", "Median time", "Planner receipts", "Last"],
                 [[esc(title(r["key"])), esc(r["requested"] or "unknown"), esc(r["main"] or "unknown"),
                   esc(", ".join(m for m in r["models"] if m != r["main"]) or "none reported"), str(r["n"]),
                   f'{r["ok"]} / {r["failed"]} / {r["unknown"]}', cost(r["cost"], r["cost_unknown"]),
                   "unknown" if r["seconds"] is None else f'{r["seconds"]} s (n={r["seconds_n"]})',
                   counts(r["receipts"]) or "none", esc(r["last"][:16])] for r in hist["rows"]])
    recent = table(["When", "Task", "Requested", "Main model", "All models", "Result", "Receipt", "Est. cost", "Time",
                    "Revision"],
                   [[esc(a["at"][:19]), esc(title(a["key"])), esc(a["requested"] or "unknown"),
                     esc(a["main"] or "unknown"), esc(", ".join(a["models"] or {}) or "unknown"), a["result"],
                     a["receipt"] or "none", "unknown" if a["cost"] is None else f'${a["cost"]:.2f}',
                     "unknown" if a["seconds"] is None else f'{a["seconds"]} s',
                     "unknown" if a["selection_revision"] is None else str(a["selection_revision"])]
                    for a in hist["recent"]])
    notes = ["Costs are Claude Code's estimates, not charges. These are ordinary runs, not a controlled comparison."]
    if hist["unattributed"]:
        notes.append(f'{hist["unattributed"]} call(s) in the last 7 days name no pipeline (older or unattributed) and '
                     "are not counted here.")
    if hist["without_usage"]:
        notes.append(f'Planner receipts with no usage row (all time): {counts(hist["without_usage"])}.')
    if hist["malformed"]:
        notes.append(f'{hist["malformed"]} planner receipt(s) are malformed and verify nothing.')
    if hist["ambiguous"]:
        notes.append(f'{hist["ambiguous"]} planner receipt(s) are claimed by several usage rows and are not joined.')
    if hist["receipts_problem"]:
        notes.append("Planner receipts can't be read.")
    if hist["problem"]:
        week = recent = f'<p class="bad">Unknown: {esc(hist["problem"])}.</p>'
    else:
        week = week if hist["rows"] else "<p>No attributed calls in the last 7 days.</p>"
        recent = recent if hist["recent"] else "<p>No attributed call recorded.</p>"
    return (f'<section class="panel"><h2>Last 7 days</h2>{week}</section>'
            f'<section class="panel"><h2>Most recent attempts</h2>{recent}'
            + "".join(f'<p class="mute">{n}</p>' for n in notes) + "</section>")


# ---------- skill approvals ----------

def _visible(text: str) -> tuple[str, bool]:
    """Invisible and direction-changing characters written out, so what is read is what is there."""
    text = text.replace("\r\n", "\n")
    out = "".join(c if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp") else
                  f"\u27e8U+{ord(c):04X}\u27e9" for c in text)
    return out, out != text


def _file(f: dict, script: bool, preview: int) -> str:
    text, hidden = _visible(f["text"])
    flags = "".join(f' <b class="wait">{x}</b>' for x, on in (("script", script), ("executable", f["exec"]),
                                                              ("has hidden characters", hidden)) if on)
    cut = (f'<p class="bad">Truncated: the first {preview} of {len(text)} characters are shown. Read the file itself '
           "before deciding.</p>" if len(text) > preview else "")
    return (f'<details><summary><code>{esc(f["path"])}</code> {f["size"]} bytes{flags}</summary>'
            f'<p class="mute">sha256 {esc(f["sha256"])}</p>{cut}<pre>{esc(text[:preview])}</pre></details>')


def _evidence_list(item: dict) -> str:
    r = item["evidence"]["reported"]
    rows = [(label, r[key]) for key, label in (("provenance", "Provenance"), ("license", "License"),
                                               ("review", "Review"), ("source_url", "Source (not fetched)"),
                                               ("source_revision", "Source revision"),
                                               ("claimed_digest", "Claimed digest (bytes unverified)")) if key in r]
    if "screen" in r:
        same = r["screen_digest"] == item["digest"]
        file = next((f["path"] for f in item["files"] or () if f["sha256"] == r["screen_digest"]), None)
        tested = ("this exact tree" if same else f"the file {file} in this tree, not the whole tree" if file else
                  "different bytes: these results don't transfer to what is shown here")
        rows.append(("Earlier screens (run before any approval; not activation validation)",
                     f"{r['screen']} Tested digest {r['screen_digest']}: {tested}."))
    rows.append(("Scan", item["evidence"]["scan"]))
    return ('<p class="mute">Reported by the lead, not checked here:</p><ul>'
            + "".join(f"<li><b>{esc(k)}:</b> {esc(_visible(v)[0])}</li>" for k, v in rows) + "</ul>")


def _again(item: dict, password: bool) -> str:
    """The password field of a decision form, in the mode that asks for it again."""
    return _password("password", "Your password again", "current-password", "password-" + item["id"]) if password else ""


def _recorded(receipt: dict) -> str:
    return f'{esc(receipt["at"])}, signed in by {SIGNED_IN_BY[approvals().auth_method(receipt)]}'


def approvals_body(items: list, forms: dict, message: str, password: bool = True) -> str:
    oa = approvals()
    parts = [f'<p class="note" role="status">{esc(message)}</p>' if message else ""]
    history = []
    for item in items:
        files = item["files"] or []
        head = (f'<h2>{esc(item["name"])} <small>{esc(item["state"])}</small></h2>'
                f'<p>{esc(item["why"])}</p>')
        listing_ = "".join(_file(f, oa.is_script(f), oa.PREVIEW) for f in files)
        decided = item["receipt"]
        record = (f'<p>Recorded: <b>{esc(decided["choice"])}</b> on {_recorded(decided)}, for digest '
                  f'<code>{esc(decided["digest"])}</code></p>' if decided else "")
        form = ""
        if item["id"] in forms:
            form = (f'<p class="mute">Private offline evaluation only.</p>'
                    f'<form method="post" action="/decide">{_hidden(**forms[item["id"]])}<button disabled hidden></button>'
                    f'{_again(item, password)}'
                    '<p><button class="primary" name="choice" value="approved">Approve evaluation</button> '
                    '<button name="choice" value="declined">Decline</button></p></form>')
        evidence = (f'<p class="mute">Revision {item["revision"]} · Tree digest <code>'
                    f'{esc(item["digest"] or "none (source link only)")}</code></p>'
                    f'<p>Approving covers {esc(oa.ALLOWS)}. {esc(oa.NEVER)}</p>'
                    + _evidence_list(item) + listing_ + record)
        section = f'<section class="panel">{head}{form}<details><summary>Skill and evaluation details</summary>{evidence}</details></section>'
        (parts if item["state"] == "pending" else history).append(section)
    if not any(i["state"] == "pending" for i in items):
        parts.append("<p>No pending skill approvals.</p>")
    if history:
        parts.append(f'<details class="panel"><summary>Skill history ({len(history)})</summary>{"".join(history)}</details>')
    if not password:
        parts.append(f'<details><summary>Private link access</summary><p>{esc(LINK_NOTE)}</p></details>')
    return "".join(parts)


# ---------- engineering approvals ----------

def _engineering_item(item: dict, form: dict | None, password: bool) -> str:
    ea, r, bound = engineering(), item["evidence"]["bound"]["review"], item["evidence"]["bound"]
    said, deploy = item["evidence"]["said"], item["action"] == "deploy"
    auto = item.get("store") == ea.AUTO_MODE
    job = item.get("job") if auto else None
    expires = datetime.fromtimestamp(item["binding"]["expires"]).strftime("%b %-d %Y, %-I:%M %p")

    def rows(pairs):
        return "<ul>" + "".join(f"<li><b>{esc(k)}:</b> {esc(_visible(v)[0])}</li>" for k, v in pairs) + "</ul>"

    if deploy:
        checkout, branch = json.loads(item["target"])
        title = f"{'Automatic deployment' if auto else 'Deploy'} {item['revision'][:12]} to {branch}"
        target = [("Running checkout", checkout), ("Branch", branch), ("Expected base", bound["base"]),
                  ("Exact commit", item["revision"])]
        review = [("Commit review engine", r["reviewer_engine"]), ("Commit review model", r["reviewer_model"]),
                  ("Verdict", r["verdict"]),
                  ("Reviewed commit", r["revision"]), ("Reviewer session", r["reviewer_session"]),
                  ("Author session", r["author_session"]), ("Implementer session", r["implementer_session"]),
                  ("Checks and tests", r["checks"])]
        shown = (f'<details><summary>Changed paths ({len(bound["paths"])})</summary><ul>'
                 + "".join(f"<li><code>{esc(_visible(p)[0])}</code></li>" for p in bound["paths"])
                 + "</ul></details>")
    else:
        title = f"Start plan {item['target']}"
        target = [("Plan file", "/".join(ea.PLANS) + f"/{item['target']}.md"), ("Plan SHA-256", item["revision"])]
        review = [("Plan review model", r["reviewer_model"]), ("Verdict", r["verdict"]), ("Draft", r["draft"]),
                  ("Reviewed SHA-256", r["revision"]), ("Reviewer session", r["reviewer_session"]),
                  ("Author session", r["author_session"])]
        text, hidden = _visible(item["plan"])
        shown = (('<p class="wait">The plan has hidden characters; they are written out.</p>' if hidden else "")
                 + f'<details><summary>The whole plan as queued</summary>'
                 + f"<pre>{esc(text)}</pre></details>")
    decided = item["receipt"]
    effect = ("Deploy this commit once, automatically." if auto else
              "Deploy this commit once." if deploy else "Start this reviewed plan.")
    body = (f'<h2>{esc(title)} <small>{esc(item["state"])}</small></h2>'
            f'<p><b>{esc(_visible(said["synopsis"])[0])}</b></p>'
            f'<p class="mute">{esc(effect)}</p>'
            + (f'<p>{esc(item["why"])}</p>' if item["state"] not in ("pending", "approved", "applied") else ""))
    details = (f'<p>{esc(ea.AUTO_ALLOWS if auto else ea.ALLOWS[item["action"]])}</p>'
               + (f'<p>{esc(ea.EFFECT)}</p>' if deploy else "")
               + f'<p><b>Limits:</b> {esc(_visible(said["limits"])[0])}</p>'
               + (f'<p>Recorded: <b>{esc(decided["choice"])}</b> on {_recorded(decided)}.</p>' if decided else "")
               + rows(target) + f'<p class="mute">Request {esc(item["id"])}'
               + (f' replaces {esc(item["supersedes"])}' if item["supersedes"] else "")
               + f". Queued {esc(item['created'])}. Expires {esc(expires)} unless the lead renews it.</p>"
               + '<p class="mute">Reported by the lead, not checked here:</p>'
               + rows(review) + shown)
    if job:
        body += f'<p><b>Worker: {esc(str(job.get("state", "unavailable")))}</b> · {esc(str(job.get("at") or ""))}</p>'
        body += f'<p>{esc(str(job.get("reason") or ""))}</p>'
        if job.get("head"):
            details += f'<p>Recorded checkout: <code>{esc(str(job["head"]))}</code></p>'
        if job.get("refresh"):
            body += '<p class="wait">Owner service refresh needed (separate approval).</p>'
    elif auto and item["state"] == "approved":
        body += '<p>Worker queued.</p>'
    if job and job.get("next"):
        details += f'<p>{esc(str(job["next"]))}</p>'
    if form:
        what = "Approve automatic deployment" if auto else "Approve deployment" if deploy else "Approve start"
        action = "/decide-auto-deploy" if auto else "/decide-engineering"
        # a disabled first button: Enter in the password field submits nothing, so a choice is always clicked
        body += (f'<form method="post" action="{action}">{_hidden(**form)}<button disabled hidden></button>'
                 f'{_again(item, password)}'
                 f'<p><button class="primary" name="choice" value="approved">{what}</button> '
                 '<button name="choice" value="declined">Decline</button></p></form>')
    body += '<details><summary>Exact request and independent review evidence</summary>' + details + '</details>'
    return f'<section class="panel">{body}</section>'


def engineering_body(items: list, forms: dict, message: str, password: bool = True, auto_problem: bool = False) -> str:
    parts = [f'<p class="note" role="status">{esc(message)}</p>' if message else "",
             '<p class="alert">Automatic deployment records are unavailable.</p>' if auto_problem else ""]
    for heading, states in (("Pending approvals", ("pending",)), ("Worker active", ("intent", "waiting", "applying")),
                            ("Approved", ("approved",)), ("Applied deployments", ("applied", "present")),
                            ("Held or expired", ("held", "expired", "blocked")), ("History", ("declined", "superseded"))):
        found = [_engineering_item(i, forms.get(i["id"]), password) for i in items if i["state"] in states]
        if not found:
            continue
        if heading in ("Pending approvals", "Worker active"):
            parts.append(f"<h2>{heading} ({len(found)})</h2>{''.join(found)}")
        else:
            parts.append(f"<details class=panel><summary>{heading} ({len(found)})</summary>{''.join(found)}</details>")
    if not any(i["state"] == "pending" for i in items) and not auto_problem:
        parts.insert(1, "<p>No pending engineering approvals.</p>")
    parts.append('<details><summary>About approvals</summary><p>Plan and manual deployment decisions are recorded for the lead. '
                 'An automatic deployment approval authorizes the worker to apply the displayed exact commit once.</p>'
                 + (f'<p>{esc(LINK_NOTE)}</p>' if not password else "") + '</details>')
    return "".join(parts)


# ---------- the service ----------

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def check_scrypt() -> None:
    """This Python must run the password hash with exactly these parameters: there is no weaker fallback."""
    try:
        _hash("fictional-check", bytes(16))
    except (AttributeError, ValueError, TypeError, MemoryError, OSError):
        raise Unavailable("this Python can't run the password hash") from None


class Service(ThreadingHTTPServer):
    """One profile's page. Sessions, setup tokens and nonces live in memory only: a restart ends them all."""
    daemon_threads = True

    def __init__(self, name: str, port: int = PORT, clock=time.time):
        self.name, self.clock = profile_name(name), clock
        check_scrypt()
        self.mode = auth_mode(load_profile(self.name))  # fixed for this run: a change needs a restart
        self.moved = False
        self.epoch = self.mark(*auth_state(self.name)[:2])  # a missing or damaged store never serves
        self.secret = secrets.token_bytes(32)
        self.lock = threading.RLock()
        self.tokens: dict = {}
        self.issued = 0.0
        self.broken = False
        self.nonces: dict = {}
        self.sessions: dict = {}
        self.attempts: list = []
        self.slots = threading.BoundedSemaphore(CONNECTIONS)
        super().__init__((HOST, port), Handler)  # the port is owned before any token is written
        self.origin = f"http://{HOST}:{self.server_address[1]}"
        self.cookie = f"cs_model_{self.name}"

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # no reverse name lookup
        self.server_name, self.server_port = HOST, self.server_address[1]

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        print("model settings service: a request failed", file=sys.stderr)

    # -- the local files --

    # -- the sign-in mode --

    def mark(self, state: str, epoch: int):
        """What sessions, tokens and nonces are tied to. Without a password, an uninitialized store is normal, so
        its being initialized ends them too."""
        return (state, epoch) if self.mode == LINK_MODE else epoch

    def check_mode(self) -> None:
        """The profile still asks for the mode this service started in. Once it hasn't, or once it couldn't be read,
        nothing works until a restart."""
        try:
            same = auth_mode(load_profile(self.name)) == self.mode
        except Exception:  # noqa: BLE001  (unreadable or malformed: fail closed)
            same = False
        with self.lock:
            if same and not self.moved:
                return
            self.moved = True
            self.forget()
        raise Unavailable("the sign-in mode changed or couldn't be read; the service needs a restart")

    def forget(self) -> None:
        """Every token and session ends, and the bootstrap file this run wrote goes where it can."""
        self.tokens.clear()
        self.sessions.clear()
        if self.issued:
            self.drop_boot()

    def drop_boot(self) -> None:
        with contextlib.suppress(Unavailable, OSError):
            _folder(self.name)
            (auth_dir(self.name) / "bootstrap.html").unlink()

    def distrust_unsafe_boot(self) -> bool:
        """A bootstrap file that isn't this user's own regular 0600 file may have been read or replaced: its tokens
        end and it is removed (a link itself, never what it points to)."""
        boot = auth_dir(self.name) / "bootstrap.html"
        try:
            st = os.lstat(boot)
        except FileNotFoundError:
            return False
        except OSError:
            st = None
        if (st and stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o600
                and st.st_nlink == 1):
            return False
        with self.lock:
            self.tokens.clear()
        self.drop_boot()
        return True

    def token_key(self, purpose: str, mark, token: str) -> str:
        """A token is good for one purpose, mode, profile, credential state and run of this service."""
        return hmac.new(self.secret, f"{purpose}.{self.mode}.{self.name}.{mark}.{token}".encode(), "sha256").hexdigest()

    def server_close(self) -> None:
        if self.mode == LINK_MODE:
            with self.lock:
                self.forget()
        super().server_close()

    def sync(self, epoch) -> None:
        """A reset moves the store to a new epoch: every setup token, session and the stale bootstrap page go."""
        with self.lock:
            if epoch != self.epoch:
                self.tokens.clear()
                self.sessions.clear()
                (auth_dir(self.name) / "bootstrap.html").unlink(missing_ok=True)
                self.epoch = epoch

    def maintain(self) -> None:
        """Keep the two local files matching the sign-in state: a fresh setup token only while uninitialized."""
        with self.lock:
            folder = auth_dir(self.name)
            boot, opener = folder / "bootstrap.html", folder / "open.html"
            link = self.mode == LINK_MODE
            try:
                self.check_mode()
                state, epoch, _ = auth_state(self.name)
                mark = self.mark(state, epoch)
                self.sync(mark)
            except Unavailable:
                self.tokens.clear()
                self.sessions.clear()
                # remove the stale page only through a folder that still checks out, never through a redirected one
                with contextlib.suppress(Unavailable, OSError):
                    _folder(self.name)
                    _private(boot)
                    boot.unlink()
                if not self.broken:
                    print("model settings service: the sign-in store can't be used", file=sys.stderr)
                self.broken = True
                return
            self.broken = False
            if state == "initialized" and not link:
                self.tokens.clear()
                boot.unlink(missing_ok=True)
                page = _local_page("Open Watcher Dashboard", f"{self.origin}/login", True)
            else:
                now = self.clock()
                if self.distrust_unsafe_boot():
                    raise OSError("the bootstrap file wasn't private")
                self.tokens = {h: t for h, t in self.tokens.items() if t[0] == mark and t[1] > now}
                if not self.tokens or now - self.issued >= TOKEN_ROTATE or not boot.exists():
                    token = secrets.token_urlsafe(32)
                    url = f"{self.origin}/{'pair' if link else 'setup'}#{token}"
                    try:
                        _write(boot, _redirect_page("Open Watcher Dashboard", url) if link else
                               _local_page("Set up model settings", url, False))
                    except OSError:  # no usable file: no token works
                        self.tokens.clear()
                        with contextlib.suppress(OSError):
                            boot.unlink()
                        raise
                    self.tokens[self.token_key("pair" if link else "setup", mark, token)] = (mark, now + TOKEN_TTL)
                    while len(self.tokens) > TOKEN_KEPT:
                        del self.tokens[next(iter(self.tokens))]
                    self.issued = now
                page = (_redirect_page("Open Watcher Dashboard", "bootstrap.html") if link else
                        _local_page("Set up model settings", "bootstrap.html", True))
            try:
                same = opener.read_text(encoding="utf-8") == page and not opener.is_symlink()
            except (OSError, ValueError):
                same = False
            if not same:
                _write(opener, page)

    def keep(self, stop: threading.Event) -> None:
        while not stop.wait(TICK_S):
            try:
                self.maintain()
            except Exception:  # noqa: BLE001
                print("model settings service: the local page couldn't be updated", file=sys.stderr)

    # -- nonces, sessions, throttle --

    def nonce(self, purpose: str, epoch) -> str:
        head = f"{int(self.clock() + NONCE_TTL)}.{secrets.token_hex(12)}"
        signed = f"{self.mode}.{self.name}.{purpose}.{epoch}.{head}"
        return head + "." + hmac.new(self.secret, signed.encode(), "sha256").hexdigest()

    def use_nonce(self, purpose: str, epoch, value: str, once: bool = True) -> bool:
        """once False: only the signature and age, for a form whose token is itself single use."""
        m = re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{24})\.([0-9a-f]{64})", value)
        if not m:
            return False
        want = hmac.new(self.secret, f"{self.mode}.{self.name}.{purpose}.{epoch}.{m[1]}.{m[2]}".encode(),
                        "sha256").hexdigest()
        with self.lock:
            now = self.clock()
            self.nonces = {k: v for k, v in self.nonces.items() if v > now}
            if not hmac.compare_digest(want, m[3]) or int(m[1]) <= now:
                return False
            if not once:
                return True
            if m[2] in self.nonces or len(self.nonces) >= NONCE_KEPT:
                return False
            self.nonces[m[2]] = int(m[1])
        return True

    def allow_attempt(self) -> bool:
        with self.lock:
            now = self.clock()
            self.attempts = [t for t in self.attempts if now - t < ATTEMPT_WINDOW]
            if len(self.attempts) >= ATTEMPTS:
                return False
            self.attempts.append(now)
            return True

    def start_session(self, epoch: int) -> str:
        sid = secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            while len(self.sessions) >= SESSIONS_KEPT:
                del self.sessions[next(iter(self.sessions))]
            self.sessions[_digest(sid)] = {"csrf": secrets.token_urlsafe(32), "created": now, "seen": now,
                                           "epoch": epoch, "flash": ""}
        return sid

    def _live(self, sid: str | None, state: str, epoch: int, touch: bool = True) -> dict | None:
        """Under self.lock: this cookie's session, if it is of this epoch and neither idle nor too old."""
        if not sid:
            return None
        key, now = _digest(sid), self.clock()
        s = self.sessions.get(key)
        if not s:
            return None
        if (self.mode == PASSWORD_MODE and state != "initialized") or s["epoch"] != self.mark(state, epoch) \
                or now - s["seen"] >= IDLE_S \
                or now - s["created"] >= ABSOLUTE_S:
            del self.sessions[key]
            return None
        if touch:
            s["seen"] = now
        return s

    def session(self, sid: str | None, touch: bool = True) -> dict | None:
        """touch False: a request the page makes by itself, which doesn't keep an idle session alive."""
        if not sid:
            return None
        with self.lock:
            state, epoch, _ = auth_state(self.name)
            return self._live(sid, state, epoch, touch)

    # -- a decision form is bound to what it showed; nothing is kept for it --

    def challenge(self, sid: str, epoch: int, item: dict, expires: int | None = None) -> str:
        expires = expires or int(self.clock() + NONCE_TTL)
        binding = item["binding"]
        # each store signs its own kind of form, so one is never accepted as the other
        what = (["engineering-decision", item["store"], item["action"], item["id"], item["revision"]]
                if "store" in item else ["skill-decision", item["id"], item["revision"], item["digest"]])
        bound = json.dumps([*what, self.mode, self.name, _digest(sid), epoch, item["evidence_digest"], binding["session"],
                            binding["handoff"], binding["expires"], binding["seq"], expires])
        return f"{expires}." + hmac.new(self.secret, bound.encode(), "sha256").hexdigest()

    def check_challenge(self, value: str, sid: str, epoch: int, item: dict) -> bool:
        m = re.fullmatch(r"([0-9]{1,12})\.[0-9a-f]{64}", value)
        return bool(m) and int(m[1]) > self.clock() and hmac.compare_digest(
            value, self.challenge(sid, epoch, item, int(m[1])))

    @contextlib.contextmanager
    def authorized(self, sid: str | None, csrf: str, credential: tuple | None = None):
        """The signed-in session, held while the caller changes something. The service lock keeps sign-out and other
        requests away, and an open read of the sign-in store keeps a reset from another process from committing until
        the change is made. They are two files: this orders them, it isn't one transaction. credential: the (epoch,
        credential) a password was just checked against, which must still be the current one."""
        with self.lock, _auth(self.name) as (_, state, epoch, cred):
            session = self._live(sid, state, epoch)
            if not session or (credential is not None and credential != (epoch, cred)):
                raise Refused(401, "Sign in again.")
            if not hmac.compare_digest(csrf.encode(), session["csrf"].encode()):
                raise Refused(403)
            yield session


class Refused(Exception):
    def __init__(self, status: int, message: str = "The request was refused."):
        self.status, self.message = status, message


class Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT
    server_version, sys_version = "ModelControls", ""

    def log_message(self, *args):  # nothing about a request is logged
        pass

    def send_error(self, code, message=None, explain=None):  # the default page repeats parts of the request
        self.reply(code, "Request refused.\n", "text/plain; charset=utf-8")

    def reply(self, status: int, body: str = "", kind: str = "text/html; charset=utf-8", nonce: str = "",
              extra: tuple = (), script: str = "", connect: bool = False) -> None:
        data = body.encode()
        src = f"'nonce-{nonce}'" if nonce else "'none'"
        scripts = _script_hash(script) if script else src
        self.send_response(status)
        for k, v in (("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("Referrer-Policy", "same-origin"), ("X-Content-Type-Options", "nosniff"),
                     ("X-Frame-Options", "DENY"),
                     ("Content-Security-Policy", f"default-src 'none'; style-src {src}; script-src {scripts}; "
                                                 "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
                                                 + ("; connect-src 'self'" if connect else "")),
                     *extra):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def go(self, to: str, *extra) -> None:
        self.reply(303, extra=(("Location", to), *extra))

    def page(self, status: int, title: str, body: str, **more) -> None:
        nonce = secrets.token_urlsafe(16)
        self.reply(status, document(title, body, nonce, **more), nonce=nonce)

    def sid(self) -> str | None:
        found = [v for part in ";".join(self.headers.get_all("Cookie") or []).split(";")
                 for k, _, v in [part.strip().partition("=")] if k == self.server.cookie]
        return found[0] if len(found) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{20,100}", found[0]) else None

    def cookie(self, value: str, age: int) -> tuple:
        # not Secure: this is plain HTTP on the numeric loopback address
        return ("Set-Cookie", f"{self.server.cookie}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={age}")

    def host_ok(self) -> bool:
        return self.headers.get_all("Host") == [self.server.origin.removeprefix("http://")]

    def form(self) -> dict:
        h = self.headers
        if h.get_all("Origin") != [self.server.origin]:
            raise Refused(403)
        if h.get_all("Transfer-Encoding") or h.get_all("Content-Encoding"):
            raise Refused(400)
        length, kind = h.get_all("Content-Length") or [], h.get_all("Content-Type") or []
        if len(length) != 1 or not re.fullmatch(r"[0-9]{1,7}", length[0]):
            raise Refused(411)
        if int(length[0]) > BODY_MAX:
            raise Refused(413)
        if len(kind) != 1 or not re.fullmatch(r"application/x-www-form-urlencoded(; *charset=(?i:utf-8))?", kind[0]):
            raise Refused(415)
        raw = self.rfile.read(int(length[0]))
        if len(raw) != int(length[0]):
            raise Refused(400)
        try:
            pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=8,
                              errors="strict")
        except ValueError:
            raise Refused(400) from None
        out = dict(pairs)
        if len(out) != len(pairs):
            raise Refused(400)
        return out

    def do_GET(self):
        self.handle_route(self.get)

    def do_POST(self):
        self.handle_route(self.post)

    def handle_route(self, run) -> None:
        try:
            if not self.host_ok():
                raise Refused(421)
            self.server.check_mode()
            run()
        except Refused as e:
            hint = f"<p>{SHORTCUT}</p>" if e.status == 401 and self.server.mode == LINK_MODE else ""
            self.trouble(e.status, f'<p class="alert">{esc(e.message)}</p>{hint}')
        except Unavailable as e:
            self.trouble(503, f'<p class="alert">Unavailable: {esc(str(e))}.</p>')
        except (TimeoutError, ConnectionError):
            pass
        except Exception:  # noqa: BLE001  (fixed words only)
            print("model settings service: a request failed", file=sys.stderr)
            self.page(500, "Model settings", '<p class="alert">Something went wrong. Nothing more is shown.</p>',
                      narrow=True)

    def trouble(self, status: int, body: str) -> None:
        """A refusal or failure. A signed-in browser keeps the tabs and a way back to the one it was on."""
        back = BACK.get(self.path, "/")
        body += f'<p><a href="{back}">Back</a></p>'
        top = ""
        if status != 421:  # not for a request that named another host
            try:
                session = self.server.session(self.sid(), touch=False)
                if session:
                    here = next(key for key, to, _ in TABS if to == back)
                    top = self.shell(session, here, "<h1>Watcher dashboard</h1>")
            except Exception:  # noqa: BLE001  (what failed may be what the tabs need)
                top = ""
        self.page(status, "Watcher dashboard" if top else "Model settings", body, top=top, narrow=not top)

    def get(self) -> None:
        s = self.server
        link = s.mode == LINK_MODE
        if self.path == "/health":
            auth_state(s.name)
            self.reply(200, json.dumps({"service": SERVICE, "profile": s.name, "ready": True}), "application/json")
        elif self.path == "/pair" and link:
            self.pair_page()
        elif self.path == "/login" and not link:
            self.login_page()
        elif self.path == "/setup" and not link:
            if auth_state(s.name)[0] == "initialized":
                self.go("/login")
            else:
                self.setup_page()
        elif self.path == "/overview.json":
            self.snapshot()
        elif self.path in ("/", "/models") or (self.path == "/approvals" and self.approvals_on()) \
                or (self.path == "/engineering" and self.engineering_on()):
            session = s.session(self.sid())
            if not session:
                self.unsigned()
                return
            if self.path == "/":
                self.overview_page(session)
            elif self.path == "/models":
                with s.lock:
                    message, session["flash"] = session["flash"], ""
                self.settings(200, session, message)
            else:
                (self.approvals_page if self.path == "/approvals" else self.engineering_page)(session)
        else:
            self.reply(404, "Not found.\n", "text/plain; charset=utf-8")

    def unsigned(self) -> None:
        """Where a request without a session goes."""
        if self.server.mode == PASSWORD_MODE:
            self.go("/login")
        else:
            self.page(200, "Model settings", '<section class="panel"><p>This browser isn\'t signed in. Open the Watcher '
                      "Dashboard shortcut on your Desktop, or Model settings from the Watcher status page on this Mac; no "
                      "password is needed.</p></section>", narrow=True)

    def pair_page(self) -> None:
        s = self.server
        mark = s.mark(*auth_state(s.name)[:2])
        body = ('<section class="panel"><p>Signing in. If nothing happens, open Model settings from the Watcher status '
                'page again.</p></section><form id="pair" method="post" action="/pair">'
                f'{_hidden(nonce=s.nonce("pair", mark))}<input type="hidden" name="token" value=""></form>')
        nonce = secrets.token_urlsafe(16)
        self.reply(200, document("Model settings", body, nonce, narrow=True, script=PAIR_SCRIPT), nonce=nonce,
                   script=PAIR_SCRIPT)

    def pair(self, f: dict) -> None:
        """Trade the one-time token for a session. The token is checked before the throttle, so wrong ones can't lock
        a good one out."""
        s = self.server
        self.only(f, "nonce", "token")
        with s.lock:  # one submission consumes the token
            with _auth(s.name) as (_, state, epoch, _cred):
                mark = s.mark(state, epoch)
                s.sync(mark)
                if not s.use_nonce("pair", mark, f["nonce"], once=False):
                    raise Refused(403, "That link expired. Open Model settings from the status page again.")
                s.distrust_unsafe_boot()
                got, now = s.token_key("pair", mark, f["token"]), s.clock()
                if not any([hmac.compare_digest(got, h) and until > now for h, (_, until) in s.tokens.items()]):
                    if not s.allow_attempt():
                        raise Refused(429, "Too many attempts. Wait a few minutes.")
                    raise Refused(403, "That link was already used or expired. Open Model settings from the status "
                                       "page again.")
                s.check_mode()
                s.tokens.clear()
                sid = s.start_session(mark)
            try:
                s.maintain()  # the next opening gets its own token
            except (OSError, Unavailable):
                print("model settings service: the local page couldn't be updated", file=sys.stderr)
        self.go("/", self.cookie(sid, ABSOLUTE_S))

    def login_page(self, status: int = 200, message: str = "") -> None:
        note = f'<p class="alert" role="alert">{esc(message)}</p>' if message else ""
        state, epoch, _ = auth_state(self.server.name)
        if state != "initialized":
            body = ('<section class="panel"><p>No password is set yet. Open Model settings from the Watcher status '
                    "page to choose one.</p></section>")
        else:
            body = (f'{note}<form method="post" action="/login" class="panel">'
                    f'{_hidden(nonce=self.server.nonce("login", epoch))}'
                    f'{_password("password", "Password", "current-password")}'
                    '<p><button class="primary">Sign in</button></p></form>')
        self.page(status, "Model settings", body, narrow=True)

    def setup_page(self, status: int = 200, message: str = "", token: str = "") -> None:
        note = f'<p class="alert" role="alert">{esc(message)}</p>' if message else ""
        body = (f'{note}<form method="post" action="/setup" class="panel"><h2>Choose a password</h2>'
                f'<p class="mute">{PASSWORD_MIN} to {PASSWORD_MAX} characters. It can\'t be read back.</p>'
                f'{_hidden(nonce=self.server.nonce("setup", auth_state(self.server.name)[1]))}<input type="hidden" id="token" name="token" '
                f'value="{esc(token)}">{_password("password", "New password", "new-password")}'
                f'{_password("confirm", "New password again", "new-password")}'
                '<p><button class="primary">Set password</button></p></form>')
        self.page(status, "Model settings", body, narrow=True, script=SETUP_SCRIPT)

    def post(self) -> None:
        entry = ("/pair",) if self.server.mode == LINK_MODE else ("/login", "/setup")
        if self.path not in (*entry, "/save", "/retry", "/logout") \
                and not (self.path == "/decide" and self.approvals_on()) \
                and not (self.path == "/decide-engineering" and self.engineering_on()) \
                and not (self.path == "/decide-auto-deploy" and engineering().auto_enabled(load_profile(self.server.name))):
            raise Refused(404, "Not found.")
        fields = self.form()
        {"/pair": self.pair, "/login": self.login, "/setup": self.setup_password, "/save": self.save, "/retry": self.save,
         "/logout": self.logout, "/decide": self.decide, "/decide-engineering": self.decide_engineering,
         "/decide-auto-deploy": self.decide_engineering
         }[self.path](fields)

    def only(self, fields: dict, *names: str) -> None:
        if set(fields) != set(names):
            raise Refused(400)

    def login(self, f: dict) -> None:
        s = self.server
        self.only(f, "nonce", "password")
        state, epoch, cred = auth_state(s.name)
        if not s.use_nonce("login", epoch, f["nonce"]):
            raise Refused(403, "That sign-in form expired. Go back and reload it.")
        if not s.allow_attempt():
            raise Refused(429, "Too many attempts. Wait a few minutes.")
        password = f["password"]
        with s.lock:  # one scrypt at a time
            good = (state == "initialized" and len(password) <= PASSWORD_MAX
                    and hmac.compare_digest(_hash(password, cred[0]), cred[1]))
        if not good:
            self.login_page(401, "That password didn't match.")
            return
        with s.lock:  # the hash took a while: the store and the mode are asked again before a session exists
            if auth_state(s.name)[1:] != (epoch, cred):
                raise Refused(401, "The sign-in changed. Try again.")
            s.check_mode()
            s.attempts.clear()
            sid = s.start_session(epoch)
        self.go("/", self.cookie(sid, ABSOLUTE_S))

    def setup_password(self, f: dict) -> None:
        s = self.server
        self.only(f, "nonce", "token", "password", "confirm")
        with s.lock:  # one setup can win
            state, epoch, _ = auth_state(s.name)
            s.sync(epoch)
            if state != "uninitialized":
                raise Refused(409, "A password is already set.")
            if not s.use_nonce("setup", epoch, f["nonce"]):
                raise Refused(403, "That form expired. Open Model settings from the status page again.")
            if not s.allow_attempt():
                raise Refused(429, "Too many attempts. Wait a few minutes.")
            s.distrust_unsafe_boot()
            got, now = s.token_key("setup", epoch, f["token"]), s.clock()
            if not any([hmac.compare_digest(got, h) and of == epoch and until > now
                        for h, (of, until) in s.tokens.items()]):
                raise Refused(403, "That setup link expired. Open Model settings from the status page again.")
            password = f["password"]
            if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX or password != f["confirm"]:
                self.setup_page(400, f"Both entries must match and be {PASSWORD_MIN} to {PASSWORD_MAX} characters.",
                                f["token"])
                return
            if not set_password(s.name, password, epoch, s.check_mode):  # the hash took a while
                raise Refused(409, "The sign-in was reset or a password is already set. Nothing was changed.")
            s.tokens.clear()
            s.maintain()
        self.go("/login")

    def signed_in(self, f: dict) -> dict:
        session = self.server.session(self.sid())
        if not session:
            raise Refused(401, "Sign in again.")
        if not hmac.compare_digest(f.get("csrf", "").encode(), session["csrf"].encode()):
            raise Refused(403)
        return session

    def logout(self, f: dict) -> None:
        self.only(f, "csrf")
        sid = self.sid()
        with self.server.authorized(sid, f["csrf"]):
            self.server.sessions.pop(_digest(sid), None)
        self.go("/login" if self.server.mode == PASSWORD_MODE else "/", self.cookie("", 0))

    def save(self, f: dict) -> None:
        retry = self.path == "/retry"
        self.only(f, "csrf", "task", "revision", *([] if retry else ["model"]))
        self.signed_in(f)  # nothing is read or probed for a request that isn't signed in
        exe = executable()
        mp.cli_version(exe)  # it may have to ask for the version: not while the sign-in store is held
        with self.server.authorized(self.sid(), f["csrf"]) as session:
            conflict = self.change(f, retry, exe, session)
        if conflict:
            self.settings(409, session, conflict, {} if retry else {f["task"]: f["model"]})
        else:
            self.go(f"/models#{f['task']}")

    def still_allowed(self) -> None:
        """Asked inside the settings store's write transaction, under the service lock: reads the profile only."""
        self.server.check_mode()
        if mp.enabled(load_profile(self.server.name)) is not True:
            raise Refused(403, "Model settings are off or malformed in this profile. Nothing was saved.")

    def change(self, f: dict, retry: bool, exe: str, session: dict) -> str | None:
        """One checked compare-and-set of a task's choice → why nothing was saved, when the page should be shown
        again."""
        cfg, task = load_profile(self.server.name), f["task"]
        if mp.enabled(cfg) is not True:
            raise Refused(403, "Model settings are off or malformed in this profile. Nothing was saved.")
        t = mp.TASKS.get(task)
        if not t or not t.eligible or mp.inactive(cfg, task):
            raise Refused(400, "That task's model can't be chosen. Nothing was saved.")
        if not re.fullmatch(r"[0-9]{1,12}", f["revision"]):
            raise Refused(400)
        revision = int(f["revision"])
        row = next(r for r in mp.snapshot(cfg)["tasks"] if r["key"] == task)
        model = row["selected"] if retry else f["model"] or None
        # what the next run would ask for: the choice, else the planner's profile baseline, else the CLI's default
        effective = model or (cfg["routine_planner"].get("model") if task == mp.PLANNER else None) or None
        if effective is not None and (effective not in mp.MODELS or not mp.supported(effective, exe)):
            raise Refused(400, "That model can't be used with the installed Claude Code. Nothing was saved.")
        try:
            if retry and row["revision"] == revision and not (row["hold"] or row["marker"]):
                raise Refused(409, "Nothing is held or running for that task, so there is nothing to retry.")
            new = mp.save(cfg, task, model, revision, retry=retry, before_commit=self.still_allowed)
        except mp.StaleRevision:
            return "That task changed since this page was loaded. Nothing was saved; check it and save again."
        except mp.StoreError as e:
            return f"Nothing was saved: {mp.REASONS[e.reason]}."
        session["flash"] = (f"{t.title}: retry saved. It waits for the next ordinary run." if retry else
                            f"{t.title}: no change." if new == revision else
                            f"{t.title}: saved. It applies to the next ordinary run.")
        return None

    def approvals_on(self) -> bool:
        return approvals().enabled(load_profile(self.server.name))

    def engineering_on(self) -> bool:
        return engineering().enabled(load_profile(self.server.name))

    def auto_on(self) -> bool:
        cfg = load_profile(self.server.name)
        return engineering().auto_enabled(cfg) and automatic_deploy().ready(self.server.name)

    def shell(self, session: dict, here: str, title: str, sub: str = "") -> str:
        s = self.server
        sub = sub or f"<p>Profile {esc(s.name)}</p>"
        return shell(title, sub, session["csrf"], tab_links(load_profile(s.name), here, s.clock()))

    def shown(self, session: dict, here: str, title: str) -> tuple[str, str]:
        """(the header of an approvals tab, the message waiting for it)."""
        with self.server.lock:
            message, session["flash"] = session["flash"], ""
        return self.shell(session, here, f"<h1>{title}</h1>"), message

    def overview_page(self, session: dict) -> None:
        """The status page's own view inside the shell. It holds no decision form, and reads its data by itself."""
        import status as status_page
        nonce = secrets.token_urlsafe(16)
        top = self.shell(session, "overview", '<h1 id="title">Watcher status</h1>', '<p id="upd">Loading…</p>')
        signin = SHORTCUT if self.server.mode == LINK_MODE else "Reload this page to sign in again."
        self.reply(200, status_page.owner_page(nonce, top, TAB_CSS, signin), nonce=nonce, connect=True)

    def snapshot(self) -> None:
        """The overview's data: what the status page last wrote, for a signed-in session, without renewing it. The
        approval counts are the stores' own now, and every owner link is one of this service's tabs."""
        import status as status_page
        s = self.server

        def send(status: int, value: dict) -> None:
            self.reply(status, json.dumps(value), "application/json")

        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            raise Refused(403)
        if not s.session(self.sid(), touch=False):
            send(401, {"problem": "signed out"})
            return
        cfg = load_profile(s.name)
        found = status_page.snapshot(Path(cfg["data"]).parent / "status-data.js")
        if found is None:
            send(503, {"problem": "no readable status snapshot"})
            return
        counts = waiting(cfg, s.clock())
        for key, field in (("engineering", "engineering"), ("skills", "approvals")):
            found.pop(field, None)
            if key in counts:
                found[field] = {**counts[key], "link": BACK["/engineering" if key == "engineering" else "/approvals"]}
        found.pop("auto_deploy", None)
        found["deployment_guard"] = automatic_deploy().guard_status()
        if jobs := automatic_deploy().summary(cfg, s.clock()):
            found["auto_deploy"] = jobs
        models = found.pop("models", None)
        if isinstance(models, dict) and mp.enabled(cfg) is not False:
            found["models"] = {**models, "link": "/models"}
        send(200, found)

    def engineering_page(self, session: dict) -> None:
        s, sid = self.server, self.sid()
        epoch = auth_state(s.name)[1]
        ea, ad, cfg, now = engineering(), automatic_deploy(), load_profile(s.name), s.clock()
        items = ea.listing(s.name, now)
        auto_problem = False
        try:
            summary = ad.summary(cfg, now)
            if summary is not None:
                auto_problem = bool(summary.get("problem"))
                for item in ad.decisions(s.name, now):
                    if job := item.get("job"):
                        item = {**item, "state": job["state"], "why": job.get("reason") or ""}
                    elif item["state"] == "pending" and (auto_problem or not ea.auto_enabled(cfg)):
                        why = "Automatic deployment records unavailable." if auto_problem else "Automatic deployment is off."
                        item = {**item, "state": "held", "why": why}
                    items.append(item)
        except Unavailable:
            auto_problem = True
        password = s.mode == PASSWORD_MODE
        forms = {i["id"]: {"csrf": session["csrf"], "id": i["id"], "action": i["action"],
                           "challenge": s.challenge(sid, epoch, i)} for i in items if i["state"] == "pending"}
        top, message = self.shown(session, "engineering", "Engineering approvals")
        self.page(200, "Engineering approvals", engineering_body(items, forms, message, password, auto_problem), top=top)

    def approvals_page(self, session: dict) -> None:
        s, sid = self.server, self.sid()
        epoch = auth_state(s.name)[1]
        items = approvals().listing(s.name, s.clock())
        forms = {i["id"]: {"csrf": session["csrf"], "id": i["id"], "challenge": s.challenge(sid, epoch, i)}
                 for i in items if i["state"] == "pending"}
        top, message = self.shown(session, "skills", "Skill approvals")
        self.page(200, "Skill approvals", approvals_body(items, forms, message, s.mode == PASSWORD_MODE), top=top)

    def confirmed(self, f: dict, on) -> tuple:
        """The signed-in session's decision, with the password given again in that mode → the (epoch, credential) it
        was checked against."""
        s = self.server
        self.signed_in(f)
        if f["choice"] not in ("approved", "declined"):
            raise Refused(400)
        if s.mode == LINK_MODE:
            return auth_state(s.name)[1:]
        if not s.allow_attempt():
            raise Refused(429, "Too many attempts. Wait a few minutes.")
        state, epoch, cred = auth_state(s.name)
        password = f["password"]
        with s.lock:  # one scrypt at a time
            good = (state == "initialized" and len(password) <= PASSWORD_MAX
                    and hmac.compare_digest(_hash(password, cred[0]), cred[1]))
        if not good:
            raise Refused(401, "That password didn't match. Nothing was recorded.")
        with s.lock:
            s.attempts.clear()
        if not on():  # the hash took a while
            raise Refused(404, "Not found.")
        return epoch, cred

    def decision_fields(self, f: dict, *names: str) -> None:
        self.only(f, "csrf", "id", "challenge", "choice", *names,
                  *(["password"] if self.server.mode == PASSWORD_MODE else []))

    def signed_form(self, f: dict, sid: str, epoch: int, item: dict) -> bool:
        """The last thing asked before a receipt is written: the mode, then the form."""
        self.server.check_mode()
        return self.server.check_challenge(f["challenge"], sid, epoch, item)

    def decide(self, f: dict) -> None:
        """The password again where the mode asks, then the sign-in store (held) and only then the decision's own
        transaction."""
        s = self.server
        self.decision_fields(f)
        epoch, cred = self.confirmed(f, self.approvals_on)
        oa, sid = approvals(), self.sid()
        with s.authorized(sid, f["csrf"], (epoch, cred)) as session:
            try:
                receipt = oa.decide(s.name, f["id"], f["choice"],
                                    lambda item: self.signed_form(f, sid, epoch, item), s.clock,
                                    self.approvals_on, None, s.mode)
            except oa.Conflict as e:
                raise Refused(409, str(e)) from None
            session["flash"] = f"{receipt['name']}: {receipt['choice']}, recorded for the exact digest shown."
        self.go("/approvals")

    def decide_engineering(self, f: dict) -> None:
        s = self.server
        self.decision_fields(f, "action")
        auto = self.path == "/decide-auto-deploy"
        if auto:
            self.signed_in(f)
            if not self.auto_on():
                raise Refused(503, "Automatic deployment records are unavailable. Nothing was recorded.")
        on = self.auto_on if auto else self.engineering_on
        epoch, cred = self.confirmed(f, on)
        oa, ea, sid = approvals(), engineering(), self.sid()
        book = ea.AUTO_BOOK if auto else ea.BOOK
        with s.authorized(sid, f["csrf"], (epoch, cred)) as session:
            try:
                receipt = oa.decide(s.name, f["id"], f["choice"],
                                    lambda item: (f["action"] == item["action"]
                                                  and self.signed_form(f, sid, epoch, item)),
                                    s.clock, on, book, s.mode)
            except oa.Conflict as e:
                raise Refused(409, str(e)) from None
            session["flash"] = f"{receipt['action']}: {receipt['choice']}, recorded for the exact revision shown."
        self.go("/engineering")

    def settings(self, status: int, session: dict, message: str = "", draft: dict | None = None) -> None:
        cfg, exe = load_profile(self.server.name), executable()
        snap = mp.snapshot(cfg, executable=exe)
        generated = datetime.now().strftime("%b %-d, %-I:%M:%S %p")
        body = settings_body(cfg, snap, history(cfg, self.server.clock()), session["csrf"], draft or {}, message, exe,
                             generated)
        self.page(status, "Model settings", body, top=self.shell(session, "models", "<h1>Model settings</h1>"))


# ---------- the command line ----------

def port_free(port: int = PORT) -> bool:
    """Nothing answers on the loopback port, a listener on every address included."""
    with contextlib.closing(socket.socket()) as s:
        s.settimeout(2)
        return s.connect_ex((HOST, port)) != 0


def healthy(name: str, port: int = PORT) -> bool:
    con = http.client.HTTPConnection(HOST, port, timeout=3)
    try:
        con.request("GET", "/health")
        r = con.getresponse()
        return r.status == 200 and json.loads(r.read(1000)) == {"service": SERVICE, "profile": name, "ready": True}
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        con.close()


def plist(name: str) -> bytes:
    log = str(log_path(name))
    return plistlib.dumps({
        "Label": label(name),
        "ProgramArguments": [str(common.ROOT / ".venv/bin/python"), "-B", str(common.ROOT / "engine/model_controls.py"),
                             "serve", name],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30, "Umask": 0o077,
        "StandardOutPath": log, "StandardErrorPath": log,
        # the same places watch.sh looks for the command line tool
        "EnvironmentVariables": {"PATH": f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin"}})


def serve(name: str) -> int:
    load_profile(name)
    check_log(name, create=True)
    if not port_free(PORT):
        print(f"model settings service: port {PORT} is in use", file=sys.stderr)
        return 1
    try:
        service = Service(name, PORT)
    except OSError:
        print(f"model settings service: port {PORT} is in use", file=sys.stderr)
        return 1
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # launchd stopping it: close, and clear the pairing file
    with service:
        service.maintain()
        threading.Thread(target=service.keep, args=(stop,), daemon=True).start()
        print(f"model settings service: listening on {HOST}:{PORT}", flush=True)
        try:
            service.serve_forever()
        finally:
            stop.set()
    return 0


def main(argv: list | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    os.umask(0o077)
    if len(argv) != 2 or argv[0] not in ("init", "serve", "reset", "port", "health", "plist",
                                       "check-plist"):
        print("usage: model_controls.py init|serve|reset|port|health|plist|check-plist <pipeline>", file=sys.stderr)
        return 2
    command, name = argv
    try:
        profile_name(name)
        if command == "serve":
            return serve(name)
        if command == "port":
            return 0 if port_free() else 1
        if command == "health":
            for _ in range(20):
                if healthy(name):
                    return 0
                time.sleep(0.5)
            return 1
        if command == "check-plist":
            check_plist(name)
        elif command == "plist":
            load_profile(name)
            check_log(name)
            sys.stdout.buffer.write(plist(name))
        elif command == "init":
            init(name)
            print("model settings: stores ready")
        else:
            reset(name)
            print("model settings: signed everyone out; open Model settings from the status page to set a password")
        return 0
    except ValueError:
        print("model settings: not a pipeline name", file=sys.stderr)
    except (Unavailable, mp.StoreError) as e:
        print(f"model settings: {e}", file=sys.stderr)
    except OSError:
        print("model settings: a local file couldn't be used", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

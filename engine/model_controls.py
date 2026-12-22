#!/usr/bin/env python3
"""The owner's local page for the manual model choices (docs/model-controls.md, "The owner's page"). One profile per
service, on 127.0.0.1:8765 only, behind a password the owner chooses in the browser. It reads and writes the model
settings store through model_policy and launches nothing: a choice applies to the task's next natural run.

  python3 engine/model_controls.py init <pipeline>     create the sign-in and settings stores (never overwrites one)
  python3 engine/model_controls.py serve <pipeline>    the service (launchd runs it: engine/install-model-controls.sh)
  python3 engine/model_controls.py reset <pipeline>    forgotten password: sign everyone out and open setup again
  python3 engine/model_controls.py port|health|plist <pipeline>   used by the installer

No password, token, request or raw error is ever printed or logged."""
from __future__ import annotations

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
import socket
import socketserver
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

sys.path.insert(0, str(Path(__file__).resolve().parent))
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


def _make_dirs(name: str) -> Path:
    leaf = auth_dir(name)
    for path, private in ((BASE.parent, False), (BASE, True), (leaf, True)):
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise Unavailable("the sign-in folder isn't a folder of this user's")
        if private:
            _private(path, folder=True)
    if leaf.resolve().is_relative_to(common.ROOT):
        raise Unavailable("the sign-in folder must be outside the repository")
    return leaf


STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), schema integer not null, profile text not null, "
    "state text not null check (state in ('uninitialized', 'initialized')), epoch integer not null)",
    "create table credential (id integer primary key check (id = 1), salt blob not null, hash blob not null, "
    "n integer not null, r integer not null, p integer not null, dklen integer not null)",
    "create table audit (seq integer primary key autoincrement, at text not null, event text not null)",
    "create trigger audit_no_update before update on audit begin select raise(abort, 'append-only'); end",
    "create trigger audit_no_delete before delete on audit begin select raise(abort, 'append-only'); end",
)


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
    if not meta or len(meta) != 1 or meta[0][:2] != (1, name) or type(meta[0][3]) is not int:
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
def _auth(name: str, write: bool = False):
    """The validated store in one transaction → (connection, state, epoch, credential). Never creates a file."""
    path = auth_path(name)
    _private(BASE, folder=True)
    _private(path.parent, folder=True)
    _private(path)
    for extra in ("-journal", "-wal", "-shm"):
        side = path.with_name(path.name + extra)
        try:
            st = os.lstat(side)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Unavailable("the sign-in folder or a file in it isn't private to this user")
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=1,
                              isolation_level=None)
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
    folder = _make_dirs(name)
    path = auth_path(name)
    if not os.path.lexists(path):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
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


def set_password(name: str, password: str) -> bool:
    """Only from the uninitialized marker → True; False when a password is already set."""
    salt = secrets.token_bytes(16)
    digest = _hash(password, salt)
    with _auth(name, write=True) as (con, state, _, _cred):
        if state != "uninitialized":
            return False
        con.execute("insert into credential values (1, ?, ?, ?, ?, ?, ?)",
                    (salt, digest, SCRYPT["n"], SCRYPT["r"], SCRYPT["p"], SCRYPT["dklen"]))
        con.execute("update meta set state = 'initialized'")
        _audit(con, "password set")
    return True


def reset(name: str) -> None:
    """The owner's explicit local reset of a valid store: the password goes, every session ends and setup opens. A
    missing or damaged store is not reset."""
    with _auth(name, write=True) as (con, *_):
        con.execute("delete from credential")
        con.execute("update meta set state = 'uninitialized', epoch = epoch + 1")
        _audit(con, "reset")


def init(name: str) -> None:
    cfg = load_profile(name)
    init_auth(name)
    mp.initialize(cfg)
    log = auth_dir(name) / "service.log"
    os.close(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))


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


# ---------- history: the usage log and this profile's planner receipts ----------

def receipts(cfg: dict) -> dict | None:
    """action → receipt row, read-only; {} with no file, None when it can't be read."""
    path = Path(cfg["data"]).absolute() / RECEIPTS
    if not os.path.lexists(path):
        return {}
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.5)) as con:
            con.row_factory = sqlite3.Row
            return {r["action"]: dict(r) for r in con.execute("select * from planner_read")}
    except (OSError, sqlite3.Error, IndexError):
        return None


def history(cfg: dict, now: float | None = None) -> dict:
    """This profile's attempts: rows that name it, and planner reads joined to its receipts by action ID. A row with no
    pipeline is never attributed. Each usage row counts once; nothing is ranked or compared."""
    import learning_metrics as lm
    out = {"rows": [], "recent": [], "observed": {}, "unattributed": 0, "problem": None, "receipts_problem": False,
           "without_usage": {}}
    got = receipts(cfg)
    if got is None:
        out["receipts_problem"], got = True, {}
    try:
        data = lm.load([common.USAGE_LOG]) if common.USAGE_LOG.exists() else {"attempt": {}, "legacy": []}
    except (OSError, ValueError):
        out["problem"] = "the usage log can't be read"
        return out
    today = datetime.fromtimestamp(now or time.time())
    until, since = f"{today:%Y-%m-%d}", f"{today - timedelta(days=6):%Y-%m-%d}"
    name, mine, joined = cfg.get("name"), [], set()
    for a in list(data["attempt"].values()) + data["legacy"]:
        receipt = got.get(a["job_id"]) if a["task"] == "planner-read" and a["job_id"] else None
        day = common.log_day(a["at"])
        if not (a["pipeline"] == name or (a["pipeline"] is None and receipt)):
            out["unattributed"] += bool(a["pipeline"] is None and day and since <= day <= until)
            continue
        if receipt:
            joined.add(a["job_id"])
        task = a["policy_task"] or (mp.PLANNER if receipt else None)
        status = receipt["status"] if receipt and receipt["status"] in ("verified", "unknown", "started") else None
        main = a["main_model"] or (common.model_name(receipt["actual_model"]) if receipt else None)
        result = ("failed" if a["error"] is True else
                  "ok" if a["error"] is False and a["outcome"] == "ok" and status in (None, "verified") else "unknown")
        mine.append({**a, "day": day, "key": task if task in mp.TASKS else None, "main": main, "result": result,
                     "receipt": status,
                     "requested": a["requested_model"]
                     or (common.model_name(receipt["requested_model"]) if receipt else None)})
    for a in mine:
        if a["result"] == "ok" and a["key"] and a["main"] and a["day"]:
            key = (a["key"], a["main"])
            out["observed"][key] = max(a["day"], out["observed"].get(key, ""))
    groups: dict = {}
    for a in mine:
        if a["day"] and since <= a["day"] <= until:
            groups.setdefault((a["key"] or "", a["requested"] or "", a["main"] or ""), []).append(a)
    for (task, requested, main), rows in sorted(groups.items()):
        s = lm._summary(rows)
        out["rows"].append({"key": task, "requested": requested, "main": main, "n": len(rows),
                            **{k: sum(1 for a in rows if a["result"] == k) for k in ("ok", "failed", "unknown")},
                            "models": sorted({m for a in rows for m in a["models"] or {}}),
                            "cost": s["cost_usd_estimate"]["known_total"],
                            "cost_unknown": s["cost_usd_estimate"]["unknown"],
                            "seconds": s["seconds"]["median"], "seconds_n": s["seconds"]["n"],
                            "receipts": lm._count(a["receipt"] for a in rows if a["receipt"]),
                            "last": max(a["at"] for a in rows)})
    out["recent"] = sorted((a for a in mine if a["at"]), key=lambda a: a["at"], reverse=True)[:5]
    out["without_usage"] = lm._count(r["status"] for action, r in got.items() if action not in joined)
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
"""

esc = html.escape


def document(title: str, body: str, nonce: str, header: str = "", script: str = "", narrow: bool = False) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)}</title>'
            f'<style nonce="{nonce}">{CSS}</style></head><body>'
            f'<header><div><h1>{esc(title)}</h1>{header}</div></header>'
            f'<main{" class=narrow" if narrow else ""}>{body}</main>'
            + (f'<script nonce="{nonce}">{script}</script>' if script else "") + "</body></html>")


def _hidden(**fields) -> str:
    return "".join(f'<input type="hidden" name="{k}" value="{esc(str(v))}">' for k, v in fields.items())


def _password(field: str, text: str, auto: str) -> str:
    return (f'<label for="{field}">{text}</label><input id="{field}" name="{field}" type="password" required '
            f'maxlength="{PASSWORD_MAX}" autocomplete="{auto}">')


SETUP_SCRIPT = """
const token = location.hash.slice(1);
if (token) document.getElementById("token").value = token;
history.replaceState(null, "", location.pathname);
"""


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
    parts.append('<p class="mute">A saved choice applies to the task\'s next ordinary run. Saving starts nothing, '
                 "schedules nothing and compares nothing.</p>")
    eligible = [t for t in snap["tasks"] if t["eligible"]]
    active = "".join(_task_form(t, snap, hist, csrf, draft, writable, exe) for t in eligible if t["active"])
    parts.append(f'<section class="panel"><h2>Tasks you can choose a model for</h2>'
                 f'{active or "<p>No task with a selectable model runs in this profile.</p>"}</section>')
    section = cfg.get("routine_planner")
    cap = section.get("max_cost") if isinstance(section, dict) else None
    if type(cap) is int:
        parts.append(f'<p class="mute">Verified planner read budget: ${cap / 100:.2f} per read, checked against the '
                     "command line tool's estimate (not a bill). A costlier model can exceed it, and that read is then "
                     "not used. Read-only here.</p>")
    inactive = "".join(f'<li><b>{esc(t["title"])}</b>: inactive, {esc(t["inactive_reason"])}</li>'
                       for t in eligible if not t["active"])
    fixed: dict = {}
    for t in snap["tasks"]:
        if not t["eligible"]:
            fixed.setdefault(t["reason"], []).append(t["title"])
    locked = "".join(f"<li><b>{esc(reason)}</b> {esc(', '.join(titles))}</li>" for reason, titles in fixed.items())
    parts.append('<section class="panel"><h2>Not selectable</h2>'
                 + (f"<ul>{inactive}</ul>" if inactive else "")
                 + f"<details><summary>Fixed tasks, including release, safety and Notion decisions</summary>"
                   f"<ul>{locked}</ul></details><p class=mute>No model at all: {esc(', '.join(snap['no_model']))}."
                   "</p></section>")
    parts.append(_history(hist))
    parts.append(f'<p class="mute">Generated {esc(generated)}. Reload to see newer records.</p>')
    return "".join(parts)


def _evidence(task: str, model: str, hist: dict) -> str:
    day = hist["observed"].get((task, model))
    return f"observed on this task in local history, {day}" if day else mp.access(task, model)


def _task_form(t: dict, snap: dict, hist: dict, csrf: str, draft: dict, writable: bool, exe: str) -> str:
    key, chosen, base = t["key"], t["selected"], t["baseline"]
    want = draft.get(key, chosen or "")
    default = f"Profile baseline: {base}" if base else "Claude Code default"
    options = [f'<option value=""{" selected" if not want else ""}>{esc(default)}</option>']
    for m in mp.MODELS:
        ok = mp.supported(m, exe)
        note = _evidence(key, m, hist) if ok else "not in this Claude Code version's catalog"
        options.append(f'<option value="{m}"{" selected" if want == m else ""}{"" if ok else " disabled"}>'
                       f"{esc(NAMES[m])} ({esc(note)})</option>")
    options.append("<option disabled>Haiku 5.5: unavailable, not in the installed catalog</option>")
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
    uid = f"m-{key}"
    return (f'<div class="task" id="{key}"><h3>{esc(t["title"])}</h3><p>{esc(now)}</p>{state}'
            f'<form method="post" action="/save" class="pick">{_hidden(csrf=csrf, task=key, revision=t["revision"])}'
            f'<label for="{uid}">Model for {esc(t["title"])}<select id="{uid}" name="model"{off}>{"".join(options)}'
            f'</select></label><button class="primary"{off}>Save</button></form>{retry}</div>')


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


# ---------- the service ----------

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Service(ThreadingHTTPServer):
    """One profile's page. Sessions, setup tokens and nonces live in memory only: a restart ends them all."""
    daemon_threads = True

    def __init__(self, name: str, port: int = PORT, clock=time.time):
        self.name, self.clock = profile_name(name), clock
        auth_state(self.name)  # a missing or damaged store never serves
        self.secret = secrets.token_bytes(32)
        self.lock = threading.RLock()
        self.tokens: dict = {}
        self.issued = 0.0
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

    def maintain(self) -> None:
        """Keep the two local files matching the sign-in state: a fresh setup token only while uninitialized."""
        with self.lock:
            folder = auth_dir(self.name)
            boot, opener = folder / "bootstrap.html", folder / "open.html"
            try:
                state = auth_state(self.name)[0]
            except Unavailable:
                self.tokens.clear()
                boot.unlink(missing_ok=True)
                return
            if state == "initialized":
                self.tokens.clear()
                boot.unlink(missing_ok=True)
                page = _local_page("Open model settings", f"{self.origin}/login", True)
            else:
                now = self.clock()
                self.tokens = {h: until for h, until in self.tokens.items() if until > now}
                if not self.tokens or now - self.issued >= TOKEN_ROTATE or not boot.exists():
                    token = secrets.token_urlsafe(32)
                    self.tokens[_digest(token)] = now + TOKEN_TTL
                    while len(self.tokens) > TOKEN_KEPT:
                        del self.tokens[next(iter(self.tokens))]
                    self.issued = now
                    _write(boot, _local_page("Set up model settings", f"{self.origin}/setup#{token}", False))
                page = _local_page("Set up model settings", "bootstrap.html", True)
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

    def nonce(self, purpose: str) -> str:
        head = f"{int(self.clock() + NONCE_TTL)}.{secrets.token_hex(12)}"
        return head + "." + hmac.new(self.secret, f"{purpose}.{head}".encode(), "sha256").hexdigest()

    def use_nonce(self, purpose: str, value: str) -> bool:
        m = re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{24})\.([0-9a-f]{64})", value)
        if not m:
            return False
        want = hmac.new(self.secret, f"{purpose}.{m[1]}.{m[2]}".encode(), "sha256").hexdigest()
        with self.lock:
            now = self.clock()
            self.nonces = {k: v for k, v in self.nonces.items() if v > now}
            if not hmac.compare_digest(want, m[3]) or int(m[1]) <= now or m[2] in self.nonces \
                    or len(self.nonces) >= NONCE_KEPT:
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

    def session(self, sid: str | None) -> dict | None:
        """The live session of this cookie: not idle, not too old, and from before no reset."""
        if not sid:
            return None
        state, epoch, _ = auth_state(self.name)
        with self.lock:
            key, now = _digest(sid), self.clock()
            s = self.sessions.get(key)
            if not s:
                return None
            if state != "initialized" or s["epoch"] != epoch or now - s["seen"] > IDLE_S \
                    or now - s["created"] > ABSOLUTE_S:
                del self.sessions[key]
                return None
            s["seen"] = now
            return s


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
              extra: tuple = ()) -> None:
        data = body.encode()
        src = f"'nonce-{nonce}'" if nonce else "'none'"
        self.send_response(status)
        for k, v in (("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("Referrer-Policy", "same-origin"), ("X-Content-Type-Options", "nosniff"),
                     ("X-Frame-Options", "DENY"),
                     ("Content-Security-Policy", f"default-src 'none'; style-src {src}; script-src {src}; "
                                                 "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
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
            run()
        except Refused as e:
            self.page(e.status, "Model settings", f'<p class="alert">{esc(e.message)}</p><p><a href="/">Back</a></p>',
                      narrow=True)
        except Unavailable as e:
            self.page(503, "Model settings", f'<p class="alert">Unavailable: {esc(str(e))}.</p>', narrow=True)
        except (TimeoutError, ConnectionError):
            pass
        except Exception:  # noqa: BLE001  (fixed words only)
            print("model settings service: a request failed", file=sys.stderr)
            self.page(500, "Model settings", '<p class="alert">Something went wrong. Nothing more is shown.</p>',
                      narrow=True)

    def get(self) -> None:
        s = self.server
        if self.path == "/health":
            auth_state(s.name)
            self.reply(200, json.dumps({"service": SERVICE, "profile": s.name, "ready": True}), "application/json")
        elif self.path == "/login":
            self.login_page()
        elif self.path == "/setup":
            if auth_state(s.name)[0] == "initialized":
                self.go("/login")
            else:
                self.setup_page()
        elif self.path == "/":
            session = s.session(self.sid())
            if not session:
                self.go("/login")
                return
            with s.lock:
                message, session["flash"] = session["flash"], ""
            self.settings(200, session, message)
        else:
            self.reply(404, "Not found.\n", "text/plain; charset=utf-8")

    def login_page(self, status: int = 200, message: str = "") -> None:
        note = f'<p class="alert" role="alert">{esc(message)}</p>' if message else ""
        if auth_state(self.server.name)[0] != "initialized":
            body = ('<section class="panel"><p>No password is set yet. Open Model settings from the Watcher status '
                    "page to choose one.</p></section>")
        else:
            body = (f'{note}<form method="post" action="/login" class="panel">'
                    f'{_hidden(nonce=self.server.nonce("login"))}'
                    f'{_password("password", "Password", "current-password")}'
                    '<p><button class="primary">Sign in</button></p></form>')
        self.page(status, "Model settings", body, narrow=True)

    def setup_page(self, status: int = 200, message: str = "", token: str = "") -> None:
        note = f'<p class="alert" role="alert">{esc(message)}</p>' if message else ""
        body = (f'{note}<form method="post" action="/setup" class="panel"><h2>Choose a password</h2>'
                f'<p class="mute">{PASSWORD_MIN} to {PASSWORD_MAX} characters. It can\'t be read back.</p>'
                f'{_hidden(nonce=self.server.nonce("setup"))}<input type="hidden" id="token" name="token" '
                f'value="{esc(token)}">{_password("password", "New password", "new-password")}'
                f'{_password("confirm", "New password again", "new-password")}'
                '<p><button class="primary">Set password</button></p></form>')
        self.page(status, "Model settings", body, narrow=True, script=SETUP_SCRIPT)

    def post(self) -> None:
        if self.path not in ("/login", "/setup", "/save", "/retry", "/logout"):
            raise Refused(404, "Not found.")
        fields = self.form()
        {"/login": self.login, "/setup": self.setup_password, "/save": self.save, "/retry": self.save,
         "/logout": self.logout}[self.path](fields)

    def only(self, fields: dict, *names: str) -> None:
        if set(fields) != set(names):
            raise Refused(400)

    def login(self, f: dict) -> None:
        s = self.server
        self.only(f, "nonce", "password")
        if not s.use_nonce("login", f["nonce"]):
            raise Refused(403, "That sign-in form expired. Go back and reload it.")
        if not s.allow_attempt():
            raise Refused(429, "Too many attempts. Wait a few minutes.")
        state, epoch, cred = auth_state(s.name)
        password = f["password"]
        with s.lock:  # one scrypt at a time
            good = (state == "initialized" and len(password) <= PASSWORD_MAX
                    and hmac.compare_digest(_hash(password, cred[0]), cred[1]))
        if not good:
            self.login_page(401, "That password didn't match.")
            return
        with s.lock:
            s.attempts.clear()
        self.go("/", self.cookie(s.start_session(epoch), ABSOLUTE_S))

    def setup_password(self, f: dict) -> None:
        s = self.server
        self.only(f, "nonce", "token", "password", "confirm")
        if not s.use_nonce("setup", f["nonce"]):
            raise Refused(403, "That form expired. Open Model settings from the status page again.")
        with s.lock:  # one setup can win
            if auth_state(s.name)[0] != "uninitialized":
                raise Refused(409, "A password is already set.")
            if not s.allow_attempt():
                raise Refused(429, "Too many attempts. Wait a few minutes.")
            got, now = _digest(f["token"]), s.clock()
            if not any([hmac.compare_digest(got, h) and until > now for h, until in s.tokens.items()]):
                raise Refused(403, "That setup link expired. Open Model settings from the status page again.")
            password = f["password"]
            if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX or password != f["confirm"]:
                self.setup_page(400, f"Both entries must match and be {PASSWORD_MIN} to {PASSWORD_MAX} characters.",
                                f["token"])
                return
            if not set_password(s.name, password):
                raise Refused(409, "A password is already set.")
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
        self.signed_in(f)
        with self.server.lock:
            self.server.sessions.pop(_digest(self.sid()), None)
        self.go("/login", self.cookie("", 0))

    def save(self, f: dict) -> None:
        retry = self.path == "/retry"
        self.only(f, "csrf", "task", "revision", *([] if retry else ["model"]))
        session = self.signed_in(f)
        cfg, task = load_profile(self.server.name), f["task"]
        if mp.enabled(cfg) is not True:
            raise Refused(403, "Model settings are off or malformed in this profile. Nothing was saved.")
        t = mp.TASKS.get(task)
        if not t or not t.eligible or mp.inactive(cfg, task):
            raise Refused(400, "That task's model can't be chosen. Nothing was saved.")
        if not re.fullmatch(r"[0-9]{1,12}", f["revision"]):
            raise Refused(400)
        revision, exe = int(f["revision"]), executable()
        row = next(r for r in mp.snapshot(cfg)["tasks"] if r["key"] == task)
        model = row["selected"] if retry else f["model"] or None
        if not retry and model is not None and (model not in mp.MODELS or not mp.supported(model, exe)):
            raise Refused(400, "That model can't be chosen with the installed Claude Code. Nothing was saved.")
        try:
            if retry and row["revision"] == revision and not (row["hold"] or row["marker"]):
                raise Refused(409, "Nothing is held or running for that task, so there is nothing to retry.")
            new = mp.save(cfg, task, model, revision, retry=retry)
        except mp.StaleRevision:
            self.settings(409, session, "That task changed since this page was loaded. Nothing was saved; check it and "
                                        "save again.", {} if retry else {task: f["model"]})
            return
        except mp.StoreError as e:
            self.settings(409, session, f"Nothing was saved: {mp.REASONS[e.reason]}.",
                          {} if retry else {task: f["model"]})
            return
        with self.server.lock:
            session["flash"] = (f"{t.title}: retry saved. It waits for the next ordinary run." if retry else
                                f"{t.title}: no change." if new == revision else
                                f"{t.title}: saved. It applies to the next ordinary run.")
        self.go(f"/#{task}")

    def settings(self, status: int, session: dict, message: str = "", draft: dict | None = None) -> None:
        cfg, exe = load_profile(self.server.name), executable()
        snap = mp.snapshot(cfg, executable=exe)
        generated = datetime.now().strftime("%b %-d, %-I:%M:%S %p")
        body = settings_body(cfg, snap, history(cfg, self.server.clock()), session["csrf"], draft or {}, message, exe,
                             generated)
        header = (f'<p>Profile {esc(self.server.name)}</p><form method="post" action="/logout">'
                  f'{_hidden(csrf=session["csrf"])}<button>Sign out</button></form>')
        self.page(status, "Model settings", body, header=header)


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
    log = str(auth_dir(name) / "service.log")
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
    if not port_free(PORT):
        print(f"model settings service: port {PORT} is in use", file=sys.stderr)
        return 1
    try:
        service = Service(name, PORT)
    except OSError:
        print(f"model settings service: port {PORT} is in use", file=sys.stderr)
        return 1
    stop = threading.Event()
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
    if len(argv) != 2 or argv[0] not in ("init", "serve", "reset", "port", "health", "plist"):
        print("usage: model_controls.py init|serve|reset|port|health|plist <pipeline>", file=sys.stderr)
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
        if command == "plist":
            load_profile(name)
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

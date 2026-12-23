#!/usr/bin/env python3
"""The owner's approval of a discovered skill for private offline evaluation (docs/owner-decisions.md, "Skill
approvals"). The only action is "skill-discovery": approving covers the exact bytes shown and nothing else. It never
installs, activates, publishes, fetches, spends or runs anything, and nothing here can. Decisions are recorded on the
owner's signed-in model settings page (model_controls.py); these commands only queue and read them.

  python3 engine/owner_approvals.py init <pipeline>                     create the store (never overwrites) and record
                                                                        the lead
  python3 engine/owner_approvals.py lead <pipeline>                     record or renew the current lead for 24 h
  python3 engine/owner_approvals.py queue-skill <pipeline> <skill> --provenance T --license T --review T
      [--screen T --screen-digest HEX] [--source-url URL --source-revision R]
  python3 engine/owner_approvals.py queue-source <pipeline> <skill> --url URL --revision R
      --provenance T --license T --review T [--claimed-digest HEX]      not materialized: no approval
  python3 engine/owner_approvals.py revalidate <pipeline> <skill>       after a handoff change
  python3 engine/owner_approvals.py show <pipeline> <skill>             exit 0 only when approved now

Every command needs "dashboard": {"owner_approvals_enabled": true} (and "enabled" not false), the trusted checkpoint's
absolute path in "owner_approvals_checkpoint" (no default; the store is bound to it when created) and the interactive
lead session that checkpoint names; --checkpoint may only repeat that path. Anyone who can
write this user's files can change the store: it is a record, not tamper protection.

The store, lead record, receipt and decision functions take a Book, so engineering_approvals.py keeps its own store
beside this one with the same rules. Without one they mean skill approvals."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import model_controls as mc  # noqa: E402
from decision_evidence import EvidenceError, safe_text  # noqa: E402

ACTION = "skill-discovery"
MODE = "real-skill-discovery"
EVIDENCE_DIFFERS = "the reported evidence differs"
STORE = "owner-approvals.sqlite3"
TREE_TAG = b"content-studio-skill-tree-v1\n"
LEAD_TTL, BINDING_TTL = 24 * 3600, 7 * 24 * 3600
ALLOWS = "private offline evaluation of these exact bytes only, within existing authorized limits"
NEVER = "Never install, activation, publication, network or spending."

SKILL = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){0,9}")
NAME = re.compile(r"[^\W_][\w.-]{0,99}")
TOP_FILES = ("SKILL.md", "LICENSE", "LICENSE.md", "LICENSE.txt")
TOP_DIRS = ("agents", "assets", "references", "scripts")
EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".py", ".sh", ".js", ".mjs", ".ts")
SCRIPTS = (".py", ".sh", ".js", ".mjs", ".ts")
MAX_FILES, MAX_FILE, MAX_TOTAL, MAX_DEPTH, MAX_PATH = 64, 128 * 1024, 1024 * 1024, 4, 200
PREVIEW = 40_000
# a heuristic, not a scanner: a hit refuses the queueing and names the file and rule, never the value
CREDENTIALS = (
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("bearer-token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/-]{16,}", re.I)),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("api-key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|ntn_[A-Za-z0-9]{20,})")),
    ("assigned-secret", re.compile(r"\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|token)[\"']?\s*[=:]\s*"
                                   r"[\"']?(?=[A-Za-z0-9_/+.-]*[0-9])[A-Za-z0-9_/+.-]{12,}", re.I)),
)
CHECKPOINT = re.compile(r"Lead (Codex|Claude) · session ([A-Za-z0-9._:-]{8,128}) · handoff ([A-Za-z0-9._:-]{8,200})")
IDENT = re.compile(r"[A-Za-z0-9._:-]{8,200}")
CHOICES = ("approved", "declined")
BINDING_KINDS = ("submitted", "revalidated")
KINDS = (*BINDING_KINDS, "held", "superseded", *CHOICES)
LEAD_FIELDS = {"schema", "profile", "role", "session", "handoff", "written", "expires"}
DECISION_FIELDS = {"choice", "handoff", "binding", "at"}  # a receipt is these and its proposal's fixed fields
METHODS = ("password", "local-link")  # how the deciding session signed in: "auth_method" in a receipt
SESSION_VARIABLE = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}


class Conflict(Exception):
    """A decision that no longer applies. The message is fixed words."""


class Book(NamedTuple):
    """One kind of approval: its own store file, and what differs about its proposals."""
    label: str  # "Skill approvals"
    file: str
    mode: str  # the store's immutable marker
    statements: tuple
    enabled: Callable  # (profile) → is the switch on
    item: Callable  # (connection, profile, proposal ID) → the validated proposal or None
    read: Callable  # (connection, proposal) → what is true now; the slow part of a decision
    state: Callable  # (proposal, lead, now, what read said) → (state, why)
    fields: Callable  # (profile, proposal) → the fixed fields of its receipt
    lead: Callable | None = None  # (connection, profile, now) → the lead a decision is checked against; None: current


def enabled(cfg: dict) -> bool:
    """Off unless the profile says exactly true, and off with the dashboard written off."""
    section = cfg.get("dashboard") if isinstance(cfg, dict) else None
    return (isinstance(section, dict) and section.get("owner_approvals_enabled") is True
            and section.get("enabled") is not False)


def pinned(cfg: dict) -> str:
    """The profile's trusted checkpoint path, as written: absolute and already normal. The string only: nothing is
    opened, so the service can compare it without reading the vault."""
    section = cfg.get("dashboard") if isinstance(cfg, dict) else None
    path = section.get("owner_approvals_checkpoint") if isinstance(section, dict) else None
    if not (isinstance(path, str) and path.isprintable() and os.path.isabs(path) and os.path.normpath(path) == path):
        raise mc.Unavailable("dashboard.owner_approvals_checkpoint must be the checkpoint's absolute path")
    return path


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- who leads ----------

def canonical_root() -> Path:
    """The main checkout (the first entry of `git worktree list`), read from the .git file without running git."""
    git = common.ROOT / ".git"
    try:
        root = common.ROOT
        if not git.is_dir():
            found = re.fullmatch(r"gitdir: ([^\n]+)\n?", git.read_text(encoding="utf-8"))
            linked = (common.ROOT / found[1]).resolve() if found else None
            if not linked or (linked.parent.name, linked.parent.parent.name) != ("worktrees", ".git"):
                raise OSError
            root = linked.parents[2]
        if not stat.S_ISDIR(os.lstat(root / ".git").st_mode):
            raise OSError
    except (OSError, ValueError):
        raise mc.Unavailable("the main checkout can't be found") from None
    return root


def candidates_root() -> Path:
    return canonical_root() / "workspace" / "skill-candidates"


def _read_text(path: Path, limit: int, what: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError
            data = f.read(limit + 1)
        if len(data) > limit:
            raise OSError
        return data.decode("utf-8")
    except (OSError, ValueError):
        raise mc.Unavailable(f"{what} is missing or unreadable") from None


def read_selector() -> str:
    text = _read_text(canonical_root() / "AGENTS.md", 256 * 1024, "the orchestrator selector")
    found = re.findall(r"^orchestrator:(.*)$", text, re.M)
    if len(found) != 1 or found[0].strip() not in SESSION_VARIABLE:
        raise mc.Unavailable("the orchestrator selector is missing, duplicated or invalid")
    return found[0].strip()


def read_checkpoint(path: Path) -> tuple[str, str, str]:
    """(role, session, handoff) from the trusted checkpoint's one "## Checkpoint" heading."""
    mc._ancestry(path.parent)
    try:
        st = os.lstat(path)
    except OSError:
        raise mc.Unavailable("the checkpoint is missing or unreadable") from None
    if not stat.S_ISREG(st.st_mode) or not _ours(st):
        raise mc.Unavailable("the checkpoint is a link, or another account can change it")
    lines = _read_text(path, 1024 * 1024, "the checkpoint").splitlines()
    heads = [i for i, line in enumerate(lines) if line.startswith("## Checkpoint")]
    after = [line.strip() for line in lines[heads[0] + 1:] if line.strip()] if len(heads) == 1 else []
    found = CHECKPOINT.fullmatch(after[0]) if after else None
    if not found:
        raise mc.Unavailable("the checkpoint is missing, duplicated or invalid")
    return found[1].lower(), found[2], found[3]


def verify_lead(name: str) -> dict:
    """The selector, the profile's trusted checkpoint and this interactive session agree, or nothing happens. The
    profile is read again each time."""
    role, session, handoff = read_checkpoint(Path(pinned(mc.load_profile(name))))
    if role != read_selector():
        raise mc.Unavailable("the selector and the checkpoint name different leads")
    # a Claude worker inherits a Codex lead's thread variable, and stays a worker
    if os.environ.get(SESSION_VARIABLE[role]) != session or (role == "codex" and os.environ.get("CLAUDECODE")):
        raise mc.Unavailable("this session isn't the lead the checkpoint names")
    return {"role": role, "session": session, "handoff": handoff}


def _record_lead(con, name: str, lead: dict, now: float) -> None:
    record = {"schema": 1, "profile": name, **lead, "written": int(now), "expires": int(now) + LEAD_TTL}
    con.execute("insert into leads (record) values (?)", (_json(record),))


def _recorded_lead(con, name: str, now: float, lapsed: bool = False) -> dict | None:
    """The last recorded lead, if every field is good and it hasn't run out. Only the store is read. lapsed: also one
    past its 24 hours, for automatic deployments only, whose own 7-day binding still limits it."""
    row = con.execute("select record from leads order by seq desc limit 1").fetchone()
    try:
        got = json.loads(row[0])
        ok = (type(got) is dict and set(got) == LEAD_FIELDS and type(got["schema"]) is int and got["schema"] == 1
              and got["profile"] == name and got["role"] in SESSION_VARIABLE
              and all(type(got[k]) is str and IDENT.fullmatch(got[k]) for k in ("session", "handoff"))
              and type(got["written"]) is int and type(got["expires"]) is int
              and got["expires"] - got["written"] == LEAD_TTL and got["written"] - 60 <= now
              and (lapsed or now < got["expires"]))
    except (ValueError, TypeError, KeyError):
        return None
    return {k: got[k] for k in ("role", "session", "handoff")} if ok else None


def _current_lead(con, name: str, now: float, lapsed: bool = False) -> dict | None:
    """The recorded lead, if it also agrees with the selector. No vault is read here."""
    lead = _recorded_lead(con, name, now, lapsed)
    try:
        return lead if lead and lead["role"] == read_selector() else None
    except mc.Unavailable:
        return None


def _bound(con, name: str) -> None:
    """The profile still names the checkpoint the store was created with. A changed setting doesn't move authority."""
    if con.execute("select checkpoint from meta").fetchone() != (pinned(mc.load_profile(name)),):
        raise mc.Unavailable("the profile's checkpoint isn't the one this store was created with")


def _authority(name: str, lead: dict, book: Book | None = None) -> None:
    """The switch is still on and this session is still that lead: asked again around every write."""
    book = book or SKILLS
    if not book.enabled(mc.load_profile(name)):
        raise mc.Unavailable(f"{book.label.lower()} are off in this profile")
    if verify_lead(name) != lead:
        raise mc.Unavailable("the lead changed; nothing was written")


@contextlib.contextmanager
def _lead_write(name: str, lead: dict, now: float, book: Book | None = None):
    """One write transaction by the current lead, which renews the lead record with it. The same lock as a decision's,
    so no decision reads a lead record that is being replaced."""
    _authority(name, lead, book)  # before the store is even opened for writing
    with _store(name, write=True, book=book) as con:
        _authority(name, lead, book)
        _record_lead(con, name, lead, now)
        yield con
        _authority(name, lead, book)  # before the commit: anything that changed rolls it all back
        _bound(con, name)


def record_lead(name: str, lead: dict, now: float, book: Book | None = None) -> None:
    with _lead_write(name, lead, now, book):
        pass


# ---------- the candidate tree ----------

def skill_name(name) -> str:
    if not (isinstance(name, str) and len(name) <= 64 and SKILL.fullmatch(name)):
        raise mc.Unavailable("not a skill name")
    return name


def _scan(path: str, text: str) -> None:
    for rule, pattern in CREDENTIALS:
        if pattern.search(text):
            raise mc.Unavailable(f"credential scan: rule {rule} matched in {path}; nothing was stored")


def tree_digest(files: list) -> str:
    """SHA-256 over TREE_TAG, then for each file in order of its UTF-8 path bytes: the path's length (4 bytes, big
    endian), the NFC path, one executable byte (0 or 1), the size (8 bytes, big endian) and the content's 32-byte
    SHA-256."""
    out = hashlib.sha256(TREE_TAG)
    for f in sorted(files, key=lambda f: f["path"].encode()):
        path = f["path"].encode()
        out.update(struct.pack(">I", len(path)) + path + (b"\x01" if f["exec"] else b"\x00")
                   + struct.pack(">Q", f["size"]) + bytes.fromhex(f["sha256"]))
    return out.hexdigest()


def _path_ok(path: str) -> bool:
    parts = path.split("/")
    return (len(path) <= MAX_PATH and len(parts) <= MAX_DEPTH and unicodedata.normalize("NFC", path) == path
            and all(NAME.fullmatch(p) for p in parts)
            and (path in TOP_FILES if len(parts) == 1 else parts[0] in TOP_DIRS and path.endswith(EXTENSIONS)))


def _ours(st) -> bool:
    return st.st_uid == os.getuid() and not st.st_mode & 0o022


def _walk(fd: int, prefix: str, depth: int, files: list, seen: set) -> None:
    names = os.listdir(fd)
    if len(names) > MAX_FILES:
        raise mc.Unavailable("the candidate has too many entries")
    for name in sorted(names):
        path = prefix + name
        shown = ascii(path)[1:-1][:MAX_PATH]
        if not NAME.fullmatch(name) or unicodedata.normalize("NFC", name) != name or len(path) > MAX_PATH:
            raise mc.Unavailable(f"unexpected file name in the candidate: {shown}")
        key = unicodedata.normalize("NFC", path).casefold()
        if key in seen:
            raise mc.Unavailable(f"names that differ only by case or form: {shown}")
        seen.add(key)
        if len(seen) > 2 * MAX_FILES:
            raise mc.Unavailable("the candidate has too many entries")
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        folder = stat.S_ISDIR(st.st_mode)
        if not (folder or stat.S_ISREG(st.st_mode)) or not _ours(st) or (not folder and st.st_nlink != 1):
            raise mc.Unavailable(f"a link, special file or file others can change: {shown}")
        if not prefix and name not in (TOP_DIRS if folder else TOP_FILES):
            raise mc.Unavailable(f"unexpected entry in the candidate: {shown}")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if folder else 0)
        child = os.open(name, flags, dir_fd=fd)
        try:
            if folder:
                if depth >= MAX_DEPTH:
                    raise mc.Unavailable("the candidate is nested too deeply")
                _walk(child, path + "/", depth + 1, files, seen)
                continue
            if path not in TOP_FILES and not name.endswith(EXTENSIONS):
                raise mc.Unavailable(f"unexpected kind of file: {shown}")
            opened = os.fstat(child)
            data = b""
            while len(data) <= MAX_FILE and (block := os.read(child, 65536)):
                data += block
            after = os.fstat(child)
            if not stat.S_ISREG(opened.st_mode) or len(data) > MAX_FILE:
                raise mc.Unavailable(f"a file is too large: {shown}")
            if (after.st_mtime_ns, after.st_size) != (opened.st_mtime_ns, len(data)):
                raise mc.Unavailable(f"a file changed while being read: {shown}")
            try:
                text = data.decode("utf-8")
            except UnicodeError:
                text = None
            if text is None or "\x00" in text:
                raise mc.Unavailable(f"not a text file: {shown}")
            files.append({"path": path, "exec": bool(opened.st_mode & 0o111), "size": len(data), "sha256": _sha(data),
                          "text": text})
            if len(files) > MAX_FILES or sum(f["size"] for f in files) > MAX_TOTAL:
                raise mc.Unavailable("the candidate is too large")
        finally:
            os.close(child)


def snapshot(skill: str) -> tuple[str, list]:
    """(tree digest, files) of one candidate as it is now: bounded, never through a link, and refused whole."""
    root = candidates_root()
    mc._ancestry(root)
    files: list = []
    try:
        fd = os.open(root / skill_name(skill), os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            if not _ours(os.fstat(fd)):
                raise mc.Unavailable("another account can change the candidate")
            _walk(fd, "", 1, files, set())
        finally:
            os.close(fd)
    except OSError:
        raise mc.Unavailable("the candidate is missing or can't be read") from None
    if not any(f["path"] == "SKILL.md" for f in files):
        raise mc.Unavailable("the candidate has no SKILL.md")
    files.sort(key=lambda f: f["path"])
    for f in files:
        _scan(f["path"], f["text"])
    return tree_digest(files), files


def live_digest(skill: str) -> str | None:
    try:
        return snapshot(skill)[0]
    except mc.Unavailable:
        return None


def is_script(f: dict) -> bool:
    return f["exec"] or f["path"].startswith("scripts/") or f["path"].endswith(SCRIPTS) or f["text"].startswith("#!")


# ---------- the store ----------

TABLES = ("meta", "snapshots", "proposals", "events", "receipts", "leads")
STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), mode text not null, schema integer not null, "
    "profile text not null, checkpoint text not null)",
    "create table snapshots (digest text primary key, tree text not null)",
    f"create table proposals (id text primary key, action text not null check (action = '{ACTION}'), "
    "name text not null, digest text, revision integer not null, evidence text not null, "
    "evidence_digest text not null, created text not null, unique (name, revision))",
    "create table events (seq integer primary key autoincrement, proposal text not null, kind text not null, "
    "at text not null, detail text not null)",
    "create table receipts (proposal text primary key, receipt text not null)",
    "create table leads (seq integer primary key autoincrement, record text not null)",
    *(f"create trigger {t}_no_{verb} before {verb} on {t} begin select raise(abort, 'append-only'); end"
      for t in TABLES for verb in ("update", "delete")),
)


def store_path(name: str, book: Book | None = None) -> Path:
    return mc.auth_dir(name) / (book or SKILLS).file


def _at(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))


def init(name: str, lead: dict, now: float, book: Book | None = None) -> None:
    """The one explicit creation of the real store, with its first lead record. One that exists is only validated, and
    the lead renewed."""
    book = book or SKILLS
    _authority(name, lead, book)
    pin = pinned(mc.load_profile(name))
    folder = mc._folder(name)
    path = store_path(name, book)
    if os.path.lexists(path):
        record_lead(name, lead, now, book)
        return
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
    os.close(fd)
    try:
        with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
            con.execute("pragma journal_mode = delete")
            con.execute("pragma synchronous = full")
            con.execute("begin")
            for s in book.statements:
                con.execute(s)
            con.execute("insert into meta values (1, ?, 1, ?, ?)", (book.mode, name, pin))
            _record_lead(con, name, lead, now)
            con.execute("commit")
        _authority(name, lead, book)
        if pinned(mc.load_profile(name)) != pin:
            raise mc.Unavailable("the profile's checkpoint changed; nothing was created")
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        os.unlink(tmp)
    with _store(name, book=book):
        pass


@contextlib.contextmanager
def _store(name: str, write: bool = False, timeout: float = 1, book: Book | None = None):
    """The validated store in one transaction. Never creates a file; anything raised inside rolls back. A reader can't
    recover an interrupted write, so it says unavailable until a writer has."""
    book = book or SKILLS
    path = store_path(name, book)
    mc._folder(name)
    if not os.path.lexists(path):
        raise mc.Unavailable("the approvals store isn't initialized")
    mc._private(path)
    mc._sidecars(path)
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=timeout,
                              isolation_level=None)
        if con.execute("pragma journal_mode").fetchone()[0] != "delete":
            raise mc.Unavailable("the approvals store isn't valid")
        if write:
            con.execute("pragma synchronous = full")
        con.execute("begin immediate" if write else "begin")
        got = {tuple(sql.lower().split()) for (sql,) in con.execute("select sql from sqlite_master where sql is not null")
               if not sql.lower().startswith("create table sqlite_")}
        # the mode marker is checked on every open: a fictional or other profile's store is never used
        if (got != {tuple(s.lower().split()) for s in book.statements}
                or con.execute("select id, mode, schema, profile from meta").fetchall() != [(1, book.mode, 1, name)]):
            raise mc.Unavailable("the approvals store isn't valid")
        _bound(con, name)
        yield con
        con.execute("commit")
    except sqlite3.Error:
        raise mc.Unavailable("the approvals store can't be read or written") from None
    finally:
        if con is not None:
            con.close()


def _event(con, proposal: str, kind: str, now: float, detail: dict) -> None:
    con.execute("insert into events (proposal, kind, at, detail) values (?, ?, ?, ?)",
                (proposal, kind, _at(now), _json(detail)))


def proposal_id(name: str, skill: str, *identity) -> str:
    return _sha(_json([name, ACTION, skill, *identity]).encode())[:32]


def _require(ok) -> None:
    if not ok:
        raise mc.Unavailable("the approvals store isn't valid")


def _events(con, pid: str) -> list:
    out = []
    for seq, kind, at, detail in con.execute("select seq, kind, at, detail from events where proposal = ? order by seq",
                                             (pid,)):
        got = json.loads(detail)
        _require(kind in KINDS and type(got) is dict)
        if kind in BINDING_KINDS:
            _require(all(type(got.get(k)) is str and got[k] for k in ("session", "handoff"))
                     and type(got.get("expires")) is int)
        if kind == "held":
            _require(type(got.get("reason")) is str)
        out.append({**got, "seq": seq, "kind": kind, "at": at})
    return out


def _binding(e: dict) -> dict:
    return {k: e[k] for k in ("session", "handoff", "expires", "seq")}


def _receipt(con, pid: str, events: list, fixed: dict) -> dict | None:
    """The decision, only if it is exactly shaped, says what its proposal says and matches its one decision event and
    the binding that stood when it was made."""
    row = con.execute("select receipt from receipts where proposal = ?", (pid,)).fetchone()
    decisions = [e for e in events if e["kind"] in CHOICES]
    if row is None:
        _require(not decisions)
        return None
    got = json.loads(row[0])
    # receipts written before "auth_method" existed have no such field: only a password could decide then
    _require(type(got) is dict and set(got) - {"auth_method"} == set(fixed) | DECISION_FIELDS and len(decisions) == 1
             and got.get("auth_method", "password") in METHODS)
    event = decisions[0]
    before = [e for e in events if e["kind"] in BINDING_KINDS and e["seq"] < event["seq"]]
    at = datetime.strptime(got["at"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
    _require(all(got[k] == v and type(got[k]) is type(v) for k, v in fixed.items())
             and fixed.get("digest", "") is not None and got["choice"] in CHOICES and before
             and got["binding"] == _binding(before[-1]) and got["handoff"] == got["binding"]["handoff"]
             and at < got["binding"]["expires"]
             and (event["kind"], event["at"], event.get("handoff"), event.get("binding"), event.get("receipt"))
             == (got["choice"], got["at"], got["handoff"], got["binding"]["seq"], _sha(row[0].encode())))
    return got


def auth_method(receipt: dict) -> str:
    """How a recorded decision was signed in, whatever the profile says now."""
    return receipt.get("auth_method", "password")


def _fields(profile: str, item: dict) -> dict:
    """What a skill receipt says about its proposal."""
    return {"proposal": item["id"], "name": item["name"], "profile": profile, "digest": item["digest"],
            "revision": item["revision"], "evidence_digest": item["evidence_digest"], "scope": ALLOWS}


def _item(con, profile: str, pid: str) -> dict | None:
    row = con.execute("select name, digest, revision, evidence, evidence_digest, created from proposals "
                      "where id = ?", (pid,)).fetchone()
    if not row:
        return None
    name, digest, revision, body, evidence_digest, created = row
    try:
        evidence = json.loads(body)
        reported = evidence["reported"]
        _require(set(evidence) == {"reported", "scan"} and type(evidence["scan"]) is str
                 and all(type(v) is str for v in reported.values())
                 and SKILL.fullmatch(name) and type(revision) is int and revision >= 1
                 and _sha(body.encode()) == evidence_digest)
        identity = (digest,) if digest is not None else ("source", reported["source_url"], reported["source_revision"])
        _require(pid == proposal_id(profile, name, *identity))
        events = _events(con, pid)
        _require(events and events[0]["kind"] == "submitted")
        binding = _binding([e for e in events if e["kind"] in BINDING_KINDS][-1])
        receipt = _receipt(con, pid, events, _fields(profile, {"id": pid, "name": name, "digest": digest,
                                                               "revision": revision,
                                                               "evidence_digest": evidence_digest}))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise mc.Unavailable("the approvals store isn't valid") from None
    return {"id": pid, "name": name, "digest": digest, "revision": revision, "evidence": evidence,
            "evidence_digest": evidence_digest, "created": created, "events": events, "binding": binding,
            "handoff": binding["handoff"], "receipt": receipt}


def _items(con, profile: str) -> list:
    return [_item(con, profile, pid)
            for (pid,) in con.execute("select id from proposals order by name, revision").fetchall()]


def effective(item: dict, lead: dict | None, now: float, live: str | None) -> tuple[str, str]:
    """(state, why) as of now. Only "pending" can be decided and only "approved" can be acted on."""
    last = item["events"][-1]
    for e in reversed(item["events"]):  # the last event that says where the proposal stands
        if e["kind"] in ("submitted", "revalidated", "held", "superseded"):
            last = e
            break
    if item["receipt"] and item["receipt"]["choice"] == "declined":
        return "declined", "Declined for these exact bytes. That is final."
    if last["kind"] == "superseded":
        return "superseded", "Replaced by a newer proposal for this skill."
    if item["digest"] is None:
        return "held", "Source link only: the bytes aren't materialized, so there is nothing exact to approve."
    if last["kind"] == "held":
        return "held", "Revalidation found a mismatch: " + last["reason"] + "."
    if not lead:
        return "held", "No current lead is recorded and verified."
    if (item["binding"]["session"], item["handoff"]) != (lead["session"], lead["handoff"]):
        return "held", "Bound to an earlier handoff. The lead has to revalidate it."
    if now >= item["binding"]["expires"]:
        return "expired", "Expired. The lead has to revalidate it."
    if live != item["digest"]:
        return "held", "The candidate's bytes changed or can't be read."
    return ("approved", "Approved for " + ALLOWS + ".") if item["receipt"] else ("pending", "Waiting for your decision.")


def _view(name: str, now: float) -> tuple[dict | None, list]:
    with _store(name) as con:
        lead = _current_lead(con, name, now)
        items = _items(con, name)
        for item in items:
            item["files"] = None if item["digest"] is None else _stored(con, item["digest"])
    live: dict = {}
    for item in items:
        if item["name"] not in live:
            live[item["name"]] = live_digest(item["name"])
        item["state"], item["why"] = effective(item, lead, now, live[item["name"]])
    return lead, items


def listing(name: str, now: float) -> list:
    """Every proposal with its effective state and stored files, for the signed-in page and the status count."""
    return _view(name, now)[1]


def _stored(con, digest: str) -> list:
    """The stored snapshot a digest names, with every property it was taken under checked again."""
    row = con.execute("select tree from snapshots where digest = ?", (digest,)).fetchone()
    try:
        files = json.loads(row[0])
        ok = type(files) is list and 0 < len(files) <= MAX_FILES
        names: dict = {}
        total = 0
        for f in files:
            data = f["text"].encode("utf-8")
            total += len(data)
            ok = ok and (set(f) == {"path", "exec", "size", "sha256", "text"} and type(f["path"]) is str
                         and _path_ok(f["path"]) and type(f["exec"]) is bool and type(f["size"]) is int
                         and f["size"] == len(data) <= MAX_FILE and _sha(data) == f["sha256"] and "\x00" not in f["text"])
            parts = f["path"].split("/")
            for i in range(1, len(parts) + 1):
                prefix = "/".join(parts[:i])
                ok = ok and names.setdefault(prefix.casefold(), prefix) == prefix
            _scan(f["path"], f["text"])
        paths = [f["path"] for f in files]
        ok = (ok and total <= MAX_TOTAL and "SKILL.md" in paths and paths == sorted(set(paths))
              and tree_digest(files) == digest)
    except (TypeError, ValueError, KeyError, AttributeError):
        ok = False
    if not ok:
        raise mc.Unavailable("a stored snapshot is missing or doesn't match its digest")
    return files


def summary(cfg: dict, now: float) -> dict | None:
    """For the passive status page: the pending count, or unavailable (never zero), with no names. None when off."""
    if not enabled(cfg):
        return None
    try:
        name = cfg["name"]
        lead, items = _view(name, now)
        if not lead:
            raise mc.Unavailable("no verified lead")
        return {"pending": sum(1 for i in items if i["state"] == "pending"), "problem": None}
    except Exception:  # noqa: BLE001  (never breaks the page)
        return {"pending": None, "problem": "unavailable"}


# ---------- queueing (the lead) ----------

def _text(value, what: str) -> str:
    try:
        text = safe_text(value).strip()
    except EvidenceError:
        raise mc.Unavailable(f"the {what} text is too long or holds something that isn't allowed") from None
    if not text:
        raise mc.Unavailable(f"the {what} text is required")
    _scan(f"the {what} text", text)
    return text


def _hex(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise mc.Unavailable("a digest is 64 lowercase hex characters")
    return value


def _reported(fields: dict) -> dict:
    """What the lead reports. It is shown as reported: nothing here checks it, and no link is followed."""
    out = {k: _text(fields.get(k), k) for k in ("provenance", "license", "review")}
    screen, tested = fields.get("screen"), fields.get("screen_digest")
    if (screen is None) != (tested is None):
        raise mc.Unavailable("a screen result and the digest it tested go together")
    if screen is not None:
        out.update(screen=_text(screen, "screen"), screen_digest=_hex(tested))
    url, revision = fields.get("source_url"), fields.get("source_revision")
    if url is not None:
        url = _text(url, "source link")
        if not url.startswith("https://"):
            raise mc.Unavailable("a source link starts with https://")
        out["source_url"] = url
    if revision is not None:
        out["source_revision"] = _text(revision, "source revision")
    if fields.get("claimed_digest") is not None:
        out["claimed_digest"] = _hex(fields["claimed_digest"])
    return out


def _bind(lead: dict, now: float) -> dict:
    return {"session": lead["session"], "handoff": lead["handoff"], "expires": int(now) + BINDING_TTL}


def _submit(name: str, skill: str, identity: tuple, digest: str | None, files: list | None, evidence: dict,
            lead: dict, now: float) -> dict:
    body = _json(evidence)
    evidence_digest = _sha(body.encode())
    pid = proposal_id(name, skill, *identity)
    with _lead_write(name, lead, now) as con:
        item = _item(con, name, pid)
        if item and digest is not None:
            _stored(con, digest)
        if item and item["receipt"] and item["receipt"]["choice"] == "declined":
            return {"id": pid, "revision": item["revision"], "digest": digest, "result": "declined"}
        result = "submitted"
        if item and item["evidence_digest"] != evidence_digest:
            _event(con, pid, "held", now, {"reason": EVIDENCE_DIFFERS, "from_handoff": item["handoff"],
                                           "handoff": lead["handoff"]})
            result = "held"
        elif item:
            _event(con, pid, "revalidated", now, {"from_handoff": item["handoff"], **_bind(lead, now)})
            result = "revalidated"
        else:
            revision = con.execute("select count(*) from proposals where name = ?", (skill,)).fetchone()[0] + 1
            if files is not None:
                con.execute("insert or ignore into snapshots values (?, ?)", (digest, _json(files)))
                _stored(con, digest)
            con.execute("insert into proposals values (?, ?, ?, ?, ?, ?, ?, ?)",
                        (pid, ACTION, skill, digest, revision, body, evidence_digest, _at(now)))
            _event(con, pid, "submitted", now, _bind(lead, now))
        # new or returning bytes replace whatever of this skill is still undecided; a source link replaces nothing
        if digest is not None and result != "held":
            for other in _items(con, name):
                if (other["name"] == skill and other["id"] != pid and not other["receipt"]
                        and effective(other, None, now, None)[0] != "superseded"):
                    _event(con, other["id"], "superseded", now, {"by": pid})
        return {"id": pid, "revision": _item(con, name, pid)["revision"], "digest": digest, "result": result}


def queue_skill(name: str, skill: str, lead: dict, fields: dict, now: float) -> dict:
    reported = _reported(fields)
    digest, files = snapshot(skill)  # the credential scan refuses before anything is stored
    return _submit(name, skill, (digest,), digest, files,
                   {"reported": reported, "scan": "heuristic credential scan: no rule matched"}, lead, now)


def queue_source(name: str, skill: str, lead: dict, fields: dict, now: float) -> dict:
    reported = _reported(fields)
    if not {"source_url", "source_revision"} <= set(reported):
        raise mc.Unavailable("a source proposal needs a link and a revision")
    return _submit(name, skill_name(skill), ("source", reported["source_url"], reported["source_revision"]), None, None,
                   {"reported": reported, "scan": "not scanned: nothing was fetched"}, lead, now)


def revalidate(name: str, skill: str, lead: dict, now: float) -> list:
    """After a handoff change or expiry: a proposal is carried forward only if its identity, bytes and evidence are all
    unchanged. It never makes or changes a decision; any mismatch holds it."""
    skill_name(skill)
    out = []
    with _lead_write(name, lead, now) as con:
        live = live_digest(skill)
        items = [i for i in _items(con, name) if i["name"] == skill and i["digest"] is not None
                 and effective(i, None, now, None)[0] not in ("superseded", "declined")]
        for item in items:
            _stored(con, item["digest"])  # nothing is carried forward over a damaged snapshot
        current = [i for i in items if i["digest"] == live] or items
        for item in current:
            detail = {"from_handoff": item["handoff"]}
            state = next(e for e in reversed(item["events"]) if e["kind"] in ("submitted", "revalidated", "held"))
            # only the original evidence, queued again, releases this hold: unchanged bytes alone don't
            if state["kind"] == "held" and state["reason"] == EVIDENCE_DIFFERS:
                out.append({"id": item["id"], "digest": item["digest"], "result": "held"})
                continue
            if live == item["digest"]:
                _event(con, item["id"], "revalidated", now, {**detail, **_bind(lead, now)})
            else:
                _event(con, item["id"], "held", now,
                       {**detail, "handoff": lead["handoff"], "reason": "the candidate's bytes differ"})
            out.append({"id": item["id"], "digest": item["digest"],
                        "result": "revalidated" if live == item["digest"] else "held"})
    if not out:
        raise mc.Unavailable("there is nothing to revalidate for that skill")
    return out


# ---------- deciding (the owner's page) and reading a decision (the lead) ----------

def _read(con, item: dict) -> str | None:
    """The candidate's bytes now, with the stored snapshot checked."""
    live = live_digest(item["name"])
    if item["digest"] is not None:  # a source link has no bytes; its state refuses it below
        _stored(con, item["digest"])
    return live


SKILLS = Book("Skill approvals", STORE, MODE, STATEMENTS, enabled, _item, _read, effective, _fields)


def decide(name: str, pid: str, choice: str, matches, clock, on, book: Book | None = None,
           method: str = "password") -> dict:
    """Record the signed-in owner's decision, once. method: how that session signed in, kept in the receipt. The caller holds the sign-in store (always taken first). matches:
    whether the request's signed form was made for that proposal and binding, for this session, and hasn't expired.
    on: whether the profile's switch is still on."""
    book = book or SKILLS
    off = f"{book.label} are off. Nothing was recorded."
    current = book.lead or _current_lead
    if choice not in CHOICES or method not in METHODS:
        raise Conflict("That isn't a choice.")
    if not on():
        raise Conflict(off)
    with _store(name, write=True, book=book) as con:
        item = book.item(con, name, pid)
        if not item:
            raise Conflict("There is no such proposal.")
        stale = "The proposal changed or the form expired. Reload and check it again."
        if item["receipt"]:  # a repeat, from the form that made the decision, returns it and records nothing
            if not matches({**item, "binding": item["receipt"]["binding"]}):
                raise Conflict(stale)
            if item["receipt"]["choice"] == choice:
                return item["receipt"]
            raise Conflict("The other choice was already recorded. Nothing was changed.")
        if not matches(item):
            raise Conflict(stale)
        lead = current(con, name, clock())
        live = book.read(con, item)
        # those took time: everything that can run out or change is asked again, now
        if not on():
            raise Conflict(off)
        _bound(con, name)
        now = clock()
        state, why = book.state(item, current(con, name, now), now, live)
        if state != "pending":
            raise Conflict(why + " Nothing was recorded.")
        if current(con, name, now) != lead:
            raise Conflict("The lead changed. Nothing was recorded.")
        if not matches(item):  # the signed form may have expired meanwhile
            raise Conflict(stale)
        receipt = {**book.fields(name, item), "choice": choice, "handoff": item["handoff"], "binding": item["binding"],
                   "at": _at(now), "auth_method": method}
        text = _json(receipt)
        con.execute("insert into receipts values (?, ?)", (pid, text))
        _event(con, pid, choice, now, {"handoff": item["handoff"], "binding": item["binding"]["seq"],
                                       "receipt": _sha(text.encode())})
    return receipt


def show(name: str, skill: str, lead: dict, clock, on) -> dict:
    """Before acting: the actual lead, its current record, the owner's receipt, the exact bytes, expiry and handoff all
    agree."""
    digest = snapshot(skill)[0]
    with _store(name) as con:
        item = _item(con, name, proposal_id(name, skill, digest))
        if not item:
            raise mc.Unavailable("these exact bytes were never queued")
        _stored(con, digest)
        if snapshot(skill)[0] != digest:
            raise mc.Unavailable("the candidate's bytes changed")
        # the slow reads are done. Everything else is asked now, while this read keeps any writer from committing
        if not on():
            raise mc.Unavailable("skill approvals are off in this profile")
        _bound(con, name)
        if verify_lead(name) != lead:
            raise mc.Unavailable("this session is no longer the lead")
        now = clock()
        if _current_lead(con, name, now) != lead:
            raise mc.Unavailable("the recorded lead is missing, expired or not this lead; run the lead command")
        state, why = effective(item, lead, now, digest)
        if state != "approved" or item["receipt"]["choice"] != "approved":
            raise mc.Unavailable(f"not approved now ({state}): {why}")
    return {"state": state, "id": item["id"], "name": skill, "digest": digest, "allows": ALLOWS, "never": NEVER,
            "decided_at": item["receipt"]["at"], "authenticated": auth_method(item["receipt"])}


# ---------- the command line ----------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="owner_approvals.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "lead", "queue-skill", "queue-source", "revalidate", "show"):
        p = commands.add_parser(command, allow_abbrev=False)
        p.add_argument("pipeline")
        if command not in ("init", "lead"):
            p.add_argument("skill")
        p.add_argument("--checkpoint", help="only the trusted checkpoint's own path")
        if command.startswith("queue"):
            for flag in ("--provenance", "--license", "--review"):
                p.add_argument(flag, required=True)
        if command == "queue-skill":
            for flag in ("--screen", "--screen-digest", "--source-url", "--source-revision"):
                p.add_argument(flag)
        if command == "queue-source":
            p.add_argument("--url", required=True, dest="source_url")
            p.add_argument("--revision", required=True, dest="source_revision")
            p.add_argument("--claimed-digest")
    return parser


def main(argv: list | None = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)
    try:
        cfg = mc.load_profile(args.pipeline)
        if not enabled(cfg):
            raise mc.Unavailable("skill approvals are off in this profile")
        name, now = mc.profile_name(args.pipeline), time.time()
        if args.checkpoint is not None and args.checkpoint != pinned(cfg):
            raise mc.Unavailable("that isn't the trusted checkpoint")
        lead = verify_lead(name)
        if args.command == "show":
            out = show(name, args.skill, lead, time.time, lambda: enabled(mc.load_profile(name)))
        elif args.command == "init":
            init(name, lead, now)
            out = {"result": "store ready"}
        elif args.command == "lead":
            record_lead(name, lead, now)
            out = {"result": "lead recorded", "handoff": lead["handoff"], "hours": LEAD_TTL // 3600}
        elif args.command == "revalidate":
            out = revalidate(name, args.skill, lead, now)
        else:
            queue = queue_skill if args.command == "queue-skill" else queue_source
            out = queue(name, args.skill, lead, vars(args), now)
        print(json.dumps(out))
        return 0
    except ValueError:
        print("skill approvals: not a pipeline name", file=sys.stderr)
    except mc.Unavailable as e:
        print(f"skill approvals: {e}", file=sys.stderr)
    except OSError:
        print("skill approvals: a local file couldn't be used", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

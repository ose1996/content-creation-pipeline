#!/usr/bin/env python3
"""The owner's approval of a discovered skill for private offline evaluation (docs/owner-decisions.md, "Skill
approvals"). The only action is "skill-discovery": approving covers the exact bytes shown and nothing else. It never
installs, activates, publishes, fetches, spends or runs anything, and nothing here can. Decisions are recorded on the
owner's signed-in model settings page (model_controls.py); these commands only queue and read them.

  python3 engine/owner_approvals.py init <pipeline> --checkpoint <file>              create the store (never overwrites)
  python3 engine/owner_approvals.py lead <pipeline> --checkpoint <file>              record the current lead for 24 h
  python3 engine/owner_approvals.py queue-skill <pipeline> <skill> --checkpoint <file> --provenance T --license T
      --review T [--screen T --screen-digest HEX] [--source-url URL --source-revision R]
  python3 engine/owner_approvals.py queue-source <pipeline> <skill> --checkpoint <file> --url URL --revision R
      --provenance T --license T --review T [--claimed-digest HEX]                   not materialized: no approval
  python3 engine/owner_approvals.py revalidate <pipeline> <skill> --checkpoint <file>   after a handoff change
  python3 engine/owner_approvals.py show <pipeline> <skill> --checkpoint <file>      exit 0 only when approved now

Every command needs "dashboard": {"owner_approvals_enabled": true} and the interactive lead session. Anyone who can
write this user's files can change the store: it is a record, not tamper protection."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import model_controls as mc  # noqa: E402
from decision_evidence import EvidenceError, safe_text  # noqa: E402

ACTION = "skill-discovery"
MODE = "real-skill-discovery"
EVIDENCE_DIFFERS = "the reported evidence differs"
STORE, LEAD_STATE = "owner-approvals.sqlite3", "lead-state.json"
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
SESSION_VARIABLE = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID"}


class Conflict(Exception):
    """A decision that no longer applies. The message is fixed words."""


def enabled(cfg: dict) -> bool:
    """Off unless the profile says exactly true."""
    section = cfg.get("dashboard") if isinstance(cfg, dict) else None
    return isinstance(section, dict) and section.get("owner_approvals_enabled") is True


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- who leads ----------

def canonical_root() -> Path:
    """The main checkout (the first entry of `git worktree list`), read from the .git file without running git."""
    git = common.ROOT / ".git"
    try:
        if git.is_dir():
            return common.ROOT
        found = re.fullmatch(r"gitdir: (.+/\.git)/worktrees/[^/\n]+\n?", git.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        found = None
    if not found:
        raise mc.Unavailable("the main checkout can't be found")
    return Path(found[1]).parent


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
    """(role, session, handoff) from the one "## Checkpoint" heading's first line."""
    lines = _read_text(Path(path), 1024 * 1024, "the checkpoint").splitlines()
    heads = [i for i, line in enumerate(lines) if line.startswith("## Checkpoint")]
    after = [line.strip() for line in lines[heads[0] + 1:] if line.strip()] if len(heads) == 1 else []
    found = CHECKPOINT.fullmatch(after[0]) if after else None
    if not found:
        raise mc.Unavailable("the checkpoint is missing, duplicated or invalid")
    return found[1].lower(), found[2], found[3]


def verify_lead(checkpoint: Path) -> dict:
    """The selector, the actual checkpoint and this interactive session agree, or nothing happens."""
    role, session, handoff = read_checkpoint(checkpoint)
    if role != read_selector():
        raise mc.Unavailable("the selector and the checkpoint name different leads")
    # a Claude worker inherits a Codex lead's thread variable, and stays a worker
    if os.environ.get(SESSION_VARIABLE[role]) != session or (role == "codex" and os.environ.get("CLAUDECODE")):
        raise mc.Unavailable("this session isn't the lead the checkpoint names")
    return {"role": role, "session": session, "handoff": handoff}


def write_lead_state(name: str, lead: dict, now: float) -> None:
    folder = mc._folder(name)
    state = {"schema": 1, "profile": name, **lead, "written": int(now), "expires": int(now) + LEAD_TTL}
    mc._write(folder / LEAD_STATE, _json(state) + "\n")


def current_lead(name: str, now: float) -> dict | None:
    """What the lead last recorded, if it is still good and agrees with the selector. No vault is read here."""
    try:
        path = mc._folder(name) / LEAD_STATE
        mc._private(path)
        got = json.loads(_read_text(path, 4096, "the lead record"))
        ok = (set(got) == {"schema", "profile", "role", "session", "handoff", "written", "expires"}
              and got["schema"] == 1 and got["profile"] == name
              and all(type(got[k]) is str and got[k] for k in ("role", "session", "handoff"))
              and type(got["written"]) is int and type(got["expires"]) is int
              and 0 < got["expires"] - got["written"] <= LEAD_TTL and got["written"] - 60 <= now < got["expires"]
              and got["role"] == read_selector())
    except (mc.Unavailable, ValueError, TypeError):
        return None
    return {k: got[k] for k in ("role", "session", "handoff")} if ok else None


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
    return _sha(_json({"version": 1, "files": [[f["path"], f["exec"], f["size"], f["sha256"]] for f in files]}).encode())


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

TABLES = ("meta", "snapshots", "proposals", "events", "receipts")
STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), mode text not null, schema integer not null, "
    "profile text not null)",
    "create table snapshots (digest text primary key, tree text not null)",
    f"create table proposals (id text primary key, action text not null check (action = '{ACTION}'), "
    "name text not null, digest text, revision integer not null, evidence text not null, "
    "evidence_digest text not null, created text not null, unique (name, revision))",
    "create table events (seq integer primary key autoincrement, proposal text not null, kind text not null, "
    "at text not null, detail text not null)",
    "create table receipts (proposal text primary key, receipt text not null)",
    *(f"create trigger {t}_no_{verb} before {verb} on {t} begin select raise(abort, 'append-only'); end"
      for t in TABLES for verb in ("update", "delete")),
)


def store_path(name: str) -> Path:
    return mc.auth_dir(name) / STORE


def _at(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))


def init(name: str) -> None:
    """The one explicit creation of the real store. One that exists is only validated."""
    folder = mc._folder(name)
    path = store_path(name)
    if not os.path.lexists(path):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
                con.execute("pragma journal_mode = delete")
                con.execute("pragma synchronous = full")
                con.execute("begin")
                for s in STATEMENTS:
                    con.execute(s)
                con.execute("insert into meta values (1, ?, 1, ?)", (MODE, name))
                con.execute("commit")
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
    with _store(name):
        pass


@contextlib.contextmanager
def _store(name: str, write: bool = False, timeout: float = 1):
    """The validated store in one transaction. Never creates a file; anything raised inside rolls back. A reader can't
    recover an interrupted write, so it says unavailable until a writer has."""
    path = store_path(name)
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
        if (got != {tuple(s.lower().split()) for s in STATEMENTS}
                or con.execute("select id, mode, schema, profile from meta").fetchall() != [(1, MODE, 1, name)]):
            raise mc.Unavailable("the approvals store isn't valid")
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


def _item(con, pid: str) -> dict | None:
    row = con.execute("select name, digest, revision, evidence, evidence_digest, created from proposals "
                      "where id = ?", (pid,)).fetchone()
    if not row:
        return None
    name, digest, revision, evidence, evidence_digest, created = row
    events = [{"kind": k, "at": at, **json.loads(d)} for k, at, d in
              con.execute("select kind, at, detail from events where proposal = ? order by seq", (pid,))]
    binding = next((e for e in reversed(events) if e["kind"] in ("submitted", "revalidated")), None)
    if _sha(evidence.encode()) != evidence_digest or not binding:
        raise mc.Unavailable("the approvals store isn't valid")
    receipt = con.execute("select receipt from receipts where proposal = ?", (pid,)).fetchone()
    return {"id": pid, "name": name, "digest": digest, "revision": revision, "evidence": json.loads(evidence),
            "evidence_digest": evidence_digest, "created": created, "events": events, "binding": binding,
            "handoff": binding["handoff"], "receipt": json.loads(receipt[0]) if receipt else None}


def _items(con) -> list:
    return [_item(con, pid) for (pid,) in con.execute("select id from proposals order by name, revision").fetchall()]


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


def listing(name: str, now: float) -> list:
    """Every proposal with its effective state and stored files, for the signed-in page and the status count."""
    lead = current_lead(name, now)
    with _store(name) as con:
        items = _items(con)
        trees = dict(con.execute("select digest, tree from snapshots").fetchall())
    live: dict = {}
    for item in items:
        if item["name"] not in live:
            live[item["name"]] = live_digest(item["name"])
        item["files"] = None
        if item["digest"] is not None:
            item["files"] = _verified(trees.get(item["digest"]), item["digest"])
        item["state"], item["why"] = effective(item, lead, now, live[item["name"]])
    return items


def _verified(tree: str | None, digest: str) -> list:
    """The stored files, checked against the digest that names them."""
    try:
        files = json.loads(tree)
        ok = tree_digest(files) == digest and all(_sha(f["text"].encode()) == f["sha256"] for f in files)
    except (TypeError, ValueError, KeyError, AttributeError):
        ok = False
    if not ok:
        raise mc.Unavailable("a stored snapshot doesn't match its digest")
    return files


def summary(cfg: dict, now: float) -> dict | None:
    """For the passive status page: the pending count, or unavailable (never zero), with no names. None when off."""
    if not enabled(cfg):
        return None
    try:
        name = cfg["name"]
        if not current_lead(name, now):
            raise mc.Unavailable("no verified lead")
        return {"pending": sum(1 for i in listing(name, now) if i["state"] == "pending"), "problem": None}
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
    with _store(name, write=True) as con:
        item = _item(con, pid)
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
            con.execute("insert into proposals values (?, ?, ?, ?, ?, ?, ?, ?)",
                        (pid, ACTION, skill, digest, revision, body, evidence_digest, _at(now)))
            _event(con, pid, "submitted", now, _bind(lead, now))
        # new or returning bytes replace whatever of this skill is still undecided; a source link replaces nothing
        if digest is not None and result != "held":
            for other in _items(con):
                if (other["name"] == skill and other["id"] != pid and not other["receipt"]
                        and effective(other, None, now, None)[0] != "superseded"):
                    _event(con, other["id"], "superseded", now, {"by": pid})
        return {"id": pid, "revision": _item(con, pid)["revision"], "digest": digest, "result": result}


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
    try:
        live = snapshot(skill)[0]
    except mc.Unavailable:
        live = None
    out = []
    with _store(name, write=True) as con:
        items = [i for i in _items(con) if i["name"] == skill and i["digest"] is not None
                 and effective(i, None, now, None)[0] not in ("superseded", "declined")]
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

def decide(name: str, pid: str, choice: str, matches, now: float) -> dict:
    """Record the signed-in owner's decision, once. The caller holds the sign-in store (always taken first). matches:
    whether the request was made from the proposal as it is now."""
    if choice not in ("approved", "declined"):
        raise Conflict("That isn't a choice.")
    lead = current_lead(name, now)
    with _store(name, write=True) as con:
        item = _item(con, pid)
        if not item:
            raise Conflict("There is no such proposal.")
        if item["receipt"]:  # a repeat returns what was recorded and records nothing
            if item["receipt"]["choice"] == choice:
                return item["receipt"]
            raise Conflict("The other choice was already recorded. Nothing was changed.")
        if not matches(item):
            raise Conflict("The proposal changed or the form expired. Reload and check it again.")
        state, why = effective(item, lead, now, live_digest(item["name"]))
        if state != "pending":
            raise Conflict(why + " Nothing was recorded.")
        _verified(con.execute("select tree from snapshots where digest = ?", (item["digest"],)).fetchone()[0],
                  item["digest"])
        receipt = {"proposal": pid, "name": item["name"], "digest": item["digest"], "revision": item["revision"],
                   "evidence_digest": item["evidence_digest"], "choice": choice, "handoff": item["handoff"],
                   "at": _at(now), "scope": ALLOWS}
        con.execute("insert into receipts values (?, ?)", (pid, _json(receipt)))
        _event(con, pid, choice, now, {"handoff": item["handoff"]})
    return receipt


def show(name: str, skill: str, lead: dict, now: float) -> dict:
    """Before acting: the current lead, the owner's receipt, the exact bytes, expiry and handoff all agree."""
    digest = snapshot(skill)[0]
    with _store(name) as con:
        item = _item(con, proposal_id(name, skill, digest))
    if not item:
        raise mc.Unavailable("these exact bytes were never queued")
    state, why = effective(item, lead, now, digest)
    if state != "approved" or item["receipt"]["digest"] != digest \
            or item["receipt"]["evidence_digest"] != item["evidence_digest"]:
        raise mc.Unavailable(f"not approved now ({state}): {why}")
    return {"state": state, "id": item["id"], "name": skill, "digest": digest, "allows": ALLOWS, "never": NEVER,
            "decided_at": item["receipt"]["at"]}


# ---------- the command line ----------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="owner_approvals.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "lead", "queue-skill", "queue-source", "revalidate", "show"):
        p = commands.add_parser(command, allow_abbrev=False)
        p.add_argument("pipeline")
        if command not in ("init", "lead"):
            p.add_argument("skill")
        p.add_argument("--checkpoint", required=True)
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
        lead = verify_lead(Path(args.checkpoint))
        if args.command == "show":
            out = show(name, args.skill, lead, now)
        else:
            write_lead_state(name, lead, now)
            if args.command == "init":
                init(name)
                out = {"result": "store ready"}
            elif args.command == "lead":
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

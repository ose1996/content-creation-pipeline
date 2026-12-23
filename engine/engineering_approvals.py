#!/usr/bin/env python3
"""The owner's approval of two engineering actions (docs/owner-decisions.md, "Engineering approvals"): "scope", starting
one exact reviewed plan, and "deploy", one local fast-forward of the running checkout to one exact reviewed commit.
Nothing here starts, merges, pushes, restarts or runs anything: a receipt is a record the lead checks with `show`
immediately before acting. Decisions are recorded on the owner's signed-in page (model_controls.py).

  python3 engine/engineering_approvals.py init <pipeline>               create the store (never overwrites) and record
                                                                        the lead
  python3 engine/engineering_approvals.py lead <pipeline>               record or renew the current lead for 24 h
  python3 engine/engineering_approvals.py queue-scope <pipeline> <slug> --synopsis T --limits T
      --reviewer-model claude-opus-5-6 --reviewer-session ID --author-session ID --verdict approve
      --review-revision T --review-digest SHA256                        workspace/approval-plans/<slug>.md
  python3 engine/engineering_approvals.py queue-deploy <pipeline> --candidate SHA --base SHA --branch NAME
      --synopsis T --limits T --checks T --reviewer-engine codex --reviewer-model T --reviewer-session ID --author-session ID
      --implementer-session ID --verdict approve --review-revision SHA
  python3 engine/engineering_approvals.py revalidate <pipeline> <id>    renew after expiry or a handoff change
  python3 engine/engineering_approvals.py show <pipeline> <id>          exit 0 only when approved now

Automatic deployment (engine/approved_deploy.py) has its own store, mode and receipts, and nothing above can seed it:
  init-auto, lead-auto, queue-auto-deploy (queue-deploy's arguments) and revalidate-auto, which also need
  "automatic_deploy_enabled": true.

Every command needs "dashboard": {"engineering_approvals_enabled": true} (and "enabled" not false), the trusted
checkpoint in "owner_approvals_checkpoint" and the lead session it names, as skill approvals do. The store, lead record,
receipts and decisions are owner_approvals.py's, in a separate file. Git is only read, in the running checkout."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_controls as mc  # noqa: E402
import owner_approvals as oa  # noqa: E402

STORE, MODE = "engineering-approvals.sqlite3", "real-engineering"
ACTIONS = ("scope", "deploy")  # hardcoded: nothing else can be queued or decided
# fixed words, shown and put in the receipt: nothing the lead or a plan writes changes what a decision permits
ALLOWS = {
    "scope": "Approval starts only the displayed plan revision and excludes deployment, spending, live access and role "
             "changes, even if the plan mentions them.",
    "deploy": "Approval covers one local fast-forward of the running checkout's branch from the shown base to the shown "
              "commit. It pushes nothing, restarts nothing and permits no later deployment: deploying it again after a "
              "rollback needs your direct approval.",
}
EFFECT = "Updating the checkout may change what the Watcher or later engine processes load, even without a restart."
PLAN_REVIEWER = "claude-opus-5-6"  # the only plan review route supported here: the Codex lead's
COMMIT_REVIEWER = "codex"  # commit review is Codex's under either lead
# the automatic kind: a separate file, mode and identity namespace; a manual receipt means nothing to it
AUTO_STORE, AUTO_MODE = "engineering-auto-deploy-v1.sqlite3", "real-engineering-auto-deploy-v1"
AUTO_ALLOWS = ("Approval authorizes the local deployment worker to apply this exact independently reviewed fast-forward "
               "once, even when no chat is open. It changes the running checkout, pushes nothing, restarts nothing, and "
               "permits no repeat after application or rollback.")
# what a worker may never apply by itself: it stays with the lead's release. Anything not allowed below is refused too
AUTO_PROTECTED = tuple(f"engine/{m}.py" for m in (
    "engineering_approvals", "owner_approvals", "owner_decisions", "decision_evidence", "model_controls",
    "model_policy", "common", "approved_deploy", "deployment_guard")) + (
    "docs/owner-decisions.md", "docs/model-controls.md")
PLANS = ("workspace", "approval-plans")
MAX_PLAN, MAX_PATHS, MAX_BLOB = 64 * 1024, 200, 16 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
GIT_PATH = "/usr/local/bin:/usr/bin:/bin"
# in .git, any of these means a fast-forward isn't safe or ancestry can't be trusted
GIT_BUSY = ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
            "sequencer", "BISECT_START", "info/grafts")


def enabled(cfg: dict) -> bool:
    """Off unless the profile says exactly true, and off with the dashboard written off."""
    section = cfg.get("dashboard") if isinstance(cfg, dict) else None
    return (isinstance(section, dict) and section.get("engineering_approvals_enabled") is True
            and section.get("enabled") is not False)


STATEMENTS = (
    oa.STATEMENTS[0],  # the same meta table
    "create table plans (digest text primary key, body text not null)",
    "create table proposals (id text primary key, action text not null check (action in ('scope', 'deploy')), "
    "target text not null, revision text not null, generation integer not null, supersedes text, "
    "evidence text not null, evidence_digest text not null, created text not null, "
    "unique (action, target, revision, generation))",
    *(s for s in oa.STATEMENTS if s.startswith(("create table events", "create table receipts", "create table leads"))),
    *(f"create trigger {t}_no_{verb} before {verb} on {t} begin select raise(abort, 'append-only'); end"
      for t in ("meta", "plans", "proposals", "events", "receipts", "leads") for verb in ("update", "delete")),
)


def auto_enabled(cfg: dict) -> bool:
    """Engineering approvals on, and "automatic_deploy_enabled" exactly true."""
    return enabled(cfg) and cfg["dashboard"].get("automatic_deploy_enabled") is True


AUTO_STATEMENTS = tuple(s.replace("check (action in ('scope', 'deploy'))", "check (action = 'deploy')")
                        for s in STATEMENTS if "plans" not in s)


# ---------- the plan file ----------

def plan_slug(slug) -> str:
    if not (isinstance(slug, str) and len(slug) <= 64 and oa.SKILL.fullmatch(slug)):
        raise mc.Unavailable("not a plan name")
    return slug


def read_plan(slug: str) -> tuple[str, str]:
    """(SHA-256, text) of workspace/approval-plans/<slug>.md as it is now: private, bounded and never through a link."""
    folder = oa.canonical_root().joinpath(*PLANS)
    mc._ancestry(folder)
    refused = mc.Unavailable("the plan file is missing, not private, linked, too large or not plain text")
    try:
        fd = os.open(folder / f"{plan_slug(slug)}.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
                raise refused
            data = f.read(MAX_PLAN + 1)
            after = os.fstat(f.fileno())
        text = data.decode("utf-8")
    except (OSError, UnicodeError):
        raise refused from None
    if not text.strip() or "\x00" in text or len(data) > MAX_PLAN \
            or (after.st_mtime_ns, after.st_size) != (st.st_mtime_ns, len(data)):
        raise refused
    oa._scan("/".join(PLANS) + f"/{slug}.md", text)
    return oa._sha(data), text


def _plan(con, digest: str) -> str:
    """The stored plan a revision names, still matching it."""
    row = con.execute("select body from plans where digest = ?", (digest,)).fetchone()
    oa._require(row and type(row[0]) is str and oa._sha(row[0].encode()) == digest)
    return row[0]


# ---------- what is true of the running checkout (read-only Git) ----------

def _git(root: Path, *args: str, codes: tuple = (0,)) -> tuple[int, bytes]:
    """One local Git read: a fixed environment, no user or system configuration, no hooks, monitor, network or lock
    taken for a refresh. None of the commands used here reads worktree content, so no configured filter runs."""
    env = {"PATH": GIT_PATH, "HOME": os.devnull, "XDG_CONFIG_HOME": os.devnull, "LC_ALL": "C",
           "GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0"}
    command = [shutil.which("git", path=GIT_PATH) or "/usr/bin/git", "-c", "core.fsmonitor=",
               "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never", *args]
    try:
        done = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise mc.Unavailable("Git couldn't be read in time") from None
    if done.returncode not in codes:
        raise mc.Unavailable("Git couldn't answer for the checkout")
    return done.returncode, done.stdout


def _names(raw: bytes) -> list:
    try:
        return [p.decode("utf-8") for p in raw.split(b"\0") if p]
    except UnicodeError:
        raise mc.Unavailable("a path name isn't readable text") from None


def _lstat(path: Path):
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _same_as_base(path: Path, mode: str, oid: str) -> bool:
    """Whether the worktree holds exactly the base's blob, hashed here so that Git converts and filters nothing."""
    st = _lstat(path)
    if st is None:
        return False
    if mode == "120000":
        if not stat.S_ISLNK(st.st_mode):
            return False
        data = os.fsencode(os.readlink(path))
    else:
        if not stat.S_ISREG(st.st_mode) or bool(st.st_mode & 0o100) != (mode == "100755") or st.st_size > MAX_BLOB:
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            data = f.read(MAX_BLOB + 1)
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == oid


def _fold(path: str) -> str:
    """How a case- and form-insensitive filesystem may compare two spellings."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", path).casefold())


def _prefixes(path: str) -> list:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _unambiguous(tree: list, changes: list) -> None:
    """No changed path, or folder above one, is spelled two ways that could be the same file: across the commit's whole
    tree and what it removes. A file becoming a folder under the same spelling is fine."""
    spellings: dict = {}
    for path in (*tree, *(p for p, _, _, new in changes if new == "000000")):
        for prefix in _prefixes(path):
            spellings.setdefault(_fold(prefix), set()).add(prefix)
    if any(len(spellings[_fold(prefix)]) > 1 for path, *_ in changes for prefix in _prefixes(path)):
        raise mc.Unavailable("two path names differ only by case or form")


def _unreadable(error: OSError):
    raise error  # os.walk would skip a folder it can't list


def _clear(root: Path, changes: list) -> None:
    """Nothing staged, unstaged, untracked or ignored is where the fast-forward would write or delete. changes:
    (path, old mode, old object, new mode). Other local changes are left alone."""
    removed = {path for path, _, _, new in changes if new == "000000"}
    emptied = {prefix for path in removed for prefix in _prefixes(path)[:-1]}  # folders above a removed file
    dirty = mc.Unavailable("local files or changes are in the way of the fast-forward")
    for path, old, oid, new in changes:
        if "160000" in (old, new):
            raise mc.Unavailable("a submodule change isn't supported")
        parts = path.split("/")
        if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
            raise mc.Unavailable("an unexpected path is changed")
        for i, prefix in enumerate(_prefixes(path)):  # the file's own name too
            st = _lstat(root / prefix)
            if st and parts[i] not in os.listdir(root.joinpath(*parts[:i])):
                raise dirty  # on disk under another spelling
            if st and i < len(parts) - 1 and not stat.S_ISDIR(st.st_mode) and prefix not in removed:
                raise dirty
        if old != "000000":
            if not _same_as_base(root / path, old, oid):
                raise dirty
            continue
        st = _lstat(root / path)
        if st is None:
            continue
        if not stat.S_ISDIR(st.st_mode) or path not in emptied:  # an empty or unrelated folder is in the way too
            raise dirty
        # a tracked folder becoming a file: every folder and file in it must be one the removals account for
        for folder, folders, files in os.walk(root / path, onerror=_unreadable):
            for name in (*folders, *files):
                full = Path(folder, name)
                holds = name in folders and not full.is_symlink()
                if full.relative_to(root).as_posix() not in (emptied if holds else removed):
                    raise dirty


def _head(root: Path, branch: str) -> str:
    """HEAD, only with the checkout on branch and no Git operation under way."""
    if any(os.path.lexists(root / ".git" / name) for name in GIT_BUSY):
        raise mc.Unavailable("a Git operation is in progress or history is altered")
    code, ref = _git(root, "symbolic-ref", "-q", "HEAD", codes=(0, 1))
    if code or ref.decode("utf-8", "replace").strip() != f"refs/heads/{branch}":
        raise mc.Unavailable("the checkout isn't on the expected branch")
    return _git(root, "rev-parse", "--verify", "HEAD")[1].decode().strip()


def checkout_facts(root: Path, branch: str, base: str, candidate: str) -> list:
    """The changed paths, only when the running checkout is on branch at base and can safely fast-forward to candidate
    now. Anything else is a fixed-word Unavailable."""
    if not (SHA.fullmatch(base) and SHA.fullmatch(candidate) and BRANCH.fullmatch(branch)):
        raise mc.Unavailable("commits are full 40-character IDs and the branch a plain name")
    mc._ancestry(root)
    head = _head(root, branch)
    if head == candidate:
        raise mc.Unavailable("the checkout is already at this commit; deploying it again needs the owner's direct "
                             "approval")
    if head != base:
        raise mc.Unavailable("the checkout isn't at the expected base")
    for commit in (base, candidate):
        if _git(root, "cat-file", "-t", commit, codes=(0, 128))[1].strip() != b"commit":
            raise mc.Unavailable("a commit object is missing or isn't a commit")
    if _git(root, "merge-base", "--is-ancestor", base, candidate, codes=(0, 1))[0]:
        raise mc.Unavailable("the commit isn't a fast-forward of the base")
    raw = _names(_git(root, "diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                      "--no-commit-id", base, candidate)[1])
    changes = []
    for meta, path in zip(raw[::2], raw[1::2]):
        old, new, oid, _, _ = meta.lstrip(":").split(" ")
        changes.append((path, old, oid, new))
    if not changes:
        raise mc.Unavailable("the commit changes no file")
    if len(changes) > MAX_PATHS:
        raise mc.Unavailable("the commit changes too many paths to check")
    _unambiguous(_names(_git(root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", candidate)[1]), changes)
    if _git(root, "ls-files", "-u", "-z")[1]:
        raise mc.Unavailable("the index has unresolved conflicts")
    staged = _names(_git(root, "diff-index", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                         "HEAD")[1])
    touched = [_fold(path) + "/" for path, *_ in changes]
    if any(t.startswith(_fold(s) + "/") or (_fold(s) + "/").startswith(t) for s in staged for t in touched):
        raise mc.Unavailable("staged changes are in the way of the fast-forward")
    try:
        _clear(root, changes)
    except OSError:
        raise mc.Unavailable("an affected file can't be read") from None
    if _head(root, branch) != head:  # those reads took time
        raise mc.Unavailable("the checkout changed while it was being checked")
    return [path for path, *_ in changes]


# ---------- proposals ----------

def proposal_id(name: str, action: str, target: str, revision: str, generation: int, mode: str = MODE) -> str:
    return oa._sha(oa._json([name, mode, action, target, revision, generation]).encode())[:32]


def _fields(profile: str, item: dict) -> dict:
    """What a receipt says about its proposal: the store, action and request it was made for."""
    return {"proposal": item["id"], "store": MODE, "action": item["action"], "target": item["target"],
            "revision": item["revision"], "profile": profile, "evidence_digest": item["evidence_digest"],
            "scope": ALLOWS[item["action"]]}


def _auto_fields(profile: str, item: dict) -> dict:
    return {**_fields(profile, {**item, "action": "deploy"}), "store": AUTO_MODE, "scope": AUTO_ALLOWS}


def _item(con, profile: str, pid: str, auto: bool = False) -> dict | None:
    mode, fields = (AUTO_MODE, _auto_fields) if auto else (MODE, _fields)
    row = con.execute("select action, target, revision, generation, supersedes, evidence, evidence_digest, created "
                      "from proposals where id = ?", (pid,)).fetchone()
    if not row:
        return None
    action, target, revision, generation, supersedes, body, evidence_digest, created = row
    try:
        evidence = json.loads(body)
        bound, said = evidence["bound"], evidence["said"]
        oa._require(set(evidence) == {"bound", "said"} and action in (("deploy",) if auto else ACTIONS)
                    and type(generation) is int and generation >= 1 and oa._sha(body.encode()) == evidence_digest
                    and pid == proposal_id(profile, action, target, revision, generation, mode)
                    and supersedes == (proposal_id(profile, action, target, revision, generation - 1, mode)
                                       if generation > 1 else None)
                    and set(said) == {"synopsis", "limits"} and all(type(v) is str for v in said.values())
                    and all(type(v) is str for v in bound["review"].values())
                    and set(bound) == ({"review"} if action == "scope" else {"review", "base", "paths"}))
        if action == "scope":
            plan_slug(target)
        else:
            checkout, branch = json.loads(target)
            oa._require(type(checkout) is str and type(branch) is str and type(bound["base"]) is str
                        and all(type(p) is str for p in bound["paths"]))
        events = oa._events(con, pid)
        oa._require(events and events[0]["kind"] == "submitted")
        binding = oa._binding([e for e in events if e["kind"] in oa.BINDING_KINDS][-1])
        item = {"id": pid, "profile": profile, "store": mode, "action": action, "target": target, "revision": revision,
                "generation": generation, "supersedes": supersedes, "evidence": evidence,
                "evidence_digest": evidence_digest, "created": created, "events": events, "binding": binding,
                "handoff": binding["handoff"]}
        item["receipt"] = oa._receipt(con, pid, events, fields(profile, item))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, mc.Unavailable):
        raise mc.Unavailable("the approvals store isn't valid") from None
    return item


def _auto_item(con, profile: str, pid: str) -> dict | None:
    return _item(con, profile, pid, auto=True)


def _items(con, profile: str, auto: bool = False) -> list:
    return [_item(con, profile, pid, auto) for (pid,) in
            con.execute("select id from proposals order by created, target, revision, generation").fetchall()]


def problem(item: dict) -> str:
    """Why what the request is about no longer holds, checked now; "" when it does."""
    try:
        if item["action"] == "scope":
            if read_plan(item["target"])[0] != item["revision"]:
                return "the plan file changed"
            return ""
        checkout, branch = json.loads(item["target"])
        root = oa.canonical_root()
        if checkout != str(root):
            return "this isn't the running checkout the request was made for"
        bound = item["evidence"]["bound"]
        if checkout_facts(root, branch, bound["base"], item["revision"]) != bound["paths"]:
            return "the changed paths differ"
        _deployment_not_declined(item)  # last: the other kind's store is read as late as possible
        return ""
    except mc.Unavailable as e:
        return str(e)


def _standing(item: dict) -> str:
    """The last event that says where the proposal stands."""
    return next(e["kind"] for e in reversed(item["events"]) if e["kind"] not in oa.CHOICES)


def _declined(item: dict) -> bool:
    return bool(item["receipt"]) and item["receipt"]["choice"] == "declined"


def effective(item: dict, lead: dict | None, now: float, why) -> tuple[str, str]:
    """(state, why) as of now. Only "pending" can be decided and only "approved" can be acted on. why: called for what
    is true now, only when everything recorded still stands."""
    if _declined(item):
        return "declined", "Declined. That is final for this exact revision."
    standing = _standing(item)
    if standing == "superseded":
        return "superseded", "Replaced by a newer request."
    if standing == "held":
        return "held", "The reported evidence differs from what was queued. Only the original releases it."
    if not lead:
        return "held", "No current lead is recorded and verified."
    if item["action"] == "scope" and lead["role"] != "codex":
        return "held", "Plan approvals aren't supported on this lead's review route."
    if (item["binding"]["session"], item["handoff"]) != (lead["session"], lead["handoff"]):
        return "held", "Bound to an earlier handoff. The lead has to revalidate it."
    if now >= item["binding"]["expires"]:
        return "expired", "Expired. The lead has to revalidate it."
    failed = why(item)
    if failed:
        return "held", f"Checked now: {failed}."
    return ("approved", "Approved.") if item["receipt"] else ("pending", "Waiting for your decision.")


def _read(con, item: dict) -> str:
    if item["action"] == "scope":
        _plan(con, item["revision"])
    return problem(item)


BOOK = oa.Book("Engineering approvals", STORE, MODE, STATEMENTS, enabled, _item, _read,
               lambda item, lead, now, live: effective(item, lead, now, lambda _: live), _fields)


# ---------- automatic deployment ----------

def _auto_path(path: str, old: str, new: str) -> bool:
    """Whether a worker may change this path by itself: a short allowed list, so an unknown file is refused."""
    parts = path.split("/")
    if ({old, new} & {"120000", "160000"} or any(p.startswith(".") for p in parts)
            or parts[-1].casefold() in ("agents.md", "claude.md")
            or _fold(path) in {_fold(p) for p in AUTO_PROTECTED}):
        return False
    if path == "README.md" or (parts[0] == "docs" and path.endswith(".md")):
        return True
    if parts[0] == "tests" and path.endswith(".py"):
        return True
    if parts[:2] == ["render", "src"] and path.endswith((".ts", ".tsx", ".css")):
        return True
    # an existing engine module or page only: a new file beside them could shadow one the worker imports
    return len(parts) == 2 and parts[0] == "engine" and path.endswith((".py", ".html")) and "000000" not in (old, new)


def auto_problem(root: Path, base: str, candidate: str) -> str:
    """Why this change needs the lead's own release instead; "" when a worker may apply it."""
    raw = _names(_git(root, "diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                      "--no-commit-id", base, candidate)[1])
    for meta, path in zip(raw[::2], raw[1::2]):
        old, new = meta.lstrip(":").split(" ")[:2]
        if not _auto_path(path, old, new):
            return "it changes a file that only the lead may release"
    return ""


def standing_lead(con, name: str, now: float) -> dict | None:
    """The recorded lead for an automatic deployment: past its 24 hours it still counts, within the request's own
    binding. It renews nothing, and the worker checks the actual checkpoint."""
    return oa._current_lead(con, name, now, lapsed=True)


def auto_effective(item: dict, lead: dict | None, now: float, why) -> tuple[str, str]:
    receipt = item["receipt"]
    if receipt and receipt["choice"] == "approved" and receipt["binding"] != item["binding"]:
        return "held", "The request was renewed after your decision, so that approval doesn't carry over."
    return effective(item, lead, now, why)


def _auto_read(con, item: dict) -> str:
    failed = problem(item)
    if failed:
        return failed
    try:
        return auto_problem(oa.canonical_root(), item["evidence"]["bound"]["base"], item["revision"])
    except mc.Unavailable as e:
        return str(e)


AUTO_BOOK = oa.Book("Automatic deployments", AUTO_STORE, AUTO_MODE, AUTO_STATEMENTS, auto_enabled, _auto_item,
                    _auto_read, lambda item, lead, now, live: auto_effective(item, lead, now, lambda _: live),
                    _auto_fields, standing_lead)


def auto_listing(name: str, now: float) -> list:
    """Every automatic request with its effective state, read-only. approved_deploy.decisions() adds each one's job."""
    with oa._store(name, book=AUTO_BOOK) as con:
        lead = standing_lead(con, name, now)
        items = _items(con, name, auto=True)
    for item in items:
        item["plan"] = None
        item["state"], item["why"] = auto_effective(item, lead, now, lambda i: _auto_read(None, i))
    return items


def listing(name: str, now: float) -> list:
    """Every request with its effective state, and a scope request's stored plan, for the signed-in page. Read-only."""
    with oa._store(name, book=BOOK) as con:
        lead = oa._current_lead(con, name, now)
        items = _items(con, name)
        for item in items:
            item["plan"] = _plan(con, item["revision"]) if item["action"] == "scope" else None
    for item in items:
        item["state"], item["why"] = effective(item, lead, now, problem)
    return items


def summary(cfg: dict, now: float) -> dict | None:
    """For the passive status page: how many are recorded as waiting, from the store and the recorded lead's expiry
    alone. No Git, plan file or selector is read and nothing is renewed; the signed-in page does the live checks. None
    when off; unreadable or without a current lead record is unavailable, never zero."""
    if not enabled(cfg):
        return None
    try:
        name = cfg["name"]
        with oa._store(name, book=BOOK) as con:
            lead = oa._recorded_lead(con, name, now)
            items = _items(con, name)
        if not lead:
            raise mc.Unavailable("no current lead")
        return {"pending": sum(effective(i, lead, now, lambda _: "")[0] == "pending" for i in items), "problem": None}
    except Exception:  # noqa: BLE001  (never breaks the page)
        return {"pending": None, "problem": "unavailable"}


# ---------- queueing (the lead) ----------

def _review(fields: dict, lead: dict, others: tuple, revision: str) -> dict:
    """A review as the lead reports it: a passing one of exactly this revision, by someone other than the authors."""
    out = {}
    for key in ("reviewer_session", *others):
        value = fields.get(key)
        if not (isinstance(value, str) and oa.IDENT.fullmatch(value)):
            raise mc.Unavailable(f"the {key.replace('_', ' ')} isn't a session ID")
        out[key] = value
    if out["reviewer_session"] in [out[k] for k in others]:
        raise mc.Unavailable("the reviewer has to be a different session")
    if fields.get("verdict") != "approve":
        raise mc.Unavailable("only an approving review can be queued")
    if fields.get("reviewed") != revision:
        raise mc.Unavailable("the review is of a different revision")
    out.update(verdict="approve", revision=revision,
               reviewer_model=oa._text(fields.get("reviewer_model"), "reviewer model"))
    return out


def _said(fields: dict) -> dict:
    return {k: oa._text(fields.get(k), k) for k in ("synopsis", "limits")}


def _not_declined_as_other_kind(name: str, target: str, revision: str, auto: bool) -> None:
    """A declined deployment of this commit on this checkout and branch is final for the other kind too. Only a decline
    is read across: no approval ever carries over. An unreadable store refuses."""
    other = BOOK if auto else AUTO_BOOK
    if not os.path.lexists(oa.store_path(name, other)):
        return
    with oa._store(name, book=other) as con:
        items = _items(con, name, not auto)
    if any(_declined(i) and (i["action"], i["target"], i["revision"]) == ("deploy", target, revision) for i in items):
        raise mc.Unavailable("the owner declined deploying this commit; that is final for both kinds of request")


def _deployment_not_declined(item: dict) -> None:
    """A later decline of the same deployment in the other kind holds this one, queued or approved before it or not."""
    _not_declined_as_other_kind(item["profile"], item["target"], item["revision"], item["store"] == AUTO_MODE)


def _submit(name: str, action: str, target: str, revision: str, bound: dict, said: dict, plan: str | None, lead: dict,
            now: float, auto: bool = False) -> dict:
    """One request per action, target and revision. A deployment's changed base or review replaces it with a linked one
    that needs a new decision; any other changed evidence, a plan's review included, holds it until the original comes
    back. Declined is final."""
    body = oa._json({"bound": bound, "said": said})
    evidence_digest = oa._sha(body.encode())
    book, mode = (AUTO_BOOK, AUTO_MODE) if auto else (BOOK, MODE)
    with oa._lead_write(name, lead, now, book) as con:
        items = _items(con, name, auto)
        # a declined plan stays declined under any file name; a declined commit on its checkout and branch
        closed = next((i for i in items if _declined(i) and (i["action"], i["revision"]) == (action, revision)
                       and (action == "scope" or i["target"] == target)), None)
        if closed:
            return {"id": closed["id"], "revision": revision, "result": "declined"}
        if action == "deploy":
            _not_declined_as_other_kind(name, target, revision, auto)
        chain = sorted((i for i in items if (i["action"], i["target"], i["revision"]) == (action, target, revision)),
                       key=lambda i: i["generation"])
        head = chain[-1] if chain else None
        if plan is not None:
            con.execute("insert or ignore into plans values (?, ?)", (revision, plan))
            _plan(con, revision)
        if head and (action == "scope" or head["evidence"]["bound"] == bound):
            pid = head["id"]
            if auto and head["receipt"] and head["evidence_digest"] == evidence_digest:
                result = "decided"  # a decision is never renewed: that would stretch what it authorizes
            elif head["evidence_digest"] != evidence_digest:
                result = "held"
                oa._event(con, pid, "held", now, {"reason": oa.EVIDENCE_DIFFERS, "from_handoff": head["handoff"],
                                                  "handoff": lead["handoff"]})
            else:
                result = "revalidated"
                oa._event(con, pid, "revalidated", now, {"from_handoff": head["handoff"], **oa._bind(lead, now)})
        else:
            generation = len(chain) + 1
            pid = proposal_id(name, action, target, revision, generation, mode)
            result = "replaced" if head else "submitted"
            con.execute("insert into proposals values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (pid, action, target, revision, generation, head and head["id"], body, evidence_digest,
                         oa._at(now)))
            oa._event(con, pid, "submitted", now, oa._bind(lead, now))
            if head:
                oa._event(con, head["id"], "superseded", now, {"by": pid})
        if action == "scope" and result != "held":  # a changed plan replaces what was still undecided under its name
            for other in items:
                if (other["action"], other["target"]) == (action, target) and other["revision"] != revision \
                        and not other["receipt"] and _standing(other) != "superseded":
                    oa._event(con, other["id"], "superseded", now, {"by": pid})
        _item(con, name, pid, auto)
    return {"id": pid, "revision": revision, "result": result}


def queue_scope(name: str, slug: str, lead: dict, fields: dict, now: float) -> dict:
    if lead["role"] != "codex" or fields.get("reviewer_model") != PLAN_REVIEWER:
        raise mc.Unavailable(f"a plan needs the Codex lead's route, reviewed by exactly {PLAN_REVIEWER}")
    digest, plan = read_plan(slug)
    review = _review({**fields, "reviewed": fields.get("review_digest")}, lead, ("author_session",), digest)
    review["draft"] = oa._text(fields.get("review_revision"), "review revision")
    return _submit(name, "scope", slug, digest, {"review": review}, _said(fields), plan, lead, now)


def queue_deploy(name: str, lead: dict, fields: dict, now: float, auto: bool = False) -> dict:
    """Only for the running checkout: there is no setting or argument for another one. auto: a request the local worker
    may apply itself once the owner approves it."""
    candidate, base, branch = (str(fields.get(k) or "") for k in ("candidate", "base", "branch"))
    if (fields.get("reviewer_engine") != COMMIT_REVIEWER
            or str(fields.get("reviewer_model") or "").strip().lower().startswith("claude")):
        raise mc.Unavailable("a commit review has to be a Codex session's, not Claude's or another role's")
    review = _review({**fields, "reviewed": fields.get("review_revision")}, lead,
                     ("author_session", "implementer_session"), candidate)
    review.update(checks=oa._text(fields.get("checks"), "checks"), reviewer_engine=COMMIT_REVIEWER)
    root = oa.canonical_root()
    paths = checkout_facts(root, branch, base, candidate)
    failed = auto and auto_problem(root, base, candidate)
    if failed:
        raise mc.Unavailable(f"this can't be deployed automatically: {failed}; queue it with queue-deploy")
    return _submit(name, "deploy", oa._json([str(root), branch]), candidate,
                   {"review": review, "base": base, "paths": paths}, _said(fields), None, lead, now, auto)


def revalidate(name: str, pid: str, lead: dict, now: float, auto: bool = False) -> dict:
    """Renew an expired request or one from an earlier handoff, only if what it rests on still holds. It never makes or
    changes a decision."""
    with oa._lead_write(name, lead, now, AUTO_BOOK if auto else BOOK) as con:
        item = _item(con, name, pid, auto)
        if auto and item and item["receipt"]:
            raise mc.Unavailable("a decided automatic request is never renewed; use the manual deployment route")
        if not item or _declined(item) or _standing(item) in ("held", "superseded"):
            raise mc.Unavailable("there is nothing to renew: no such request, or it is declined, replaced or held")
        if item["action"] == "scope" and lead["role"] != "codex":
            raise mc.Unavailable("plan approvals aren't supported on this lead's review route")
        failed = (_auto_read if auto else _read)(con, item)
        if failed:
            raise mc.Unavailable(f"nothing was renewed: {failed}")
        oa._event(con, pid, "revalidated", now, {"from_handoff": item["handoff"], **oa._bind(lead, now)})
    return {"id": pid, "revision": item["revision"], "result": "revalidated"}


def show(name: str, pid: str, lead: dict, clock, on) -> dict:
    """Immediately before acting: the actual lead, its record, the owner's receipt, what it covers, expiry and handoff
    all agree. It says nothing about whether the action was done."""
    with oa._store(name, book=BOOK) as con:
        item = _item(con, name, pid)
        if not item:
            raise mc.Unavailable("there is no such request")
        failed = _read(con, item)
        # the slow reads are done. Everything else is asked now, while this read keeps any writer from committing
        if not on():
            raise mc.Unavailable("engineering approvals are off in this profile")
        oa._bound(con, name)
        if oa.verify_lead(name) != lead:
            raise mc.Unavailable("this session is no longer the lead")
        now = clock()
        if oa._current_lead(con, name, now) != lead:
            raise mc.Unavailable("the recorded lead is missing, expired or not this lead; run the lead command")
        state, why = effective(item, lead, now, lambda _: failed)
        if state != "approved" or item["receipt"]["choice"] != "approved":
            raise mc.Unavailable(f"not approved now ({state}): {why}")
        if item["action"] == "deploy":  # again, immediately before the lead acts
            _deployment_not_declined(item)
    out = {"state": state, "id": pid, "action": item["action"], "revision": item["revision"],
           "allows": ALLOWS[item["action"]], "decided_at": item["receipt"]["at"],
           "authenticated": oa.auth_method(item["receipt"])}
    if item["action"] == "scope":
        out["plan"] = item["target"]
    else:
        out.update(branch=json.loads(item["target"])[1], base=item["evidence"]["bound"]["base"])
    return out


# ---------- the command line ----------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="engineering_approvals.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "lead", "queue-scope", "queue-deploy", "revalidate", "show", "init-auto", "lead-auto",
                    "queue-auto-deploy", "revalidate-auto"):
        p = commands.add_parser(command, allow_abbrev=False)
        p.add_argument("pipeline")
        p.add_argument("--checkpoint", help="only the trusted checkpoint's own path")
        if command == "queue-scope":
            p.add_argument("slug")
        if command in ("revalidate", "show", "revalidate-auto"):
            p.add_argument("id")
        flags = () if not command.startswith("queue") else (
            "--synopsis", "--limits", "--reviewer-model", "--reviewer-session", "--author-session", "--verdict",
            "--review-revision", *(("--review-digest",) if command == "queue-scope" else
                                   ("--candidate", "--base", "--branch", "--checks", "--implementer-session",
                                    "--reviewer-engine")))
        for flag in flags:
            p.add_argument(flag, required=True)
    return parser


def main(argv: list | None = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)
    try:
        cfg = mc.load_profile(args.pipeline)
        auto = "auto" in args.command.split("-")
        if not enabled(cfg):
            raise mc.Unavailable("engineering approvals are off in this profile")
        if auto and not auto_enabled(cfg):
            raise mc.Unavailable("automatic deployments are off in this profile")
        name, now = mc.profile_name(args.pipeline), time.time()
        if args.checkpoint is not None and args.checkpoint != oa.pinned(cfg):
            raise mc.Unavailable("that isn't the trusted checkpoint")
        lead = oa.verify_lead(name)
        book = AUTO_BOOK if auto else BOOK
        if args.command == "show":
            out = show(name, args.id, lead, time.time, lambda: enabled(mc.load_profile(name)))
        elif args.command in ("init", "init-auto"):
            oa.init(name, lead, now, book)
            out = {"result": "store ready"}
        elif args.command in ("lead", "lead-auto"):
            oa.record_lead(name, lead, now, book)
            out = {"result": "lead recorded", "handoff": lead["handoff"], "hours": oa.LEAD_TTL // 3600}
        elif args.command in ("revalidate", "revalidate-auto"):
            out = revalidate(name, args.id, lead, now, auto)
        elif args.command == "queue-scope":
            out = queue_scope(name, args.slug, lead, vars(args), now)
        else:
            out = queue_deploy(name, lead, vars(args), now, auto)
        print(json.dumps(out))
        return 0
    except ValueError:
        print("engineering approvals: not a pipeline name", file=sys.stderr)
    except mc.Unavailable as e:
        print(f"engineering approvals: {e}", file=sys.stderr)
    except OSError:
        print("engineering approvals: a local file couldn't be used", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""The cooperating lock between the Watcher's cycles and the automatic deployment worker (docs/owner-decisions.md,
"Automatic deployment"). One per canonical checkout, shared by all its pipelines, in the private ignored folder
workspace/.deploy-guard. Standard library only, and nothing else of this repository: watch.sh runs it before loading
any of it.

  python3 -I engine/deployment_guard.py prepare     make the private folder and lock files
  python3 -I engine/deployment_guard.py shared FD   lock the open lock file FD for a Watcher cycle. Exit 0: locked;
                                                    3: a deployment has the checkout; 4: recovery is needed; 1: unsafe

A cycle holds a shared flock on the descriptor its shell opened, so it lasts while the shell and its children do; the
worker takes it exclusively. A waiting worker holds "gate", so new cycles stand aside and can't starve it. It never
touches the render lock. "state.json" records a fast-forward under way ("applying") or one that left the checkout
uncertain ("mixed"): cycles are refused until the worker settles the first, or every recorded path matches HEAD again."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ("workspace", ".deploy-guard")
BUSY = ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer",
        "BISECT_START")
STATES = ("applying", "mixed")
PAUSED = {"applying": "A deployment was interrupted and the worker hasn't settled it yet. The Watcher is paused.",
          "mixed": "A deployment left the checkout uncertain. Production recovery needed; the Watcher is paused.",
          "unsafe": "The deployment guard's files can't be trusted. Production recovery needed; the Watcher is paused."}


class GuardError(Exception):
    """The guard can't be used safely. The message is fixed words."""


def folder(root: Path, create: bool = True) -> Path | None:
    """Validate the guard directories. A passive reader can ask without creating them."""
    path = Path(root)
    for i, part in enumerate(FOLDER):
        path = path / part
        try:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(path, 0o700 if i else 0o755)
            st = os.lstat(path)
        except FileNotFoundError:
            if not create:
                return None
            raise GuardError("the guard folder can't be made") from None
        except OSError:
            raise GuardError("the guard folder can't be made") from None
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (0o077 if i else 0o022):
            raise GuardError("the guard folder is a link, or another account can change it")
    return path


def _sound(st) -> bool:
    return (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077 and st.st_nlink == 1)


def open_file(path: Path) -> int:
    """A private lock file, made 0600 when missing; never through a link."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise GuardError("a guard file can't be opened") from None
    if not _sound(os.fstat(fd)):
        os.close(fd)
        raise GuardError("a guard file isn't a private file of this user's")
    return fd


def _try(fd: int, kind: int) -> bool:
    try:
        fcntl.flock(fd, kind | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def shared(root: Path, fd: int) -> bool:
    """Lock the caller's open lock file for one cycle → False when a worker has it or is waiting for it."""
    where = folder(root)
    try:
        st, at = os.fstat(fd), os.lstat(where / "lock")
    except OSError:
        raise GuardError("the lock file isn't open") from None
    if not _sound(at) or (st.st_dev, st.st_ino) != (at.st_dev, at.st_ino):
        raise GuardError("the open file isn't the guard's lock file")
    gate = open_file(where / "gate")
    try:
        return _try(gate, fcntl.LOCK_SH) and _try(fd, fcntl.LOCK_SH)
    finally:
        os.close(gate)


@contextlib.contextmanager
def exclusive(root: Path, wait: float, poll: float = 0.5, clock=time.monotonic, sleep=time.sleep):
    """→ the locked descriptor, or None when cycles didn't end within wait seconds. A child that inherits it keeps the
    lock after this closes."""
    where = folder(root)
    held = []
    try:
        for name in ("gate", "lock"):
            held.append(open_file(where / name))
        deadline, got = clock() + wait, 0
        while got < 2:
            if _try(held[got], fcntl.LOCK_EX):
                got += 1
            elif clock() >= deadline:
                break
            else:
                sleep(poll)
        yield held[1] if got == 2 else None
    finally:
        for fd in held:
            os.close(fd)


# ---------- the record of a fast-forward ----------

def _path_ok(path) -> bool:
    return (type(path) is str and path != "" and "\x00" not in path
            and not any(p in ("", ".", "..") or p.casefold() == ".git" for p in path.split("/")))


def read_marker(root: Path) -> dict | None:
    """The record, or None when there is none. Anything unexpected is GuardError, never "none"."""
    where = folder(root, create=False)
    if where is None:
        return None
    path = where / "state.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise GuardError("the deployment record can't be read") from None
    try:
        with os.fdopen(fd, "rb") as f:
            if not _sound(os.fstat(f.fileno())):
                raise GuardError("the deployment record isn't a private file")
            got = json.loads(f.read(1024 * 1024))
        ok = (type(got) is dict and got.get("state") in STATES and type(got.get("paths")) is list
              and got["paths"] and all(_path_ok(p) for p in got["paths"]))
    except (OSError, ValueError):
        ok = False
    if not ok:
        raise GuardError("the deployment record isn't valid")
    return got


def _replace(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-")  # 0600 from creation
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write_marker(root: Path, record: dict) -> None:
    _replace(folder(root) / "state.json", json.dumps(record, sort_keys=True))


def clear_marker(root: Path) -> None:
    (folder(root) / "state.json").unlink(missing_ok=True)


def git(root: Path, *args: str) -> bytes:
    """One local Git read with no user or system configuration, hooks, monitor or network."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": os.devnull, "XDG_CONFIG_HOME": os.devnull, "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
           "GIT_DIR": str(Path(root) / ".git"), "GIT_WORK_TREE": str(root)}
    try:
        done = subprocess.run(["git", "--literal-pathspecs", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                               *args], cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise GuardError("Git couldn't be read") from None
    if done.returncode:
        raise GuardError("Git couldn't answer for the checkout")
    return done.stdout


def _entries(raw: bytes, path: str) -> list:
    """The metadata of the entries named exactly path (a folder's listing names its files instead)."""
    out = []
    for record in raw.split(b"\0"):
        meta, tab, name = record.partition(b"\t")
        if tab and name == os.fsencode(path):
            out.append(meta.decode("ascii").split())
    return out


def _worktree_is(path: Path, mode: str, oid: str) -> bool:
    try:
        st = os.lstat(path)
        if mode == "120000":
            if not stat.S_ISLNK(st.st_mode):
                return False
            data = os.fsencode(os.readlink(path))
        else:
            if not stat.S_ISREG(st.st_mode) or bool(st.st_mode & 0o100) != (mode == "100755"):
                return False
            data = path.read_bytes()
    except OSError:
        return False
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == oid


def matches_head(root: Path, paths: list) -> bool:
    """Whether every one of these paths is the same in HEAD, the index and the worktree, with no Git operation under
    way. A path HEAD lacks must be absent from both (or be a folder)."""
    root = Path(root)
    if any(os.path.lexists(root / ".git" / name) for name in BUSY):
        return False
    for path in paths:
        head = _entries(git(root, "ls-tree", "-z", "HEAD", "--", path), path)
        index = _entries(git(root, "ls-files", "-s", "-z", "--", path), path)
        file = root / path
        if head and head[0][1] == "blob":
            mode, _, oid = head[0]
            if index != [[mode, oid, "0"]] or not _worktree_is(file, mode, oid):
                return False
        elif index or ((file.is_symlink() or file.is_file()) if not head else
                       (file.is_symlink() or not file.is_dir())):
            return False
    return True


def paused(root: Path) -> str:
    """Why Watcher cycles are refused now, in fixed words; "" when they aren't. A settled "mixed" record is cleared."""
    try:
        marker = read_marker(root)
        if not marker:
            return ""
        if marker["state"] == "mixed" and matches_head(root, marker["paths"]):
            clear_marker(root)
            return ""
        return PAUSED[marker["state"]]
    except (GuardError, OSError):
        return PAUSED["unsafe"]


def publish(root: Path, reason: str) -> None:
    """guard-status.js, for the passive status page: written only when it changes."""
    path = folder(root) / "guard-status.js"
    text = f"showGuard({json.dumps({'paused': bool(reason), 'reason': reason})});\n"
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except FileNotFoundError:
        pass  # The passive page needs a definite clear state on the first normal cycle.
    _replace(path, text)


def main(argv: list) -> int:
    try:
        if argv == ["prepare"]:
            where = folder(ROOT)
            for name in ("gate", "lock"):
                os.close(open_file(where / name))
            return 0
        if len(argv) == 2 and argv[0] == "shared" and argv[1].isdigit():
            if not shared(ROOT, int(argv[1])):
                return 3
            reason = paused(ROOT)  # under the shared lock: no worker can be writing the record
            publish(ROOT, reason)
            if reason:
                print(f"deployment guard: {reason}", file=sys.stderr)
                return 4
            return 0
        print("usage: deployment_guard.py prepare | shared <fd>", file=sys.stderr)
    except GuardError as e:
        print(f"deployment guard: {e}", file=sys.stderr)
    except OSError:
        print("deployment guard: a local file couldn't be used", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

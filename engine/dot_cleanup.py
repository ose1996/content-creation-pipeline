#!/usr/bin/env python3
"""Cleanup of the files the request handler itself made: excerpts, delivered copies, scratch and interrupted writes.

A manifest (data/dot-cleanup.json) records each file's path and identity as it is created. Only a file that still
matches its entry is ever removed; anything else (not recorded, changed, linked, shared, outside the owned folders,
belonging to an unfinished request) is left and counted. Scratch and proven interrupted writes are removed on any
run. Finished copies are removed only with "dot_requests": {"cleanup": {"enabled": true, "max_bytes_per_run": N}},
after retention_days. Nothing remote is touched.

Usage: python3 engine/dot_cleanup.py <pipeline> inventory|dry-run|run
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import common  # noqa: E402
import dot_requests  # noqa: E402
import footage  # noqa: E402

DEFAULTS = {"enabled": False, "retention_days": 14, "max_bytes_per_run": 0}
EVERY_S = 3600          # how often the watcher's call does a run
TEMPORARY = ("scratch", "pending")


def rules(cfg: dict) -> dict:
    c = dot_requests.settings(cfg).get("cleanup")
    return {**DEFAULTS, **(c if isinstance(c, dict) else {})}


# ---------- the manifest ----------

def load(cfg: dict) -> dict:
    """Raises ValueError for a damaged manifest: without it nothing can be proven, and it is never written over."""
    try:
        doc = json.loads((cfg["data"] / "dot-cleanup.json").read_text())
    except FileNotFoundError:
        return {"files": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), dict):
        raise ValueError("damaged cleanup manifest")
    return doc


def save(cfg: dict, doc: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=cfg["data"], prefix=".dot-cleanup.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cfg["data"] / "dot-cleanup.json")
    finally:
        Path(tmp).unlink(missing_ok=True)


def record(cfg: dict, path: Path, kind: str, request: str | None, meta=None, sha256: str | None = None) -> None:
    """Remember a file or folder this workflow made. meta: its stat, when it isn't at `path` yet."""
    meta = meta or os.lstat(path)
    doc = load(cfg)
    old = doc["files"].get(str(path)) or {}
    refs = list(dict.fromkeys([*(old.get("requests") or []), *([request] if request else [])]))
    doc["files"][str(path)] = {"kind": kind, "dev": meta.st_dev, "ino": meta.st_ino, "size": meta.st_size,
                               "sha256": sha256, "requests": refs, "at": dot_requests.stamp()}
    save(cfg, doc)


def refer(cfg: dict, path: Path, request: str | None) -> None:
    """Another request uses a recorded file. An unrecorded file is never adopted."""
    doc = load(cfg)
    e = doc["files"].get(str(path))
    if e and request and request not in e["requests"]:
        e["requests"].append(request)
        save(cfg, doc)


def forget(cfg: dict, path: Path) -> None:
    doc = load(cfg)
    if doc["files"].pop(str(path), None) is not None:
        save(cfg, doc)


# ---------- removing, through the parent folder's descriptor and never through a link ----------

def _plain(path: Path) -> bool:
    """The folder a path is in is reached without any link."""
    return os.path.realpath(path.parent) == str(path.parent)


def _same(meta, e: dict) -> bool:
    return meta.st_uid == os.getuid() and (meta.st_dev, meta.st_ino) == (e["dev"], e["ino"])


def remove_file(path: Path, e: dict) -> int | None:
    """Unlink a recorded plain file with a single name. Its size, or None when it isn't provably that file."""
    if not _plain(path):
        return None
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        m = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(m.st_mode) or m.st_nlink != 1 or not _same(m, e):
            return None
        os.unlink(path.name, dir_fd=fd)
        return m.st_size
    finally:
        os.close(fd)


def _empty(fd: int) -> int:
    """Remove the plain single-name files and folders under an open scratch folder. Links are left."""
    total = 0
    for name in os.listdir(fd):
        m = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if m.st_uid != os.getuid():
            continue
        if stat.S_ISDIR(m.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                total += _empty(child)
            finally:
                os.close(child)
            with contextlib.suppress(OSError):
                os.rmdir(name, dir_fd=fd)
        elif stat.S_ISREG(m.st_mode) and m.st_nlink == 1:
            os.unlink(name, dir_fd=fd)
            total += m.st_size
    return total


def remove_scratch(path: Path, e: dict) -> int | None:
    """Remove a recorded scratch folder. None when it isn't that folder or something in it had to stay."""
    if not _plain(path):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not _same(os.fstat(fd), e):
            return None
        total = _empty(fd)
        if os.listdir(fd):
            return None
    finally:
        os.close(fd)
    os.rmdir(path)
    return total


def reconcile(cfg: dict, path: Path) -> bool:
    """An interrupted write of this workflow's own, proven by its manifest entry: removed. Anything else is left."""
    e = load(cfg)["files"].get(str(path))
    if not e or e["kind"] not in ("pending", "excerpt") or not os.path.lexists(path) or remove_file(path, e) is None:
        return False
    forget(cfg, path)
    return True


@contextlib.contextmanager
def scratch(cfg: dict, request: str | None):
    """A recorded private folder for one delivery; every temporary file made inside goes there. Removed on the way
    out, success or not; after a crash the next cleanup run removes it."""
    root = cfg["data"] / "dot-scratch"
    root.mkdir(mode=0o700, exist_ok=True)
    m = os.lstat(root)
    if not stat.S_ISDIR(m.st_mode) or m.st_uid != os.getuid() or m.st_mode & 0o077:
        raise dot_requests.Blocked("permission")
    work = Path(tempfile.mkdtemp(prefix="run-", dir=root))
    try:
        record(cfg, work, "scratch", request)
    except BaseException:
        work.rmdir()
        raise
    before, tempfile.tempdir = tempfile.tempdir, str(work)
    try:
        yield work
    finally:
        tempfile.tempdir = before
        with contextlib.suppress(OSError, ValueError):  # left recorded: the next cleanup run takes it
            if remove_scratch(work, load(cfg)["files"][str(work)]) is not None:
                forget(cfg, work)


# ---------- the run ----------

def folders(cfg: dict) -> dict:
    """The only folders files are ever removed from. destination: None unless it passes the delivery checks now."""
    import dot_playback
    out = {"store": cfg["data"] / "dot-playback", "scratch": cfg["data"] / "dot-scratch", "destination": None}
    dest = (dot_requests.settings(cfg).get("playback") or {}).get("destination") or {}
    adapter = dot_playback.ADAPTERS.get(dest.get("adapter"))
    if adapter:
        with contextlib.suppress(dot_requests.Blocked, OSError):
            out["destination"] = adapter(cfg, dest)
    return out


def judge(cfg: dict, path: Path, e: dict, recs: dict, roots: dict, now: float) -> str | None:
    """None when the entry may be removed now; otherwise why it stays ("missing": it is already gone)."""
    if not os.path.lexists(path):
        return "missing" if path.parent in roots.values() else "destination not verified"
    allowed = [roots["scratch"]] if e["kind"] == "scratch" else [roots["store"], roots["destination"]]
    if path.parent not in allowed or not _plain(path):
        return "destination not verified" if roots["destination"] is None else "outside the owned folders"
    m = os.lstat(path)
    if not _same(m, e):
        return "identity changed"
    if e["kind"] == "scratch":
        return None if stat.S_ISDIR(m.st_mode) else "identity changed"
    if not stat.S_ISREG(m.st_mode) or m.st_nlink != 1:
        return "linked or shared"
    if e["kind"] == "pending":
        return None
    if m.st_mode & 0o077:
        return "shared with others"
    refs = e.get("requests") or []
    if not refs or any(r not in recs for r in refs):
        return "unknown request"
    if any(recs[r]["state"] != "done" or not recs[r].get("done_at") for r in refs):
        return "request still open"
    if any(r["state"] != "done" and (r.get("evidence") or {}).get("delivery", {}).get("sha256") == e["sha256"]
           for r in recs.values()):
        return "in use by an open request"
    keep = float(rules(cfg)["retention_days"]) * 86400
    if now - max(dot_requests.seconds(recs[r]["done_at"]) for r in refs) < keep:
        return "inside retention"
    if m.st_size != e["size"] or autoedit.file_sha256(path) != e["sha256"]:
        return "content changed"
    return None


def untracked(doc: dict, roots: dict) -> list[Path]:
    """Files in the owned folders that the manifest doesn't know: never removed."""
    import dot_playback
    return [p for k in ("store", "scratch", "destination") if roots[k] and roots[k].is_dir()
            for p in sorted(roots[k].iterdir()) if str(p) not in doc["files"] and p.name != dot_playback.PIN_FILE]


def inventory(cfg: dict, now: float | None = None) -> list[dict]:
    """Every recorded and unrecorded file with what would happen to it. Reads only."""
    now = dot_requests.now_s() if now is None else now
    doc, roots = load(cfg), folders(cfg)
    recs = {r["id"]: r for r in dot_requests.records(cfg)}
    out = [{"name": Path(p).name, "kind": e["kind"], "bytes": e["size"],
            "status": judge(cfg, Path(p), e, recs, roots, now) or "eligible"} for p, e in doc["files"].items()]
    return out + [{"name": p.name, "kind": "other", "bytes": os.lstat(p).st_size,
                   "status": "not made by this workflow"} for p in untracked(doc, roots)]


@contextlib.contextmanager
def locks(cfg: dict):
    """Cleanup's own lock, then the writer's, the requests' and the render lock. Yields the name of one that is held
    by someone else (nothing is done then; it is never removed), else None."""
    handles, render = [], None
    try:
        busy = None
        for label, name in (("cleanup", ".dot-cleanup.lock"), ("writer", ".production-writer.lock"),
                            ("requests", ".dot-requests.lock")):
            f = open(cfg["data"] / name, "a")
            handles.append(f)
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                busy = label
                break
        if busy is None:
            held = footage.render_lock(footage.ROOT / "workspace")
            try:
                held.__enter__()
                render = held
            except FileExistsError:
                busy = "render"
        yield busy
    finally:
        if render:
            render.__exit__(None, None, None)
        for f in handles:
            f.close()


def run(cfg: dict, now: float | None = None) -> dict | None:
    """Remove what may be removed and record the result. None when off."""
    if not dot_requests.enabled(cfg):
        return None
    now = dot_requests.now_s() if now is None else now
    with locks(cfg) as busy:
        if busy:
            return {"busy": busy}
        r = rules(cfg)
        live, cap = r["enabled"] is True, int(r["max_bytes_per_run"] or 0)
        res = {"at": dot_requests.stamp(now), "mode": "delete" if live else "report", "removed": 0, "bytes": 0,
               "eligible": 0, "eligible_bytes": 0, "skipped": {}, "errors": 0}
        doc, roots, used = load(cfg), folders(cfg), 0
        recs = {x["id"]: x for x in dot_requests.records(cfg)}

        def skip(why):
            res["skipped"][why] = res["skipped"].get(why, 0) + 1

        for name, e in list(doc["files"].items()):
            path = Path(name)
            try:
                why = judge(cfg, path, e, recs, roots, now)
                if why == "missing":  # removed before the manifest could say so
                    del doc["files"][name]
                    continue
                if why:
                    skip(why)
                    continue
                temporary = e["kind"] in TEMPORARY
                if not temporary:
                    res["eligible"] += 1
                    res["eligible_bytes"] += e["size"]
                    if not live:
                        continue
                    if used + e["size"] > cap:
                        skip("over the run cap")
                        continue
                n = (remove_scratch if e["kind"] == "scratch" else remove_file)(path, e)
                if n is None:
                    skip("could not be proven")
                    continue
                used += 0 if temporary else n
                res["removed"] += 1
                res["bytes"] += n
                del doc["files"][name]
            except OSError:
                res["errors"] += 1
        for _ in untracked(doc, roots):
            skip("not made by this workflow")
        doc["last"], doc["runs"] = res, [*(doc.get("runs") or []), res][-50:]
        try:
            save(cfg, doc)
        except OSError:  # a full disk: what was removed is found "missing" next time
            res["errors"] += 1
        return res


def last(cfg: dict) -> dict | None:
    """The last recorded run, for the status page."""
    try:
        return load(cfg).get("last")
    except (OSError, ValueError):
        return {"unavailable": True}


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[2] not in ("inventory", "dry-run", "run"):
        sys.exit(__doc__)
    cfg = common.pipeline(sys.argv[1])
    if not dot_requests.enabled(cfg):
        return
    if sys.argv[2] == "run":
        before = dot_requests.seconds((last(cfg) or {}).get("at"))
        if before is None or dot_requests.now_s() - before >= EVERY_S:
            run(cfg)
        return
    items = inventory(cfg)  # both read only
    if sys.argv[2] == "dry-run":
        items = [x for x in items if x["status"] == "eligible"]
        print(f"would remove {len(items)} file(s), {sum(x['bytes'] for x in items)} bytes (before the run cap)")
    for x in items:
        print(f"{x['status']}: {x['kind']} {x['name']} ({x['bytes']} bytes)")


if __name__ == "__main__":
    main()

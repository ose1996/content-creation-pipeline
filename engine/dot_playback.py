"""One private excerpt for a playback request, delivered to a pinned owner-only destination.

The excerpt is made by the OF-011 helper (source_review_media): exact requested bounds, original audio, length, audio
and sync checked, under the render lock. It goes to "local-test", a folder on this Mac, or to "drive", one approved
owner-only Drive folder for one preauthorized row (dot_drive.py). There is no public link, no sharing change and no
other route. Every local file made here is recorded for dot_cleanup.py; a delivery never removes anything but its own
scratch and proven interrupted writes, and a full cap is a blocker. Copies in Drive are never removed."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path

import autoedit
import common
import dot_cleanup
import dot_drive
import footage
import source_review_media as media
from dot_requests import Blocked, Busy, now_s, seconds

PIN_FILE = ".dot-destination"
VIDEO = (".mp4", ".mov", ".m4v")


class OutOfBounds(ValueError):
    """The requested interval can't be cut from this recording; the message asks for another."""


class Excluded(Exception):
    """The footage is excluded by the creator's locker-room rule."""


def _rules(cfg: dict) -> dict:
    return (cfg.get("dot_requests") or {}).get("playback") or {}


def _owner_only(path: Path) -> bool:
    try:
        m = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(m.st_mode) and m.st_uid == os.getuid() and not m.st_mode & 0o077


def local_test(cfg: dict, dest: dict) -> Path:
    """The pinned folder: absolute, not a link, owner-only, holding its pin, outside every Drive folder."""
    path, pin = Path(str(dest.get("path") or "")), str(dest.get("pin") or "")
    if dest.get("expires"):
        until = seconds(dest["expires"])
        if until is None or until <= now_s():
            raise Blocked("expired")
    if not path.is_absolute() or not pin or os.path.realpath(path) != str(path) or not _owner_only(path):
        raise Blocked("destination")
    drive = (cfg.get("env") or {}).get("DRIVE_ROOT")
    if (drive and path.is_relative_to(os.path.realpath(drive))) or "CloudStorage" in path.parts \
            or "Mobile Documents" in path.parts:
        raise Blocked("destination")
    mark = path / PIN_FILE
    try:
        m = os.lstat(mark)
        if not stat.S_ISREG(m.st_mode) or m.st_uid != os.getuid() or mark.read_text().strip() != pin:
            raise Blocked("destination")
    except OSError:
        raise Blocked("destination") from None
    return path


ADAPTERS = {"local-test": local_test}   # folders on this Mac: the only ones cleanup may ever remove a copy from


def authorized(cfg: dict, delivery: dict, row: str) -> dot_drive.Route | None:
    """No service call. A Drive delivery may still be told to this row: the route is on and unexpired, the recording is
    still approved with that hash, and the grant still names exactly this row, recording, hash and interval."""
    if delivery.get("adapter") != "drive":
        return None
    dest = _rules(cfg).get("destination") or {}
    if _rules(cfg).get("enabled") is not True or dest.get("adapter") != "drive":
        raise Blocked("route")
    route = dot_drive.Route(cfg, dest)
    sid, sha = delivery.get("source"), delivery.get("source_sha256")
    if (((cfg.get("dot_requests") or {}).get("sources") or {}).get(sid) or {}).get("sha256") != sha:
        raise Blocked("source-approval")
    route.authorize(row, sid, sha, *delivery["interval"])
    if delivery.get("folder_id") != route.folder_id:
        raise Blocked("destination")
    return route


def confirm(cfg: dict, delivery: dict, row: str) -> None:
    """Before the row is told about a delivery: still authorized, and still what was verified."""
    route = authorized(cfg, delivery, row)
    if route:
        route.confirm(delivery)


def _used(folder: Path) -> int:
    return sum(os.lstat(p).st_size for p in folder.iterdir())


def _plain_private(path: Path) -> bool:
    try:
        m = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(m.st_mode) and m.st_uid == os.getuid() and m.st_nlink == 1 and not m.st_mode & 0o077


def upload(cfg: dict, excerpt: Path, digest: str, folder: Path, name: str, cap: int, request: str | None) -> None:
    """Copy to a new pending file, then rename; read back. A pending file is only ever created, never opened again:
    one that is there is removed if the manifest proves it is this workflow's interrupted write, else left alone. A
    delivered copy is reused and a different file under its name is left alone."""
    target, pending = folder / name, folder / f".{name}.pending"
    if os.path.lexists(target):
        if _plain_private(target) and autoedit.file_sha256(target) == digest:
            dot_cleanup.refer(cfg, target, request)
            return
        raise Blocked("interrupted")
    if os.path.lexists(pending) and not dot_cleanup.reconcile(cfg, pending):
        raise Blocked("interrupted")
    if _used(folder) + excerpt.stat().st_size > cap:
        raise Blocked("storage")
    try:
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise Blocked("storage" if e.errno == 28 else "destination") from None
    try:
        with os.fdopen(fd, "wb") as out, open(excerpt, "rb") as src:
            dot_cleanup.record(cfg, pending, "pending", request, meta=os.fstat(out.fileno()))
            os.fchmod(out.fileno(), 0o600)
            shutil.copyfileobj(src, out, 1 << 20)
            out.flush()
            os.fsync(out.fileno())
            dot_cleanup.record(cfg, target, "copy", request, meta=os.fstat(out.fileno()), sha256=digest)
        os.replace(pending, target)
    except BaseException:
        dot_cleanup.reconcile(cfg, pending)
        raise
    dot_cleanup.forget(cfg, pending)
    if not _plain_private(target) or autoedit.file_sha256(target) != digest:
        raise Blocked("interrupted")


def recording(cfg: dict, sid: str, entry: dict) -> tuple[Path, dict]:
    """The approved recording and what is known of it."""
    try:
        live = (json.loads((cfg["data"] / "live.json").read_text()).get("lives") or {}).get(sid) or {}
    except (OSError, ValueError):
        live = {}
    try:
        man = json.loads((cfg["data"] / "sources" / sid / "manifest.json").read_text())
    except (OSError, ValueError):
        man = {}
    path = Path(str(entry.get("path") or live.get("local") or ""))
    if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in VIDEO:
        raise Blocked("input-missing")
    if not man.get("duration_s") or "has_audio" not in man:
        from ingest import probe
        man = probe(path)
    return path, man


def make(cfg: dict, store: Path, work: Path, source: Path, start: float, end: float, *, cap: int, has_audio: bool,
         pinned: str, key: str, request: str | None) -> dict:
    """The excerpt in the store: a confirmed one is reused, otherwise it is made in scratch and moved in. Only an
    excerpt that was never committed is redone; a committed file whose partner is missing or wrong stays for a person."""
    stem = f"excerpt-{key}"
    kept = [store / f"{stem}.mp4", store / f"{stem}.json"]
    try:
        if all(os.path.lexists(p) for p in kept):
            made = media.reuse(store, key)
            for p in kept:
                dot_cleanup.refer(cfg, p, request)
            dot_cleanup.commit(cfg, kept)
            return made
        for p in [*kept, store / f"{stem}.pending.mp4", store / f"{stem}.json.pending"]:
            if os.path.lexists(p) and not dot_cleanup.reconcile(cfg, p):
                for k in kept:  # this request waits on them: they are retained while it is open
                    dot_cleanup.refer(cfg, k, request)
                raise Blocked("interrupted")
        made = media.excerpt(work, cap - _used(store), source, start, end, has_audio=has_audio, source_hash=pinned,
                             key=key, created=lambda p, meta: dot_cleanup.record(cfg, p, "temp", request, meta=meta))
        for p in kept:
            new = work / p.name
            dot_cleanup.record(cfg, p, "incomplete", request, meta=os.lstat(new), sha256=autoedit.file_sha256(new))
            os.replace(new, p)
            dot_cleanup.forget(cfg, new)
        dot_cleanup.commit(cfg, kept)
        return made
    except media.LockHeld:
        raise Busy() from None
    except media.Unplayable as e:
        text = str(e)
        if "storage" in text.lower():
            raise Blocked("storage") from None
        if "Reconcile" in text or "Unconfirmed" in text:
            raise Blocked("interrupted") from None
        raise Blocked("media", retry=True) from None
    except OSError as e:
        raise Blocked("storage" if e.errno == 28 else "error", retry=True) from None


def deliver(cfg: dict, sid: str, entry: dict, start: float, end: float, *, request: str | None = None,
            gate=lambda: None, row: str | None = None) -> dict:
    """gate: called right before delivery; it raises when the request may no longer be delivered. row: the log row
    asking, which the Drive route requires to be the preauthorized one."""
    rules = _rules(cfg)
    if rules.get("enabled") is not True:
        raise Blocked("route")
    dest = rules.get("destination") or {}
    adapter, route = ADAPTERS.get(dest.get("adapter")), None
    if dest.get("adapter") == "drive":
        route = dot_drive.Route(cfg, dest)
    elif not adapter:
        raise Blocked("route")
    folder = adapter(cfg, dest) if adapter else None
    pinned = str(entry.get("sha256") or "")
    if len(pinned) != 64:
        raise Blocked("source-approval")
    if route:
        route.authorize(row, sid, pinned, start, end)
    source, man = recording(cfg, sid, entry)
    duration = float(man.get("duration_s") or 0)
    if not 0 <= start < end <= duration + 0.05:
        raise OutOfBounds(f"The interval isn't inside the recording ({duration:.0f} s). Give another interval.")
    if end - start > media.MAX_SECONDS:
        raise OutOfBounds(f"An excerpt is at most {media.MAX_SECONDS} s and is never shortened. Give a shorter one.")
    cap = int(rules.get("max_bytes") or 0)
    floor = float((cfg.get("alerts") or {}).get("min_free_gb", 2)) * 1e9
    if cap <= 0 or shutil.disk_usage(cfg["data"]).free < floor \
            or (folder and shutil.disk_usage(folder).free < floor):
        raise Blocked("storage")
    store = cfg["data"] / "dot-playback"
    store.mkdir(mode=0o700, exist_ok=True)
    if not _owner_only(store):
        raise Blocked("permission")
    if autoedit.file_sha256(source) != pinned:
        raise Blocked("source-changed")
    has_audio = bool(man.get("has_audio", True))
    if route:
        route.preflight()  # fails closed before anything is encoded
    key = footage.key([media.SCHEMA, pinned, start, end, has_audio])
    with dot_cleanup.scratch(cfg, request) as work:
        ok, _ = common.people_clear(cfg, str(source), start, end)
        if ok is False:
            raise Excluded()
        if ok is not True:
            raise Blocked("unverified", retry=True)
        made = make(cfg, store, work, source, start, end, cap=cap, has_audio=has_audio, pinned=pinned, key=key,
                    request=request)
        name = f"dot-{hashlib.sha256(key.encode()).hexdigest()[:16]}.mp4"
        gate()
        if route:
            sent = route.put(store / made["file"], made["sha256"], name, cap, request, gate=gate)
        else:
            upload(cfg, store / made["file"], made["sha256"], folder, name, cap, request)
            sent = {}
    return {"file": name, "sha256": made["sha256"], "seconds": made["checks"]["seconds"], "checks": made["checks"],
            "source": sid, "source_sha256": pinned, "interval": [start, end], "adapter": dest["adapter"], **sent}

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
import locker_room
import source_review_media as media
import dot_requests
from dot_requests import Blocked, Busy, now_s, seconds, stamp

PIN_FILE = ".dot-destination"
VIDEO = (".mp4", ".mov", ".m4v")


class OutOfBounds(ValueError):
    """The request can't be carried out as written (an interval that doesn't fit, a recording that is missing or
    ambiguous); the message is the reviewer-facing question for the same row."""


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


# ---------- standing playback (OF-016) ----------

def standing_config(cfg: dict) -> dict:
    """The standing settings that are in force: the mode is on, and it names the very folder and account the existing
    playback route is pinned to. No second folder exists. The cap in seconds never exceeds the excerpt maximum."""
    import dot_requests
    s = dot_requests.standing(cfg)
    dest = _rules(cfg).get("destination") or {}
    if s is None:
        raise Blocked("route")
    if str(s.get("folder_id") or "") != str(dest.get("folder_id") or "") \
            or str(s.get("folder_name") or "") != str(dest.get("folder_name") or "") \
            or str(s.get("owner") or "").strip().casefold() != str(dest.get("owner") or "").strip().casefold():
        raise Blocked("destination")
    try:
        longest = min(float(s.get("max_seconds") or media.MAX_SECONDS), float(media.MAX_SECONDS))
        cap = int(s.get("max_bytes") or 0)
    except (TypeError, ValueError):
        raise Blocked("route") from None
    return {"max_seconds": longest, "max_bytes": cap, "locker": s.get("require_locker_check") is not False}


MANAGED = ("inbox", "lives", "broll-cache")


def managed(cfg: dict, p: Path) -> Path | None:
    """The file's place inside this pipeline's own original-recording folders, walked one name at a time from the
    pipeline's real folder: a link anywhere on the way (a folder that is a link included), a ".." or a place outside
    inbox, lives and broll-cache (another pipeline, renders) is refused. A file that isn't there yet still has its
    place, so "offline" can be told apart from "unknown"."""
    ws = Path(os.path.realpath(cfg["data"].parent))
    rel = None
    for base in (cfg["data"].parent, ws):
        try:
            rel = p.relative_to(base)
            break
        except ValueError:
            continue
    if rel is None or not rel.parts or rel.parts[0] not in MANAGED or ".." in rel.parts:
        return None
    cur = ws
    for part in rel.parts:
        cur = cur / part
        try:
            if stat.S_ISLNK(os.lstat(cur).st_mode):
                return None
        except OSError:
            break
    return ws.joinpath(*rel.parts)


def _json(p: Path) -> dict:
    try:
        v = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def catalog(cfg: dict) -> list[dict]:
    """Every recording the pipeline's own records name, read on demand, so a new one needs no setup: lives (live.json),
    ingests (data/sources/*/manifest.json) and B-roll (broll-library.json). One entry per file, with the IDs and the
    names it answers to. A record pointing outside the managed folders is not trusted and is left out."""
    data, found = cfg["data"], {}
    extra = {k.lower(): [str(a).lower() for a in (v.get("aliases") or [])] for k, v in
             ((cfg.get("dot_requests") or {}).get("sources") or {}).items() if isinstance(v, dict)}

    def add(sid, path, *names):
        p = Path(str(path or ""))
        place = managed(cfg, p) if p.is_absolute() and p.suffix.lower() in VIDEO else None
        if place is None:
            return
        p, real = place, str(place)
        e = found.setdefault(real, {"ids": [], "names": set(), "path": p, "real": real})
        e["ids"].append(sid) if sid not in e["ids"] else None
        e["names"].update(str(n).lower() for n in (sid, p.name, *names) if n)
        e["names"].update(extra.get(str(sid).lower(), []))

    for sid, lv in (_json(data / "live.json").get("lives") or {}).items():
        if isinstance(lv, dict):
            add(sid, lv.get("local"), lv.get("original"))
    for man in sorted((data / "sources").glob("*/manifest.json")) if (data / "sources").is_dir() else []:
        m = _json(man)
        add(str(m.get("source_id") or man.parent.name), m.get("path"), m.get("filename"))
    for clip in _json(data / "broll-library.json").get("clips") or []:
        name = str((clip or {}).get("file") or "").split("#")[0] if isinstance(clip, dict) else ""
        if name and "/" not in name and "\\" not in name:
            add("broll:" + name, ws_path(cfg, "broll-cache") / name)
    return list(found.values())


def ws_path(cfg: dict, name: str) -> Path:
    return cfg["data"].parent / name


def resolve(cfg: dict, name: str) -> dict:
    """The one recording a stable ID, alias or file name means; otherwise the question to ask. Matching is whole-name
    and case-insensitive. Two different files for one name is never resolved by guessing."""
    want = str(name or "").strip().lower()
    hits = [e for e in catalog(cfg) if want and want in e["names"]]
    if not hits:
        raise OutOfBounds(f"I can't find a recording called \"{name}\". Give its recording ID, or its exact file name.")
    if len(hits) > 1:
        ids = ", ".join(sorted(e["ids"][0] for e in hits)[:6])
        raise OutOfBounds(f"\"{name}\" matches more than one recording ({ids}). Give one recording ID.")
    e = hits[0]
    try:
        m = os.lstat(e["path"])
    except OSError:
        m = None
    if m is None or not stat.S_ISREG(m.st_mode):
        raise OutOfBounds(f"The original of {e['ids'][0]} isn't available on this Mac right now (offline or missing). "
                          "Reply once it is back, or give another recording.")
    return {"id": e["ids"][0], "path": e["path"], "stat": m}


def _identity(m: os.stat_result) -> list[int]:
    return [m.st_size, m.st_mtime_ns, m.st_ino]


def pin_standing(cfg: dict, row: str, revision: int, name: str, start: float, end: float) -> dict:
    """Resolve the source and fix, for this row revision, exactly which file (full SHA-256 and identity) and which
    interval may be rendered. Bounds are checked against the real duration. Nothing is rendered or sent here."""
    conf = standing_config(cfg)
    if end - start > conf["max_seconds"]:
        raise OutOfBounds(f"An excerpt is at most {conf['max_seconds']:g} s and is never shortened. Give a shorter one.")
    found = resolve(cfg, name)
    _, man = recording(cfg, found["id"], {"path": str(found["path"])})
    if not man.get("has_audio", True):
        raise OutOfBounds(f"{found['id']} has no audio track, so playback with its original synced audio isn't "
                          "possible. Give another recording.")
    duration = float(man.get("duration_s") or 0)
    if not 0 <= start < end <= duration + 0.05:
        raise OutOfBounds(f"The interval isn't inside the recording ({duration:.0f} s). Give another interval.")
    return {"row": row, "revision": revision, "source": found["id"], "name": str(name), "path": str(found["path"]),
            "policy": dot_requests.policy(cfg), "max_seconds": conf["max_seconds"], "max_bytes": conf["max_bytes"],
            "sha256": autoedit.file_sha256(found["path"]), "identity": _identity(found["stat"]),
            "interval": [start, end], "at": stamp()}


def check_pin(cfg: dict, pin: dict, row: str, revision: int, params: dict) -> None:
    """The pin still describes this row revision and this very file. A changed recording, a re-pointed name or a
    revoked standing mode stops the work; nothing is re-pinned silently."""
    standing_config(cfg)
    if pin.get("policy") != dot_requests.policy(cfg):
        raise Blocked("destination")
    if pin.get("row") != row or pin.get("revision") != revision or pin.get("interval") != params.get("interval"):
        raise Blocked("grant")
    try:  # both the stable ID and the name that was asked for must still mean this very file
        found = [resolve(cfg, n) for n in dict.fromkeys([pin["source"], pin.get("name") or pin["source"]])]
    except OutOfBounds:
        raise Blocked("source-changed") from None
    if any(str(f["path"]) != pin["path"] or f["id"] != pin["source"] or _identity(f["stat"]) != pin["identity"]
           for f in found):
        raise Blocked("source-changed")


def enforce(now: dict, pin: dict, start: float, end: float, cap: int, where: tuple, size: int = 0) -> None:
    """The profile as it is now (a fresh read) still allows exactly this delivery. Used right before bytes move and
    again before a queued link is written, so a lowered or withdrawn setting stops both. The cap accepted when the
    request was pinned is the floor: lowering it afterwards stops the work."""
    conf = standing_config(now)
    rules, dest = _rules(now), _rules(now).get("destination") or {}
    if rules.get("enabled") is not True or dest.get("adapter") != "drive" or dot_requests.fixed_row(now, pin["row"]) \
            or "playback" not in (dot_requests.settings(now).get("operations") or []):
        raise Blocked("route")
    if (dest.get("folder_id"), dest.get("folder_name"), str(dest.get("owner") or "").strip().casefold()) != where \
            or pin.get("policy") != dot_requests.policy(now):
        raise Blocked("destination")
    accepted = int(pin.get("max_bytes") or cap)
    if end - start > conf["max_seconds"] or conf["max_bytes"] < max(cap, accepted) or size > conf["max_bytes"]:
        raise Blocked("storage")
    if conf["locker"] and not locker_room.enabled(now):
        raise Blocked("unverified")


def hold(cfg: dict, route: dot_drive.Route, pin: dict, start: float, end: float, cap: int) -> None:
    """Right before bytes move."""
    enforce(dot_requests.live(cfg), pin, start, end, cap, (route.folder_id, route.folder_name, route.owner))


def authorized(cfg: dict, delivery: dict, row: str) -> dot_drive.Route | None:
    """No service call. A Drive delivery may still be told to this row: the route is on and unexpired, the recording is
    still approved with that hash, and the grant still names exactly this row, recording, hash and interval. A
    standing delivery instead needs the mode still on, its pin to name this row and the file as it was pinned."""
    if delivery.get("adapter") != "drive":
        return None
    dest = _rules(cfg).get("destination") or {}
    if _rules(cfg).get("enabled") is not True or dest.get("adapter") != "drive":
        raise Blocked("route")
    if delivery.get("standing"):
        pin = delivery["standing"]
        standing_config(cfg)
        route = dot_drive.Route(cfg, dest, standing=True)
        route.authorize(row, delivery.get("source"), delivery.get("source_sha256"), *delivery["interval"], pinned=pin)
        check_pin(cfg, pin, row, pin.get("revision"), {"interval": delivery["interval"]})
        if delivery.get("folder_id") != route.folder_id:
            raise Blocked("destination")
        enforce(cfg, pin, *delivery["interval"], 0, (route.folder_id, route.folder_name, route.owner),
                int(delivery.get("bytes") or 0))
        return route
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
    safe = "/" not in sid and "\\" not in sid and sid not in ("", ".", "..")
    try:
        live = (json.loads((cfg["data"] / "live.json").read_text()).get("lives") or {}).get(sid) or {}
    except (OSError, ValueError):
        live = {}
    try:
        man = json.loads((cfg["data"] / "sources" / sid / "manifest.json").read_text()) if safe else {}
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
            gate=lambda: None, row: str | None = None, standing: dict | None = None) -> dict:
    """gate: called right before delivery; it raises when the request may no longer be delivered. row: the log row
    asking, which the Drive route requires to be the preauthorized one. standing: the pin of a standing request; only
    the Drive route takes it, and then the pinned file and interval are all that may be made."""
    rules = _rules(cfg)
    if rules.get("enabled") is not True:
        raise Blocked("route")
    dest = rules.get("destination") or {}
    adapter, route = ADAPTERS.get(dest.get("adapter")), None
    longest, cap = float(media.MAX_SECONDS), int(rules.get("max_bytes") or 0)
    if standing is not None:
        conf = standing_config(cfg)
        longest, cap = conf["max_seconds"], conf["max_bytes"]
        if conf["locker"] and not locker_room.enabled(cfg):
            raise Blocked("unverified")  # standing playback never goes out without the locker-room check
    if dest.get("adapter") == "drive":
        route = dot_drive.Route(cfg, dest, standing=standing is not None)
    elif not adapter:
        raise Blocked("route")
    folder = adapter(cfg, dest) if adapter else None
    pinned = str(entry.get("sha256") or "")
    if len(pinned) != 64:
        raise Blocked("source-approval")
    if route:
        route.authorize(row, sid, pinned, start, end, pinned=standing)
    source, man = recording(cfg, sid, entry)
    duration = float(man.get("duration_s") or 0)
    if not 0 <= start < end <= duration + 0.05:
        raise OutOfBounds(f"The interval isn't inside the recording ({duration:.0f} s). Give another interval.")
    if end - start > longest:
        raise OutOfBounds(f"An excerpt is at most {longest:g} s and is never shortened. Give a shorter one.")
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
    if standing is not None and not has_audio:
        raise OutOfBounds(f"{sid} has no audio track, so playback with its original synced audio isn't possible. "
                          "Give another recording.")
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
        def guarded():  # the caller's gate, then the profile as it is on disk at this very point
            gate()
            if standing is not None:
                hold(cfg, route, standing, start, end, cap)

        guarded()
        if route:
            sent = route.put(store / made["file"], made["sha256"], name, cap, request, gate=guarded)
        else:
            upload(cfg, store / made["file"], made["sha256"], folder, name, cap, request)
            sent = {}
    return {"file": name, "sha256": made["sha256"], "seconds": made["checks"]["seconds"], "checks": made["checks"],
            "source": sid, "source_sha256": pinned, "interval": [start, end], "adapter": dest["adapter"],
            **({"standing": standing} if standing is not None else {}), **sent}

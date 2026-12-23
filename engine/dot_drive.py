"""Restricted Google Drive delivery for one preauthorized playback request (docs/dot-pilot.md). Off unless a profile's
playback destination says "adapter": "drive".

One folder, pinned by ID and name, owned by and shared with exactly one approved account, until a set date. The folder
is listed through rclone (RCLONE_REMOTE), pinned by ID; permissions are checked and the file is created through the
Drive API with the remote's own sign-in. The token is held in memory only and never printed, logged or stored here.
A new file gets an ID that is saved before the upload, so a repeated or interrupted run finds it instead of making a
second one. Nothing here changes sharing, moves, overwrites or deletes anything in Drive. Anything that can't be
confirmed stops the delivery."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import autoedit
import broll
import dot_requests
from dot_requests import Blocked, now_s, page_id, seconds, stamp

API = "https://www.googleapis.com/drive/v3/"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
FILE_FIELDS = ("id,name,mimeType,size,md5Checksum,sha256Checksum,trashed,ownedByMe,owners(emailAddress),parents,"
               "driveId,shortcutDetails")
PERMISSION_FIELDS = ("nextPageToken,permissions(id,type,role,emailAddress,domain,allowFileDiscovery,expirationTime,"
                     "deleted,pendingOwner,view,permissionDetails)")
_ID = re.compile(r"[A-Za-z0-9_-]{10,128}")
_REMOTE = re.compile(r"[A-Za-z0-9_+@.-][A-Za-z0-9_+@. -]*")


def link(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the sign-in is never forwarded anywhere else
        return None


def _unavailable(detail: str) -> Blocked:
    """drive-unavailable with a safe technical detail: an HTTP status and Drive's reason code, or an error's kind.
    Never a response body, a URL, rclone's output or anything from the sign-in."""
    e = Blocked("drive-unavailable", retry=True)
    e.detail = detail
    return e


def _reason(status: int, body: bytes) -> str:
    try:
        reason = json.loads(body)["error"]["errors"][0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError):
        reason = ""
    return f"HTTP {status}" + (f" {reason}" if re.fullmatch(r"[A-Za-z]{1,60}", str(reason)) else "")


def http(method: str, url: str, headers: dict, data=None, timeout: int = 600):
    """(status, headers, body). Only the Drive API, and writes only to its upload endpoint."""
    if not (url.startswith(API) and method == "GET") and \
            not (url.startswith(UPLOAD + "?") and method in ("POST", "PUT")):
        raise Blocked("route")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read(4000)  # only its reason code is ever kept (_reason)
        except (OSError, AttributeError):
            body = b""
        return e.code, {}, body
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise _unavailable(type(getattr(e, "reason", e)).__name__) from None


def rclone(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([broll.rclone(), *args, "--ask-password=false"], capture_output=True, text=True, timeout=300)


def _run(*args: str) -> str:
    """rclone's output. Its errors are never shown: they can quote the configuration."""
    try:
        r = rclone(*args)
    except (OSError, subprocess.SubprocessError) as e:
        raise _unavailable(f"rclone {type(e).__name__}") from None
    if r.returncode:
        raise _unavailable(f"rclone exit {r.returncode}")
    return r.stdout or ""


# ---------- the durable record of what was sent ----------

def _records(cfg: dict) -> dict:
    """A damaged record stops delivery: without it a second copy could be made."""
    try:
        doc = json.loads((cfg["data"] / "dot-drive.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Blocked("interrupted") from None
    if not isinstance(doc, dict):
        raise Blocked("interrupted")
    return doc


def _save(cfg: dict, doc: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=cfg["data"], prefix=".dot-drive.", suffix=".tmp")  # 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cfg["data"] / "dot-drive.json")
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextlib.contextmanager
def _lock(cfg: dict):
    with open(cfg["data"] / ".dot-drive.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise dot_requests.Busy() from None
        yield


def inventory(cfg: dict) -> list[dict]:
    """The copies this Mac recorded sending. Local records only; cleanup never touches any of them."""
    try:
        doc = _records(cfg)
    except Blocked:
        return [{"name": "(record unreadable)", "bytes": 0, "state": "unavailable", "verified_at": None}]
    return [{"name": r.get("name"), "bytes": r.get("size") or 0, "state": r.get("state"),
             "verified_at": r.get("verified_at")} for r in doc.values()]


def _digests(path: Path) -> tuple[int, str]:
    h = hashlib.md5(usedforsecurity=False)
    size = 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


class Route:
    """The one approved folder and account. Every check fails closed."""

    def __init__(self, cfg: dict, dest: dict, standing: bool = False):
        """standing: the OF-016 standing mode. Same folder and account, no expiry date and no per-clip grant: what may be
        sent is decided by the pin the request's handler saved for that row revision (see authorize)."""
        self.standing = standing
        self.cfg, self.grant = cfg, dest.get("grant") if isinstance(dest.get("grant"), dict) else {}
        self.remote = str((cfg.get("env") or {}).get("RCLONE_REMOTE") or "").rstrip(":")
        self.folder_id, self.folder_name = str(dest.get("folder_id") or ""), str(dest.get("folder_name") or "")
        self.owner = str(dest.get("owner") or "").strip().casefold()
        self.until = seconds(dest.get("expires"))
        self.current()
        if not _REMOTE.fullmatch(self.remote) or not _ID.fullmatch(self.folder_id) or not self.folder_name \
                or "@" not in self.owner:
            raise Blocked("route")
        self._token = None

    def current(self) -> None:
        """The access hasn't run out. Asked again wherever time has passed since the last answer."""
        if self.standing:
            return
        if self.until is None or self.until <= now_s():
            raise Blocked("expired")

    def authorize(self, row: str | None, sid: str, sha: str, start: float, end: float, pinned: dict | None = None) -> None:
        """Exactly the preauthorized log row, recording, hash and interval. A standing route takes no grant: it requires
        the pin saved for this row revision to name exactly this row, recording, hash and interval, and a fixed route
        never accepts a pin."""
        if self.standing or pinned is not None:
            if not self.standing or not row or not isinstance(pinned, dict) or pinned.get("row") != row \
                    or pinned.get("source") != sid or pinned.get("sha256") != sha or len(sha) != 64 \
                    or pinned.get("interval") != [start, end]:
                raise Blocked("grant")
            return
        g = self.grant
        span = dot_requests.interval(str(g.get("interval") or ""))
        if not row or page_id(str(g.get("row") or "")) != row or g.get("source") != sid or g.get("sha256") != sha \
                or span != [start, end]:
            raise Blocked("grant")

    # ---------- the sign-in ----------

    def _access(self) -> str:
        if self._token:
            return self._token
        _run("about", f"{self.remote}:", "--json")  # rclone renews an expired token and stores it itself
        opts = dict((k.strip(), v.strip()) for k, v in
                    (x.split("=", 1) for x in _run("config", "show", self.remote).splitlines() if "=" in x))
        if opts.get("type") != "drive" or opts.get("team_drive"):
            raise Blocked("route")
        try:
            tok = json.loads(opts["token"])
            access = str(tok["access_token"])
            expiry = datetime.fromisoformat(re.sub(r"\.\d+", "", str(tok["expiry"])).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            raise Blocked("permission") from None
        if expiry.timestamp() <= now_s() + 30:
            raise Blocked("drive-unavailable", retry=True)
        self._token = access
        return access

    def _call(self, method: str, url: str, data=None, headers: dict | None = None, before=None):
        sent = {"Authorization": f"Bearer {self._access()}", **(headers or {})}
        if before:
            before()  # after the sign-in, which can be slow: nothing but the request follows
        status, got, body = http(method, url, sent, data)
        if status == 401:
            raise Blocked("permission")
        if status == 403 or status == 429 or status >= 500:
            raise _unavailable(_reason(status, body))
        return status, got, body

    def _get(self, path: str) -> dict | None:
        status, _, body = self._call("GET", API + path)
        if status == 404:
            return None
        try:
            doc = json.loads(body) if status == 200 else None
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            raise _unavailable(_reason(status, body))
        return doc

    # ---------- checks ----------

    def account(self) -> None:
        user = (self._get("about?fields=user(emailAddress)") or {}).get("user") or {}
        if str(user.get("emailAddress") or "").casefold() != self.owner:
            raise Blocked("sharing")

    def meta(self, file_id: str) -> dict | None:
        return self._get(f"files/{file_id}?supportsAllDrives=true&fields={FILE_FIELDS}")

    def _private(self, file_id: str, meta: dict) -> None:
        """Owned by the approved account and shared with nobody else: not by link, domain, group or inheritance."""
        owners = [str(o.get("emailAddress") or "").casefold() for o in meta.get("owners") or []]
        if meta.get("trashed") is not False or meta.get("driveId") or meta.get("shortcutDetails") \
                or meta.get("ownedByMe") is not True or owners != [self.owner]:
            raise Blocked("sharing")
        found, page = [], ""
        for _ in range(20):
            doc = self._get(f"files/{file_id}/permissions?supportsAllDrives=true&pageSize=100"
                            f"&fields={PERMISSION_FIELDS}{page}")
            if doc is None or not isinstance(doc.get("permissions"), list):
                raise Blocked("sharing")
            found += doc["permissions"]
            if not doc.get("nextPageToken"):
                break
            page = "&pageToken=" + urllib.parse.quote(doc["nextPageToken"], safe="")
        else:
            raise Blocked("sharing")
        p = found[0] if len(found) == 1 and isinstance(found[0], dict) else {}
        if p.get("type") != "user" or p.get("role") != "owner" \
                or str(p.get("emailAddress") or "").casefold() != self.owner \
                or any(p.get(k) for k in ("domain", "allowFileDiscovery", "expirationTime", "deleted", "pendingOwner",
                                          "view")) \
                or not self._details(p.get("permissionDetails")):
            raise Blocked("sharing")

    @staticmethod
    def _details(details) -> bool:
        """How the one owner's access arises. My Drive shows this same person's inherited writer access next to the
        direct ownership; that is accepted, nothing else is: no other kind, role or field, and the ownership must be
        direct and single. The permission is the approved account's own, so inherited access is never anyone else's."""
        if details is None:
            return True
        if not isinstance(details, list) or not all(isinstance(d, dict) for d in details):
            return False
        direct = [d for d in details if d.get("inherited") is False]
        return (len(direct) == 1 and direct[0].get("role") == "owner"
                and all(set(d) <= {"permissionType", "role", "inherited", "inheritedFrom"}
                        and d.get("permissionType") == "file"
                        and (d.get("role") == "owner" if d.get("inherited") is False
                             else d.get("inherited") is True and d.get("role") == "writer")
                        for d in details)) or not details

    def folder(self) -> None:
        meta = self.meta(self.folder_id)
        if meta is None or meta.get("id") != self.folder_id or meta.get("mimeType") != FOLDER \
                or meta.get("name") != self.folder_name:
            raise Blocked("destination")
        self._private(self.folder_id, meta)

    def listing(self) -> list[dict]:
        """The folder through rclone, by ID."""
        out = _run("lsjson", f"{self.remote}:", "--drive-root-folder-id", self.folder_id, "--files-only", "--hash",
                   "--no-mimetype", "--no-modtime")
        try:
            return [{"id": x["ID"], "name": x["Name"], "size": int(x["Size"])} for x in json.loads(out or "[]")]
        except (KeyError, TypeError, ValueError):
            raise Blocked("drive-unavailable", retry=True) from None

    def preflight(self) -> list[dict]:
        """Read-only: the account, the folder, and its contents as rclone sees them."""
        self.account()
        self.folder()
        return self.listing()

    def _file(self, rec: dict) -> None:
        meta = self.meta(rec["file_id"])
        if meta is None or meta.get("id") != rec["file_id"] or meta.get("name") != rec["name"] \
                or meta.get("parents") != [self.folder_id] or str(meta.get("size")) != str(rec["size"]) \
                or meta.get("md5Checksum") != rec["md5"] \
                or meta.get("sha256Checksum", rec["sha256"]) != rec["sha256"]:
            raise Blocked("remote-changed")
        self._private(rec["file_id"], meta)

    def _verify(self, rec: dict) -> None:
        self.account()
        self.folder()
        self._file(rec)
        same = [x for x in self.listing() if x["name"] == rec["name"]]
        if [(x["id"], x["size"]) for x in same] != [(rec["file_id"], rec["size"])]:
            if any(x["id"] != rec["file_id"] for x in same):
                raise Blocked("collision")
            raise Blocked("drive-unavailable", retry=True)

    def confirm(self, delivery: dict) -> None:
        """Right before anyone is told about the file: it and the folder are still as verified."""
        if delivery.get("folder_id") != self.folder_id:
            raise Blocked("destination")
        self._verify({"file_id": delivery["file_id"], "name": delivery["file"], "size": delivery["bytes"],
                      "md5": delivery["md5"], "sha256": delivery["sha256"]})
        self.current()

    # ---------- the transfer ----------

    def _new_id(self) -> str:
        ids = (self._get("files/generateIds?count=1&space=drive") or {}).get("ids") or []
        if len(ids) != 1 or not _ID.fullmatch(str(ids[0])):
            raise Blocked("drive-unavailable", retry=True)
        return ids[0]

    def _create(self, path: Path, rec: dict, gate) -> None:
        """A resumable upload under the saved ID: Drive refuses a second file with an ID that exists. Before each of
        its two requests the row is asked about again (gate) and then the expiry."""
        def boundary():
            gate()
            self.current()

        body = json.dumps({"id": rec["file_id"], "name": rec["name"], "parents": [self.folder_id],
                           "mimeType": "video/mp4"}).encode()
        status, got, reply = self._call("POST", UPLOAD + "?uploadType=resumable&supportsAllDrives=true", body,
                                    {"Content-Type": "application/json; charset=UTF-8",
                                     "X-Upload-Content-Type": "video/mp4",
                                     "X-Upload-Content-Length": str(rec["size"])}, before=boundary)
        session = got.get("Location") if status == 200 else None
        if not session or not session.startswith(UPLOAD + "?"):
            raise _unavailable(_reason(status, reply))
        with open(path, "rb") as f:
            status, _, reply = self._call("PUT", session, f, {"Content-Type": "video/mp4",
                                                          "Content-Length": str(rec["size"])}, before=boundary)
        if status not in (200, 201):
            raise _unavailable(_reason(status, reply))

    def put(self, path: Path, digest: str, name: str, cap: int, request: str | None, gate=lambda: None) -> dict:
        with _lock(self.cfg):
            listed = self.preflight()
            size, md5 = _digests(path)
            if autoedit.file_sha256(path) != digest:
                raise Blocked("interrupted")
            doc = _records(self.cfg)
            key = hashlib.sha256(f"{self.folder_id}:{digest}".encode()).hexdigest()
            rec = doc.get(key)
            same = [x for x in listed if x["name"] == name]
            if any(not rec or x["id"] != rec["file_id"] for x in same):
                raise Blocked("collision")
            there = self.meta(rec["file_id"]) if rec else None
            if there is None:
                if rec and rec.get("state") == "verified":  # it was delivered and is gone: a person decides
                    raise Blocked("remote-changed")
                if sum(max(0, x["size"]) for x in listed) + size > cap:
                    raise Blocked("storage")
                if not rec:
                    rec = doc[key] = {"file_id": self._new_id(), "name": name, "sha256": digest, "md5": md5,
                                      "size": size, "state": "reserved", "at": stamp(), "requests": []}
                    _save(self.cfg, doc)
                try:
                    self._create(path, rec, gate)
                except Blocked:
                    if self.meta(rec["file_id"]) is None:  # it didn't arrive; the same ID is used next time
                        raise
            self._verify(rec)
            rec.update(state="verified", verified_at=stamp(),
                       requests=list(dict.fromkeys([*rec["requests"], *([request] if request else [])])))
            _save(self.cfg, doc)
        return {"file": name, "file_id": rec["file_id"], "folder_id": self.folder_id, "bytes": size, "md5": md5,
                "link": link(rec["file_id"]), "verified_at": rec["verified_at"]}

"""Reading videos from the creator's Drive folders through rclone. It never changes, moves or deletes anything there."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from cards.creator import profile
from cards.db import server

KEEP_FREE = 16e9                                                 # bytes that stay free after a download


def _rclone(*args, timeout=600) -> str:
    program = os.environ.get("CARDS_RCLONE") or shutil.which("rclone", path="/usr/local/bin:/opt/homebrew/bin:/usr/bin")
    if not program:
        raise ValueError("rclone is not installed")
    try:
        p = subprocess.run([program, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:                             # counted as a failed try, like any other
        raise ValueError(f"Drive took longer than {timeout / 60:.0f} minutes") from None
    if p.returncode:
        raise ValueError(f"Drive could not be read: {(p.stderr.strip().splitlines() or ['no reason given'])[-1][:200]}")
    return p.stdout


def _at(path: str) -> str:
    return f"{profile.load()['drive']['remote']}:{path}"


def files(folder: str) -> list[dict]:
    """The files directly in one folder: [{ID, Name, Size, ModTime, Hashes, Path}]. Subfolders such as Processed are left alone."""
    return json.loads(_rclone("lsjson", "--files-only", "--hash", _at(folder)))


def fetch(path: str, size: int, sha256: str | None, to: Path, md5: str | None = None) -> str:
    """Copy one file here, complete and unchanged or not at all. Returns its SHA-256."""
    to.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if shutil.disk_usage(to.parent).free - size < KEEP_FREE:
        raise ValueError(f"The disk is too full to fetch {to.name}")
    part = to.with_name(f".{to.name}.{os.getpid()}.part")
    try:
        _rclone("copyto", _at(path), str(part), timeout=3 * 3600)
        with open(part, "rb") as f:
            got = hashlib.file_digest(f, "sha256").hexdigest()
            f.seek(0)
            same = f.seek(0, 2) == size and (not sha256 or got == sha256)
            if same and md5 and not sha256:
                f.seek(0)
                same = hashlib.file_digest(f, "md5").hexdigest() == md5
        if not same:
            raise ValueError(f"{to.name} did not arrive complete")
        part.chmod(0o400)                                        # an original: nothing here may write to it
        part.replace(to)
        return got
    finally:
        part.unlink(missing_ok=True)


def bring_back(video: dict) -> None:
    """Fetch an original whose Mac copy is gone, to the place where it was."""
    path, origin = Path(video["path"]), video.get("origin") or {}
    if path.exists():
        return
    if not origin.get("path"):
        raise ValueError(f"{path.name} is not on this Mac, and it is not known where it is in Drive")
    if not path.is_relative_to(server.home()):
        raise ValueError(f"{path} is gone. It is outside this system's folder, so it is not put back")
    fetch(origin["path"], origin["size"], video["sha256"], path)


def still_there(origin: dict, sha256: str) -> bool:
    """Does Drive have the identical file right now?"""
    if not origin.get("path"):
        return False
    folder, _, name = origin["path"].rpartition("/")
    return any(f["Name"] == name and f.get("Hashes", {}).get("sha256") == sha256 and f["Size"] == origin["size"] for f in files(folder))

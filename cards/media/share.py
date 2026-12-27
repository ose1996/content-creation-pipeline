"""A finished clip on Drive, to be watched from a link: uploaded through rclone to one folder, checked, then linked.

Only finished clips go there, never originals. Each version is its own file, and nothing there is changed or deleted.
The link is open to anyone who has it, so it can be watched on a phone and used by a scheduler later.
"""
import hashlib
import json
from pathlib import Path
import urllib.request
from urllib.parse import urlsplit

from cards.creator import profile
from cards.media import drive, media


def folder() -> str:
    cfg = profile.load()
    name = (cfg.get("telegram") or {}).get("clips_folder")
    if not name:
        raise ValueError('profile.json has no "telegram": {"clips_folder": ...}')
    return f"{cfg['drive']['remote']}:{name}"


def upload(card: int, version: int, path: Path, sha256: str, name: str = "") -> str:
    """The link to this exact clip on Drive, uploading it first unless an identical copy is there. name: put before the card, as for a trial."""
    target = f"{folder()}/{name}card{card}-v{version}-{sha256[:12]}.mp4"
    with open(path, "rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != sha256:
            raise ValueError(f"{path.name} is not the clip that was checked")
        f.seek(0)
        md5 = hashlib.file_digest(f, "md5").hexdigest()
    if not same(target, path.stat().st_size, sha256, md5):
        try:
            drive._rclone("copyto", str(path), target, timeout=1800)
        except ValueError as e:
            raise ValueError(str(e).replace("Drive could not be read", "The upload failed")) from None
        if not same(target, path.stat().st_size, sha256, md5):
            raise ValueError("The copy on Drive is not complete")
    return drive._rclone("link", target).strip()


def listed() -> list[dict]:
    """Every clip in the folder. None yet when nothing was ever uploaded."""
    try:
        return json.loads(drive._rclone("lsjson", "--files-only", "--hash", folder()))
    except ValueError as e:
        if "directory not found" in str(e):
            return []
        raise


def _find(card: int, sha256: str, files: list[dict]) -> dict | None:
    """The finished clip among them, whichever version it was uploaded for."""
    for f in files:
        hashes = {k.lower(): v for k, v in (f.get("Hashes") or {}).items()}
        if f["Name"].startswith(f"card{card}-v") and f["Name"].endswith(f"-{sha256[:12]}.mp4") and hashes.get("sha256", sha256) == sha256:
            return {"target": f"{folder()}/{f['Name']}", "size": f["Size"], "md5": hashes.get("md5"), "sure": "sha256" in hashes}
    return None


def has(card: int, path: Path, sha256: str, files: list[dict]) -> bool:
    """Does Drive have exactly this file? The file itself is read, not only what was written down about it."""
    f = _find(card, sha256, files)
    if not f or path.stat().st_size != f["size"] or media.sha256(path) != sha256:
        return False
    if f["sure"]:
        return True
    with open(path, "rb") as g:
        return hashlib.file_digest(g, "md5").hexdigest() == f["md5"]


def there(card: int, sha256: str) -> tuple[str, int]:
    """(link, size) of a clip that is only in Drive now."""
    f = _find(card, sha256, listed())
    if not f:
        raise ValueError("the clip is neither on this Mac nor in Drive")
    return drive._rclone("link", f["target"]).strip(), f["size"]


def bring_back(card: int, path: Path) -> None:
    """Fetch a finished clip whose Mac copy is gone, to the place where it was."""
    if path.exists():
        return
    sha256 = json.loads((path.parent / "edit.json").read_text())["sha256"]
    f = _find(card, sha256, listed())
    if not f:
        raise ValueError(f"{path.name} of card {card} is neither on this Mac nor in Drive")
    part = path.with_name(f".{path.name}.part")
    try:
        drive._rclone("copyto", f["target"], str(part), timeout=1800)
        if media.sha256(part) != sha256:
            raise ValueError(f"{path.name} did not arrive complete")
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def opens(link: str) -> bool:
    """Can anyone with the link open it, without signing in?"""
    try:
        with urllib.request.urlopen(urllib.request.Request(link, method="GET"), timeout=20) as r:
            return r.status == 200 and "accounts." not in urlsplit(r.url).netloc
    except (OSError, ValueError):
        return False


def same(target: str, size: int, sha256: str, md5: str) -> bool:
    try:
        listed = json.loads(drive._rclone("lsjson", "--hash", target))
    except ValueError:
        return False
    if len(listed) != 1 or listed[0].get("Size") != size:
        return False
    hashes = {k.lower(): v for k, v in (listed[0].get("Hashes") or {}).items()}
    return hashes.get("sha256", sha256) == sha256 and hashes.get("md5", md5) == md5 and bool({"sha256", "md5"} & set(hashes))

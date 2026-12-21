"""One bounded, verified excerpt per reviewed moment. No services, queues or public links.

The excerpt is a single continuous source interval at full frame and normal speed, encoded by the
OF-008 preview encoder. Before a receipt is written the output is checked against the source:
picture length (seek), an audio track of the same length, and the OF-010 audio activity windows
shifted by the excerpt start (sync). Anything that cannot be confirmed is removed and reported.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

import autoedit
import footage
import frame_probe

SCHEMA = 1
LENGTH_TOLERANCE = 0.1   # seconds between the expected and decoded picture length
SYNC_TOLERANCE = 0.15    # seconds; OF-010 audio activity is measured in 0.1 s blocks
MAX_SECONDS = frame_probe.MAX_SECONDS


class Unplayable(ValueError):
    """The excerpt cannot be shown. The message is a reviewer-facing reason without media content."""


class LockHeld(Unplayable):
    """Another owner holds the render lock; nothing was made and their lock is left alone."""


def tool_files():
    return [Path(__file__), Path(footage.__file__), Path(frame_probe.__file__), Path(autoedit.FFMPEG)]


def _receipt(key, digest, checks):
    body = dict(schema=SCHEMA, key=key, sha256=digest, checks=checks)
    return footage.encode(dict(body, checksum=footage.key(body)))


def _aligned(source, excerpt, start):
    """Same number of activity windows, each boundary within tolerance after shifting by start."""
    shifted = [[a - start, b - start] for a, b in source]
    return len(shifted) == len(excerpt) and all(
        abs(a - c) <= SYNC_TOLERANCE and abs(b - d) <= SYNC_TOLERANCE
        for (a, b), (c, d) in zip(shifted, excerpt))


def verify(source, path, start, end, has_audio):
    length = end - start
    picture, sound = autoedit.stream_seconds(path, "v"), autoedit.stream_seconds(path, "a")
    if picture is None or abs(picture - length) > LENGTH_TOLERANCE:
        raise Unplayable("Excerpt length does not match the requested source interval")
    if sound is None or abs(sound - picture) > LENGTH_TOLERANCE:
        raise Unplayable("Excerpt audio track is missing or a different length from the picture")
    checks = dict(seconds=round(picture, 3), audio="source" if has_audio else "silent placeholder (source has no audio)")
    if not has_audio:
        checks["sync"] = "not applicable: no source audio"
        return checks
    ffmpeg = Path(autoedit.FFMPEG)
    try:
        before = frame_probe.probe(source, start, end, ffmpeg)["audio"]
        after = frame_probe.probe(path, 0, length, ffmpeg)["audio"]
    except ValueError as exc:
        raise Unplayable(f"Excerpt check unavailable ({exc})") from None
    if not before:
        checks["sync"] = "not measurable: no audible activity in the source interval"
    elif not _aligned(before, after, start):
        raise Unplayable("Excerpt audio does not line up with the source")
    else:
        checks["sync"] = "verified"
        checks["activity"] = [[round(a - start, 2), round(b - start, 2)] for a, b in before]
    return checks


def reuse(folder, key):
    """Return a confirmed excerpt, or raise if its bytes or receipt are missing, unreadable or changed."""
    stem = f"excerpt-{key}"
    media, receipt = folder / f"{stem}.mp4", folder / f"{stem}.json"
    for path in (receipt, media):
        try:
            meta = os.lstat(path)
        except OSError:
            raise Unplayable("Excerpt is inaccessible. Reconcile " + stem) from None
        # A symbolic or hard link could point the page at bytes this tool never checked.
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid():
            raise Unplayable("Excerpt is linked or not a plain private file. Reconcile " + stem)
    try:
        doc = json.loads(receipt.read_bytes())
        if _receipt(key, doc["sha256"], doc["checks"]) != receipt.read_bytes():
            raise Unplayable("Excerpt receipt is damaged. Reconcile " + stem)
        if not media.is_file() or not os.access(media, os.R_OK):
            raise Unplayable("Excerpt is inaccessible. Reconcile " + stem)
        if autoedit.file_sha256(media) != doc["sha256"]:
            raise Unplayable("Excerpt changed after it was checked. Reconcile " + stem)
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        raise Unplayable("Excerpt is inaccessible. Reconcile " + stem) from None
    return dict(file=media.name, sha256=doc["sha256"], checks=doc["checks"])


class _Created:
    """The encoder's output path: reports the new file's identity as soon as it exists."""

    def __init__(self, path, created):
        self.path, self.name, self.created = path, path.name, created

    def open(self, mode):
        f = self.path.open(mode)
        try:
            self.created(self.path, os.fstat(f.fileno()))
        except BaseException:
            f.close()
            raise
        return f


def excerpt(folder, budget, source, start, end, *, has_audio, source_hash, key, created=None):
    """Make or reuse one excerpt inside the caller's locked owner-only directory. created(path, stat): told of every
    file and folder made here, a rename's new name before the rename, so a caller can prove what is its own."""
    note = created or (lambda path, meta: None)
    stem = f"excerpt-{key}"
    media, receipt = folder / f"{stem}.mp4", folder / f"{stem}.json"
    pending, pending_receipt = folder / f"{stem}.pending.mp4", folder / f"{stem}.json.pending"
    if receipt.exists() or receipt.is_symlink():
        return reuse(folder, key)
    if media.exists() or pending.exists() or pending_receipt.exists():
        raise Unplayable("Unconfirmed excerpt. Reconcile " + stem)
    if not 0 <= start < end or end - start > MAX_SECONDS:
        raise Unplayable("Excerpt is outside the bounded length")
    spec = dict(ranges=[[start, end]], audio="source" if has_audio else "mute", captions=[], overlays=[])
    try:
        lock = footage.render_lock(footage.ROOT / "workspace")
        lock.__enter__()
    except FileExistsError:
        raise LockHeld("Another process holds the render lock. Excerpt not made") from None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            note(Path(tmp), os.lstat(tmp))
            before = source.stat()
            try:
                output = _Created(pending, created) if created else pending
                footage.encode_clip(source, spec, output, budget - 4096, Path(tmp), None)
                os.chmod(pending, 0o600)
                checks = verify(source, pending, start, end, has_audio)
                if (autoedit.file_sha256(source) != source_hash
                        or source.stat().st_ctime_ns != before.st_ctime_ns):
                    raise Unplayable("Recording changed while the excerpt was made")
            except BaseException as exc:
                # Only this call's uncommitted output is removed. Committed files are never touched.
                pending.unlink(missing_ok=True)
                if isinstance(exc, ValueError) and not isinstance(exc, Unplayable):
                    raise Unplayable(str(exc).split(". Reconcile")[0]) from None
                raise
        digest = autoedit.file_sha256(pending)
        data = _receipt(key, digest, checks)
        if len(data) > budget - os.path.getsize(pending):
            pending.unlink()
            raise Unplayable("Storage limit reached before the excerpt receipt")
        note(media, os.lstat(pending))
        os.replace(pending, media)
        with os.fdopen(os.open(pending_receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            note(pending_receipt, os.fstat(f.fileno()))
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        note(receipt, os.lstat(pending_receipt))
        os.replace(pending_receipt, receipt)
    finally:
        lock.__exit__(None, None, None)
    return reuse(folder, key)

#!/usr/bin/env python3
"""Production log: every decision production makes is queued here and sent to the shared Notion "Production log"
(pipeline.json notion.log) by engine/sync.py, so the reviewer and the creator (pipeline.json "people") see what
happened and why.

emit() only appends to workspace/<name>/data/outbox.jsonl (cheap, no network); sync.py flushes it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def emit(cfg: dict, ref: str, kind: str, entry: str, details: str = "", *, card: str | None = None,
         status: str = "Done", for_: str = "Everyone", prod_status: str | None = None) -> None:
    """Queue one log row. kind: a Type option of the log (Held, Rendered, Question, ...). status Open = needs an answer.
    for_: "creator" or "reviewer" (the profile's people, by name in the log) or a For option as is.
    prod_status: also set the card's "Production status" to this value."""
    if not (cfg.get("notion") or {}).get("log"):
        return
    if for_ in ("creator", "reviewer"):
        from common import people
        for_ = people(cfg)[for_]
    row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ref": ref, "type": kind,
           "entry": entry[:180], "details": details[:1900], "card": card, "status": status, "for": for_,
           "prod_status": prod_status}
    with open(cfg["data"] / "outbox.jsonl", "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def queue_update(cfg: dict, page: str, props: dict) -> None:
    """Queue property changes for a Notion page (a card or a log row); sync.py sends them with the log rows."""
    with open(cfg["data"] / "outbox.jsonl", "a") as f:
        f.write(json.dumps({"update": page, "props": props}, ensure_ascii=False) + "\n")


def render_of(con: sqlite3.Connection, ref: str) -> dict:
    """The current render of a post: its script version and file name (what the creator signs off on)."""
    v = con.execute("select version from scripts where source_id = ?", (ref,)).fetchone()
    o = con.execute("select output, meta from drafts where source_id = ?", (ref,)).fetchone()
    if not v and o:  # a voiceover render: its version is in the draft's meta
        v = [(json.loads(o[1] or "{}") or {}).get("version")]
    return {"version": v[0] if v else None, "file": (o[0] or "").rsplit("/", 1)[-1] if o else None}


def drive_id_of(link: str | None) -> str | None:
    m = re.search(r"/file/d/([A-Za-z0-9_-]{20,})", link or "")
    return m.group(1) if m else None


def fingerprint(path: Path) -> dict:
    """SHA-256 (compared with Metricool's copy) and MD5 (what Google Drive reports) of a file."""
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
    return {"sha256": sha.hexdigest(), "md5": md5.hexdigest(), "bytes": path.stat().st_size}


def render_record(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """The exact render the creator is shown: version, file, Drive file ID and fingerprints of the Drive copy."""
    from common import ready_dir
    r = render_of(con, ref)
    r["drive_id"], r["link"] = drive_id_of(link), link
    o = con.execute("select output from drafts where source_id = ?", (ref,)).fetchone()
    rdir = ready_dir(cfg)
    for f in ([rdir / r["file"]] if rdir and r.get("file") else []) + ([Path(o[0])] if o and o[0] else []):
        if f.is_file():
            r.update(fingerprint(f))
            break
    return r


def playback(check: dict | None) -> str:
    """The playback check's result in one phrase, from the saved export check (autoedit.verify_export)."""
    if not check:
        return "playback check: no record"
    if check.get("problems"):
        return "playback check at 1×: FAILED (" + "; ".join(check["problems"])[:160] + ")"
    bits = [f"captions {check['captions_match']:.0%} match the audio" if "captions_match" in check else None,
            "ending heard in full" if check.get("ending_match") is not None else None,
            "audio identical to the source" if "audio_match" in check else None]
    return "playback check at 1×: passed (" + ", ".join(b for b in bits if b) + ")"


def export_check(cfg: dict, ref: str, version) -> dict | None:
    sid, _, cut = ref.partition("#")
    f = cfg["data"] / "drafts" / sid / f"export-check{('-' + cut) if cut else ''}-v{version}.json"
    if not f.exists():  # a voiceover take keeps its export check with the take
        f = cfg["data"].parent / "voiceover" / sid / f"export-check-v{version}.json"
    try:
        return json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def link_preview(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """Put the finished render's version, Drive file ID, preview link and playback-check result on the post's card,
    for the creator's sign-off."""
    r = render_record(cfg, con, ref, link)
    card = card_for(con, ref)
    if card and (cfg.get("notion") or {}).get("log"):
        queue_update(cfg, card, {"Footage or edit": f"Render v{r['version']} · {r['file']} · Drive file ID "
                                 f"{r.get('drive_id') or 'unknown'} · {link or 'Drive ready folder'} · "
                                 f"{playback(export_check(cfg, ref, r['version']))}"
                                 " · awaiting the creator's sign-off before any schedule"})
    return r


def card_for(con: sqlite3.Connection, ref: str) -> str | None:
    """The content-calendar card of a post (src_xxx#c1) or recording."""
    r = con.execute("select page_url from scripts where source_id = ? and page_url is not null", (ref,)).fetchone()
    if r:
        return r[0].split("?")[0]
    r = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
    if r:
        b = (json.loads(r[0] or "{}") or {}).get("brief")
        if b:
            return b.split("?")[0]
    try:  # a voiceover render names its card in the draft's meta
        r = con.execute("select meta from drafts where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        return None
    c = (json.loads((r or [None])[0] or "{}") or {}).get("card")
    return c.split("?")[0] if c else None

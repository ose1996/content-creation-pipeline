#!/usr/bin/env python3
"""Production log: every decision production makes is queued here and sent to the shared Notion "Production log"
(pipeline.json notion.log) by engine/sync.py, so the reviewer (e.g. Dot) and the creator see what happened and why.

emit() only appends to workspace/<name>/data/outbox.jsonl (cheap, no network); sync.py flushes it.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone


def emit(cfg: dict, ref: str, kind: str, entry: str, details: str = "", *, card: str | None = None,
         status: str = "Done", for_: str = "Everyone", prod_status: str | None = None) -> None:
    """Queue one log row. kind: a Type option of the log (Held, Rendered, Question, ...). status Open = needs an answer.
    prod_status: also set the card's "Production status" to this value."""
    if not (cfg.get("notion") or {}).get("log"):
        return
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
    o = con.execute("select output from drafts where source_id = ?", (ref,)).fetchone()
    return {"version": v[0] if v else None, "file": (o[0] or "").rsplit("/", 1)[-1] if o else None}


def link_preview(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """Put the finished render's version and Drive preview on the post's card, for the creator's sign-off."""
    r = render_of(con, ref)
    card = card_for(con, ref)
    if card and (cfg.get("notion") or {}).get("log"):
        queue_update(cfg, card, {"Footage or edit": f"Render v{r['version']} · {r['file']} · {link or 'Drive ready folder'}"
                                 + " · awaiting the creator's sign-off before any schedule"})
    return r


def card_for(con: sqlite3.Connection, ref: str) -> str | None:
    """The content-calendar card of a post (src_xxx#c1) or recording."""
    r = con.execute("select page_url from scripts where source_id = ? and page_url is not null", (ref,)).fetchone()
    if r:
        return r[0].split("?")[0]
    r = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
    if r:
        b = (json.loads(r[0] or "{}") or {}).get("brief")
        return b.split("?")[0] if b else None
    return None

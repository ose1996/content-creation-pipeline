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

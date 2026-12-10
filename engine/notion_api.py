"""Read-only access to Notion's API with the pipeline's own integration token (NOTION_TOKEN in local.env).

Production otherwise reaches Notion through headless Claude. Facts that release depends on (the creator's sign-off,
a card's script version and review, its Publish decision and time) are read here instead, by fixed code, so no
language model decides them. Everything here only reads; a failed read raises NotionError and callers fail closed.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

API = "https://api.notion.com/v1/"
VERSION = "2022-06-28"
TEXT_BLOCKS = {"paragraph", "bulleted_list_item", "numbered_list_item", "to_do"}  # where a sign-off line may be
HEADINGS = {"heading_1": 1, "heading_2": 2, "heading_3": 3}


class NotionError(RuntimeError):
    pass


def page_id(url: str | None) -> str:
    m = re.search(r"([0-9a-f]{32})", (url or "").replace("-", ""))
    if not m:
        raise NotionError(f"not a Notion page link: {url!r}")
    return m.group(1)


def get(cfg: dict, path: str) -> dict:
    tok = cfg["env"].get("NOTION_TOKEN")
    if not tok:
        raise NotionError("NOTION_TOKEN is not set in local.env")
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {tok}", "Notion-Version": VERSION})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise NotionError(f"Notion API {e.code} on {path.split('?')[0]}: {body}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise NotionError(f"Notion API unreachable: {e}") from e


def plain(rich: list) -> str:
    return "".join(t.get("plain_text", "") for t in rich or [])


def prop(page: dict, name: str):
    """A property's value as plain data: text, select name, or the date dict."""
    p = (page.get("properties") or {}).get(name)
    if not p:
        return None
    t = p.get("type")
    if t in ("title", "rich_text"):
        return plain(p[t])
    if t in ("select", "status"):
        return (p[t] or {}).get("name")
    if t == "date":
        return p["date"]
    return p.get(t)


def children(cfg: dict, block: str) -> list:
    out, cursor = [], None
    while True:
        r = get(cfg, f"blocks/{block}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else ""))
        out += r.get("results") or []
        if not r.get("has_more"):
            return out
        cursor = r.get("next_cursor")


def section_lines(cfg: dict, page: str, title: str) -> list[str] | None:
    """The text lines under every heading of the page named `title` (case and spacing ignored), down to the next
    heading of the same or a higher level. Only paragraphs, list items and to-dos count: quotes, callouts, code
    blocks and toggles are skipped, so a quoted example can't pass for the real thing. None if no such heading."""
    want = re.sub(r"\s+", " ", title).strip().lower()
    found, lines = False, []

    def text_of(b: dict) -> str:
        return plain((b.get(b["type"]) or {}).get("rich_text"))

    def walk(blocks: list) -> None:
        nonlocal found
        level = None  # inside a matching section: its heading level
        for b in blocks:
            t = b.get("type")
            if t in HEADINGS:
                name = re.sub(r"\s+", " ", text_of(b)).strip().lower().rstrip(":")
                if level is not None and HEADINGS[t] <= level:
                    level = None
                if name == want:
                    found, level = True, HEADINGS[t]
                    if b.get("has_children"):  # a toggle heading keeps its section inside
                        for c in children(cfg, b["id"]):
                            if c.get("type") in TEXT_BLOCKS:
                                lines.append(text_of(c))
                continue
            if level is not None and t in TEXT_BLOCKS:
                lines.append(text_of(b))

    walk(children(cfg, page_id(page)))
    return lines if found else None


def card(cfg: dict, url: str) -> dict:
    """What release depends on, read straight from the card."""
    p = get(cfg, f"pages/{page_id(url)}")
    ver = prop(p, "Script version") or ""
    m = re.match(r"\s*v(\d+)\b", ver)
    when = prop(p, "Publish time") or {}
    return {"id": p.get("id"), "script_version": int(m.group(1)) if m else None, "script_version_text": ver,
            "review": prop(p, "Pre-edit review"), "decision": prop(p, "Publish decision"),
            "publish_time": when.get("start") if isinstance(when, dict) else None,
            "archived": bool(p.get("archived") or p.get("in_trash")),
            "height": (prop(p, "Height (confirmed)") or "").strip() or None,
            "weight": (prop(p, "Shoot-day weight (confirmed)") or "").strip() or None}


def brief_fingerprint(cfg: dict, page: str | None) -> str | None:
    """What production re-versions on: only the text under the card's "Recording brief" heading, read by code.
    Dot's notes, review sections, scripts and properties don't count. None if unreadable or there's no such section."""
    import hashlib
    if not page:
        return None
    try:
        lines = section_lines(cfg, page_id(page), "Recording brief")
    except NotionError:
        return None
    if lines is None:
        return None
    text = "\n".join(re.sub(r"\s+", " ", ln).strip() for ln in lines if ln.strip())
    return hashlib.sha1(text.encode()).hexdigest()[:10]

"""Access to Notion's API with the pipeline's own integration token (NOTION_TOKEN in local.env).

Production otherwise reaches Notion through headless Claude. Facts that release depends on (the creator's sign-off,
a card's script version and review, its Publish decision and time) are read here instead, by fixed code, so no
language model decides them. A failed read raises NotionError and callers fail closed. Writes (write, create_page,
append_text) are for records production owns outright: the Recording Inventory, cards production creates, and
production's own notes on a card.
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
    # the id is the 32 hex digits that end the path; a title slug ending in a hex letter ("…-Simple-4339…") must
    # not shift it
    m = re.search(r"([0-9a-f]{32})(?![0-9a-f])", (url or "").split("?")[0].replace("-", ""))
    if not m:
        raise NotionError(f"not a Notion page link: {url!r}")
    return m.group(1)


def get(cfg: dict, path: str, body: dict | None = None) -> dict:
    """GET a path, or POST `body` to it (only for queries, which read)."""
    tok = cfg["env"].get("NOTION_TOKEN")
    if not tok:
        raise NotionError("NOTION_TOKEN is not set in local.env")
    hdr = {"Authorization": f"Bearer {tok}", "Notion-Version": VERSION}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, headers=hdr, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise NotionError(f"Notion API {e.code} on {path.split('?')[0]}: {body}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise NotionError(f"Notion API unreachable: {e}") from e


def write(cfg: dict, path: str, body: dict, method: str = "PATCH") -> dict:
    tok = cfg["env"].get("NOTION_TOKEN")
    if not tok:
        raise NotionError("NOTION_TOKEN is not set in local.env")
    req = urllib.request.Request(API + path, data=json.dumps(body).encode(), method=method,
                                 headers={"Authorization": f"Bearer {tok}", "Notion-Version": VERSION,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise NotionError(f"Notion API {e.code} on {path.split('?')[0]}: {e.read().decode(errors='replace')[:300]}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise NotionError(f"Notion API unreachable: {e}") from e


def rt(text: str) -> list:
    """Rich text for a property or block (Notion caps one text object at 2000 characters)."""
    text = str(text or "")
    return [{"type": "text", "text": {"content": text[i:i + 2000]}} for i in range(0, len(text), 2000)] or []


def create_page(cfg: dict, database: str, props: dict, paragraphs: list[str] | None = None) -> dict:
    return write(cfg, "pages", {"parent": {"database_id": page_id(database)}, "properties": props,
                                "children": [{"object": "block", "type": "paragraph",
                                              "paragraph": {"rich_text": rt(x)}} for x in paragraphs or []]}, "POST")


def append_text(cfg: dict, page: str, heading: str, paragraphs: list[str]) -> None:
    """Add a heading and its paragraphs at the end of a page."""
    kids = [{"object": "block", "type": "heading_3", "heading_3": {"rich_text": rt(heading)}}] + \
           [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt(x)}} for x in paragraphs]
    write(cfg, f"blocks/{page_id(page)}/children", {"children": kids})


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


PLACEHOLDER = re.compile(r"^\(?\s*write changes requested here\s*\)?$", re.I)


def version_notes(cfg: dict, page: str, version: int) -> dict | None:
    """The reviewer's notes for ONE script version, read straight from the card: the lines under the notes heading inside
    the "Pre-edit script v<version> …" section (placeholders left out), with the latest edit time among them.
    {"text": "...", "edited": ISO time or None, "blocks": n}; None if the card has no section for that version."""
    want = re.compile(rf"^(pre-edit script|voiceover plan) v{version}\b", re.I)
    lines, edited = [], None
    top = children(cfg, page_id(page))
    inside, in_notes, sec_level = False, False, None

    def take(b: dict) -> None:
        nonlocal edited
        t = plain((b.get(b["type"]) or {}).get("rich_text")).strip()
        if t and not PLACEHOLDER.match(t):
            lines.append(t)
            e = b.get("last_edited_time")
            edited = max(edited or e, e) if e else edited
        if b.get("has_children") and b["type"] in TEXT_BLOCKS:
            for c in children(cfg, b["id"]):
                if c.get("type") in TEXT_BLOCKS:
                    take(c)

    for b in top:
        t = b.get("type")
        if t in HEADINGS:
            name = plain((b.get(t) or {}).get("rich_text")).strip()
            if want.match(name):
                inside, in_notes, sec_level = True, False, HEADINGS[t]
                continue
            if inside and HEADINGS[t] <= sec_level:
                break  # the next version's section
            if inside:
                from common import notes_heading
                want_notes = notes_heading(cfg).lower().replace("’", "'")
                in_notes = name.lower().rstrip(":").replace("’", "'") == want_notes
            continue
        if inside and in_notes and t in TEXT_BLOCKS:
            take(b)
    if not inside:
        return None
    return {"text": "\n".join(lines), "edited": edited, "blocks": len(lines)}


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
    The reviewer's notes, review sections, scripts and properties don't count. None if unreadable or there's no such section."""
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


def query(cfg: dict, database: str, body: dict | None = None) -> list:
    """Every page of a database (a query only reads), following pagination."""
    out, cursor = [], None
    while True:
        b = dict(body or {}, page_size=100, **({"start_cursor": cursor} if cursor else {}))
        r = get(cfg, f"databases/{page_id(database)}/query", b)
        out += r.get("results") or []
        if not r.get("has_more"):
            return out
        cursor = r.get("next_cursor")


def sections(cfg: dict, page: str) -> list[dict]:
    """The page's top-level headings in order, each with its text blocks: [{"heading", "level", "edited",
    "paras": [{"text", "bold": whole block bold?, "edited"}]}]. Text before the first heading has heading "".
    Quotes, callouts and code blocks are left out, as in section_lines."""
    out = [{"heading": "", "level": 0, "edited": None, "paras": []}]
    for b in children(cfg, page_id(page)):
        t = b.get("type")
        rich = (b.get(t) or {}).get("rich_text") or []
        if t in HEADINGS:
            out.append({"heading": plain(rich).strip(), "level": HEADINGS[t], "edited": b.get("last_edited_time"),
                        "paras": []})
        elif t in TEXT_BLOCKS:
            txt = plain(rich).strip()
            if txt:
                bold = all((r.get("annotations") or {}).get("bold") for r in rich if r.get("plain_text", "").strip())
                out[-1]["paras"].append({"text": txt, "bold": bold, "edited": b.get("last_edited_time")})
    return out

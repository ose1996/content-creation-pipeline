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
import time
import urllib.error
import urllib.request

API = "https://api.notion.com/v1/"
VERSION = "2022-06-28"
TEXT_BLOCKS = {"paragraph", "bulleted_list_item", "numbered_list_item", "to_do"}  # where a sign-off line may be
HEADINGS = {"heading_1": 1, "heading_2": 2, "heading_3": 3}


class NotionError(RuntimeError):
    """uncertain: a write that may have been applied although no confirmation came back."""
    uncertain = False


class Conflict(NotionError):
    """Notion holds something other than what production left there: nothing is written over it."""


SERVER = {"now": None}  # Notion's own clock at the last reply: its edit times are compared with this, not this Mac's


def _send(cfg: dict, req, kind: str) -> dict:
    """One request. With the production review it is counted, a throttled one (429: refused, nothing applied) is tried
    again after the wait Notion asks for, and a write that failed without a clear refusal is marked uncertain."""
    import common
    on = common.one_pass(cfg)
    for k in range(4 if on else 1):
        if on:
            common.tally(f"notion {kind}")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if on:
                    from email.utils import parsedate_to_datetime
                    try:
                        SERVER["now"] = parsedate_to_datetime(r.headers.get("Date"))
                    except (TypeError, ValueError, AttributeError):
                        SERVER["now"] = None
                return json.load(r)
        except urllib.error.HTTPError as e:
            if on and e.code == 429 and k < 3:
                try:
                    wait = float((e.headers or {}).get("Retry-After") or 1)
                except ValueError:
                    wait = 1.0
                common.tally("notion throttled")
                time.sleep(min(30.0, max(0.0, wait)))
                continue
            if on:
                common.tally(f"notion {kind} failed")
            err = NotionError(f"Notion API {e.code} on {req.full_url.removeprefix(API).split('?')[0]}: "
                              f"{e.read().decode(errors='replace')[:300]}")
            err.uncertain = kind == "writes" and e.code >= 500
            raise err from e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if on:
                common.tally(f"notion {kind} failed")
            err = NotionError(f"Notion API unreachable: {e}")
            err.uncertain = kind == "writes"
            raise err from e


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
    return _send(cfg, req, "reads")


def write(cfg: dict, path: str, body: dict, method: str = "PATCH") -> dict:
    tok = cfg["env"].get("NOTION_TOKEN")
    if not tok:
        raise NotionError("NOTION_TOKEN is not set in local.env")
    req = urllib.request.Request(API + path, data=json.dumps(body).encode(), method=method,
                                 headers={"Authorization": f"Bearer {tok}", "Notion-Version": VERSION,
                                          "Content-Type": "application/json"})
    return _send(cfg, req, "writes")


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


def complete(cfg: dict, r) -> dict:
    """A list answer as read. For publishing reads that must be complete (common.api_only), an answer that doesn't say in
    a known shape whether there is more is a failure, never an empty or finished list."""
    import common
    if common.api_only(cfg):
        rows, more = (r.get("results"), r.get("has_more")) if isinstance(r, dict) else (None, None)
        if not (isinstance(rows, list) and all(isinstance(x, dict) for x in rows) and type(more) is bool
                and (not more or (isinstance(r.get("next_cursor"), str) and r["next_cursor"]))):
            raise NotionError("Notion answered a list in an unknown or incomplete shape")
    return r


def require_props(cfg: dict, page, names: tuple) -> None:
    """For publishing reads (common.api_only): a page without one of the named properties (renamed or removed), or with
    only part of a relation, is a failed read, never an empty value."""
    import common
    if not common.api_only(cfg):
        return
    props = page.get("properties") if isinstance(page, dict) else None
    for name in names:
        p = props.get(name) if isinstance(props, dict) else None
        if not (isinstance(p, dict) and p.get("type") in p) or p.get("has_more"):
            raise NotionError(f"the property \"{name}\" is missing or incomplete")


def children(cfg: dict, block: str) -> list:
    out, cursor = [], None
    while True:
        r = complete(cfg, get(cfg, f"blocks/{block}/children?page_size=100"
                              + (f"&start_cursor={cursor}" if cursor else "")))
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


def section_blocks(cfg: dict, page: str, title: str, top: list | None = None) -> list[dict] | None:
    """section_lines, as the blocks themselves (with who wrote and last edited each, and when). None if no such heading.
    top: the page's own blocks when they're at hand already."""
    want = re.sub(r"\s+", " ", title).strip().lower()
    found, out, level = False, [], None
    for b in children(cfg, page_id(page)) if top is None else top:
        t = b.get("type")
        if t in HEADINGS:
            name = re.sub(r"\s+", " ", plain((b.get(t) or {}).get("rich_text"))).strip().lower().rstrip(":")
            if level is not None and HEADINGS[t] <= level:
                level = None
            if name == want:
                found, level = True, HEADINGS[t]
                if b.get("has_children"):
                    out += [c for c in children(cfg, b["id"]) if c.get("type") in TEXT_BLOCKS]
            continue
        if level is not None and t in TEXT_BLOCKS:
            out.append(b)
    return out if found else None


def by_person(item: dict, user: str | None) -> bool:
    """Written by exactly this Notion user and not edited by anyone else since. No user or no author: False."""
    made = (item.get("created_by") or {}).get("id")
    edited = (item.get("last_edited_by") or {}).get("id")
    return bool(user) and made == user and (edited == user or (edited is None and item.get("object") == "comment"))


def command_by(cfg: dict, page: str, pattern: re.Pattern, user: str | None, after: str | None,
               blocks: list[dict] | None = None, comments: list[dict] | None = None) -> str | None:
    """None when `user` gave this exact command on the page: a line whose whole text matches `pattern`, written and last
    edited by that Notion account (by_person), or a comment of theirs whose whole text matches, made at or after `after`
    (Notion's own time, e.g. when the version it answers was put on the page). Otherwise why not, as a word:
    "no account" (no user configured), "after unknown" (no time to compare with), "other" (only someone else or an
    unknown author gave it), "stale" (only before `after`) or "missing". A page's properties, its last editor and a
    command inside longer text never count. blocks: page_blocks(), comments: human_comments(), when at hand."""
    if not user:
        return "no account"
    if not after:
        return "after unknown"
    blocks = page_blocks(cfg, page) if blocks is None else blocks
    comments = human_comments(cfg, page) if comments is None else comments
    hits = [(by_person(b, user), b.get("created_time")) for b in blocks
            if b.get("type") in TEXT_BLOCKS and pattern.fullmatch(plain((b.get(b["type"]) or {}).get("rich_text")).strip())]
    hits += [(c.get("by") == user, c.get("created")) for c in comments if pattern.fullmatch((c.get("text") or "").strip())]
    if not hits:
        return "missing"
    mine = [t for ok, t in hits if ok]
    if not mine:
        return "other"
    return None if any(t and t >= after for t in mine) else "stale"


def command_why(why: str, who: str, line: str, what: str) -> str:
    """command_by's word, said for a person: what isn't there, and the exact line that would be."""
    return {"no account": f"no Notion account is set for {who} (production_review.identities), so {what} can't be "
                          f"verified as {who}'s",
            "after unknown": f"production can't tell when this was put on the page, so no {what} can be matched to it",
            "other": f"\"{line}\" on the page wasn't written by {who}'s own Notion account (another or an unknown author "
                     "wrote or edited it)",
            "stale": f"\"{line}\" was written before this version was put on the page: it has to be written again",
            }.get(why, f"there is no \"{line}\" from {who}'s own Notion account")


PLACEHOLDER =re.compile(r"^\(?\s*write changes requested here\s*\)?$", re.I)


def version_notes(cfg: dict, page: str, version: int, top: list | None = None) -> dict | None:
    """The reviewer's notes for ONE script version, read straight from the card: the lines under the notes heading inside
    the "Pre-edit script v<version> …" section (placeholders left out), with the latest edit time among them.
    {"text": "...", "edited": ISO time or None, "blocks": n}; None if the card has no section for that version.
    top: the page's blocks when they're at hand already."""
    want = re.compile(rf"^(pre-edit script|voiceover plan) v{version}\b", re.I)
    lines, edited = [], None
    top = children(cfg, page_id(page)) if top is None else top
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
    require_props(cfg, p, ("Publish decision", "Publish time", "Script version", "Pre-edit review"))
    return card_of(p)


def card_of(p: dict) -> dict:
    """card()'s fields from a page already read."""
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
        r = complete(cfg, get(cfg, f"databases/{page_id(database)}/query", b))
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


# ---------- production review: whose words they are, and writes that can be recovered ----------

def bot_id(cfg: dict) -> str | None:
    """The integration's own user id (asked once per token), or None if it can't be read: then nothing counts as
    production's own, so nobody's change is ever skipped."""
    import common
    try:
        return common.cached(cfg, "notion bot", "1", common.digest(cfg["env"].get("NOTION_TOKEN")),
                             lambda: get(cfg, "users/me").get("id"), keep=bool)
    except NotionError:
        return None


def ours(item: dict, bot: str | None) -> bool:
    """Written by production and not touched by anyone else since. A missing author is somebody else's."""
    made, edited = (item.get("created_by") or {}).get("id"), (item.get("last_edited_by") or {}).get("id")
    return bool(bot) and made == bot and (edited == bot or (item.get("object") == "comment" and edited is None))


def human_comments(cfg: dict, page: str) -> list[dict]:
    """Every open comment on the page that production didn't write: [{"id", "at", "text"}]. An edited comment has a
    new text and time."""
    out, cursor = [], None
    while True:
        r = complete(cfg, get(cfg, f"comments?block_id={page_id(page)}&page_size=100"
                              + (f"&start_cursor={cursor}" if cursor else "")))
        out += r.get("results") or []
        if not r.get("has_more"):
            break
        cursor = r.get("next_cursor")
    bot = bot_id(cfg) if out else None
    return [{"id": c.get("id"), "at": c.get("last_edited_time") or c.get("created_time"), "text": plain(c.get("rich_text")),
             "by": (c.get("created_by") or {}).get("id"), "created": c.get("created_time")}
            for c in out if not ours({**c, "object": "comment"}, bot)]


def page_blocks(cfg: dict, page: str) -> list[dict]:
    """The page's blocks in reading order with nested ones right after their parent, so a change inside a toggle or a
    sub-list is seen too."""
    out = []

    def walk(parent: str) -> None:
        for b in children(cfg, parent):
            out.append(dict(b, has_children=False))
            if b.get("has_children") and b.get("type") not in ("child_page", "child_database"):
                walk(b["id"])
    walk(page_id(page))
    return out


def block_text(b: dict) -> str:
    return re.sub(r"\s+", " ", plain((b.get(b.get("type")) or {}).get("rich_text"))).strip()


def settled(edited: str | None) -> bool:
    """Notion's edit times are whole minutes: a page read within two minutes of its last edit can still change under
    the same time. Both times are Notion's own, so this Mac's clock doesn't matter. Unknown: not settled."""
    from datetime import datetime
    if not edited or not SERVER["now"]:
        return False
    return (SERVER["now"] - datetime.fromisoformat(edited.replace("Z", "+00:00"))).total_seconds() >= 120


def md_blocks(md: str) -> list[dict]:
    """A script's markdown (headings, list items, paragraphs, <b>bold</b>) as Notion blocks. Sub-items become items
    of their own, so every line can be read back with one request."""
    out = []
    for ln in md.splitlines():
        s = ln.strip()
        if not s:
            continue
        h = re.match(r"(#{1,3}) (.*)", s)
        t, text = (f"heading_{len(h[1])}", h[2]) if h else ("bulleted_list_item", s[2:]) if s.startswith("- ") else \
            ("paragraph", s)
        rich = []
        for k, part in enumerate(re.split(r"</?b>", text)):
            rich += [dict(x, annotations={"bold": True}) if k % 2 else x for x in rt(part)]
        out.append({"object": "block", "type": t, t: {"rich_text": rich}})
    return out


def sent_text(b: dict) -> str:
    """The text of a block as production sends it."""
    return re.sub(r"\s+", " ", "".join(x["text"]["content"] for x in b[b["type"]]["rich_text"])).strip()


def text_blocks(heading: str, paragraphs: list[str]) -> list[dict]:
    return [{"object": "block", "type": "heading_3", "heading_3": {"rich_text": rt(heading)}}] + \
        [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt(x)}} for x in paragraphs if str(x).strip()]


OPS_FILE, OPS_KEPT = "notion-ops.json", 500


def op_state(cfg: dict, op: str) -> dict | None:
    """What is known about one write, by its stable id: None (never tried), "started" (it may have been applied) or
    "done"."""
    import common
    return common.read_json(cfg["data"] / OPS_FILE, {}).get(op)


def _op_set(cfg: dict, op: str, rec: dict | None) -> None:
    import common
    j = common.read_json(cfg["data"] / OPS_FILE, {})
    if rec is None:
        j.pop(op, None)
    else:
        j[op] = {**(j.get(op) or {}), **rec, "at": time.time()}
        for old in sorted((k for k in j if j[k].get("state") == "done"), key=lambda k: j[k].get("at") or 0)[
                :max(0, len(j) - OPS_KEPT)]:
            del j[old]
    common.write_json(cfg["data"] / OPS_FILE, j)


def written_part(top: list[dict], blocks: list[dict]) -> int:
    """How many of `blocks` already stand on the page, in order, from their first one. Conflict when something else
    follows an unfinished part: adding the rest would put it in the wrong place."""
    have, want = [(b.get("type"), block_text(b)) for b in top], [(b["type"], sent_text(b)) for b in blocks]
    starts = [i for i, x in enumerate(have) if x == want[0]]
    if not starts:
        return 0
    a, k = starts[-1], 0
    while k < len(want) and a + k < len(have) and have[a + k] == want[k]:
        k += 1
    if k < len(want) and a + k < len(have):
        raise Conflict(f"the section \"{want[0][1][:80]}\" was only partly written and other text follows it")
    return k


def put_blocks(cfg: dict, op: str, page: str, blocks: list[dict]) -> bool:
    """Add a section to the end of a page exactly once, and read it back. A try that broke off is compared with what
    the page holds and finished from there. False if this section was already complete."""
    import common
    h, rec, have = common.digest(blocks, 16), op_state(cfg, op), 0
    if rec and rec.get("state") == "done" and rec.get("hash") == h:
        return False
    if rec:
        have = written_part(children(cfg, page_id(page)), blocks)
    _op_set(cfg, op, {"state": "started", "hash": h, "page": page})
    for i in range(have, len(blocks), 100):
        write(cfg, f"blocks/{page_id(page)}/children", {"children": blocks[i:i + 100]})
    if have < len(blocks) and written_part(children(cfg, page_id(page)), blocks) != len(blocks):
        raise NotionError("the section doesn't read back as written; it is checked again before another try")
    _op_set(cfg, op, {"state": "done"})
    return have < len(blocks)


def put_page(cfg: dict, op: str, database: str, props: dict, blocks: list[dict], find: dict, check: bool = False) -> dict:
    """Create a page exactly once → {"id", "url"}. `find` is the filter that recognises it in the database, used when an
    earlier try may have made it. check: read the content back even when one confirmed request held all of it."""
    import common
    h, rec = common.digest([props, blocks], 16), op_state(cfg, op)
    if rec and rec.get("state") == "done":
        if rec.get("hash") != h:
            raise Conflict(f"production already made this page with other content: {rec.get('url')}")
        return {"id": rec["id"], "url": rec["url"]}
    pg = None
    if rec:
        rows = [p for p in query(cfg, database, {"filter": find}) if not (p.get("archived") or p.get("in_trash"))]
        if len(rows) > 1:
            raise Conflict("more than one page carries this identity: " + ", ".join(str(p.get("url")) for p in rows[:3]))
        pg = rows[0] if rows else None
        if pg and rec.get("hash") != h:
            raise Conflict(f"an interrupted try made this page with other content: {pg.get('url')}")
    made = pg is None
    if made:
        _op_set(cfg, op, {"state": "started", "hash": h})
        try:
            pg = write(cfg, "pages", {"parent": {"database_id": page_id(database)}, "properties": props,
                                      "children": blocks[:100]}, "POST")
        except NotionError as e:
            if not e.uncertain:  # refused: nothing was made
                _op_set(cfg, op, None)
            raise
    if blocks and (check or len(blocks) > 100 or not made):
        have = written_part(children(cfg, page_id(pg["id"])), blocks)
        for i in range(have, len(blocks), 100):
            write(cfg, f"blocks/{page_id(pg['id'])}/children", {"children": blocks[i:i + 100]})
        if have < len(blocks) and written_part(children(cfg, page_id(pg["id"])), blocks) != len(blocks):
            raise NotionError("the page doesn't read back as written; it is checked again before another try")
    _op_set(cfg, op, {"state": "done", "id": pg["id"], "url": pg["url"]})
    return {"id": pg["id"], "url": pg["url"]}


def schema(cfg: dict, database: str) -> dict:
    """{property name: type} of a database, read once a run."""
    k = f"schema:{page_id(database)}"
    memo = cfg.setdefault("_memo", {})
    if k not in memo:
        memo[k] = {n: v.get("type") for n, v in (get(cfg, f"databases/{page_id(database)}").get("properties") or {}).items()}
    return memo[k]


def prop_value(ptype: str, v):
    """A plain value → the API's property value, by the property's type."""
    if ptype in ("title", "rich_text"):
        return {ptype: rt("" if v is None else str(v))}
    if ptype in ("select", "status"):
        return {ptype: {"name": str(v)} if v else None}
    if ptype == "multi_select":
        return {ptype: [{"name": str(x)} for x in (v if isinstance(v, list) else [v]) if x]}
    if ptype in ("url", "number"):
        return {ptype: v if v != "" else None}
    if ptype == "date":
        return {ptype: {"start": v} if v else None}
    raise NotionError(f"a property of type {ptype} isn't written by production")

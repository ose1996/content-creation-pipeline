#!/usr/bin/env python3
"""Planner brief lookup: before any on-screen text or captions are written, find the content-calendar entry in
Notion that a new video was recorded for, and return its brief (on-screen title, edit notes, approved copy).

Config (pipelines/<name>/pipeline.json):
  "notion": {"calendar": "collection://<data source id>",
             "statuses": ["Ready to film", "In review", "Approved", "Idea"]}   # rows considered for a match
Needs Claude Code signed in with the Notion connector available to headless `claude -p`.
The result is cached in workspace/<name>/data/drafts/<source id>/brief.json so editing and captions use the
same brief. Read-only: nothing in Notion is changed here (see publish.py for the write-back).
Usage: python3 engine/brief.py <pipeline> <source id>     (prints the brief JSON; --refresh ignores the cache)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
TOOLS = "mcp__claude_ai_Notion__notion-query-data-sources,mcp__claude_ai_Notion__notion-fetch"

PROMPT = """You match a newly recorded video to the creator's content calendar in Notion. Read-only: never edit Notion.

1. {list_step} Consider only rows whose Status is one of: {statuses}.
2. Using the row names, formats, dates and statuses, shortlist up to 3 entries that this video could have been
   recorded for, then fetch those pages and read their recording briefs.
3. Decide which entry (if any) the transcript below fulfils. A match needs the video to actually cover that
   brief's topic and talking points, not just share a general theme. Prefer rows that are Ready to film or In review.

Return ONLY one JSON object, no prose:
{{"matched": true|false,
  "confidence": "high"|"medium"|"low",
  "page_url": "<Notion page url or null>",
  "name": "<row name or null>",
  "status": "<row status or null>",
  "on_screen": {{"title": "<exact on-screen title the brief asks for, or null>",
                "subtitle": "<subtitle the brief asks for, or null>",
                "data_card": true|false|null}},
  "edit_notes": "<the brief's editing instructions in one or two sentences, or null>",
  "approved_copy": {{"tiktok": {{"title": "...", "text": "..."}},
                     "youtube": {{"title": "...", "description": "..."}}}} or null,
  "caption_guidance": "<the brief's caption/copy ideas and review rules, or null>",
  "why": "<one sentence: why this entry matches, or why none does>"}}
approved_copy is ONLY for copy the page explicitly marks as signed off / approved; otherwise null.
Never invent a title or copy that is not in the brief.

TRANSCRIPT OF THE NEW VIDEO:
{transcript}
"""

RECHECK = """This video was already matched to the Notion content-calendar page {page}. Read-only: never edit Notion.
Fetch only that page and re-read its current brief (the planner may have changed it). Keep "matched": true and
"confidence": "high" unless the page is gone or no longer about this video. Answer in exactly this format:
"""


def lookup(cfg: dict, transcript: str, page_url: str | None = None) -> dict:
    nc = cfg.get("notion") or {}
    if not nc.get("calendar"):
        return {"matched": False, "why": "no notion.calendar in pipeline.json"}
    # A saved view is read with notion-query-data-sources in VIEW mode, which Notion's shared query quota doesn't count.
    list_step = (f'List the calendar with ONE notion-query-data-sources call in VIEW mode: {{"data": {{"mode": "view", '
                 f'"view_url": "{nc["briefs_view"]}", "filter_properties": "all"}}}} (do not use SQL or rows mode: they are '
                 'rate limited).' if nc.get("briefs_view") else f"Query the Notion data source {nc['calendar']} in rows mode.")
    prompt = PROMPT.format(calendar=nc["calendar"], list_step=list_step,
                           statuses=", ".join(nc.get("statuses") or ["Ready to film", "In review", "Approved", "Idea"]),
                           transcript=transcript)
    if page_url:  # re-read the already-matched page instead of matching again
        prompt = RECHECK.format(page=page_url) + prompt[prompt.index("Return ONLY"):]
    try:
        from common import claude_cli  # records the call's usage for the status page
        r = claude_cli([CLAUDE, "-p", "--output-format", "text", "--allowedTools", TOOLS], prompt, 600)
        m = re.search(r"\{.*\}", r.stdout, re.S)
        if r.returncode == 0 and m:
            b = json.loads(m.group(0))
            if b.get("matched") and b.get("confidence") == "low":  # too unsure to steer the edit
                b = {**b, "matched": False, "why": "low-confidence match ignored: " + (b.get("why") or "")}
            return b
        err = (r.stderr or r.stdout)[-300:]
    except Exception as e:  # noqa: BLE001 — a failed lookup must not stop the edit
        err = str(e)
    return {"matched": False, "error": err.strip()[:300], "why": "Notion lookup failed"}


def get_brief(cfg: dict, sid: str, transcript: str, refresh: bool = False) -> dict:
    """Cached brief; refresh=True re-reads Notion (just the matched page if there is one)."""
    path = cfg["data"] / "drafts" / sid / "brief.json"
    old = json.loads(path.read_text()) if path.exists() else None
    if old is not None and not refresh:
        return old
    b = lookup(cfg, transcript, (old or {}).get("page_url") if (old or {}).get("matched") else None)
    if old and old.get("matched") and b.get("error"):  # Notion unreachable: keep the brief we had
        return old
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(b, indent=1, ensure_ascii=False))
    return b


def page_key(url: str | None) -> str:
    """A Notion page URL without its query string, for comparing cards."""
    return (url or "").split("?")[0].rstrip("/")


def post_brief(cfg: dict, con, key: str, transcript: str = "", refresh: bool = False, card: str | None = None,
               cached_only: bool = False) -> dict:
    """The brief of a post's OWN card. A take is matched to one card, which belongs to its first post; when one take
    makes several posts, the others have their own cards, and a change on one card must not touch the others.
    refresh=True re-reads Notion; cached_only=True never calls Notion ({} when the post's own brief isn't known yet)."""
    from logbook import card_for
    take = key.split("#")[0]
    tpath = cfg["data"] / "drafts" / take / "brief.json"
    tb = json.loads(tpath.read_text()) if tpath.exists() else {}
    own = page_key(card or card_for(con, key))
    if "#" not in key or not own or own == page_key(tb.get("page_url")):
        return get_brief(cfg, take, transcript, refresh=True) if refresh and not cached_only else tb
    path = cfg["data"] / "drafts" / take / f"brief-{key.split('#')[1]}.json"
    old = json.loads(path.read_text()) if path.exists() else None
    if cached_only or (old is not None and not refresh):
        return old or {}
    b = lookup(cfg, transcript, own)
    if b.get("error"):  # Notion unreachable: keep the brief we had
        return old or {}
    b["page_url"] = own
    path.write_text(json.dumps(b, indent=1, ensure_ascii=False))
    return b


def as_prompt(b: dict) -> str:
    """The brief as instructions for the editor / caption writer."""
    if not b or not b.get("matched"):
        return ""
    lines = [f'PLANNER BRIEF from the content calendar ("{b.get("name")}", status {b.get("status")}). '
             "It overrides the defaults and the standing rules where they disagree:"]
    os_ = b.get("on_screen") or {}
    if os_.get("title"):
        lines.append(f'- On-screen title: use exactly "{os_["title"]}".')
    if os_.get("subtitle"):
        lines.append(f'- Subtitle: "{os_["subtitle"]}".')
    if os_.get("data_card") is False:
        lines.append("- No data card.")
    for k in ("edit_notes", "caption_guidance"):
        if b.get(k):
            lines.append(f"- {k.replace('_', ' ').capitalize()}: {b[k]}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    c = pipeline(sys.argv[1])
    import sqlite3
    con = sqlite3.connect(c["data"] / "studio.db")
    row = con.execute("select manifest from sources where id = ?", (sys.argv[2],)).fetchone()
    if not row:
        sys.exit(f"no source {sys.argv[2]}")
    man = json.loads(Path(row[0]).read_text())
    print(json.dumps(get_brief(c, sys.argv[2], (man.get("transcript") or {}).get("text", ""),
                               refresh="--refresh" in sys.argv), indent=1, ensure_ascii=False))

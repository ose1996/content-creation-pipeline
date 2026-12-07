#!/usr/bin/env python3
"""Pre-edit approval: nothing is rendered until the reviewer (e.g. the Dot agent) approves a written edit script.

  new     for each newly ingested video: plan the edit (autoedit.plan_draft) and propose post copy (publish.py),
          write it as a versioned "Pre-edit script" on the matching content-calendar card in Notion (or a new
          card when none matches), set the card's "Pre-edit review" to Pending and stop
  check   for each script waiting on the reviewer, read its card:
            Approved + same version  → apply any corrections the reviewer made in the script, render exactly
                                       that, deliver it, and send it to Metricool as a draft (or swap the video
                                       into the existing Metricool draft)
            Changes requested        → write the next version addressing the reviewer's notes; Pending again
            Pending / other version  → wait
  version <sid> --reason TEXT   write a new script version for an already rendered draft (revise.py uses this
          when the Notion brief changes)

Approval here is for the edit only. Publishing still needs the founder's approval in Metricool.
Config (pipelines/<name>/pipeline.json): "notion": {"calendar": "collection://..."} and the "metricool" block.
Usage: python3 engine/script.py <pipeline> new|check [--ready-dir DIR] [--only src_xxx]
       python3 engine/script.py <pipeline> version <src_xxx> --reason "..."
       python3 engine/script.py <pipeline> show <src_xxx>        (prints the script markdown, posts nothing)
Prints SCRIPTS_POSTED=<n>, RENDERED=<n>, REVISED=<n>, HELD=<n> lines for the watcher.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autoedit import db, plan_draft, render_plan  # noqa: E402
from common import pipeline  # noqa: E402
from publish import json_in, load_brief, propose_captions, run_claude  # noqa: E402

NOTION_READ = "mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-get-comments"
NOTION_WRITE = ("mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-update-page,"
                "mcp__claude_ai_Notion__notion-create-pages")
NET_NAMES = {"tiktok": "TikTok", "youtube": "YouTube Shorts", "instagram": "Instagram Reels"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def table(con: sqlite3.Connection) -> None:
    con.execute("""create table if not exists scripts (source_id text primary key, version int, status text,
        page_url text, plan text, markdown text, updated_at text, note text)""")


def mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def heading(plan: dict) -> str:
    return f"Pre-edit script v{plan['version']} · {plan['sid']}"


def to_markdown(cfg: dict, plan: dict) -> str:
    src, b = plan["source"], plan.get("brief") or {}
    nets = plan.get("networks") or []
    dropped = set(plan.get("drop") or [])
    kept = [sc for sc in plan["scenes"] if sc["n"] not in dropped]
    first = kept[0]["spoken"] if kept else ""
    L = [f"## {heading(plan)}", "",
         f"<b>For Dot:</b> production renders nothing until this exact version is approved. Correct anything below "
         f"directly (title, subtitle, data card, spoken excerpts to drop, caption spelling, post copy), then set "
         f"<b>Pre-edit review</b> to <b>Approved</b>, or to <b>Changes requested</b> with the reason under "
         f"\"Dot's notes\". Approving the edit is not approval to publish; Ose approves the post in Metricool.", "",
         "### Overview",
         f"- <b>Concept:</b> {b.get('name') or plan['title']}"
         + ("" if b else " (no planned card matched; production created this card)"),
         f"- <b>Networks:</b> {', '.join(NET_NAMES.get(n, n) for n in nets)} (one edit for all)",
         f"- <b>Opening:</b> title \"{plan['title']}\"" + (f" / subtitle \"{plan['subtitle']}\"" if plan.get('subtitle') else "")
         + f" over Ose on camera saying \"{first[:140]}\"",
         f"- <b>Takeaway:</b> {plan.get('takeaway') or '—'}",
         f"- <b>Expected duration:</b> {plan['duration_s']} s (recording {src['duration_s']} s; pauses between words removed, every spoken word kept)",
         f"- <b>Source assets:</b> {src['filename']}, talking head, recorded {(src.get('created') or '')[:10] or 'date unknown'}. "
         "No B-roll: production cannot cut in separate footage yet, so Ose stays on camera the whole video.",
         "- <b>Check before approving:</b>" + ("" if plan.get("flags") else " nothing flagged"),
         *[f"    - {f}" for f in plan.get("flags") or []], "",
         "### Scenes",
         "All scenes: Ose on camera (single continuous take), word-by-word captions of exactly what is said, "
         "title stays on screen. Cuts are jump cuts where pauses are removed; no shots are reordered.", ""]
    for sc in plan["scenes"]:
        tag = " — DROPPED" if sc["n"] in dropped else ""
        L += [f"<b>Scene {sc['n']} · output {mmss(sc['out_start'])}–{mmss(sc['out_end'])} · source "
              f"{mmss(sc['src_in'])}–{mmss(sc['src_out'])}</b>{tag}",
              f"- Spoken: \"{sc['spoken']}\"",
              "- On screen: " + ("title" + (" + subtitle" if plan.get("subtitle") else "") + " appear; " if sc is kept[0] else "")
              + "captions of the spoken line"
              + (f"; data card: {' / '.join(plan['data_card']['lines'])}" if plan.get("data_card")
                 and sc["words"][0] <= (plan["data_card"].get("from_word") or -1) <= sc["words"][1] else ""),
              ""]
    L += ["### On-screen text",
          f"- Title: \"{plan['title']}\"",
          f"- Subtitle: " + (f"\"{plan['subtitle']}\"" if plan.get("subtitle") else "none"),
          f"- Data card: " + (" / ".join(plan["data_card"]["lines"]) if plan.get("data_card") else "none"),
          f"- Caption spelling fixes: " + (", ".join(f"\"{f['w']}\"" for f in plan.get("fixes") or []) or "none"), "",
          "### Post copy (separate from on-screen text)"]
    for n in nets:
        c = (plan.get("copy") or {}).get(n) or {}
        L.append(f"<b>{NET_NAMES.get(n, n)}</b>")
        if n == "youtube":
            L += [f"- Title: {c.get('title', '')}", f"- Description: {c.get('description', '')}",
                  f"- Tags: {', '.join(c.get('tags') or [])}"]
        else:
            if c.get("title"):
                L.append(f"- Title: {c.get('title')}")
            L.append(f"- Caption: {c.get('text', '')}")
    L += ["", "### Dot's notes", "- (write changes requested here)", ""]
    return "\n".join(L)


# ---------- Notion ----------

POST_PROMPT = """Write a pre-edit script to the Notion page {page}. Do not ask for confirmation; this is pre-approved.
1. Use notion-update-page with command insert_content and position {{"type": "end"}} to append the markdown
   between the markers below EXACTLY as given (do not reword, shorten or reformat it).
2. Use notion-update-page with command update_properties to set "Pre-edit review" to "Pending" and
   "Script version" to "{version}". If its Status is "Idea" or "Ready to film", also set Status to "In review".
Change nothing else on the page. Reply with only DONE or the error.
<<<MARKDOWN
{md}
MARKDOWN>>>"""

CREATE_PROMPT = """In the Notion data source {calendar}, create one page with notion-create-pages
(parent: the data source). Properties: Name = {name}, Status = "In review", Platform = {platforms},
"Pre-edit review" = "Pending", "Script version" = "{version}". Page content: the markdown between the markers,
EXACTLY as given (do not reword, shorten or reformat it). Do not ask for confirmation; this is pre-approved.
Reply with only the new page's URL.
<<<MARKDOWN
{md}
MARKDOWN>>>"""

READ_PROMPT = """Read the Notion page {page} (fetch it, and read its comments with notion-get-comments). Read-only.
Return ONLY one JSON object:
{{"review": "<value of the property Pre-edit review, or null>",
  "version": "<value of the property Script version, or null>",
  "section": "<the full text of the section headed '{heading}' up to the next 'Pre-edit script' heading or
              the end of the page, verbatim>",
  "notes": "<everything written under that section's 'Dot's notes' heading plus any page comments made after
            {since}, verbatim; empty string if none>"}}"""

RECONCILE_PROMPT = """A reviewer approved this pre-edit script for a short video, possibly after correcting it.
ORIGINAL PLAN (JSON, what production wrote):
{plan}
THE APPROVED SCRIPT AS IT NOW READS IN NOTION:
{section}
REVIEWER NOTES:
{notes}

Work out what the reviewer changed. Only these changes can be rendered from this single take: the title,
subtitle, data card lines (or removing it), dropping whole scenes (by scene number), spelling fixes to caption
words, and the post copy per network. Ignore pure formatting differences (bold, escaping, spacing).
Return ONLY one JSON object:
{{"changed": true|false,
  "title": "...", "subtitle": "..." or null, "data_card_lines": [..] or null,
  "drop": [scene numbers to leave out],
  "caption_fixes": [{{"scene": n, "from": "word as written in the plan", "to": "corrected word"}}],
  "copy": {{network: {{...same keys as the plan's copy...}}}},
  "unsupported": ["any requested change that needs something else, e.g. reordering, new footage, B-roll"]}}
Give the final values (unchanged ones copied from the plan)."""

REVISE_PROMPT = """You revise a pre-edit script for a short video after the reviewer asked for changes.
CURRENT PLAN (JSON): {plan}
WHY A NEW VERSION IS NEEDED: {reason}
Allowed changes from this single take: title, subtitle, data card lines (or none), dropping whole scenes (by
number), spelling fixes to caption words, post copy per network. Never invent words the speaker did not say.
Return ONLY one JSON object with the same keys as RECONCILE: changed, title, subtitle, data_card_lines, drop,
caption_fixes [{{"scene": n, "from": "...", "to": "..."}}], copy, unsupported (requests you could not apply)."""


def post_script(cfg: dict, plan: dict, md: str) -> str:
    page = (plan.get("brief") or {}).get("page_url")
    ver = f"v{plan['version']} · {plan['sid']}"
    if page:
        out = run_claude(POST_PROMPT.format(page=page, version=ver, md=md), tools=NOTION_WRITE, timeout=900)
        if "DONE" not in out:
            raise RuntimeError("Notion did not take the script: " + out.strip()[-300:])
        return page
    plats = json.dumps([NET_NAMES.get(n, n) for n in plan.get("networks") or []])
    out = run_claude(CREATE_PROMPT.format(calendar=cfg["notion"]["calendar"], name=json.dumps(plan["title"]),
                                          platforms=plats, version=ver, md=md), tools=NOTION_WRITE, timeout=900)
    m = re.search(r"https://[^\s\"')]*notion\.(?:so|com)[^\s\"')]*", out)
    if not m:
        raise RuntimeError("Notion card not created: " + out.strip()[-300:])
    return m.group(0)


def apply_changes(plan: dict, ch: dict, words: list) -> dict:
    p = dict(plan)
    p["title"] = ch.get("title") or plan["title"]
    p["subtitle"] = ch.get("subtitle") or None
    lines = ch.get("data_card_lines")
    p["data_card"] = ({**(plan.get("data_card") or {}), "lines": lines[:3]} if lines else None)
    valid = {sc["n"] for sc in plan["scenes"]}
    p["drop"] = sorted({int(n) for n in ch.get("drop") or [] if int(n) in valid})
    fixes = {f["i"]: f for f in plan.get("fixes") or []}
    by_n = {sc["n"]: sc for sc in plan["scenes"]}
    for f in ch.get("caption_fixes") or []:
        sc = by_n.get(f.get("scene"))
        if not sc or not f.get("to"):
            continue
        for i in range(sc["words"][0], sc["words"][1] + 1):
            cur = fixes.get(i, {}).get("w") or words[i]["w"]
            if cur.strip(".,?!").lower() == str(f.get("from", "")).strip(".,?!").lower():
                fixes[i] = {"i": i, "w": f["to"]}
                break
    p["fixes"] = sorted(fixes.values(), key=lambda f: f["i"])
    if ch.get("copy"):
        p["copy"] = {n: ch["copy"].get(n) or (plan.get("copy") or {}).get(n) for n in plan.get("networks") or []}
    p["unsupported"] = ch.get("unsupported") or []
    return p


# ---------- stages ----------

def new_scripts(cfg: dict, con: sqlite3.Connection, only: str | None) -> None:
    rows = con.execute("select id, manifest from sources where id not in (select source_id from drafts)"
                       + (" and id = ?" if only else ""), (only,) if only else ()).fetchall()
    posted = 0
    for sid, mpath in rows:
        man = json.loads(Path(mpath).read_text())
        print(f"script {sid} {man['filename']}", flush=True)
        try:
            plan = plan_draft(cfg, sid, man)
            if plan is None:
                con.execute("insert or replace into drafts values (?, 'skipped', null, null, ?, ?)",
                            (sid, now(), json.dumps({"reason": "no speech"})))
                con.commit()
                continue
            post_new_version(cfg, con, sid, man, plan, 1, "first version")
            posted += 1
        except Exception as e:  # noqa: BLE001
            con.execute("insert or replace into drafts values (?, 'failed', null, null, ?, ?)",
                        (sid, now(), json.dumps({"reason": "script: " + str(e)[-400:]})))
            print(f"  FAILED {str(e)[-300:]}")
        con.commit()
    print(f"SCRIPTS_POSTED={posted}")


def post_new_version(cfg: dict, con: sqlite3.Connection, sid: str, man: dict, plan: dict, version: int,
                     note: str) -> None:
    mc = cfg.get("metricool") or {}
    plan["version"] = version
    plan["networks"] = plan.get("networks") or mc.get("networks", ["tiktok"])
    if not plan.get("copy"):
        plan["copy"] = propose_captions(cfg, man, plan["title"], plan["networks"], load_brief(cfg, sid))
    md = to_markdown(cfg, plan)
    page = post_script(cfg, plan, md)
    con.execute("insert or replace into scripts values (?,?,?,?,?,?,?,?)",
                (sid, version, "pending", page, json.dumps(plan), md, now(), note))
    if not con.execute("select 1 from drafts where source_id = ?", (sid,)).fetchone():
        con.execute("insert into drafts values (?, 'script', ?, null, ?, null)", (sid, plan["title"], now()))
    (cfg["data"] / "drafts" / sid).mkdir(parents=True, exist_ok=True)
    (cfg["data"] / "drafts" / sid / f"script-v{version}.md").write_text(md)
    print(f"  posted script v{version} → {page}")


def check_scripts(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None, only: str | None) -> None:
    rows = con.execute("select s.source_id, s.version, s.page_url, s.plan, s.updated_at, src.manifest from scripts s "
                       "join sources src on src.id = s.source_id where s.status = 'pending'"
                       + (" and s.source_id = ?" if only else ""), (only,) if only else ()).fetchall()
    rendered = revised = held = 0
    for sid, version, page, plan_s, since, mpath in rows:
        plan, man = json.loads(plan_s), json.loads(Path(mpath).read_text())
        try:
            r = json_in(run_claude(READ_PROMPT.format(page=page, heading=heading(plan), since=since),
                                   tools=NOTION_READ, timeout=600))
        except Exception as e:  # noqa: BLE001
            print(f"{sid}: could not read Notion ({str(e)[-200:]}); will retry")
            continue
        review, ver = (r.get("review") or "").strip(), (r.get("version") or "")
        same = ver.strip().startswith(f"v{version} ") or ver.strip() == f"v{version}"
        words = (man.get("transcript") or {}).get("words") or []
        if review == "Approved" and same:
            ch = json_in(run_claude(RECONCILE_PROMPT.format(plan=json.dumps(plan, ensure_ascii=False),
                                                            section=r.get("section") or "", notes=r.get("notes") or "")))
            final = apply_changes(plan, ch, words) if ch.get("changed") else dict(plan)
            if final.get("unsupported"):
                con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                            ("approved with changes production can't make: " + "; ".join(final["unsupported"]), now(), sid))
                held += 1
                print(f"{sid}: HELD approved v{version} asks for {final['unsupported']}")
                con.commit()
                continue
            final["approved"] = True
            print(f"{sid}: v{version} approved" + (" with corrections" if ch.get("changed") else "") + " — rendering", flush=True)
            try:
                res = render_plan(cfg, sid, man, final, False, ready_dir)
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED render {str(e)[-300:]}")
                continue
            con.execute("update drafts set status = 'ready', title = ?, output = ?, meta = ? where source_id = ?",
                        (res["title"], res["output"], json.dumps(res), sid))
            con.execute("update scripts set status = 'rendered', plan = ?, updated_at = ? where source_id = ?",
                        (json.dumps(final), now(), sid))
            con.commit()
            rendered += 1
            print(f"{sid}: rendered {Path(res['output']).name}")
            pub = con.execute("select status from publish where source_id = ?", (sid,)).fetchone() \
                if con.execute("select name from sqlite_master where name='publish'").fetchone() else None
            if pub and pub[0] == "draft" and ready_dir:  # already in Metricool: swap the video in place
                from revise import swap_into_metricool
                swap_into_metricool(cfg, con, sid, res, ready_dir)
        elif review == "Changes requested" and same:
            reason = (r.get("notes") or "").strip() or "the reviewer asked for changes without notes"
            ch = json_in(run_claude(REVISE_PROMPT.format(plan=json.dumps(plan, ensure_ascii=False), reason=reason)))
            nxt = apply_changes(plan, ch, words)
            nxt["flags"] = list(plan.get("flags") or []) + [f"v{version + 1} addresses: {reason[:300]}"] + \
                [f"Not possible from this take: {u}" for u in nxt.get("unsupported") or []]
            post_new_version(cfg, con, sid, man, nxt, version + 1, reason[:500])
            revised += 1
        con.commit()
    print(f"RENDERED={rendered}\nREVISED={revised}\nHELD={held}")


def new_version_for(cfg: dict, con: sqlite3.Connection, sid: str, reason: str) -> None:
    """A rendered draft whose brief changed: write the next script version (re-planned from the new brief)."""
    row = con.execute("select manifest from sources where id = ?", (sid,)).fetchone()
    man = json.loads(Path(row[0]).read_text())
    prev = con.execute("select version from scripts where source_id = ?", (sid,)).fetchone()
    plan = plan_draft(cfg, sid, man)  # the brief was just refreshed by the caller
    plan["flags"] = [f"New version because: {reason}"] + plan["flags"]
    post_new_version(cfg, con, sid, man, plan, (prev[0] if prev else 0) + 1, reason)
    con.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["new", "check", "version", "show"])
    ap.add_argument("sid", nargs="?")
    ap.add_argument("--only")
    ap.add_argument("--ready-dir", type=Path)
    ap.add_argument("--reason", default="manual request")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if not (cfg.get("notion") or {}).get("calendar"):
        sys.exit("no notion.calendar in pipeline.json: the pre-edit approval step needs it")
    con = db(cfg)
    table(con)
    if a.cmd == "new":
        new_scripts(cfg, con, a.only)
    elif a.cmd == "check":
        check_scripts(cfg, con, a.ready_dir, a.only)
    elif a.cmd == "version":
        new_version_for(cfg, con, a.sid, a.reason)
    elif a.cmd == "show":
        man = json.loads(Path(con.execute("select manifest from sources where id = ?", (a.sid,)).fetchone()[0]).read_text())
        plan = plan_draft(cfg, a.sid, man)
        plan["version"], plan["networks"] = 0, (cfg.get("metricool") or {}).get("networks", ["tiktok"])
        plan["copy"] = propose_captions(cfg, man, plan["title"], plan["networks"], load_brief(cfg, a.sid))
        print(to_markdown(cfg, plan))
        (cfg["data"] / "drafts" / a.sid / "plan-preview.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Sync production with the shared Notion "Production log" and with Metricool, so nothing between the reviewer
(e.g. Dot), the creator and this machine gets lost.

Each run (engine/watch.sh calls it; every step is cheap when there's nothing to do):
  1. flush:     send queued log rows and card updates (engine/logbook.py outbox) to Notion
  2. inbox:     read Open log rows addressed to production, replies to production's questions, and each card's
                "Publish decision"; act on them and log what was done
                  - reply to a Held row → the reply is added to the reviewer notes and the script is checked again
                  - question to production → answered from this machine's records (or passed to the creator)
                  - Publish decision Schedule + Publish time → every Metricool entry of the post is scheduled then
                  - Publish decision Hold / Bank → its scheduled Metricool entries go back to unpublished drafts
  3. metricool: compare Metricool with the last snapshot; changes production didn't make (someone else rescheduled,
                split, deleted or edited a post) and newly published posts are logged and put on the card
Usage: python3 engine/sync.py <pipeline> [--force]   (--force: run steps 2 and 3 now, ignoring their intervals)
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402
from logbook import card_for, emit  # noqa: E402
from publish import LOOKUP_FAILED, PLANNER_LOOKBACK_DAYS, json_in, run_claude  # noqa: E402

NOTION_W = "mcp__claude_ai_Notion__notion-create-pages,mcp__claude_ai_Notion__notion-update-page"
NOTION_Q = "mcp__claude_ai_Notion__notion-query-data-sources,mcp__claude_ai_Notion__notion-fetch"
MC = "mcp__metricool__getScheduledPosts,mcp__metricool__updateScheduledPost"
INBOX_EVERY_MIN, METRICOOL_EVERY_MIN = 10, 15


def iso_day(offset: int) -> str:
    """Start of the day `offset` days from today, with this machine's UTC offset (Metricool requires one)."""
    d = (datetime.now() + timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.astimezone().isoformat(timespec="seconds")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def due(cfg: dict, name: str, minutes: int, force: bool) -> bool:
    stamp = cfg["data"] / f".sync-{name}"
    if not force and stamp.exists() and datetime.now().timestamp() - stamp.stat().st_mtime < minutes * 60:
        return False
    stamp.touch()
    return True


def page_id(url: str | None) -> str:
    m = re.search(r"([0-9a-f]{32})", (url or "").replace("-", ""))
    return m.group(1) if m else ""


from logbook import queue_update  # noqa: E402,F401 (shared with publish/revise)


# ---------- 1. flush ----------
FLUSH_PROMPT = """Write these items to Notion. Do not ask for confirmation; this is pre-approved and expected.
A) Create one page per row in data source {log} with ONE notion-create-pages call (parent data_source_id {log_id}).
   Properties per row: "Entry" = entry, "Who" = "Production", "For" = for, "Type" = type, "Status" = status,
   "Details" = details, "Ref" = ref, and "Card" = [card] only when card is not null.
   Rows: {rows}
B) For each item in this list, call notion-update-page (update_properties) on "page" with exactly "props":
   {updates}
Skip A or B when its list is empty. Reply with only JSON: {{"created": <pages created>, "updated": <pages updated>, "errors": ["..."]}}"""


def flush(cfg: dict) -> None:
    box = cfg["data"] / "outbox.jsonl"
    if not box.exists() or not box.read_text().strip():
        return
    items = [json.loads(x) for x in box.read_text().splitlines() if x.strip()]
    rows = [i for i in items if "update" not in i]
    updates = [{"page": i["update"], "props": i["props"]} for i in items if "update" in i]
    for r in rows:  # the card's Production status follows the latest row that sets it
        if r.get("prod_status") and r.get("card"):
            updates.append({"page": r["card"], "props": {"Production status": r["prod_status"]}})
    log = cfg["notion"]["log"]
    out = run_claude(FLUSH_PROMPT.format(log=log, log_id=log.split("//")[-1], rows=json.dumps(
        [{k: r.get(k) for k in ("entry", "for", "type", "status", "details", "ref", "card")} for r in rows],
        ensure_ascii=False), updates=json.dumps(updates, ensure_ascii=False)), tools=NOTION_W, timeout=900)
    res = json_in(out)
    if res.get("created", 0) < len(rows):
        print(f"log flush incomplete ({res}); will retry")
        return
    with open(cfg["data"] / "outbox-sent.jsonl", "a") as f:
        f.write("".join(json.dumps(dict(i, sent=now()), ensure_ascii=False) + "\n" for i in items))
    box.write_text("")
    print(f"log: {len(rows)} row(s), {len(updates)} card update(s) sent" + (f"; errors {res['errors']}" if res.get("errors") else ""))


# ---------- 2. inbox ----------
READ_PROMPT = """Read-only. Make exactly two notion-query-data-sources calls in VIEW mode (the only mode not limited by
Notion's query quota), then reply with only one JSON object {{"log": [rows of call 1], "decisions": [rows of call 2]}},
every row copied exactly as returned (if a call reports has_more, call again with its next_cursor and add those rows).
1) {{"data": {{"mode": "view", "view_url": "{log_view}", "filter_properties": "all"}}}}
2) {{"data": {{"mode": "view", "view_url": "{cal_view}", "filter_properties": "all"}}}}
If a call fails, reply {{"error": "<the error>"}}."""

ANSWER_PROMPT = """You are production (the video pipeline on the creator's Mac) answering a message in the shared
production log. Answer factually from these records only; never invent. If it needs a decision only the creator can
make, or you can't tell from the records, start the answer with NEEDS_OSE and say what is needed.
Message ({who}, {kind}): {entry}
{details}
Production records (posts, scripts, Metricool entries; JSON): {records}
Recent production log lines: {log_tail}
Reply with only the answer text (2-6 short sentences)."""


def ref_for_card(con: sqlite3.Connection, card: str) -> list[str]:
    pid = page_id(card)
    return [sid for sid, url in con.execute("select source_id, page_url from scripts where page_url is not null")
            if page_id(url) == pid] if pid else []


def entries(meta: dict) -> dict:
    m = meta.get("metricool") or {}
    return m if meta.get("per_network") else ({"all": m} if m.get("uuid") else {})


SCHEDULE_PROMPT = """In Metricool brand {brand} (timezone {tz}) call getScheduledPosts from {start} to {end} and find the
post whose uuid is "{uuid}". If getScheduledPosts is not available or returns an error, call no other tool and reply
LOOKUP_FAILED. If there is none, or it is already published, call no other tool and reply NOT_FOUND.
Otherwise call updateScheduledPost exactly once for it with its full original info unchanged (text, providers, media,
and the network data object of each network in providers, exactly as returned; leave out data objects of networks not
in providers, e.g. empty twitterData/instagramData), except: {change}. This change is pre-approved; don't ask.
Reply with only JSON: {{"uuid": "...", "id": "<new id>", "date": "<publicationDate.dateTime>", "draft": true|false}}"""


def set_schedule(cfg: dict, uuid: str, when: datetime | None) -> dict:
    """when: schedule to publish then; None: back to an unpublished draft (date kept, or tomorrow if it has passed)."""
    mc = cfg["metricool"]
    tz = mc.get("timezone", "America/New_York")
    if when:
        change = (f'"draft": false, "autoPublish": true, publicationDate {{"dateTime": "{when:%Y-%m-%dT%H:%M:%S}", '
                  f'"timezone": "{tz}"}}')
    else:
        later = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
        change = (f'"draft": true, "autoPublish": false; keep publicationDate unless it is in the past, then use '
                  f'{{"dateTime": "{later}", "timezone": "{tz}"}}')
    out = run_claude(SCHEDULE_PROMPT.format(brand=mc["brand_id"], tz=tz, uuid=uuid, change=change,
                                            start=iso_day(-PLANNER_LOOKBACK_DAYS),
                                            end=iso_day(90)),
                     tools=MC, timeout=600)
    if LOOKUP_FAILED in out:
        print(f"metricool: could not read the planner for {uuid}; will retry")
        return {"status": "failed"}
    return {"status": "not_found"} if "NOT_FOUND" in out else dict(json_in(out), status="ok")


SIGNOFF_PROMPT = """Read the Notion page {card} (fetch it, and read its comments with notion-get-comments). Read-only.
Find where the reviewer recorded that {who} approved the FINISHED RENDER for release: render v{version}, file
"{file}" (or a clearly identified batch that includes this render). It must be about the finished video itself. These do
NOT count: approving a pre-edit script, an editorial review, silence, a placeholder date, or approval of an earlier
render or version. Never infer it. Reply with only JSON: {{"approved": "<the exact sentence, verbatim>" or null}}"""


def creator_signed_off(cfg: dict, con: sqlite3.Connection, ref: str, card: str, meta: dict) -> str | None:
    """The card's recorded sign-off on this post's current render, or None. Only when the pipeline asks for it
    (pipeline.json "approval": {"render_signoff": true}); otherwise any Schedule decision stands."""
    if not (cfg.get("approval") or {}).get("render_signoff"):
        return "not required"
    from logbook import render_of
    r = meta.get("render") or render_of(con, ref)
    out = run_claude(SIGNOFF_PROMPT.format(card=card, who=cfg.get("speaker") or "the creator",
                                           version=r.get("version"), file=r.get("file")),
                     tools=NOTION_Q + ",mcp__claude_ai_Notion__notion-get-comments", timeout=300)
    return (json_in(out).get("approved") or "").strip() or None


def apply_decision(cfg: dict, con: sqlite3.Connection, d: dict, snap: dict) -> None:
    decision, when_s = d.get("Publish decision"), d.get("date:Publish time:start")
    key = f"{decision}|{when_s or ''}"
    for ref in ref_for_card(con, d["url"]):
        row = con.execute("select status, meta from publish where source_id = ?", (ref,)).fetchone()
        meta = json.loads(row[1] or "{}") if row else {}
        if meta.get("decision_applied") == key:
            continue
        card = d["url"].split("?")[0]
        if not row:  # not rendered / not in Metricool yet
            if decision == "Bank":
                con.execute("update scripts set status = 'held', note = 'banked via Publish decision' where source_id = ? "
                            "and status = 'pending'", (ref,))
                emit(cfg, ref, "Banked", f"Banked: {d.get('Name')}", "Publish decision = Bank; nothing renders.",
                     card=card, prod_status="Banked")
            elif decision == "Schedule":
                emit(cfg, ref, "Note", f"Schedule noted: {d.get('Name')}", "Not rendered yet. Once it is in Metricool "
                     f"it is scheduled for {when_s}"
                     + (", after the creator's sign-off on the finished render is recorded on the card."
                        if (cfg.get("approval") or {}).get("render_signoff") else "."), card=card)
            con.execute("insert or replace into publish values (?, 'pending', ?, ?)",
                        (ref, now(), json.dumps({"decision_applied": key})))
            continue
        ents = entries(meta)
        if decision == "Schedule" and not when_s:
            emit(cfg, ref, "Question", f"Need a Publish time: {d.get('Name')}", "Publish decision is Schedule but "
                 "Publish time is empty. Set a date and time (ET).", card=card, status="Open", for_="Dot")
            meta["decision_applied"] = key
        elif decision == "Schedule" and (row[0] or "") != "scheduled" \
                and not creator_signed_off(cfg, con, ref, card, meta):
            # Release needs the creator's sign-off on this exact finished render, recorded on the card (already
            # scheduled posts keep their approval). Ask once per decision; check again every sync.
            from logbook import render_of
            r = meta.get("render") or render_of(con, ref)
            print(f"{ref}: Schedule set, but no sign-off on render v{r.get('version')} recorded on the card; not scheduled")
            if meta.get("signoff_asked") != key:
                who = cfg.get("speaker") or "the creator"
                emit(cfg, ref, "Question", f"Waiting for {who}'s sign-off: {d.get('Name')}",
                     f"Publish decision is Schedule for {when_s}, but the card doesn't record {who}'s approval of the "
                     f"finished render v{r.get('version')} ({r.get('file')}). Production schedules nothing until it does. "
                     f"Record it on the card (for example \"{who} approved render v{r.get('version')}\") and production "
                     "schedules on the next sync.", card=card, status="Open", for_="Dot")
                meta["signoff_asked"] = key
        elif decision == "Schedule":
            when = datetime.fromisoformat(when_s.replace("Z", "+00:00"))
            if when.tzinfo:
                when = when.astimezone().replace(tzinfo=None)
            want = [n for n, e in ents.items() if e.get("uuid")]
            done = [n for n in want if set_schedule(cfg, ents[n]["uuid"], when)["status"] == "ok"]
            for n in done:
                snap.get(ents[n]["uuid"], {}).update({"date": f"{when:%Y-%m-%dT%H:%M:%S}", "draft": False})
            if want and len(done) == len(want):
                con.execute("update publish set status = 'scheduled' where source_id = ?", (ref,))
                emit(cfg, ref, "Scheduled", f"Scheduled {when:%a %b %d %I:%M %p}: {d.get('Name')}",
                     f"Metricool entries scheduled: {', '.join(done)}.", card=card, prod_status="Scheduled")
                meta["decision_applied"] = key
            else:  # never report "scheduled" for what isn't: say so once, and retry on the next sync
                missing = [n for n in want if n not in done]
                print(f"{ref}: could not schedule {', '.join(missing) or 'any entry (none recorded)'}; will retry")
                if meta.get("schedule_problem") != key:
                    emit(cfg, ref, "Held", f"Not scheduled yet: {d.get('Name')}",
                         f"Publish decision is Schedule for {when:%a %b %d %I:%M %p}, but production couldn't schedule "
                         f"{', '.join(missing) or 'any Metricool entry (none recorded for this post)'}"
                         + (f" (scheduled: {', '.join(done)})" if done else "") + ". It retries every sync; reply here "
                         "if the drafts were changed or recreated.", card=card, status="Open", for_="Dot")
                    meta["schedule_problem"] = key
        else:  # Hold / Bank
            done = []
            for n, e in ents.items():
                if e.get("uuid") and not snap.get(e["uuid"], {}).get("draft", True):
                    if set_schedule(cfg, e["uuid"], None)["status"] == "ok":
                        done.append(n)
                        snap.get(e["uuid"], {}).update({"draft": True})
            con.execute("update publish set status = 'draft' where source_id = ?", (ref,))
            emit(cfg, ref, "Unscheduled" if done else ("Banked" if decision == "Bank" else "Held"),
                 f"{decision}: {d.get('Name')}", (f"Back to unpublished drafts: {', '.join(done)}." if done
                                                  else "Nothing was scheduled; drafts stay unpublished."),
                 card=card, prod_status="Banked" if decision == "Bank" else "Held")
            meta["decision_applied"] = key
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        con.commit()


def records(con: sqlite3.Connection) -> str:
    rec = {"scripts": [dict(zip(("ref", "version", "status", "note", "card"), r)) for r in con.execute(
               "select source_id, version, status, substr(coalesce(note,''),1,300), page_url from scripts "
               "order by updated_at desc limit 15")],
           "publish": [{"ref": r[0], "status": r[1], "metricool": {n: {k: e.get(k) for k in ("uuid", "plannerUrl")}
                                                                   for n, e in entries(json.loads(r[2] or "{}")).items()}}
                       for r in con.execute("select source_id, status, meta from publish order by rowid desc limit 15")]}
    return json.dumps(rec, ensure_ascii=False)[:9000]


def inbox(cfg: dict, con: sqlite3.Connection, snap: dict) -> None:
    res = json_in(run_claude(READ_PROMPT.format(log_view=cfg["notion"]["log_open_view"],
                                                cal_view=cfg["notion"]["decisions_view"]),
                             tools=NOTION_Q, timeout=600))
    if res.get("error"):
        print(f"log: could not read Notion ({str(res['error'])[:200]}); will retry")
        (cfg["data"] / ".sync-inbox").unlink(missing_ok=True)
        return
    rows = [r for r in res.get("log") or [] if (r.get("Who") != "Production" and r.get("For") in ("Production", "Everyone"))
            or (r.get("Who") == "Production" and (r.get("Reply") or "").strip())]
    for d in res.get("decisions") or []:  # rows mode returns the date as "Publish time"
        d.setdefault("date:Publish time:start", d.get("Publish time"))
    for r in rows:
        r["Entry"] = (r.get("Entry") or "").replace("\\[", "[").replace("\\]", "]")
    for r in rows:
        ref = (r.get("Ref") or "").strip()
        if r.get("Who") == "Production":  # someone answered production's question
            base, ctag = (ref.split("#")[0], f"-{ref.split('#')[1]}") if "#" in ref else (ref, "")
            if ref and con.execute("select 1 from scripts where source_id = ? and status = 'held'", (ref,)).fetchone():
                (cfg["data"] / "drafts" / base).mkdir(parents=True, exist_ok=True)
                with open(cfg["data"] / "drafts" / base / f"reply{ctag}.txt", "a") as f:
                    f.write(r["Reply"].strip() + "\n")
                con.execute("update scripts set status = 'pending' where source_id = ?", (ref,))
                con.commit()
                note = "Picked up: the script is checked again with this answer."
            else:
                note = "Noted."
            queue_update(cfg, r["url"], {"Status": "Done", "Reply": f"{r['Reply']}\n— production: {note}"})
            print(f"log: reply on {ref or r.get('Entry')} picked up")
        else:  # a question, decision or note for production
            tail = (cfg["data"] / "watch.log").read_text()[-3000:] if (cfg["data"] / "watch.log").exists() else ""
            ans = run_claude(ANSWER_PROMPT.format(who=r.get("Who"), kind=r.get("Type"), entry=r.get("Entry"),
                                                  details=r.get("Details") or "", records=records(con), log_tail=tail),
                             timeout=300).strip()
            if ans.startswith("NEEDS_OSE"):
                queue_update(cfg, r["url"], {"For": "Ose", "Reply": "Production: " + ans[9:].strip(" :")})
                print(f"log: '{r.get('Entry')}' passed to Ose")
            else:
                queue_update(cfg, r["url"], {"Status": "Done", "Reply": "Production: " + ans})
                print(f"log: answered '{r.get('Entry')}'")
    for d in res.get("decisions") or []:
        apply_decision(cfg, con, d, snap)


# ---------- 3. metricool ----------
LIST_PROMPT = """Read-only. Call the Metricool tool getScheduledPosts once for brand {brand} from {start} to {end},
timezone {tz}. Reply with the tool's result copied exactly, character for character, and nothing else."""


def condense(raw: list) -> list:
    """Metricool posts → the fields sync compares (parsed here, never summarized by a model)."""
    out = []
    for p in raw:
        st = {}
        for pr in p.get("providers") or []:
            s = str(pr.get("status") or "")
            if s == "AWAITING_CONFIRMATION" and str(pr.get("detailedStatus") or "").startswith("Published"):
                s = "PUBLISHED"
            st[pr.get("network")] = {"status": s, "url": pr.get("publicUrl")}
        out.append({"uuid": str(p.get("uuid")), "id": p.get("id"), "date": (p.get("publicationDate") or {}).get("dateTime"),
                    "draft": bool(p.get("draft")), "autoPublish": p.get("autoPublish"), "networks": st,
                    "media": (p.get("media") or [None])[0],
                    "title": (p.get("tiktokData") or {}).get("title") or (p.get("youtubeData") or {}).get("title"),
                    "text": (p.get("text") or "")[:80]})
    return out


def metricool(cfg: dict, con: sqlite3.Connection, snap: dict) -> dict:
    mc = cfg["metricool"]
    tz = mc.get("timezone", "America/New_York")
    out = run_claude(LIST_PROMPT.format(brand=mc["brand_id"], tz=tz,
                                        start=iso_day(-PLANNER_LOOKBACK_DAYS),
                                        end=iso_day(60)),
                     tools="mcp__metricool__getScheduledPosts", timeout=600)
    try:
        raw = json.loads(out[out.index("{"):out.rindex("}") + 1])["data"]
    except (ValueError, KeyError):
        print("metricool: could not read the planner; will retry")
        return snap
    posts = {p["uuid"]: p for p in condense(raw) if p.get("uuid")}
    owner, media_ref = {}, {}  # uuid -> post ref, media -> post ref
    for ref, meta_s in con.execute("select source_id, meta from publish"):
        for n, e in entries(json.loads(meta_s or "{}")).items():
            if e.get("uuid"):
                owner[str(e["uuid"])] = ref
                if snap.get(str(e["uuid"]), {}).get("media"):
                    media_ref[snap[str(e["uuid"])]["media"]] = ref
    first = not snap
    for u, p in posts.items():
        ref = owner.get(u) or media_ref.get(p.get("media")) or ""
        card = card_for(con, ref) if ref else None
        old = snap.get(u)
        what = f"{p.get('title') or p.get('text')!s} ({', '.join(p.get('networks') or {})})"
        recent = datetime.fromisoformat(p.get("date") or "2000-01-01T00:00:00") > datetime.now() - timedelta(days=3)
        if not first and old is None and u not in owner and (p.get("draft") or recent):
            emit(cfg, ref or "unknown", "Changed outside pipeline", f"New Metricool entry made outside production: {what}",
                 f"{'Draft' if p.get('draft') else 'Scheduled'} for {p.get('date')}. uuid {u}.", card=card,
                 prod_status="Changed outside pipeline" if card else None)
            if ref:  # adopt it so later changes are tracked against this post
                row = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
                meta = json.loads(row[0] or "{}")
                if meta.get("per_network"):
                    meta["metricool"][f"{'+'.join(p.get('networks') or {})}*{u[-4:]}"] = {"uuid": u}
                    con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        elif old and (old.get("date") != p.get("date") or old.get("draft") != p.get("draft")
                      or old.get("text") != p.get("text")):
            emit(cfg, ref or "unknown", "Changed outside pipeline", f"Metricool entry changed outside production: {what}",
                 f"Was {'draft' if old.get('draft') else 'scheduled'} {old.get('date')}; now "
                 f"{'draft' if p.get('draft') else 'scheduled'} {p.get('date')}"
                 + ("; text edited" if old.get("text") != p.get("text") else "") + f". uuid {u}.", card=card,
                 prod_status="Changed outside pipeline" if card else None)
        for n, s in (p.get("networks") or {}).items():
            was = ((old or {}).get("networks") or {}).get(n, {}).get("status")
            if str(s.get("status")).upper() == "PUBLISHED" and str(was).upper() != "PUBLISHED" and not first:
                emit(cfg, ref or "unknown", "Published", f"Published on {n}: {p.get('title') or p.get('text')}",
                     s.get("url") or "", card=card, prod_status="Published")
                if card and s.get("url"):
                    queue_update(cfg, card, {"Published post": s["url"]})
                if ref:
                    con.execute("update publish set status = 'published' where source_id = ?", (ref,))
    for u, old in snap.items():
        if u not in posts and not first and not any(str(s.get("status")).upper() == "PUBLISHED"
                                                    for s in (old.get("networks") or {}).values()):
            when = datetime.fromisoformat(old.get("date") or "2000-01-01T00:00:00")
            ref = owner.get(u, "")
            if not old.get("draft") and when <= datetime.now():  # went out on time, then left the planner list
                emit(cfg, ref or "unknown", "Published", f"Went out (left Metricool after its time): {old.get('title')}",
                     f"Was scheduled for {old.get('date')} on {', '.join(old.get('networks') or {})}; Metricool no longer "
                     f"lists it. Check the platform to confirm. uuid {u}.", card=card_for(con, ref) if ref else None,
                     prod_status="Published" if ref else None)
            elif old.get("draft") or when > datetime.now() - timedelta(days=PLANNER_LOOKBACK_DAYS):
                emit(cfg, ref or "unknown", "Changed outside pipeline", f"Metricool entry deleted: {old.get('title')}",
                     f"It was {'a draft' if old.get('draft') else 'scheduled'} for {old.get('date')}. uuid {u}.",
                     card=card_for(con, ref) if ref else None)
    clear_posted(cfg, con, posts, snap)
    con.commit()
    return {u: {k: p.get(k) for k in ("date", "draft", "networks", "media", "title", "text")} for u, p in posts.items()}


def went_out(u: str, posts: dict, snap: dict) -> bool:
    """Has this Metricool entry gone live on every network it was for?"""
    p = posts.get(u)
    if p:
        nets = (p.get("networks") or {}).values()
        return bool(nets) and all(str(s.get("status")).upper() == "PUBLISHED" for s in nets)
    old = snap.get(u)  # left the planner list: out if it had published, or was scheduled and its time passed
    if not old:
        return False
    if any(str(s.get("status")).upper() == "PUBLISHED" for s in (old.get("networks") or {}).values()):
        return True
    return not old.get("draft") and datetime.fromisoformat(old.get("date") or "2999-01-01T00:00:00") <= datetime.now()


def clear_posted(cfg: dict, con: sqlite3.Connection, posts: dict, snap: dict) -> None:
    """Remove a post's files from the Drive ready folder once ALL its Metricool entries have gone live, so the folder
    only holds work still waiting. Metricool keeps its own copy; Drive keeps deleted files in its trash for 30 days."""
    from autoedit import remove_previous
    from common import ready_dir
    rdir = ready_dir(cfg)
    if not rdir:
        return
    for ref, meta_s in con.execute("select source_id, meta from publish where status = 'published'").fetchall():
        meta = json.loads(meta_s or "{}")
        uuids = [str(e["uuid"]) for e in entries(meta).values() if e.get("uuid")]
        if meta.get("ready_cleared") or not uuids or not all(went_out(u, posts, snap) for u in uuids):
            continue
        out = (con.execute("select output from drafts where source_id = ?", (ref,)).fetchone() or [None])[0]
        tag = Path(out).stem.rsplit("_", 1)[-1] if out else ""
        gone = remove_previous(tag, "__keep_none__", rdir) if tag else []
        meta["ready_cleared"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        if gone:
            print(f"{ref}: live everywhere; removed from the ready folder: {', '.join(gone)}")
            emit(cfg, ref, "Note", f"Removed from the Drive ready folder after it went live: {', '.join(gone)[:120]}",
                 "Every Metricool entry of this post is published. Metricool keeps its own copy; the Drive files are in "
                 "Drive's trash for 30 days.", card=card_for(con, ref))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if not (cfg.get("notion") or {}).get("log"):
        return
    con = sqlite3.connect(cfg["data"] / "studio.db")
    snap_p = cfg["data"] / "metricool-snapshot.json"
    snap = json.loads(snap_p.read_text()) if snap_p.exists() else {}
    try:
        if (cfg.get("metricool") or {}).get("brand_id") and due(cfg, "metricool", METRICOOL_EVERY_MIN, a.force):
            snap = metricool(cfg, con, snap)  # first, so decisions act on Metricool as it is now
        if due(cfg, "inbox", INBOX_EVERY_MIN, a.force):
            inbox(cfg, con, snap)
    except Exception as e:  # noqa: BLE001
        print(f"sync FAILED {str(e)[-300:]}")
    snap_p.write_text(json.dumps(snap, indent=1, ensure_ascii=False))
    try:
        flush(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"log flush FAILED {str(e)[-300:]}; will retry")


if __name__ == "__main__":
    main()

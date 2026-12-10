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
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402
from logbook import card_for, emit  # noqa: E402
from release import SPACING_H, read_planner, release, set_schedule  # noqa: E402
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

ANSWER_PROMPT = """You are production (the video pipeline on the creator's Mac) replying to a message in the shared
production log. You report FACTS from these records only (render and draft IDs, versions, file names, timestamps,
what succeeded or failed); never invent, never decide. Say plainly what the records don't show.
Classify the message:
- "facts": it only asks what happened or what the state is, and the records fully answer it.
- "unknown": it asks for facts the records don't fully show (someone still needs to find out).
- "request": it asks production to DO something (a new version, a fix, a re-render). Production acts through the
  card (Changes requested, versions), never from this log row: report what the records show about it so far.
- "decision": it needs a choice by a person (editorial, approval, release, scheduling, anything for Ose or the
  reviewer). Give the relevant facts, decide nothing, and say whose decision it is: "Ose" for the creator's own
  approval, sign-off, health or personal facts; otherwise "Dot".
Message ({who}, {kind}): {entry}
{details}
Production records (posts, scripts, Metricool entries; JSON): {records}
Recent production log lines: {log_tail}
Reply with only JSON: {{"kind": "facts|unknown|request|decision", "answer": "2-6 short factual sentences",
"decision_for": "Ose|Dot|null"}}"""


def ref_for_card(con: sqlite3.Connection, card: str) -> list[str]:
    pid = page_id(card)
    return [sid for sid, url in con.execute("select source_id, page_url from scripts where page_url is not null")
            if page_id(url) == pid] if pid else []


def entries(meta: dict) -> dict:
    m = meta.get("metricool") or {}
    return m if meta.get("per_network") else ({"all": m} if m.get("uuid") else {})


def schedule_post(cfg: dict, con: sqlite3.Connection, ref: str, card: str, d: dict, meta: dict, key: str,
                  snap: dict) -> None:
    """Carry out Schedule only through the release checks (engine/release.py). Problems are reported once per
    decision and problem; production retries every sync while the approved time is ahead."""
    if not (cfg.get("approval") or {}).get("render_signoff"):
        print(f"{ref}: release checks need \"approval\": {{\"render_signoff\": true}} in pipeline.json; not scheduled")
        return
    r = release(cfg, con, ref, card, d, meta)
    when = r["when"]
    for n, st in r["nets"].items():
        u = str(((meta.get("metricool") or {}).get(n) if meta.get("per_network") else meta.get("metricool") or {})
                .get("uuid"))
        if st == "queued" and when:
            snap.get(u, {}).update({"date": f"{when:%Y-%m-%dT%H:%M:%S}", "draft": False})
    meta.setdefault("release", {})[key] = {"state": r["state"], "nets": r["nets"], "at": now()}
    if r["state"] == "scheduled":
        con.execute("update publish set status = 'scheduled' where source_id = ?", (ref,))
        emit(cfg, ref, "Scheduled", f"Scheduled {when:%a %b %d %I:%M %p}: {d.get('Name')}",
             f"Every check passed (sign-off on render v{meta['render'].get('version')}, Drive file, video fingerprint, "
             f"copy, time). Verified queued in Metricool: {', '.join(r['nets'])}.", card=card, prod_status="Scheduled")
        meta["decision_applied"] = key
        return
    print(f"{ref}: not scheduled ({r['state']}): {'; '.join(r['problems'])[:400]}")
    sig = key + "|" + hashlib.sha1("|".join(r["problems"]).encode()).hexdigest()[:8]
    if meta.get("release_reported") == sig:
        return
    meta["release_reported"] = sig
    if r["state"] == "expired":
        emit(cfg, ref, "Question", f"Need a new Publish time: {d.get('Name')}",
             "Not scheduled: " + "; ".join(r["problems"]) + ". Production never moves a slot on its own. Set a new "
             "Publish time on the card once Ose has approved it.", card=card, status="Open", for_="Dot")
    elif r["state"] == "spacing":  # an editorial call for Dot, not a failure: Dot clears it or picks another time
        meta["spacing_asked"] = r["spacing"]["sig"]
        emit(cfg, ref, "Question", f"Check spacing: {d.get('Name')}",
             f"Every release check passed, but on the same platform a closely related post is under {SPACING_H} hours "
             f"from {when:%a %b %d %I:%M %p}, with no other post between them:\n- "
             + "\n- ".join(f"{m['net']}: \"{m['title']}\" at {m['date']} ({m['gap_h']} h away). Topic {m['verdict']}: "
                           f"{m['why']}" for m in r["spacing"]["matches"])
             + "\nNothing was written to Metricool. Reply \"Spacing OK\" here to release at this time, or set a new "
               "Publish time on the card.", card=card, status="Open", for_="Dot")
    elif r["state"] == "partial":
        emit(cfg, ref, "Held", f"Partly scheduled: {d.get('Name')}",
             f"Queued at {when:%a %b %d %I:%M %p}: {', '.join(n for n, s in r['nets'].items() if s == 'queued') or 'none'}. "
             "Not verified: " + "; ".join(r["problems"]) + ". Production retries only the missing ones while the time "
             "is ahead, and never duplicates an entry.", card=card, status="Open", for_="Dot")
    else:
        size_q = any(p.startswith("SIZE CONFLICT") for p in r["problems"])  # only Ose can say which weight is right
        emit(cfg, ref, "Held", f"Not scheduled, release checks failed: {d.get('Name')}",
             "Nothing was written to Metricool. What failed:\n- " + "\n- ".join(r["problems"]) + "\nProduction checks "
             "again every sync and schedules once all of these pass.", card=card, status="Open",
             for_="Ose" if size_q else "Dot")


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
        elif decision == "Schedule" and (row[0] or "") != "scheduled":
            schedule_post(cfg, con, ref, card, d, meta, key, snap)
        elif decision == "Schedule":
            meta["decision_applied"] = key  # already scheduled: nothing to do
        else:  # Hold / Bank
            queued = [n for n, e in ents.items() if e.get("uuid") and not snap.get(str(e["uuid"]), {}).get("draft", True)]
            if queued and meta.get("unschedule_ok") != key:
                # Taking a scheduled post out of the queue needs a decision for that post, not just a changed field.
                print(f"{ref}: {decision} set on a scheduled post; waiting for a confirmed reply before unscheduling")
                if meta.get("unschedule_asked") != key:
                    emit(cfg, ref, "Question", f"Confirm unscheduling: {d.get('Name')}",
                         f"Publish decision is now {decision}, but this post is scheduled ({', '.join(queued)}). "
                         "Production takes it out of the queue only after a reply on this row saying \"Unschedule\". "
                         "Until then it stays scheduled.", card=card, status="Open", for_="Dot")
                    meta["unschedule_asked"] = key
            else:
                done = []
                for n in queued:
                    if set_schedule(cfg, str(ents[n]["uuid"]), None, autopublish_off=True)["status"] == "ok":
                        done.append(n)
                        snap.get(str(ents[n]["uuid"]), {}).update({"draft": True})
                if queued and len(done) != len(queued):
                    print(f"{ref}: could not unschedule {', '.join(n for n in queued if n not in done)}; will retry")
                else:
                    con.execute("update publish set status = 'draft' where source_id = ?", (ref,))
                    emit(cfg, ref, "Unscheduled" if done else ("Banked" if decision == "Bank" else "Held"),
                         f"{decision}: {d.get('Name')}", (f"Back to unpublished drafts: {', '.join(done)}." if done
                                                          else "Nothing was scheduled; drafts stay unpublished."),
                         card=card, prod_status="Banked" if decision == "Bank" else "Held")
                    meta["decision_applied"] = key
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        con.commit()


def records(con: sqlite3.Connection) -> str:
    rec = {"scripts": [dict(zip(("ref", "version", "status", "note", "card", "title"), r)) for r in con.execute(
               "select source_id, version, status, substr(coalesce(note,''),1,300), page_url, "
               "json_extract(plan, '$.title') from scripts order by updated_at desc limit 15")],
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
            elif ref and r["Entry"].startswith("Confirm unscheduling") and re.search(r"\bunschedule\b", r["Reply"], re.I) \
                    and not re.search(r"\b(don'?t|do not|no|not)\b", r["Reply"], re.I):
                prow = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
                pm = json.loads((prow or ["{}"])[0] or "{}")
                pm["unschedule_ok"] = pm.get("unschedule_asked")
                con.execute("update publish set meta = ? where source_id = ?", (json.dumps(pm), ref))
                con.commit()
                note = "Confirmed: production takes it out of the queue on this sync."
            elif ref and r["Entry"].startswith("Check spacing") and re.search(r"\bspacing ok\b", r["Reply"], re.I) \
                    and not re.search(r"\b(don'?t|do not|not)\b", r["Reply"], re.I):
                prow = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
                pm = json.loads((prow or ["{}"])[0] or "{}")
                pm["spacing_ok"] = pm.get("spacing_asked")  # only for the posts and time Dot was shown
                con.execute("update publish set meta = ? where source_id = ?", (json.dumps(pm), ref))
                con.commit()
                note = "Cleared: production releases at this time on this sync if every other check still passes."
            elif r["Entry"].startswith("Check B-roll tags"):
                from broll import apply_corrections
                try:
                    note = apply_corrections(cfg, r["Reply"])
                except Exception as e:  # noqa: BLE001
                    print(f"log: couldn't apply the B-roll correction ({str(e)[-150:]}); will retry")
                    continue
            else:
                note = "Noted."
            queue_update(cfg, r["url"], {"Status": "Done", "Reply": f"{r['Reply']}\n— production: {note}"})
            print(f"log: reply on {ref or r.get('Entry')} picked up")
        elif re.match(r"\s*b-?roll\s*:", r["Entry"], re.I):  # "B-roll: IMG_0245 is a rack pull"
            from broll import apply_corrections
            try:
                note = apply_corrections(cfg, f"{r['Entry']}\n{r.get('Details') or ''}")
            except Exception as e:  # noqa: BLE001
                print(f"log: couldn't apply the B-roll correction ({str(e)[-150:]}); will retry")
                continue
            queue_update(cfg, r["url"], {"Status": "Done", "Reply": f"Production: {note}"})
            print(f"log: B-roll correction '{r['Entry'][:60]}' applied")
        else:  # a question, decision or note for production
            tail = (cfg["data"] / "watch.log").read_text()[-3000:] if (cfg["data"] / "watch.log").exists() else ""
            try:
                ans = json_in(run_claude(ANSWER_PROMPT.format(who=r.get("Who"), kind=r.get("Type"), entry=r.get("Entry"),
                                                              details=r.get("Details") or "", records=records(con),
                                                              log_tail=tail), timeout=300))
            except Exception as e:  # noqa: BLE001
                print(f"log: couldn't answer '{r.get('Entry')}' ({str(e)[-150:]}); will retry")
                continue
            kind, text = ans.get("kind"), (ans.get("answer") or "").strip()
            if kind == "facts" and text:  # fully answered from the records: done
                queue_update(cfg, r["url"], {"Status": "Done", "Reply": "Production: " + text})
                print(f"log: answered '{r.get('Entry')}'")
            elif kind == "decision":  # facts only; the decision stays open with whoever makes it
                who = "Ose" if ans.get("decision_for") == "Ose" else "Dot"
                queue_update(cfg, r["url"], {"For": who, "Reply": f"Production (facts): {text}\nDecision left to {who}."})
                print(f"log: '{r.get('Entry')}' passed to {who}")
            elif kind == "request":  # production acts through the card; the row stays open until it's delivered
                queue_update(cfg, r["url"], {"For": r.get("Who") if r.get("Who") in ("Dot", "Ose") else "Dot",
                                             "Reply": f"Production (status): {text}\nNot done yet: production acts on "
                                                      "this through the card. Close this row once it's delivered."})
                print(f"log: '{r.get('Entry')}' acknowledged as a request; left open")
            else:  # the records don't fully answer it: stays open
                queue_update(cfg, r["url"], {"For": "Dot" if r.get("Who") != "Dot" else "Ose",
                                             "Reply": f"Production (facts): {text or 'The records do not show this.'}\n"
                                                      "Not resolved: production's records don't fully answer this."})
                print(f"log: '{r.get('Entry')}' left open: records don't fully answer it")
    for d in res.get("decisions") or []:
        apply_decision(cfg, con, d, snap)


# ---------- 3. metricool ----------
def metricool(cfg: dict, con: sqlite3.Connection, snap: dict) -> dict:
    mc = cfg["metricool"]
    tz = mc.get("timezone", "America/New_York")
    posts = read_planner(cfg, 60)
    if posts is None:
        print("metricool: could not read the planner; will retry")
        return snap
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
    roll_placeholders(cfg, posts, owner)
    clear_posted(cfg, con, posts, snap)
    con.commit()
    return {u: {k: p.get(k) for k in ("date", "draft", "networks", "media", "title", "text")} for u, p in posts.items()}


def roll_placeholders(cfg: dict, posts: dict, owner: dict, limit: int = 3) -> None:
    """Unpublished drafts of production's posts carry a placeholder date (never a chosen time). Move it forward
    before it comes close, so banked drafts stay inside every planner lookup window (back PLANNER_LOOKBACK_DAYS)."""
    soon = datetime.now() + timedelta(days=2)
    for u, p in posts.items():
        if limit and u in owner and p.get("draft") and datetime.fromisoformat(p.get("date") or "2000-01-01T00:00:00") < soon:
            r = set_schedule(cfg, u, None, only_if_draft=True)
            print(f"{owner[u]}: draft {u} placeholder date moved forward ({r.get('status')})")
            if r.get("status") == "ok":
                p["date"] = r.get("date") or p.get("date")
            limit -= 1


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


READY_KEEP_H = 48


def clear_posted(cfg: dict, con: sqlite3.Connection, posts: dict, snap: dict) -> None:
    """Remove a post's files from the Drive ready folder READY_KEEP_H hours after ALL its Metricool entries went live,
    unless a correction is open for it, so the folder only holds work still waiting. Files go to Drive's trash
    (kept 30 days); the local render, the approval record on the card and the published links stay."""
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
        if not meta.get("all_live_at"):  # keep the exact approved export 48 h after the last platform went live
            meta["all_live_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
            continue
        if datetime.now(timezone.utc) - datetime.fromisoformat(meta["all_live_at"]) < timedelta(hours=READY_KEEP_H):
            continue
        open_fix = con.execute("select status from scripts where source_id = ?", (ref,)).fetchone()
        if (open_fix and open_fix[0] in ("pending", "held")) or meta.get("correction_open"):
            continue  # a correction or re-upload is open for this post: keep the export until it's resolved
        out = (con.execute("select output from drafts where source_id = ?", (ref,)).fetchone() or [None])[0]
        tag = Path(out).stem.rsplit("_", 1)[-1] if out else ""
        gone = remove_previous(tag, "__keep_none__", rdir) if tag else []
        meta["ready_cleared"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        if gone:
            print(f"{ref}: live everywhere; removed from the ready folder: {', '.join(gone)}")
            emit(cfg, ref, "Note", f"Removed from the Drive ready folder after it went live: {', '.join(gone)[:120]}",
                 f"Every Metricool entry of this post has been live for {READY_KEEP_H} hours and no correction is open. "
                 "Metricool keeps its own copy, the files are in Drive's trash for 30 days, and the local render, approval "
                 "record and published links stay.", card=card_for(con, ref))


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

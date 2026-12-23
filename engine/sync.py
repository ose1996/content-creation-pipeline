#!/usr/bin/env python3
"""Sync production with the shared Notion "Production log" and with Metricool, so nothing between the reviewer,
the creator (pipeline.json "people") and this machine gets lost.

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
import common  # noqa: E402
import preview_delivery  # noqa: E402
import routine_planner  # noqa: E402
from common import creator, pipeline, reviewer  # noqa: E402
from logbook import (beat, bind_route, blocked, blocking, card_for, contact, contact_for, emit,  # noqa: E402,F401
                     hold_legacy, hold_package, is_blocked, legacy_live, live_route, owner_relay_waiting, package_held,
                     packaged, status_props, trouble, trouble_cleared, unblocked)
from release import (local_time, read_planner, release, release_package, set_schedule,  # noqa: E402
                     spacing_hours)
from publish import LOOKUP_FAILED, PLANNER_LOOKBACK_DAYS, json_in, run_claude  # noqa: E402

NOTION_W = "mcp__claude_ai_Notion__notion-create-pages,mcp__claude_ai_Notion__notion-update-page"
NOTION_Q = "mcp__claude_ai_Notion__notion-query-data-sources,mcp__claude_ai_Notion__notion-fetch"
MC = "mcp__metricool__getScheduledPosts,mcp__metricool__updateScheduledPost"
INBOX_EVERY_MIN, METRICOOL_EVERY_MIN, METRICOOL_QUIET_MIN = 10, 15, 60
METRICOOL_NEAR = (timedelta(minutes=90), timedelta(hours=2))  # a post due in this window keeps the 15-minute check



def save_reply(cfg: dict, con, ref: str, row: dict) -> None:
    """A Production log answer for a post, kept with when it was written, the log row and the version it was about,
    so a revision can tell a fresh answer from a stale one (script.py card_instruction)."""
    base, ctag = (ref.split("#")[0], f"-{ref.split('#')[1]}") if "#" in ref else (ref, "")
    d = cfg["data"] / "drafts" / base
    d.mkdir(parents=True, exist_ok=True)
    ver = con.execute("select version from scripts where source_id = ?", (ref,)).fetchone()
    at = row.get("last_edited_time") or row.get("Last edited") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(d / f"reply{ctag}.txt", "a") as f:
        f.write(json.dumps({"at": at, "version": ver[0] if ver else None, "row": row.get("url"),
                            "text": (row.get("Reply") or "").strip()}, ensure_ascii=False) + "\n")

def iso_day(offset: int) -> str:
    """Start of the day `offset` days from today, with this machine's UTC offset (Metricool requires one)."""
    d = (datetime.now() + timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.astimezone().isoformat(timespec="seconds")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def metricool_every(cfg: dict, snap: dict, now_local: datetime | None = None) -> int:
    """How often the planner is read: every METRICOOL_EVERY_MIN while a queued post is due from 90 minutes ago to 2
    hours ahead and isn't published on every network (to see it go live), otherwise every METRICOOL_QUIET_MIN. With
    no snapshot yet, the short interval. Release reads the planner itself whenever it schedules."""
    from zoneinfo import ZoneInfo
    if not snap:
        return METRICOOL_EVERY_MIN
    tz = ZoneInfo(common.tz_name(cfg))
    now_l = (now_local or datetime.now(tz)).replace(tzinfo=None)
    for p in snap.values():
        if not isinstance(p, dict) or p.get("draft") or not p.get("date"):
            continue
        nets = _nets(p)
        if nets and len(nets) == len(p.get("networks") or {}) and all(
                str(x.get("status")).upper() == "PUBLISHED" for x in nets.values()):
            continue
        try:
            at = datetime.fromisoformat(str(p["date"])).replace(tzinfo=None)
        except ValueError:
            return METRICOOL_EVERY_MIN
        if now_l - METRICOOL_NEAR[0] <= at <= now_l + METRICOOL_NEAR[1]:
            return METRICOOL_EVERY_MIN
    return METRICOOL_QUIET_MIN


def planner_needed(cfg: dict, con: sqlite3.Connection) -> bool:
    """Whether the periodic planner read (a model-run Metricool call) has any work. Without the production review:
    always, as before. With it, only while a post on the old steps has Metricool entries that aren't finished (gone,
    or live everywhere and cleared from the ready folder); a release package reads the planner itself, through code,
    when it is released. An idle opted-in profile makes no planner call (its check time is still stamped, so the
    watcher doesn't start a sync for it every minute)."""
    if not common.one_pass(cfg):
        return True
    try:
        rows = con.execute("select source_id, status, meta from publish").fetchall()
    except sqlite3.OperationalError:
        return False
    for ref, status, meta_s in rows:
        meta = read_meta(meta_s)
        if meta is None or not any(e.get("uuid") for e in entries(meta).values()) or live_route(cfg, con, ref) == "package" \
                or package_held(cfg, con, ref, meta):
            continue
        if status == "gone" or (status == "published" and meta.get("ready_cleared")):
            continue
        return True
    return False


def due(cfg: dict, name: str, minutes: int, force: bool) -> bool:
    stamp = cfg["data"] / f".sync-{name}"
    if not force and stamp.exists() and datetime.now().timestamp() - stamp.stat().st_mtime < minutes * 60:
        return False
    stamp.touch()
    return True


def job(cfg: dict, *operation) -> str | None:
    """The attempt log's job ID of one operation of this pipeline, or None when part of its identity is missing."""
    name = cfg.get("name")
    if not isinstance(name, str) or not name.strip() or None in operation or "" in operation:
        return None
    return common.job_ref(name, *operation)


def cycle(cfg: dict, name: str) -> int | None:
    """What identifies this due run of a timed step: its stamp's time (due() writes it before the step runs)."""
    try:
        return (cfg["data"] / f".sync-{name}").stat().st_mtime_ns
    except OSError:
        return None


def page_id(url: str | None) -> str:
    """The 32 hex digits that end a Notion link's path ("" if none). A title slug ending in a hex letter
    ("…-Simple-4339…") must not shift it: same rule as notion_api.page_id."""
    m = re.search(r"([0-9a-f]{32})(?![0-9a-f])", (url or "").split("?")[0].replace("-", ""))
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


def prop_value(ptype: str, v):
    """A plain value (as queued for the Notion connector) → the Notion API's property value, by the property's type.
    Raises for a type this doesn't write, so that item goes to the Claude write instead."""
    import notion_api
    if ptype in ("title", "rich_text"):
        return {ptype: notion_api.rt("" if v is None else str(v))}
    if ptype in ("select", "status"):
        return {ptype: {"name": str(v)} if v else None}
    if ptype == "url":
        return {"url": v or None}
    if ptype == "relation":
        return {"relation": [{"id": page_id(u)} for u in (v if isinstance(v, list) else [v]) if u]}
    if ptype == "number":
        return {"number": v}
    if ptype == "checkbox":
        return {"checkbox": bool(v)}
    raise ValueError(f"property type {ptype} isn't written by code")


class NotSent(ValueError):
    """Refused here, before any request that could create something left this machine."""


class Unconfirmed(RuntimeError):
    """A routed row given to the model write whose outcome isn't proven: only finding it settles it."""


def write_by_api(cfg: dict, item: dict, schema: dict) -> None:
    """One outbox item through the Notion API (no model): a new log row, or property updates on a page."""
    import notion_api
    if "update" in item:
        page = notion_api.get(cfg, f"pages/{page_id(item['update'])}")
        types = {k: v["type"] for k, v in (page.get("properties") or {}).items()}
        missing = [k for k in item["props"] if k not in types]
        if missing:
            raise ValueError(f"no property {missing} on the page")
        notion_api.write(cfg, f"pages/{page_id(item['update'])}",
                         {"properties": {k: prop_value(types[k], v) for k, v in item["props"].items()}})
        return
    op = f"[log {item['op']}]" if item.get("op") else ""  # its identity, so an interrupted send can be found again

    def readback() -> list:
        return notion_api.query(cfg, page_id(cfg["notion"]["log_open_view"].split("?")[0]),
                                {"filter": {"property": "Details", "rich_text": {"contains": op}}})

    if op and (item.get("tried") or item.get("modeled")):
        if found := readback():
            if item.get("contact"):
                bind_route(cfg, item["op"], found)
            return  # it arrived, only the confirmation was lost
        if item.get("modeled"):  # not found isn't proof it won't arrive: never created again
            raise Unconfirmed("the model write's outcome isn't proven")
    vals = {"Entry": item.get("entry"), "Who": "Production", "For": item.get("for"), "Type": item.get("type"),
            "Status": item.get("status"), "Details": "\n".join(x for x in (item.get("details"), op) if x),
            "Ref": item.get("ref")}
    if item.get("card"):
        vals["Card"] = [item["card"]]
    missing = [k for k in vals if k not in schema]
    if missing:
        raise NotSent(f"the log has no property {missing}")
    try:
        props = {k: prop_value(schema[k], v) for k, v in vals.items() if v is not None}
    except ValueError as e:
        raise NotSent(str(e)) from e
    notion_api.create_page(cfg, page_id(cfg["notion"]["log_open_view"].split("?")[0]), props)
    if item.get("contact"):  # the row's ID, from the API's own readback; without it the row stays unclassified
        try:
            bind_route(cfg, item["op"], readback())
        except Exception:  # noqa: BLE001  (the row is created: never a reason to send it again)
            print("log: a contact route couldn't be tied to its row; it stays unclassified")


def flush_by_api(cfg: dict, box: Path) -> int:
    """Send what the Notion API can, one item at a time, rewriting the outbox after each one (a stop between items
    never sends one twice). Items it can't send stay in the outbox for the Claude write. Returns how many it sent."""
    import notion_api
    items = [json.loads(x) for x in box.read_text().splitlines() if x.strip()]
    for r in [i for i in items if "update" not in i]:  # the card's Production status follows the row that sets it
        if r.get("prod_status") and r.get("card") and not r.get("prod_queued"):
            r["prod_queued"] = True
            items.append({"update": r["card"], "props": status_props(cfg, r)})
    try:
        db = notion_api.get(cfg, f"databases/{page_id(cfg['notion']['log_open_view'].split('?')[0])}")
        schema = {k: v["type"] for k, v in (db.get("properties") or {}).items()}
    except Exception as e:  # noqa: BLE001
        print(f"log: Notion API can't read the log's properties ({str(e)[:150]}); using the Claude write")
        return 0
    left, sent = list(items), 0
    for it in items:
        try:
            first = bool(it.get("op")) and not it.get("tried")
            if first:  # on disk before the request leaves: after a stop right there, the next run looks first
                box.write_text("".join(json.dumps(dict(x, tried=True) if x is it else x, ensure_ascii=False) + "\n"
                                       for x in left))
            write_by_api(cfg, it, schema)
        except Exception as e:  # noqa: BLE001
            print(f"log: one item left for " + ("the next sync" if common.one_pass(cfg) or it.get("modeled")
                                               else "the Claude write")
                  + f" ({str(e)[:150]})")
            if first and it.get("contact") and isinstance(e, NotSent):  # surely not sent: the model write may
                box.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in left))
            elif first:
                it["tried"] = True
            continue
        left.remove(it)
        sent += 1
        beat(cfg, "reply-write")
        box.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in left))
        with open(cfg["data"] / "outbox-sent.jsonl", "a") as f:
            f.write(json.dumps(dict(it, sent=now(), by="api"), ensure_ascii=False) + "\n")
    return sent


def flush(cfg: dict) -> None:
    box = cfg["data"] / "outbox.jsonl"
    if not box.exists() or not box.read_text().strip():
        return
    sent = flush_by_api(cfg, box)
    if sent:
        print(f"log: {sent} item(s) sent through the Notion API")
    if not box.read_text().strip():
        if common.one_pass(cfg):
            trouble_cleared(cfg, "production-log-send", "sending log rows and card updates to Notion")
        return
    if common.one_pass(cfg):  # a write whose fate is unknown is never repeated by a model: it waits, and is looked up
        n = len([x for x in box.read_text().splitlines() if x.strip()])
        trouble(cfg, "production-log-send", "sending log rows and card updates to Notion",
                f"{n} item(s) couldn't be sent through the Notion API; they stay queued", contact_class="technical")
        return
    items = [json.loads(x) for x in box.read_text().splitlines() if x.strip()]
    held = [i for i in items if i.get("contact") and (i.get("tried") or i.get("modeled"))]  # never the model again
    items = [i for i in items if i not in held]
    keep = "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in held)
    if not items:
        _held_rows(cfg, held)
        return
    for r in items:
        if r.get("contact"):  # so that a later API send finds what the model wrote
            r["modeled"] = True
    if any(i.get("contact") for i in items):
        box.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in held + items))
    rows = [i for i in items if "update" not in i]
    updates = [{"page": i["update"], "props": i["props"]} for i in items if "update" in i]
    for r in rows:  # the card's Production status follows the latest row that sets it
        if r.get("prod_status") and r.get("card") and not r.get("prod_queued"):
            updates.append({"page": r["card"], "props": status_props(cfg, r)})
    log = cfg["notion"]["log"]
    ops = [i.get("op") for i in items]  # the batch is one operation only if every item in it says which it is
    ops = ",".join(sorted(ops)) if all(isinstance(o, str) and o for o in ops) else None
    with common.attempt_context(task="log-write-fallback", job_id=job(cfg, "log-write", ops)):
        out = run_claude(FLUSH_PROMPT.format(log=log, log_id=log.split("//")[-1], rows=json.dumps(
            [{k: ("\n".join(x for x in (r.get(k), f"[log {r['op']}]") if x) if k == "details" and r.get("contact")
                  else r.get(k)) for k in ("entry", "for", "type", "status", "details", "ref", "card")} for r in rows],
            ensure_ascii=False), updates=json.dumps(updates, ensure_ascii=False)), tools=NOTION_W, timeout=900)
    res = json_in(out)
    if res.get("created", 0) < len(rows):
        print(f"log flush incomplete ({res}); will retry")
        return
    with open(cfg["data"] / "outbox-sent.jsonl", "a") as f:
        f.write("".join(json.dumps(dict(i, sent=now()), ensure_ascii=False) + "\n" for i in items))
    box.write_text(keep)
    print(f"log: {len(rows)} row(s), {len(updates)} card update(s) sent" + (f"; errors {res['errors']}" if res.get("errors") else ""))
    _held_rows(cfg, held)


def _held_rows(cfg: dict, held: list) -> None:
    """Report rows that wait for the API's readback (after the outbox is written, so the report isn't lost)."""
    if held:
        trouble(cfg, "production-log-send", "sending log rows and card updates to Notion",
                f"{len(held)} item(s) couldn't be confirmed through the Notion API; they stay queued",
                contact_class="technical")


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
- "request": it asks production to DO something (a new version, a fix, a re-render) that production's steps will
  do through the card (Changes requested, versions), never from this log row. Report what the records show about it
  so far and say what triggers it and when (e.g. "on the next card check after Changes requested").
- "blocked": it asks production to do something the records show it CAN'T do or already failed to do (a revision it
  blocked, a step production has no way to take, something stuck). Give the reason from the records in "why" and
  what would unblock it in "unblock" (who must do what). Never promise it will happen by itself.
- "decision": it needs a choice by a person (editorial, approval, release, scheduling, anything for {creator} or the
  reviewer). Give the relevant facts, decide nothing, and say whose decision it is: "{creator}" for the creator's own
  approval, sign-off, health or personal facts; otherwise "{reviewer}".
Message ({who}, {kind}): {entry}
{details}
Production records (voiceover takes and how the voiceover step works; posts, scripts, Metricool entries; JSON): {records}
Recent production log lines: {log_tail}
Reply with only JSON: {{"kind": "facts|unknown|request|blocked|decision", "answer": "2-6 short factual sentences",
"decision_for": "{creator}|{reviewer}|null", "why": "if blocked: the reason, else null",
"unblock": "if blocked: who must do what, else null"}}"""


def ref_for_card(con: sqlite3.Connection, card: str) -> list[str]:
    """The posts of a card: scripted posts by their script record, voiceover posts by their draft record."""
    pid = page_id(card)
    if not pid:
        return []
    refs = [sid for sid, url in con.execute("select source_id, page_url from scripts where page_url is not null")
            if page_id(url) == pid]
    try:
        vo = con.execute("select source_id, meta from drafts where meta like '%\"mode\": \"voiceover\"%'").fetchall()
    except sqlite3.OperationalError:
        vo = []
    return refs + [sid for sid, m in vo if sid not in refs and page_id((json.loads(m or "{}") or {}).get("card")) == pid]


def read_meta(s) -> dict | None:
    """A publish record's meta, or None when it can't be read as a mapping: such a record is skipped by the steps that
    go through every record (it may be a package's, so it is never treated as an ordinary post's), not a crash."""
    try:
        m = json.loads(s or "{}")
    except (ValueError, TypeError):
        return None
    return m if isinstance(m, dict) else None


def _uuid_ok(u) -> bool:
    """A planner entry id production can use: a nonempty string or a number (never a mapping, list or flag)."""
    return (isinstance(u, str) and bool(u.strip())) or (isinstance(u, int) and not isinstance(u, bool))


def _nets(p) -> dict:
    """A planner entry's per-network states, well-formed ones only (a value that isn't a mapping is left out)."""
    n = p.get("networks") if isinstance(p, dict) else None
    return {k: s for k, s in n.items() if isinstance(s, dict)} if isinstance(n, dict) else {}


def entries(meta) -> dict:
    """A publish record's Metricool entries by network ("all" for one entry for every network). Only well-formed ones:
    a record whose "metricool" isn't a mapping has none, and a per-network value that isn't a mapping, or whose uuid
    isn't a usable id, is left out, so every other entry (a held package's included, for its planner ownership) and
    every other record is still read."""
    if not isinstance(meta, dict):
        return {}
    m = meta.get("metricool")
    if not isinstance(m, dict):
        return {}
    if not meta.get("per_network"):
        return {"all": m} if _uuid_ok(m.get("uuid")) else {}
    return {n: e for n, e in m.items() if isinstance(e, dict) and (e.get("uuid") in (None, "") or _uuid_ok(e.get("uuid")))}


def align_copy(cfg: dict, con: sqlite3.Connection, ref: str, card: str, meta: dict) -> None:
    """Right before release: when the post's copy comes from the card ("Approved post copy": voiceovers, and scripts
    without copy) and its unpublished Metricool drafts carry other text, put the card's copy into those drafts.
    Drafts only: swap_media refuses anything queued or published. The video stays the same file. meta is
    refreshed in place with what the swap recorded."""
    from common import ready_dir
    from publish import card_copy_of
    if package_held(cfg, con, ref, meta) or live_route(cfg, con, ref):
        return  # a package's copy is exactly what was signed off, and a held post is left as it is
    row = con.execute("select status from publish where source_id = ?", (ref,)).fetchone()
    if not row or row[0] != "draft":
        return
    nets = meta.get("networks") or [n for n in entries(meta) if meta.get("per_network")]
    plan = con.execute("select plan from scripts where source_id = ?", (ref,)).fetchone()
    scopy = (json.loads((plan or ["{}"])[0] or "{}") or {}).get("copy") or {}
    if not nets or all(scopy.get(n) for n in nets):
        return  # the script's approved copy is what went to Metricool and what release checks
    cc, _ = card_copy_of(cfg, card, nets)
    if not cc or cc == {n: (meta.get("captions") or {}).get(n) for n in nets}:
        return  # no complete card copy (release holds it and says why), or the drafts already carry it
    out = (con.execute("select output, title from drafts where source_id = ?", (ref,)).fetchone() or [None, None])
    rdir = ready_dir(cfg)
    if not out[0] or not rdir:
        return
    from revise import FromCard, swap_into_metricool
    print(f"{ref}: putting the card's approved copy into its Metricool drafts before release")
    swap_into_metricool(cfg, con, ref, {"output": out[0], "title": out[1]}, rdir, new_copy=FromCard(cc))
    fresh = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
    if fresh:
        meta.clear()
        meta.update(json.loads(fresh[0] or "{}"))


def save_package(con: sqlite3.Connection, ref: str, meta: dict, record: list, status: str | None = None) -> bool:
    """A release package's publish record (and the status that follows from it) written in one statement, only over
    the exact text in record[0]: the record its release checks were made on (release_package's record). True when
    written (record[0] is then the new text). Otherwise another writer changed it (a revoked clearance, another entry,
    a new package): their record stands, untouched, nothing is marked done, and the next sync reads it afresh."""
    text = json.dumps(meta)
    try:
        con.commit()
        n = con.execute("update publish set meta = ?, status = coalesce(?, status) where source_id = ? and meta = ?",
                        (text, status, ref, record[0])).rowcount
        con.commit()
    except sqlite3.Error:
        con.rollback()
        n = 0
    if n == 1:
        record[0] = text
        return True
    print(f"{ref}: its publish record changed after the release checks read it; nothing saved"
          + (f" and not marked {status}" if status else ""))
    return False


PACKAGE_SAVED = "package saved"  # schedule_post's answer once it made a scheduled package's one save, written or not


SUPERVISED_LIVE = ("pending", "delivered", "withdrawing")  # a handoff that is, or may be, in the log and not yet withdrawn


def _reject_constant(name: str):
    """NaN, Infinity and -Infinity aren't JSON: a log row holding one is malformed, so its evidence is unknown."""
    raise ValueError(f"invalid JSON constant {name}")


def notice_seen(cfg: dict, ref: str, prefix: str, key: str) -> bool | None:
    """Whether a supervised notice (a handoff or its withdrawal) already went to the log: a row of ref whose entry starts
    with prefix (it names the handoff's code) in the outbox or the sent outbox, or blocked.json holding its key for ref.
    That evidence decides, never a retry. True: seen. False: every file was read (or is absent) and none has it. None:
    a file that exists couldn't be read (blocked.json also if it isn't a JSON object), or a nonempty line in the outbox
    or the sent outbox isn't one whole JSON object (a truncated last row included, or one holding NaN, Infinity or
    -Infinity, which aren't JSON, wherever it is, even after a match),
    so it can't be told: the caller sends nothing and records nothing as delivered or withdrawn, and the next sync
    looks again, once the file is repaired."""
    found = False
    for name in ("outbox.jsonl", "outbox-sent.jsonl"):
        p = cfg["data"] / name
        try:
            text = p.read_text() if p.exists() else ""
        except (OSError, ValueError):
            return None
        for ln in text.splitlines():
            if not ln.strip():
                continue
            try:
                row = json.loads(ln, parse_constant=_reject_constant)
            except ValueError:
                return None
            if not isinstance(row, dict):
                return None
            if row.get("ref") == ref and str(row.get("entry") or "").startswith(prefix):
                found = True
    if found:
        return True
    p = cfg["data"] / "blocked.json"
    try:
        st = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    k = hashlib.sha1(f"{ref}\n{key}".encode()).hexdigest()[:10]
    mine = st.get(ref)
    return isinstance(mine, dict) and mine.get("key") == k


def handoffs_owed(sv) -> bool:
    """Whether meta["supervised"] still has a handoff that is, or may be, in the log and isn't withdrawn: its own
    (SUPERVISED_LIVE, with a code) or a predecessor it carries ("prev": kept until withdrawn or replaced in the log)."""
    if not isinstance(sv, dict):
        return False
    return bool(sv.get("code") and sv.get("state") in SUPERVISED_LIVE) or any(
        isinstance(p, dict) and p.get("code") and p.get("state") in SUPERVISED_LIVE for p in sv.get("prev") or [])


def supervised_handoff(cfg: dict, con: sqlite3.Connection, ref: str, card: str, d: dict, meta: dict, key: str,
                       r: dict, record: list) -> str:
    """A package release_package handed over (supervised mode, OF-004 rev 3). release_package already wrote the
    handoff as "pending", with its code, over the record it checked; here it goes to the log and the card once, and is
    marked "delivered" over that same record. A pending one found again (a run stopped between the two) is delivered
    only if the outbox, the sent outbox and blocked.json show no row for its code (notice_seen), and is then marked
    delivered: never a second row. The post is never marked scheduled and its decision never applied: a person
    schedules it in Metricool. Already delivered: nothing is saved or reported again. Returns PACKAGE_SAVED: the
    caller saves nothing more."""
    sv = meta.get("supervised")
    if not isinstance(sv, dict) or sv.get("state") != "pending":
        return PACKAGE_SAVED
    from release import stored_record
    if stored_record(con, ref)[0] != record[0]:  # someone else wrote the record since: theirs stands, nothing is said
        common.clip_stage(ref, "release", "conflict")
        return PACKAGE_SAVED
    import supervised
    code = sv["code"]
    seen = notice_seen(cfg, ref, f"Hand-off {code}:", f"supervised {code}")
    if seen is None:  # can't tell whether it is in the log: left pending, nothing sent, the next sync looks again
        print(f"{ref}: the log's records can't be read; hand-off {code} left pending")
        common.clip_stage(ref, "release", "pending")
        return PACKAGE_SAVED
    if not seen:
        entry, details, unblock = supervised.handoff(cfg, meta["package"], sv, d.get("Name"))
        try:
            blocked(cfg, ref, entry, details, card=card, for_="creator", unblock=unblock, key=f"supervised {code}")
        except OSError:  # whether the row was written can't be told: left pending, looked up next sync
            print(f"{ref}: hand-off {code} couldn't be written to the log; left pending")
            common.clip_stage(ref, "release", "pending")
            return PACKAGE_SAVED
    meta.pop("release_reported", None)  # a failure after this handoff is reported afresh, once
    meta.setdefault("release", {})[key] = {"state": "supervised", "nets": {}, "at": now()}
    # delivered: it names the predecessors it replaces ("replaces"), so they are no longer owed a withdrawal
    meta["supervised"] = {k: v for k, v in sv.items() if k != "prev"} | {"state": "delivered"}
    if not save_package(con, ref, meta, record):  # the row stands; the next run finds it in the outbox and says no more
        common.clip_stage(ref, "release", "conflict")
    return PACKAGE_SAVED


def supervised_withdraw(cfg: dict, con: sqlite3.Connection, ref: str, card: str | None, meta: dict, record: list,
                        why: str, name: str | None) -> bool:
    """Every handoff that may be in the log and no longer holds (handoffs_owed: the record's own, SUPERVISED_LIVE, and
    the predecessors it carries until they are withdrawn or replaced in the log) is withdrawn: one notice each, on the
    log and in place of the card's reason, saying not to schedule from it. Predecessors go first, then the record's own.
    Each is marked "withdrawing" over the record first, then its notice goes out unless notice_seen finds it already
    sent, then it is marked "withdrawn" (a predecessor is then dropped): a run stopped anywhere in between never sends a
    second one. A pending handoff that is known never to have reached the log is just marked withdrawn. Evidence that
    can't be read (notice_seen None) or a notice that can't be written leaves it "withdrawing", unsettled, for the next
    sync: never counted as withdrawn. Records are saved only over record[0] (save_package): another writer's record
    stands, and nothing more is said. Returns whether a notice is (now or already) out."""
    sv = meta.get("supervised")
    if not handoffs_owed(sv):
        return False
    why, out = str(why)[:600], False
    for i in range(len(sv.get("prev") or [])):
        cur = meta["supervised"]
        h = (cur.get("prev") or [])[0]  # the first left: each settled one is dropped below

        def put(x: dict, cur=cur) -> None:
            rest = (cur.get("prev") or [])[1:]
            left = ([x] if x.get("state") in SUPERVISED_LIVE else []) + rest
            meta["supervised"] = {k: v for k, v in cur.items() if k != "prev"} | ({"prev": left} if left else {})
        pk = dict(meta.get("package") or {}, digest=h.get("package") or "unknown")
        done = _withdraw_one(cfg, con, ref, card, meta, record, h, put, pk, why, name)
        if done is None:
            return out
        out = out or done
    sv = meta["supervised"]
    if sv.get("code") and sv.get("state") in SUPERVISED_LIVE:
        def put_own(x: dict) -> None:
            meta["supervised"] = x
        done = _withdraw_one(cfg, con, ref, card, meta, record, sv, put_own, meta.get("package"), why, name)
        out = out or bool(done)
    return out


def _withdraw_one(cfg: dict, con: sqlite3.Connection, ref: str, card: str | None, meta: dict, record: list, h: dict,
                  put, pk, why: str, name: str | None) -> bool | None:
    """One handoff h withdrawn (supervised_withdraw). put(x) puts x in h's place in meta. True: its notice is (now or
    already) out; False: it never reached the log, nothing to take back; None: not settled (another writer, unreadable
    evidence or a notice that couldn't be written), left for the next sync."""
    if not isinstance(h, dict) or not h.get("code") or h.get("state") not in SUPERVISED_LIVE:
        put(dict(h or {}, state="withdrawn"))
        return False if save_package(con, ref, meta, record) else None
    import supervised
    code = h["code"]
    if h["state"] == "pending" and notice_seen(cfg, ref, f"Hand-off {code}:", f"supervised {code}") is False:
        put(dict(h, state="withdrawn"))  # known never delivered: nothing to take back
        return False if save_package(con, ref, meta, record) else None
    if h["state"] != "withdrawing":  # delivered, or pending and maybe delivered (unreadable evidence): taken back
        h = dict(h, state="withdrawing", why=why)
        put(h)
        if not save_package(con, ref, meta, record):
            return None
    seen = notice_seen(cfg, ref, f"Hand-off {code} withdrawn", f"supervised-withdrawn {code}")
    if seen is None:
        print(f"{ref}: the log's records can't be read; the withdrawal of hand-off {code} is left for the next sync")
        return None
    if not seen:
        entry, details, unblock = supervised.withdrawal(pk, code, h.get("why") or why, name)
        try:
            blocked(cfg, ref, entry, details, card=card, for_="creator", unblock=unblock,
                    key=f"supervised-withdrawn {code}")
        except OSError:  # whether it was written can't be told: still withdrawing, looked up next sync
            print(f"{ref}: the withdrawal of hand-off {code} couldn't be written to the log; left for the next sync")
            return None
    put(dict(h, state="withdrawn"))
    save_package(con, ref, meta, record)
    return True


def withdraw_cleared(cfg: dict, con: sqlite3.Connection, decisions: list) -> None:
    """A handoff whose card no longer has a Publish decision at all (cleared, so it isn't among decisions) is withdrawn
    (supervised_withdraw). A card that still has one is left to apply_decision. A held package's record is left as it
    is (package_held)."""
    listed = {page_id(d.get("url") or "") for d in decisions if isinstance(d, dict) and d.get("Publish decision")}
    try:
        rows = con.execute("select source_id, meta from publish").fetchall()
    except sqlite3.OperationalError:
        return
    for ref, text in rows:
        meta = read_meta(text)
        if not handoffs_owed((meta or {}).get("supervised")):
            continue
        if live_route(cfg, con, ref) != "package" or package_held(cfg, con, ref, meta):
            continue
        card = card_for(con, ref)
        if card and page_id(card) in listed:
            continue
        supervised_withdraw(cfg, con, ref, card, meta, [text], "the card's Publish decision was cleared", None)


def schedule_post(cfg: dict, con: sqlite3.Connection, ref: str, card: str, d: dict, meta: dict, key: str,
                  snap: dict, record: list | None = None) -> list | str | None:
    """Carry out Schedule only through the release checks (engine/release.py). Problems are reported once per
    decision and problem; production retries every sync while the approved time is ahead. A release package returns
    the record its checks were made on (record, filled in by release_package): the caller saves meta only over it
    (save_package). A scheduled package is saved and marked scheduled here, in one write, and returns PACKAGE_SAVED
    whether that write went through or not (another writer, or a database error): the caller saves nothing more, so
    its record and decision are never written without the status. Anything else returns None."""
    if package_held(cfg, con, ref, meta):  # never the ordinary release for a post that carries a package
        hold_package(cfg, con, ref, "released")
        return None
    if not (cfg.get("approval") or {}).get("render_signoff"):
        print(f"{ref}: release checks need \"approval\": {{\"render_signoff\": true}} in pipeline.json; not scheduled")
        return None
    own = packaged(cfg, con, ref)  # a live highlight in one pass: exactly its signed-off package, by code only
    if own:
        record = [None] if record is None else record
        r = release_package(cfg, con, ref, card, meta, record=record, decision=key)
        if r["state"] != "scheduled":  # scheduled counts only once it is saved (below)
            common.clip_stage(ref, "release", r["state"])
        if r["state"] == "supervised":
            return supervised_handoff(cfg, con, ref, card, d, meta, key, r, record)
        # a hand-off was given, and now something doesn't hold: it is withdrawn in its own notice, once. The failure
        # itself is reported below as usual, once per decision and problem (never with the withdrawal in it)
        supervised_withdraw(cfg, con, ref, card, meta, record, "; ".join(r["problems"]) or r["state"], d.get("Name"))
    else:
        align_copy(cfg, con, ref, card, meta)
        r = release(cfg, con, ref, card, d, meta)
        if r["state"] == "held":  # it carries a package after all (release.release looked again): left as it is
            hold_package(cfg, con, ref, "released")
            return None
    earlier = sorted({n for x in (meta.get("release") or {}).values() for n, s in (x.get("nets") or {}).items() if s == "queued"})
    when = r["when"]
    for n, st in r["nets"].items():
        u = str((entries(meta).get(n if meta.get("per_network") else "all") or {}).get("uuid"))
        if st == "queued" and when:
            snap.get(u, {}).update({"date": f"{when:%Y-%m-%dT%H:%M:%S}", "draft": False})
    meta.setdefault("release", {})[key] = {"state": r["state"], "nets": r["nets"], "at": now()}
    if r["state"] == "scheduled":
        if own:  # the record, its decision and the scheduled status together, only over the record that was checked
            meta["decision_applied"] = key
            if not save_package(con, ref, meta, record, "scheduled"):
                common.clip_stage(ref, "release", "conflict")
                return PACKAGE_SAVED  # the stored record stands: not marked scheduled, no success, no second save
            common.clip_stage(ref, "release", "scheduled")
        else:
            con.execute("update publish set status = 'scheduled' where source_id = ?", (ref,))
        emit(cfg, ref, "Scheduled", f"Scheduled {when:%a %b %d %I:%M %p}: {d.get('Name')}",
             f"Every check passed (sign-off on render v{meta['render'].get('version')}, Drive file, video fingerprint, "
             f"copy, time). Verified queued in Metricool: {', '.join(r['nets'])}.", card=card, prod_status="Scheduled")
        meta["decision_applied"] = key
        return PACKAGE_SAVED if own else None
    print(f"{ref}: not scheduled ({r['state']}): {'; '.join(r['problems'])[:400]}")
    sig = key + "|" + hashlib.sha1("|".join(r["problems"]).encode()).hexdigest()[:8]
    if meta.get("release_reported") == sig:
        return record if own else None
    meta["release_reported"] = sig
    auto = common.automatic_on(cfg)
    if r["state"] == "manual":  # OF-007: an automatic release was claimed and didn't end verified: once, for a person
        blocked(cfg, ref, f"Automatic release stopped, a person reconciles it: {d.get('Name')}",
                "; ".join(r["problems"]), card=card, for_="creator", key=f"automatic {meta['package']['digest'][:12]}",
                unblock="a person, in Metricool and on the card. Production does nothing more for this package.")
    elif r["state"] == "disabled" and auto:
        blocked(cfg, ref, f"No automatic release: the profile can't be used for it now: {d.get('Name')}",
                f"Production didn't release package {meta['package']['digest'][:12]}: " + "; ".join(r["problems"])
                + ". Nothing was copied, shared, read from or written to Metricool.", card=card, for_="creator",
                unblock="the profile is fixed so `common.py readiness` passes; production then checks everything again "
                        "by itself.")
    elif r["state"] == "disabled" and common.supervised_on(cfg):  # the supervised mode can't be used (or conflicts)
        # never "signed off" (with both modes on the card isn't even read) and never a way to schedule it anyway
        blocked(cfg, ref, f"No hand-off: the supervised mode can't be used now: {d.get('Name')}",
                f"Production didn't hand release package {meta['package']['digest'][:12]} over"
                + (" and didn't run the card's checks" if common.modes_conflict(cfg) else "") + ": "
                + "; ".join(r["problems"]) + ". Nothing was read from or written to Metricool. This row isn't a "
                "sign-off result and gives no permission to schedule anything.", card=card, for_="creator",
                unblock="the profile is fixed so `common.py readiness` passes with only production_review.supervised_mcp "
                        "on; production then checks everything again by itself. Nobody schedules from this row.")
    elif r["state"] == "disabled":  # the package write gate is shut: an activation matter, not something on the card
        blocked(cfg, ref, f"Signed off, but release package writes are off: {d.get('Name')}",
                f"Every check on the card passed for package {meta['package']['digest'][:12]}. Not scheduled: "
                + "; ".join(r["problems"]) + ". Nothing was shared, read from or written to Metricool.", card=card,
                for_="creator", unblock="schedule it by hand from the package on the card, or turn package writes on "
                                        "once the profile passes `common.py readiness` and the release is authorized.")
    elif r["state"] == "dependency":
        blocked(cfg, ref, f"Signed off, but production can't schedule it: {d.get('Name')}",
                f"Every check on the card passed for package {meta['package']['digest'][:12]}. Not scheduled: "
                + "; ".join(r["problems"]) + ". Nothing was shared or written to Metricool.", card=card, for_="creator",
                unblock="schedule it by hand from the package on the card, or give production direct planner access.")
    elif r["state"] == "expired":
        then = (f"{reviewer(cfg)} sets a new Publish time on the card; production then makes a new package, posted by its "
                "own instruction." if own and meta["package"].get("post") else
                f"Set a new Publish time on the card once {creator(cfg)} has approved it.")
        emit(cfg, ref, "Question", f"Need a new Publish time: {d.get('Name')}",
             "Not scheduled: " + "; ".join(r["problems"]) + ". Production never moves a slot on its own. " + then,
             card=card, status="Open", for_="reviewer")
    elif r["state"] == "spacing":  # an editorial call for the reviewer, not a failure: the reviewer clears it or picks another time
        meta["spacing_asked"] = r["spacing"]["sig"]
        mark = f"\n[spacing {r['spacing']['sig']}]" if own else ""  # the answer counts for exactly this question
        emit(cfg, ref, "Question", f"Check spacing: {d.get('Name')}",
             f"Every release check passed, but on the same platform a closely related post is under {spacing_hours(cfg):g} hours "
             f"from {when:%a %b %d %I:%M %p}, with no other post between them:\n- "
             + "\n- ".join(f"{m['net']}: \"{m['title']}\" at {m['date']} ({m['gap_h']} h away). Topic {m['verdict']}: "
                           f"{m['why']}" for m in r["spacing"]["matches"])
             + ("\nNothing was written to Metricool. " + (
                 f"To release at this time, {reviewer(cfg)} writes exactly \"{spacing_line(r['spacing']['sig'])}\" as a "
                 "comment on this row from their own Notion account (a Reply alone can't be told apart from anyone "
                 "else's), or sets a new Publish time on the card." if own else
                 "Reply \"Spacing OK\" here to release at this time, or set a new Publish time on the card.")) + mark,
             card=card, status="Open", for_="reviewer")
    elif r["state"] == "partial":
        emit(cfg, ref, "Held", f"Partly scheduled: {d.get('Name')}",
             f"Queued at {when:%a %b %d %I:%M %p}: {', '.join(n for n, s in r['nets'].items() if s == 'queued') or 'none'}. "
             "Not verified: " + "; ".join(r["problems"]) + ". Production retries only the missing ones while the time "
             "is ahead, and never duplicates an entry.", card=card, status="Open", for_="reviewer")
    else:
        size_q = any(p.startswith("SIZE CONFLICT") for p in r["problems"])  # only the creator can say which weight is right
        emit(cfg, ref, "Held", f"Not scheduled, release checks failed: {d.get('Name')}",
             ("Nothing was written to Metricool" + (f" now; queued earlier and left as they are: {', '.join(earlier)}"
                                                    if own and earlier else "") + ". What failed:\n- ")
             + "\n- ".join(r["problems"]) + "\nProduction checks again every sync and "
             + ("releases it automatically, once," if own and auto else "hands it over to be scheduled by hand"
                if own and common.supervised_on(cfg) else "schedules")
             + " once all of these pass.", card=card, status="Open",
             for_="creator" if size_q else "reviewer")
    return record if own else None


def package_decision(cfg: dict, con: sqlite3.Connection, ref: str, card: str, d: dict, row: tuple | None, meta: dict,
                     key: str, snap: dict) -> None:
    """A live highlight's Publish decision under the production review. Schedule releases its signed-off package; Hold and
    Bank only stop what hasn't gone to the planner yet: production never takes a queued post out by itself. Its record
    is saved only over the exact text it was read from (row), or the one release_package checked: save_package."""
    decision, name = d.get("Publish decision"), d.get("Name")
    pk = meta.get("package")
    if not pk:  # no package yet: a Schedule and its time are read when it is made (publish.py)
        row_s = con.execute("select version, status from scripts where source_id = ?", (ref,)).fetchone()
        if decision == "Bank" and row_s and row_s[1] == "pending":
            from script import bank_command  # only the reviewer banks, and Notion must say the reviewer wrote it
            why = bank_command(cfg, card, row_s[0])
            if why:
                blocked(cfg, ref, f"Bank not applied: {name}", f"The card's Publish decision is Bank, but {why}. Nothing "
                        "was banked or changed.", card=card, key=f"bank {key}",
                        unblock=f"{reviewer(cfg)} writes \"Bank v{row_s[0]}\" on the card (a line or a comment) from their "
                                "own Notion account.")
            elif con.execute("update scripts set status = 'held', note = 'banked via Publish decision' where source_id = ? "
                             "and status = 'pending'", (ref,)).rowcount:
                emit(cfg, ref, "Banked", f"Banked: {name}", "Publish decision = Bank, confirmed by "
                     f"{reviewer(cfg)} on the card; nothing renders.", card=card, prod_status="Banked")
            con.commit()
        return
    rel = list((meta.get("release") or {}).values())
    queued = sorted({n for x in rel for n, s in (x.get("nets") or {}).items() if s == "queued"})
    same_time = local_time(cfg, d.get("date:Publish time:start")) == datetime.fromisoformat(pk["slot"])
    record = [row[1] if row else None]  # the record as read for this decision; release_package moves it on
    if decision == "Schedule" and (row[0] or "") != "scheduled":
        if schedule_post(cfg, con, ref, card, d, meta, key, snap, record) == PACKAGE_SAVED:
            return  # its one save was made (or refused) with the scheduled status: never saved again without it
    elif decision == "Schedule" and same_time:  # the card says what is queued (again)
        if is_blocked(cfg, ref):
            rp = blocking(cfg)["reason_property"]
            queue_update(cfg, card, {"Production status": "Scheduled", **({rp: ""} if rp else {})})
            unblocked(cfg, ref)
        meta["decision_applied"] = key
    elif decision == "Schedule" or queued:  # something is in the planner's queue, and the card now says otherwise
        at = pk["slot"].replace("T", " ")
        blocked(cfg, ref, f"Changed after it was queued: {name}",
                f"The card now says {decision} {d.get('date:Publish time:start') or ''}".rstrip() + f", but {', '.join(queued)} is "
                f"already queued in Metricool for {at} ({pk['timezone']}). Production left it as it is.", card=card,
                unblock="change or remove it in Metricool by hand, or put the card back.", key=key)
        meta["decision_applied"] = key
    else:
        supervised_withdraw(cfg, con, ref, card, meta, record, f"the card's Publish decision is now {decision}", name)
        if meta.get("decision_applied") != key:  # a withdrawal left unsettled and retried: the decision isn't reported again
            bank = False
            if decision == "Bank":  # only the reviewer banks; otherwise it is a hold, which stops just as much
                from script import bank_command
                bank = bank_command(cfg, card, pk["version"]) is None
            emit(cfg, ref, "Banked" if bank else "Held", f"{decision}: {name}", "Nothing was scheduled." + (
                "" if bank or decision != "Bank" else f" Held, not banked: banking needs \"Bank v{pk['version']}\" on the "
                f"card from {reviewer(cfg)}'s own Notion account."), card=card, prod_status="Banked" if bank else "Held")
            meta["decision_applied"] = key
    save_package(con, ref, meta, record)  # over the record that was checked, or not at all


def apply_decision(cfg: dict, con: sqlite3.Connection, d: dict, snap: dict) -> None:
    decision, when_s = d.get("Publish decision"), d.get("date:Publish time:start")
    key = f"{decision}|{when_s or ''}"
    for ref in ref_for_card(con, d["url"]):
        row = con.execute("select status, meta from publish where source_id = ?", (ref,)).fetchone()
        meta = read_meta(row[1]) if row else {}
        if meta is None:  # a record that can't be read is never acted on as an ordinary post's
            if package_held(cfg, con, ref):
                hold_package(cfg, con, ref, f"acted on (Publish decision {decision})")
            else:
                print(f"{ref}: its publish record can't be read; Publish decision {decision} not acted on")
            continue
        # an applied decision is done, unless a handoff given since still owes a withdrawal (one left unsettled)
        if meta.get("decision_applied") == key and not (
                decision != "Schedule" and handoffs_owed(meta.get("supervised")) and live_route(cfg, con, ref) == "package"):
            continue
        card = d["url"].split("?")[0]
        route = live_route(cfg, con, ref)
        if route == "package":
            package_decision(cfg, con, ref, card, d, row, meta, key, snap)
            continue
        if package_held(cfg, con, ref, meta):  # its record is left exactly as it is, so the decision is read again
            hold_package(cfg, con, ref, f"acted on (Publish decision {decision})")  # once it is a package again
            continue
        if route == "legacy":  # nothing on the old steps: no release, no unscheduling, no copy swap
            hold_legacy(cfg, con, ref, f"acted on (Publish decision {decision})")
            meta["decision_applied"] = key
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
            con.commit()
            continue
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
        ents, record = entries(meta), None
        if preview_delivery.active(cfg) and not ents and \
                ((row[0] or "") != "draft" or preview_delivery.unsent_draft(row[0], meta)):
            # nothing is in Metricool yet (a release waiting on its checks): the record keeps its state, so publish.py
            # reads it again; "draft" would mark it sent
            if decision == "Schedule" and not when_s:
                emit(cfg, ref, "Question", f"Need a Publish time: {d.get('Name')}", "Publish decision is Schedule but "
                     f"Publish time is empty. Set a date and time ({common.tz_name(cfg)}).", card=card, status="Open",
                     for_="reviewer")
            elif decision == "Schedule":
                meta.pop("at", None)  # due now
            elif decision == "Bank":
                emit(cfg, ref, "Banked", f"Banked: {d.get('Name')}", "Nothing was sent to Metricool.", card=card,
                     prod_status="Banked")
            meta["decision_applied"] = key
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
            con.commit()
            continue
        if decision == "Schedule" and not when_s:
            emit(cfg, ref, "Question", f"Need a Publish time: {d.get('Name')}", "Publish decision is Schedule but "
                 f"Publish time is empty. Set a date and time ({common.tz_name(cfg)}).", card=card, status="Open", for_="reviewer")
            meta["decision_applied"] = key
        elif decision == "Schedule" and (row[0] or "") != "scheduled":
            record = schedule_post(cfg, con, ref, card, d, meta, key, snap)  # a list only if it went as a package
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
                         "Until then it stays scheduled.", card=card, status="Open", for_="reviewer")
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
        if record == PACKAGE_SAVED:  # a scheduled package: its one save was made (or refused) with its status
            continue
        if record is not None:  # released as a package after all: saved only over the record its checks were made on
            save_package(con, ref, meta, record)
            continue
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        con.commit()


VOICEOVER_HOW = (  # what the voiceover step does, for answering questions about it (keep in step with voiceover.py)
    "Drive '{folder}' (top level) is read through rclone; .m4a .mov .mp4 .m4v accepted; videos and screen "
    "recordings give audio only. Each file is copied, size-checked and moved unchanged to Processed. Matching is by the "
    "hook only: the take's opening words must be close (80%+, not exact) to the first line of one card's script "
    "('Voiceover script' section; source/match/recording/plan/notes sections are never the script), beating every other "
    "card by 15 points. File names, Drive file IDs and lifts never decide, so the card needs no Drive details. Ties are "
    "asked, never guessed; the take must end with the sign-off; one take per card; '[Test]' cards are never matched; "
    "production never creates cards. A take with no clear card waits and is matched again every time the cards change "
    "(asked once per reason). A take not rendered yet moves when its card is removed or another card's hook fits it "
    "instead; a rendered one is never moved (a question is posted; Metricool is untouched). Footage is checked after upload when planning: "
    "setup/set-down around sets, then other same-lift clips, then clips slowed evenly to as low as 40%, else a blocker. "
    "Template from the card's Format line: first sentence over the physique front (card's capture or newest one with a "
    "confirmed measurements row), workout switching on each newly named lift, sign-off with a beat; no script analysis. "
    "The plan is posted on the card (Pending, 'Voiceover plan vN ... plan <hash>'); blockers go to a Held log row. Render "
    "only when the card is Approved at that version with the same plan hash; output to Ready, then Metricool as unpublished drafts (one per platform); a newer version swaps the video in.")


def voiceover_records(cfg: dict | None) -> list[dict]:
    p = cfg["data"] / "voiceover.json" if cfg else None
    if not p or not p.exists():
        return []
    out = []
    for tid, t in json.loads(p.read_text()).get("takes", {}).items():
        m, plan = t.get("match") or {}, t.get("plan") or {}
        out.append({"take": tid, "file": t.get("original"), "status": t.get("status"), "card": m.get("card_title"),
                    "matched_by": m.get("by"), "why": (m.get("why") or t.get("why") or "")[:200] or None,
                    "version": t.get("version"), "plan": plan.get("hash"), "blockers": (plan.get("blockers") or [])[:2],
                    "shots": [f"{x['clip']}" + (f" at {x['speed']:.0%} speed" if x.get("speed") else "")
                              for x in plan.get("timeline") or []],
                    "received": t.get("received"), "posted": t.get("posted"), "rendered": t.get("output")})
    return out


def records(con: sqlite3.Connection, cfg: dict | None = None) -> str:
    vo = {"voiceovers": voiceover_records(cfg),
          "voiceover_workflow": VOICEOVER_HOW.replace("{folder}", ((cfg or {}).get("voiceover") or {}).get("drive_folder")
                                                      or "the voiceover folder")}
    rec = {"scripts": [dict(zip(("ref", "version", "status", "note", "card", "title"), r)) for r in con.execute(
               "select source_id, version, status, substr(coalesce(note,''),1,300), page_url, "
               "json_extract(plan, '$.title') from scripts order by updated_at desc limit 15")],
           "publish": [{"ref": r[0], "status": r[1], "metricool": {n: {k: e.get(k) for k in ("uuid", "plannerUrl")}
                                                                   for n, e in entries(read_meta(r[2])).items()}}
                       for r in con.execute("select source_id, status, meta from publish order by rowid desc limit 15")]}
    return json.dumps(vo, ensure_ascii=False)[:7000] + "\n" + json.dumps(rec, ensure_ascii=False)[:9000]


def utc_z(start: str | None) -> str | None:
    """A Notion date as the view query returns it: a date stays a date, a date-time becomes UTC with ".000Z"
    ("2026-12-11T18:40:00.000-05:00" → "2026-12-11T23:40:00.000Z"). Decision keys stored per post use this form."""
    if not start or "T" not in start:
        return start
    t = datetime.fromisoformat(start.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def log_rows(cfg: dict, requests: bool = False) -> list[dict]:
    """The open Production log rows (Status = Open, oldest first), read by code. Rows of the request handler
    (dot_requests.py) are left out unless requests: no other step or model reads them."""
    import dot_requests
    import notion_api
    log = []
    for p in notion_api.query(cfg, page_id(cfg["notion"]["log_open_view"].split("?")[0]),
                              {"filter": {"property": "Status", "select": {"equals": "Open"}},
                               "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}):
        if p.get("archived") or p.get("in_trash"):
            continue
        notion_api.require_props(cfg, p, ("Entry", "Details", "For", "Ref", "Reply", "Status", "Type", "Who", "Card"))
        r = {k: v if isinstance(v := notion_api.prop(p, k), str) else None
             for k in ("Entry", "Details", "For", "Ref", "Reply", "Status", "Type", "Who")}
        r["Card"] = ["https://app.notion.com/p/" + x["id"].replace("-", "")
                     for x in notion_api.prop(p, "Card") or []]
        r["url"] = "https://app.notion.com/p/" + p["id"].replace("-", "")
        if common.one_pass(cfg):  # who wrote the row and who last edited it (a reply is an edit): Notion's own record
            r["created_by"] = (p.get("created_by") or {}).get("id")
            r["edited_by"] = (p.get("last_edited_by") or {}).get("id")
            r["created"] = p.get("created_time")
        log.append(r)
    if not requests and dot_requests.enabled(cfg):
        known = dot_requests.request_rows(cfg)
        log = [r for r in log if dot_requests.page_id(r["url"]) not in known and not dot_requests.is_request(cfg, r)]
    return log


def read_views(cfg: dict) -> dict:
    """The two saved views, read by code through the Notion API (no model), as rows shaped like the view query's:
    the open Production log rows (Status = Open, oldest first) and the cards with a Publish decision."""
    import notion_api
    nc = cfg["notion"]

    def url(p):
        return "https://app.notion.com/p/" + p["id"].replace("-", "")

    def text(p, k):
        v = notion_api.prop(p, k)
        return v if isinstance(v, str) else None

    import dot_requests
    log, decisions = log_rows(cfg, requests=True) if dot_requests.enabled(cfg) else log_rows(cfg), []
    for p in notion_api.query(cfg, page_id(nc["decisions_view"].split("?")[0]),
                              {"filter": {"property": "Publish decision", "select": {"is_not_empty": True}}}):
        if p.get("archived") or p.get("in_trash"):
            continue
        notion_api.require_props(cfg, p, ("Name", "Publish decision", "Publish time", "Production status"))
        when = notion_api.prop(p, "Publish time") or {}
        decisions.append({"Name": text(p, "Name"), "Publish decision": text(p, "Publish decision"),
                          "Production status": text(p, "Production status"),
                          "date:Publish time:start": utc_z(when.get("start")) if isinstance(when, dict) else None,
                          "url": url(p)})
    return {"log": log, "decisions": decisions}


def spacing_line(sig: str) -> str:
    """The reviewer's answer that clears exactly one spacing question (its code names the question)."""
    return f"Spacing OK {sig[:12]}"


def spacing_cleared(cfg: dict, con: sqlite3.Connection, r: dict) -> str | None:
    """An answer on the spacing question of a release package. It clears exactly the question it answers, and only as
    one exact command, "Spacing OK <code>", written as a comment (or a line) on the question's own row by the reviewer's
    own Notion account: the code and the row's mark name the package and every neighbour as they were when it was
    asked, and it must be the question production is waiting on now. The Reply property, the row's last editor or a
    reply that merely contains the words never clear it ("Spacing OK? Please hold." doesn't). Anything else clears
    nothing; the row is closed with why, and the question is asked afresh on the next release attempt. Returns the
    note for the row, or None when the row isn't such an answer or nothing has been said on it yet."""
    import notion_api
    from release import SPACING_MARK
    ref = (r.get("Ref") or "").strip()
    if not (r["Entry"].startswith("Check spacing") and packaged(cfg, con, ref)):
        return None
    meta = json.loads((con.execute("select meta from publish where source_id = ?", (ref,)).fetchone() or ["{}"])[0] or "{}")
    mark = SPACING_MARK.search(r.get("Details") or "")
    rev = reviewer(cfg)  # production's own notes on the row (a row opened again keeps them) are nobody's answer
    reply = "\n".join(x for x in (r.get("Reply") or "").splitlines() if not x.startswith("— production:")).strip()
    if not mark:
        if not reply:
            return None
        why = "the row doesn't name the question it asks"
    else:
        line = spacing_line(mark[1])
        cmd = re.compile(rf"\s*spacing\s+ok\s*[·:\-–—]?\s*{mark[1][:12]}\s*[.!]?\s*", re.I)
        said = notion_api.command_by(cfg, r["url"], cmd, common.identity(cfg, "reviewer"), r.get("created"))
        if not reply and said in ("missing", "no account", "after unknown"):
            return None  # nothing said on it yet: the question stays open, and nothing is read into silence
        if reply and not cmd.fullmatch(reply):
            why = f"the reply says \"{reply[:80]}\", not exactly \"{line}\""
        elif said:
            why = notion_api.command_why(said, rev, line, "a spacing answer") + (
                ". A Reply can't be told apart from anyone else's: it has to be a comment on this row" if reply else "")
        elif mark[1] != meta.get("spacing_asked"):
            why = "it answers an earlier spacing question; the package, the time or the posts around it have changed since"
        else:
            why = None
    if not why:
        meta["spacing_ok"] = mark[1]
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        con.commit()
        return ("Cleared for exactly the package, time and nearby posts this question named: production releases on this "
                "sync if every other check still passes, and asks again if any of them has changed.")
    meta.pop("release_reported", None)  # the next release attempt asks again, on a new row
    con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
    con.commit()
    return f"Not cleared: {why}. Production asks again on the next release attempt if the spacing still applies."


def follow_up(cfg: dict, who: str | None, legacy: str, *said) -> str:
    """For on a question production can't finish. Off, or the reviewer's own question: legacy. Opted in: the reviewer,
    or the creator when the whole text is protected or the setup is unusable."""
    if not contact(cfg)["on"] or who == reviewer(cfg):
        return legacy
    return contact_for(cfg, creator(cfg), "operational", *said)


def inbox(cfg: dict, con: sqlite3.Connection, snap: dict) -> None:
    try:
        res = read_views(cfg)
    except Exception as e:  # noqa: BLE001  (the API can't read them now: read the views through Claude as before)
        res = {"error": f"Notion API read failed: {str(e)[:150]}"} if common.api_only(cfg) else None
        if res is None:
            print(f"log: Notion API read failed ({str(e)[:150]}); reading the views through Claude")
    if res is None:
        with common.attempt_context(task="notion-read-fallback",
                                    job_id=job(cfg, "notion-read", cycle(cfg, "inbox"))):
            res = json_in(run_claude(READ_PROMPT.format(log_view=cfg["notion"]["log_open_view"],
                                                        cal_view=cfg["notion"]["decisions_view"]),
                                     tools=NOTION_Q, timeout=600))
    if res.get("error"):
        print(f"log: could not read Notion ({str(res['error'])[:200]}); will retry")
        trouble(cfg, "production-log", "reading the Production log and decisions", str(res["error"]),
                contact_class="technical")
        (cfg["data"] / ".sync-inbox").unlink(missing_ok=True)
        return
    trouble_cleared(cfg, "production-log", "reading the Production log and decisions")
    beat(cfg, "inbox-read")
    if (cfg.get("alerts") or {}).get("enabled") is True or (cfg.get("dashboard") or {}).get("enabled") is True:
        import watcher_health
        watcher_health.decisions(cfg, res.get("log") or [])
    rows = [r for r in res.get("log") or [] if (r.get("Who") != "Production" and r.get("For") in ("Production", "Everyone"))
            or (r.get("Who") == "Production" and (r.get("Reply") or "").strip())
            # a package's spacing question is answered by a comment on its row, so it is looked at with no Reply too
            or (r.get("Who") == "Production" and common.one_pass(cfg) and (r.get("Entry") or "").startswith("Check spacing"))]
    for d in res.get("decisions") or []:  # rows mode returns the date as "Publish time"
        d.setdefault("date:Publish time:start", d.get("Publish time"))
    ob = cfg["data"] / "outbox.jsonl"  # rows production already answered this run, not yet sent: don't answer again
    waiting = {json.loads(x).get("update") for x in ob.read_text().splitlines() if x.strip()} if ob.exists() else set()
    rows = [r for r in rows if r.get("url") not in waiting]
    import dot_requests
    if dot_requests.enabled(cfg):  # a Dot request is only recorded here; dot_requests.py answers it
        rows = dot_requests.intake(cfg, rows)
    for r in rows:
        r["Entry"] = (r.get("Entry") or "").replace("\\[", "[").replace("\\]", "]")
        r["Ref"] = re.sub(r"\\([\\_*#\[\]`~])", r"\1", r.get("Ref") or "")  # Notion markdown escapes "src\_…"
    waiting_relays = [r for r in rows if owner_relay_waiting(cfg, r)]  # (3) a reply never closes an owner relay
    for r in waiting_relays:
        print(f"log: '{r['Entry'][:60]}' stays open: it waits for the creator's decision, not a log reply")
    rows = [r for r in rows if r not in waiting_relays]
    if common.one_pass(cfg) and rows:  # rows about a live candidate join it: no model, no second analysis or card
        import live
        st, left = live.load(cfg), []
        for r in rows:
            if r.get("Who") == "Production":
                said = (r.get("Reply") or "").strip()
                note = (live.take_answer(cfg, st, r) if said else None) or spacing_cleared(cfg, con, r)
                if not note and not said:
                    continue  # a question nobody has answered yet: it stays open as it is
                props = {"Status": "Done", "Reply": "\n".join(x for x in (said, f"— production: {note}") if x)} if note else None
            else:
                try:
                    note = live.propose_format(cfg, con, r)
                except Exception as e:  # noqa: BLE001  (this row stays open and is tried again)
                    print(f"log: couldn't write down the format ({str(e)[-200:]}); will retry")
                    trouble(cfg, r["url"], "writing down a reusable format", str(e)[-400:], contact_class="technical")
                    continue
                props = {"Status": "Done", "Reply": f"Production: {note}"} if note else live.coalesce(cfg, st, r)
            if props:
                live.save(cfg, st)
                queue_update(cfg, r["url"], props)
                print(f"log: '{r['Entry'][:60]}' joined to its live candidate")
            else:
                left.append(r)
        rows = left
    for r in rows:
        ref = (r.get("Ref") or "").strip()
        if r.get("Who") == "Production" and ref and package_held(cfg, con, ref):
            # an answer about a held package (a spacing answer, an unscheduling confirmation, a reply to a held script)
            # changes nothing: the row stays open as it is, and is read as usual once it is a package again
            print(f"log: reply on {ref} left open: its release package is held")
            continue
        if r.get("Who") == "Production":  # someone answered production's question
            base, ctag = (ref.split("#")[0], f"-{ref.split('#')[1]}") if "#" in ref else (ref, "")
            if ref and con.execute("select 1 from scripts where source_id = ? and status = 'held'", (ref,)).fetchone():
                save_reply(cfg, con, ref, r)
                con.execute("update scripts set status = 'pending' where source_id = ?", (ref,))
                con.commit()
                note = "Picked up: the script is checked again with this answer."
            elif ref and (cur := con.execute("select version, status, page_url, json_extract(plan, '$.title') from scripts "
                                             "where source_id = ?", (ref,)).fetchone()):
                # the post has a card and isn't held: the answer goes into its next revision, and says where it stands
                save_reply(cfg, con, ref, r)
                state = {"pending": "is on the card waiting for review", "rendered": "is rendered"}.get(cur[1], cur[1])
                note = (f"Picked up: {cur[3]} v{cur[0]} {state} ({(cur[2] or '').split('?')[0]}). Check whether it already "
                        "does this; if not, set Changes requested on the card and this answer goes into that revision.")
            elif re.fullmatch(r"src_[0-9a-f]+#c\d+", ref) and con.execute(
                    "select 1 from sources where id = ?", (ref.split("#")[0],)).fetchone() \
                    and not con.execute("select 1 from scripts where source_id = ?", (ref,)).fetchone():
                from script import queue_cut  # an idea from a take that never got a card: plan it from the take
                queue_cut(cfg, ref, f"{r['Entry']}\n{r.get('Details') or ''}\nREVIEWER'S ANSWER (takes precedence):\n"
                                    f"{r['Reply']}")
                note = ("Picked up: production plans this cut from the existing take on the next card check and "
                        "posts it Pending on a new card. Nothing renders until it's approved.")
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
                pm["spacing_ok"] = pm.get("spacing_asked")  # only for the posts and time the reviewer was shown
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
        elif re.fullmatch(r"src_[0-9a-f]+#c\d+", ref) and con.execute(
                "select 1 from sources where id = ?", (ref.split("#")[0],)).fetchone() \
                and not con.execute("select 1 from scripts where source_id = ?", (ref,)).fetchone():
            # a new cut asked for from a take already in production (Ref names a post that has no card yet)
            from script import queue_cut
            queue_cut(cfg, ref, f"{r['Entry']}\n{r.get('Details') or ''}", row=r["url"])
            queue_update(cfg, r["url"], {"Reply": "Production (status): queued. The cut is planned from the existing "
                                                  "take on the next card check and posted Pending on a new card; this row "
                                                  "is closed with the link when it's posted. Nothing renders until it's "
                                                  "approved."})
            print(f"log: '{r.get('Entry')}' queued as a new cut from {ref}")
        else:  # a question, decision or note for production
            cre, rev = creator(cfg), reviewer(cfg)
            tail = (cfg["data"] / "watch.log").read_text()[-3000:] if (cfg["data"] / "watch.log").exists() else ""
            try:
                with common.attempt_context(task="log-answer", job_id=job(cfg, "log-answer", r.get("url"))):
                    ans = json_in(run_claude(ANSWER_PROMPT.format(
                        creator=cre, reviewer=rev, who=r.get("Who"), kind=r.get("Type"), entry=r.get("Entry"),
                        details=r.get("Details") or "", records=records(con, cfg), log_tail=tail), timeout=300))
            except Exception as e:  # noqa: BLE001
                print(f"log: couldn't answer '{r.get('Entry')}' ({str(e)[-150:]}); will retry")
                continue
            kind, text = ans.get("kind"), (ans.get("answer") or "").strip()
            if kind == "facts" and text:  # fully answered from the records: done
                queue_update(cfg, r["url"], {"Status": "Done", "Reply": "Production: " + text})
                print(f"log: answered '{r.get('Entry')}'")
            elif kind == "decision":  # facts only; the decision stays open with whoever makes it
                who = cre if ans.get("decision_for") == cre else rev
                # the model's label never sends protected text, or an unusable setup's question, away from the creator
                if contact(cfg)["on"] and contact_for(cfg, cre, "operational", r.get("Entry"), r.get("Details"),
                                                      r.get("Reply"), text) == cre:
                    who = cre
                queue_update(cfg, r["url"], {"For": who, "Reply": f"Production (facts): {text}\nDecision left to {who}."})
                print(f"log: '{r.get('Entry')}' passed to {who}")
            elif kind == "blocked":  # production can't do it: say so, with the reason, on the row and the card
                why = (ans.get("why") or text or "production's records show it can't do this").strip()
                unblock = (ans.get("unblock") or "").strip()
                asker = r.get("Who") if r.get("Who") in (rev, cre) else rev
                follow = follow_up(cfg, r.get("Who"), asker, r.get("Entry"), r.get("Details"), why, unblock, text)
                queue_update(cfg, r["url"], {"For": follow, "Reply": f"Production (blocked): {why}"
                                             + (f"\nTo unblock: {unblock}" if unblock else "")})
                moved = follow != asker  # opted in: the new row goes where this one does
                blocked(cfg, ref or r["url"], f"Can't do: {r.get('Entry')}"[:180], why,
                        card=card_for(con, ref) if ref else None, unblock=unblock,
                        for_="creator" if moved or asker != rev else "reviewer",
                        contact_class="operational" if moved and follow == rev else None)
                print(f"log: '{r.get('Entry')}' blocked: {why[:150]}")
            elif kind == "request":  # production acts through the card; the row stays open until it's delivered
                asker = r.get("Who") if r.get("Who") in (rev, cre) else rev
                queue_update(cfg, r["url"], {"For": follow_up(cfg, r.get("Who"), asker, r.get("Entry"),
                                                              r.get("Details"), text),
                                             "Reply": f"Production (status): {text}\nNot done yet: production acts on "
                                                      "this through the card. Close this row once it's delivered."})
                print(f"log: '{r.get('Entry')}' acknowledged as a request; left open")
            else:  # the records don't fully answer it: stays open
                queue_update(cfg, r["url"], {"For": follow_up(cfg, r.get("Who"), rev if r.get("Who") != rev else cre,
                                                              r.get("Entry"), r.get("Details"), text),
                                             "Reply": f"Production (facts): {text or 'The records do not show this.'}\n"
                                                      "Not resolved: production's records don't fully answer this."})
                print(f"log: '{r.get('Entry')}' left open: records don't fully answer it")
    for d in res.get("decisions") or [] if not NO_METRICOOL else []:
        apply_decision(cfg, con, d, snap)
    if common.one_pass(cfg):  # a supervised handoff whose card's decision was cleared is withdrawn (writes no planner)
        withdraw_cleared(cfg, con, res.get("decisions") or [])


# ---------- 3. metricool ----------
def metricool(cfg: dict, con: sqlite3.Connection, snap: dict) -> dict:
    mc = cfg["metricool"]
    tz = common.tz_name(cfg)
    failures = []
    posts = routine_planner.read(cfg, job(cfg, "planner-read", cycle(cfg, "metricool")), lambda: read_planner(cfg, 60), failures)
    if posts is None:
        reason = failures[-1] if failures else "unknown"
        print(f"metricool: could not read the planner ({reason}); will retry")
        trouble(cfg, "metricool", "reading the Metricool planner", f"planner verification: {reason}",
                contact_class="technical")
        return snap
    trouble_cleared(cfg, "metricool", "reading the Metricool planner")
    owner, media_ref = {}, {}  # uuid -> post ref, media -> post ref
    for ref, meta_s in con.execute("select source_id, meta from publish").fetchall():
        for n, e in entries(read_meta(meta_s)).items():  # well-formed entries only; the rest of a record still counts
            if _uuid_ok(e.get("uuid")):
                owner[str(e["uuid"])] = ref
                if snap.get(str(e["uuid"]), {}).get("media"):
                    media_ref[snap[str(e["uuid"])]["media"]] = ref
    first = not snap
    held: dict = {}

    def is_held(ref: str) -> bool:  # package_held(), once per post in this pass
        if ref not in held:
            held[ref] = bool(ref) and package_held(cfg, con, ref)
        return held[ref]
    for u, p in posts.items():
        if not isinstance(p, dict):
            continue  # an entry that can't be read: nothing is told or marked from it
        ref = owner.get(u) or media_ref.get(p.get("media")) or ""
        old = snap.get(u) if isinstance(snap.get(u), dict) else None
        if is_held(ref):  # a held package's record and card are left exactly as they are, whatever happened to the
            # entry outside production (made, changed or went out): not adopted, not marked, no notice on its card
            if not first and old != {k: p.get(k) for k in (old or {})}:
                print(f"{ref}: release package held; its planner entry {u} changed, and its record and card are left "
                      "as they are")
            continue
        card = card_for(con, ref) if ref else None
        what = f"{p.get('title') or p.get('text')!s} ({', '.join(p.get('networks') or {})})"
        recent = datetime.fromisoformat(p.get("date") or "2000-01-01T00:00:00") > datetime.now() - timedelta(days=3)
        if not first and old is None and u not in owner and (p.get("draft") or recent):
            emit(cfg, ref or "unknown", "Changed outside pipeline", f"New Metricool entry made outside production: {what}",
                 f"{'Draft' if p.get('draft') else 'Scheduled'} for {p.get('date')}. uuid {u}.", card=card,
                 prod_status="Changed outside pipeline" if card else None)
            if ref:  # adopt it so later changes are tracked against this post
                row = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
                meta = read_meta(row[0]) if row else None
                if meta and meta.get("per_network") and isinstance(meta.get("metricool"), dict):
                    meta["metricool"][f"{'+'.join(p.get('networks') or {})}*{u[-4:]}"] = {"uuid": u}
                    con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
        elif old and (old.get("date") != p.get("date") or old.get("draft") != p.get("draft")
                      or old.get("text") != p.get("text")):
            emit(cfg, ref or "unknown", "Changed outside pipeline", f"Metricool entry changed outside production: {what}",
                 f"Was {'draft' if old.get('draft') else 'scheduled'} {old.get('date')}; now "
                 f"{'draft' if p.get('draft') else 'scheduled'} {p.get('date')}"
                 + ("; text edited" if old.get("text") != p.get("text") else "") + f". uuid {u}.", card=card,
                 prod_status="Changed outside pipeline" if card else None)
        for n, s in _nets(p).items():
            was = _nets(old).get(n, {}).get("status")
            if str(s.get("status")).upper() == "PUBLISHED" and str(was).upper() != "PUBLISHED" and not first:
                emit(cfg, ref or "unknown", "Published", f"Published on {n}: {p.get('title') or p.get('text')}",
                     s.get("url") or "", card=card, prod_status="Published")
                if card and s.get("url"):
                    queue_update(cfg, card, {"Published post": s["url"]})
                if ref:
                    con.execute("update publish set status = 'published' where source_id = ?", (ref,))
    for u, old in snap.items():
        if not isinstance(old, dict):
            continue
        if u not in posts and not first and not any(str(s.get("status")).upper() == "PUBLISHED"
                                                    for s in _nets(old).values()):
            when = datetime.fromisoformat(old.get("date") or "2000-01-01T00:00:00")
            ref = owner.get(u, "")
            if is_held(ref):  # nothing is posted for, or marked on, a held package: not even that it left the planner
                print(f"{ref}: release package held; its planner entry {u} left the planner, and its record and card are "
                      "left as they are")
                continue
            if not old.get("draft") and when <= datetime.now():  # went out on time, then left the planner list
                emit(cfg, ref or "unknown", "Published", f"Went out (left Metricool after its time): {old.get('title')}",
                     f"Was scheduled for {old.get('date')} on {', '.join(old.get('networks') or {})}; Metricool no longer "
                     f"lists it. Check the platform to confirm. uuid {u}.", card=card_for(con, ref) if ref else None,
                     prod_status="Published" if ref else None)
            elif old.get("draft") or when > datetime.now() - timedelta(days=PLANNER_LOOKBACK_DAYS):
                emit(cfg, ref or "unknown", "Changed outside pipeline", f"Metricool entry deleted: {old.get('title')}",
                     f"It was {'a draft' if old.get('draft') else 'scheduled'} for {old.get('date')}. uuid {u}.",
                     card=card_for(con, ref) if ref else None)
    # a package's entries, and a held live highlight's, are never moved by production, not even a draft's placeholder
    # (nor one whose record carries a package production no longer handles as one: package_held)
    roll_placeholders(cfg, posts, {u: r for u, r in owner.items()
                                   if live_route(cfg, con, r) is None and not package_held(cfg, con, r)})
    clear_posted(cfg, con, posts, snap)
    con.commit()
    return {u: {k: p.get(k) for k in ("date", "draft", "networks", "media", "title", "text")} for u, p in posts.items()
            if isinstance(p, dict)}


def roll_placeholders(cfg: dict, posts: dict, owner: dict, limit: int = 3) -> None:
    """Unpublished drafts of production's posts carry a placeholder date (never a chosen time). Move it forward
    before it comes close, so banked drafts stay inside every planner lookup window (back PLANNER_LOOKBACK_DAYS)."""
    soon = datetime.now() + timedelta(days=2)
    for u, p in posts.items():
        if limit and u in owner and isinstance(p, dict) and p.get("draft") and datetime.fromisoformat(p.get("date") or "2000-01-01T00:00:00") < soon:
            r = set_schedule(cfg, u, None, only_if_draft=True)
            print(f"{owner[u]}: draft {u} placeholder date moved forward ({r.get('status')})")
            if r.get("status") == "ok":
                p["date"] = r.get("date") or p.get("date")
            limit -= 1


def _published(s) -> bool:
    st = s.get("status") if isinstance(s, dict) else None
    return isinstance(st, str) and st.upper() == "PUBLISHED"


def went_out(u: str, posts: dict, snap: dict, platforms: tuple = ()) -> bool:
    """Is there positive proof that this Metricool entry went live on every network it was for, each of platforms
    among them? Read from the planner as it is now, or, only once the entry has left it, from the last snapshot of it.
    Only a PUBLISHED status counts, network by network: neither the passing of its scheduled time nor another network
    having published proves a platform went out, and anything that can't be read (an entry or snapshot without
    networks, with one that isn't a mapping, with a network key that isn't a plain platform name (blank, padded or
    malformed, as _platform reads it), or without one of platforms) is never taken as out."""
    src = posts.get(u) if u in posts else snap.get(u)
    raw = src.get("networks") if isinstance(src, dict) else None
    if not isinstance(raw, dict) or not raw or not all(_platform(n) and isinstance(s, dict) for n, s in raw.items()):
        return False
    return all(_published(s) for s in raw.values()) and all(n in raw for n in platforms)


_PLANNER_ID = re.compile(r"[0-9A-Za-z-]+")  # a Metricool uuid as publish reads it from the reply


def _cleanup_id(u) -> str | None:
    """A stored planner entry id exactly as it is kept, when it is one: a string of a Metricool uuid's characters with
    no padding, so it is the very key its planner ownership (owner[str(uuid)]) and the planner read use. Anything else
    (padded, empty, a number, a mapping, a flag) is never matched up to a published entry."""
    return u if isinstance(u, str) and _PLANNER_ID.fullmatch(u) else None


def _platform(n) -> bool:
    return isinstance(n, str) and bool(n) and n == n.strip() and "+" not in n and "*" not in n


def cleanup_entries(meta) -> list[tuple[str, tuple[str, ...]]] | None:
    """Every planner entry of a publish record, read unfiltered, for the step that removes its files: each exact id with
    the platforms its record ties it to, or None when the record can't be read as complete. Unlike entries() (which
    keeps a record's valid entries, for its planner ownership), nothing is left out here: a malformed or missing entry,
    an id that isn't exact or is repeated, an expected platform ("networks", else the platforms the record's entries
    are kept under) without its own entry, or an entry whose platforms can't be read means the post is never taken as
    live everywhere, so neither the keep timer nor the removal starts.
    - per network: the entry kept under a platform is that platform's; one adopted from outside production is kept
      under "<platform>+<platform>*<id end>" and is tied to each platform named there.
    - one shared entry for every network (older records): tied to every platform the record lists, and in any case
      only proved out when every network it shows is published (went_out)."""
    if not isinstance(meta, dict):
        return None
    m = meta.get("metricool")
    if not isinstance(m, dict) or not m:
        return None
    nets = meta.get("networks")
    if nets is not None and (not isinstance(nets, list) or not all(_platform(n) for n in nets)
                             or len(set(nets)) != len(nets)):
        return None
    if not meta.get("per_network"):
        u = _cleanup_id(m.get("uuid"))
        return [(u, tuple(nets or ()))] if u else None
    out = []
    for k, e in m.items():
        u = _cleanup_id(e.get("uuid")) if isinstance(e, dict) else None
        if not u or not isinstance(k, str):
            return None
        head, adopted, tail = k.partition("*")
        plats = tuple(head.split("+")) if adopted else (k,)
        if (adopted and not tail) or not all(_platform(n) for n in plats):
            return None
        out.append((u, plats))
    expected = nets or [k for k in m if "*" not in k]  # read as the rest of sync reads it
    if not expected or not set(expected) <= set(m):
        return None  # each expected platform needs the entry kept under its own name
    return out if len({u for u, _ in out}) == len(out) else None


def _stamp(s) -> datetime | None:
    """A stored UTC stamp (all_live_at), or None when it isn't one."""
    try:
        t = datetime.fromisoformat(s) if isinstance(s, str) else None
    except ValueError:
        return None
    return t if t is not None and t.tzinfo is not None else None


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
        meta = read_meta(meta_s)
        if meta is None or package_held(cfg, con, ref, meta) or live_route(cfg, con, ref):
            continue  # a release package's file stays where its card says it is; a held one is left as it is
        ents = cleanup_entries(meta)  # every entry, unfiltered, with its platforms: one that can't be read keeps the files
        if "ready_cleared" in meta or not ents or not all(went_out(u, posts, snap, plats) for u, plats in ents):
            continue  # each platform needs its own proof that it went out
        if "all_live_at" not in meta:  # keep the exact approved export 48 h after the last platform went live
            meta["all_live_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), ref))
            continue
        live_at = _stamp(meta["all_live_at"])  # one that is there but can't be read (empty, no UTC offset) is kept as is
        now = datetime.now(timezone.utc)
        if live_at is None or live_at > now or now - live_at < timedelta(hours=READY_KEEP_H):
            continue  # a stamp that can't be read, or is later than now, keeps the files, as they are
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


NO_METRICOOL = False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-metricool", action="store_true", help="test runs: don't read or change Metricool or act on "
                    "Publish decisions; the Production log is still read and answered")
    a = ap.parse_args()
    global NO_METRICOOL
    NO_METRICOOL = a.no_metricool
    cfg = pipeline(a.pipeline)
    if not (cfg.get("notion") or {}).get("log"):
        return
    with common.single_writer(cfg) as mine:
        if not mine:
            print("sync: another production run is writing; this one leaves it to that run")
            return
        with common.ledger(cfg, "sync"):
            run(cfg, a.force)


def run(cfg: dict, force: bool) -> None:
    con = sqlite3.connect(cfg["data"] / "studio.db")
    snap_p = cfg["data"] / "metricool-snapshot.json"
    snap = json.loads(snap_p.read_text()) if snap_p.exists() else {}
    try:
        if (cfg.get("metricool") or {}).get("brand_id") and not NO_METRICOOL \
                and due(cfg, "metricool", metricool_every(cfg, snap), force) and planner_needed(cfg, con):
            snap = metricool(cfg, con, snap)  # first, so decisions act on Metricool as it is now
        if due(cfg, "inbox", INBOX_EVERY_MIN, force):
            inbox(cfg, con, snap)
    except Exception as e:  # noqa: BLE001
        print(f"sync FAILED {str(e)[-300:]}")
        trouble(cfg, "sync", "the Notion and Metricool sync", str(e)[-400:], contact_class="protected",  # may be sign-in
                unblock="if the error is about Claude's sign-in or usage limit, run `claude setup-token` or wait for the "
                        "limit to reset. Production keeps retrying by itself and clears this once it works.")
    else:
        trouble_cleared(cfg, "sync", "the Notion and Metricool sync")
    con.commit()  # what the decisions changed (a bank, a decision applied) is kept; without it each sync redid them
    snap_p.write_text(json.dumps(snap, indent=1, ensure_ascii=False))
    try:
        flush(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"log flush FAILED {str(e)[-300:]}; will retry")


if __name__ == "__main__":
    main()

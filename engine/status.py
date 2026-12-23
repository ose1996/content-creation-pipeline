#!/usr/bin/env python3
"""Status page: one page, workspace/<name>/status.html, written once; watch.sh only updates its data
(workspace/<name>/status-data.js) every minute, and the open page reloads that data every 30 seconds by itself.

Shows what the watcher is doing right now, where every post stands (from production's own records, not a live card
read), the renders in the ready folder, the newest B-roll and recent activity. Read-only: it never changes anything.
Usage: python3 engine/status.py <pipeline>
"""
from __future__ import annotations

import html
import json
import math
import time
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import pipeline  # noqa: E402

STEPS = {"script.py": {"check": "Reading cards; rendering approved versions", "new": "Writing scripts for new videos"},
         "sync.py": "Syncing the Production log and Metricool", "revise.py": "Checking cards for brief changes",
         "broll.py": "Tagging new B-roll", "intake.py": "Receiving or transcribing videos",
         "publish.py": "Sending drafts to Metricool", "ingest.py": "Transcribing a video",
         "live.py": {"run": "Working on a livestream", "pending": "Checking for new livestreams"},
         "voiceover.py": {"run": "Processing voiceovers", "pending": "Checking for voiceovers"},
         "preview_delivery.py": {"run": "Delivering private previews", "pending": "Checking finished previews"}}
KEEP = re.compile(r"posted script|rendered |approved|held|HELD|blocked|banked|Tagged|FAILED|Rendering|swap|"
                  r"asked for changes|banked \d|Got \d|received|transcribed|picked up|answered|passed to|Scheduled|published|"
                  r"plan v\d+ posted|^live |: (matched|unmatched|ambiguous|incomplete) ", re.I)


def local(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00").replace(" ", "T"))
        return (d.astimezone() if d.tzinfo else d).strftime("%b %-d, %-I:%M %p")
    except ValueError:
        return iso[:16]


def running(root: Path) -> list[dict]:
    """Only real Python engine invocations from the running checkout are current Watcher work."""
    result = subprocess.run(["ps", "-axo", "lstart=,command="], capture_output=True, text=True)
    out = []
    engine = re.escape(str(root / "engine"))
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            continue
        executable, _, args = fields[5].partition(" ")
        if not re.fullmatch(r"[Pp]ython(?:\d+(?:\.\d+)*)?", Path(executable).name):
            continue
        match = re.match(r"(?:-[A-Za-z]+\s+)*" + engine + r"/(\w+\.py)\s+\S+(?:\s+(\w+))?", args)
        if not match or match[1] in ("status.py", "model_controls.py", "owner_approvals.py",
                                     "engineering_approvals.py", "approved_deploy.py", "deployment_guard.py",
                                     "render_incidents.py"):
            continue
        step = STEPS.get(match[1], match[1])
        if isinstance(step, dict):
            step = step.get(match[2] or "", match[1])
        out.append({"what": step, "since": " ".join(fields[1:4])[:-3]})
    return out


def progress(root: Path) -> dict | None:
    """Current render progress only from the live renderer's record. The shared lock also covers other work."""
    lock = root / "workspace" / ".render.lock"
    if not lock.exists():
        return None
    try:
        p = json.loads((root / "workspace" / ".render-progress.json").read_text())
        if type(p["pid"]) is not int or p["pid"] <= 0 or float(p["updated"]) < lock.stat().st_mtime - 1:
            return None
        os.kill(p["pid"], 0)
        stage = p.get("stage")
        done, total = int(p.get("done") or 0), int(p.get("total") or 0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if stage == "rendered" and total > 0:
        pct = 0.9 * done / total
        label = f"Rendering frame {done} of {total}" + (f" · {p['eta']} left" if p.get("eta") else "")
    elif stage == "stitched" and total > 0:
        pct = 0.9 + 0.08 * done / total
        label = f"Encoding the video · {done} of {total}"
    elif stage == "checking":
        pct, label = 0.98, "Rendered · checking playback"
    elif stage == "starting":
        pct, label = 0.01, "Starting the render"
    else:
        return None
    return {"post": p.get("post") or "", "pct": max(1, min(99, round(pct * 100))), "label": label}


def approved(d: Path, rows: list[dict]) -> set[str]:
    """Ids of rows still waiting on review that the watcher's own card check already saw Approved for that version
    (data/render-queue.json for talking heads, the take's "approved" for voiceovers). No Notion reads here: an
    approval shows once the watcher has checked the card.

    A missing file is an empty queue; raises when the file can't be read or isn't a queue, which is unknown."""
    try:
        q = json.loads((d / "render-queue.json").read_text())
    except FileNotFoundError:
        q = {}
    if not (isinstance(q, dict) and all(type(v) is int for v in q.values())):
        raise ValueError("not a render queue")
    return {r["id"] for r in rows if r.get("_waiting") and r.get("v") is not None
            and (q.get(r["id"]) == r["v"] or r.get("_approved") == r["v"])}


def plain(status: str, note: str | None, version: int, pub: str | None) -> tuple[str, str]:
    note = note or ""
    if status == "pending":
        return f"Waiting for {WHO['reviewer']}'s review of v{version}", "wait"
    if status == "rendered":
        return {"scheduled": "Scheduled", "published": "Published", "draft": "Rendered; draft in Metricool"}.get(
            pub or "", "Rendered") + f" (v{version})", "ok"
    if status == "held":
        if note.startswith("banked"):
            return "Banked", "off"
        if note.startswith("blocked"):
            return f"Held: {WHO['reviewer']} asked for something production can't do yet (v{version})", "bad"
        if "QA failed" in note:
            return f"Held: v{version} failed playback checks", "bad"
        return f"Held (v{version})", "bad"
    return {"superseded": "Replaced", "manual": "Handled by hand"}.get(status, status), "off"


VO_STATUS = {  # take status → (what it means, tone)
    "received": ("Received: transcribing", "wait"), "prepared": ("Matching to a card", "wait"),
    "matched": ("Matched: planning the edit", "wait"), "planned": ("Plan ready (not posted)", "wait"),
    "posted": ("Plan v{v} pending your approval", "wait"), "rendered": ("Rendered v{v}: in the Ready folder", "ok"),
    "blocked": ("Held: {why}", "bad"), "held": ("Held: {why}", "bad"), "failed": ("Couldn't read it: {why}", "bad"),
    "unmatched": ("No card matched: question in the Production log", "bad"),
    "ambiguous": ("More than one card fits: question in the Production log", "bad"),
    "incomplete": ("Doesn't end with the sign-off: question in the Production log", "bad")}


VO_PUBLISH = {"draft": ("Rendered v{v}: drafts in Metricool", "ok"), "copy": ("Rendered v{v}: waiting for {who}'s post copy", "wait"),
              "failed": ("Rendered v{v}: not in Metricool yet (see the Production log)", "bad"),
              "scheduled": ("Scheduled (v{v})", "ok"), "published": ("Published (v{v})", "ok")}


def voiceovers(d: Path) -> list[dict]:
    """One row per voiceover recording: which card it went to and where it stands. Once rendered, where its Metricool
    entries stand (drafts, scheduled, published) comes from the publish record."""
    p = d / "voiceover.json"
    if not p.exists():
        return []
    pubs = {}
    if (d / "studio.db").exists():
        con = sqlite3.connect(d / "studio.db")
        if con.execute("select name from sqlite_master where name='publish'").fetchone():
            pubs = dict(con.execute("select source_id, status from publish where source_id like 'vo_%'").fetchall())
        con.close()
    rows = []
    for tid, t in json.loads(p.read_text()).get("takes", {}).items():
        m, plan = t.get("match") or {}, t.get("plan") or {}
        why = ((plan.get("blockers") or [None])[0] or t.get("why") or "see the Production log")[:140]
        label, tone = VO_STATUS.get(t["status"], (t["status"], "off"))
        if t["status"] == "rendered" and pubs.get(tid) in VO_PUBLISH:
            label, tone = VO_PUBLISH[pubs[tid]]
        rows.append({"id": tid, "v": t.get("version"), "_waiting": t["status"] == "posted", "_approved": t.get("approved"),
                     "title": m.get("card_title") or "(no card)", "file": t["original"],
                     "status": label.format(v=t.get("version") or "", why=why, who=WHO["reviewer"]), "tone": tone,
                     "updated": local(t.get("rendered") or t.get("posted") or t.get("checked") or t.get("received")),
                     "card": m.get("card") or "", "_at": t.get("received") or "",
                     "_state": t["status"], "_rendered": t.get("rendered") or ""})
    rows.sort(key=lambda r: r.pop("_at"), reverse=True)
    return rows


LIVE_STAGE = {"received": "Transcribing", "transcribed": "Scanning the footage for lifts",
              "scanned": "Checking each set frame by frame", "sets_checked": "Finding the moments",
              "found": "Posting the batch"}


TRANSCRIBE_RATE = 0.57  # seconds of transcribing per second of live (an 82-min live took ~46 min); past lives refine it
LIVE_STEPS = {"received": (0.05, 0.55), "transcribed": (0.55, 0.75), "scanned": (0.75, 0.95), "sets_checked": (0.95, 0.99),
              "found": (0.99, 1.0)}  # each step's share of the bar, roughly by how long it takes


def secs_since(iso: str | None) -> float:
    try:
        return max(0.0, datetime.now(timezone.utc).timestamp() - datetime.fromisoformat(iso).timestamp())
    except (TypeError, ValueError):
        return 0.0


def mins_left(s: float) -> str:
    return f"about {max(1, round(s / 60))} min left" if s > 0 else "taking longer than usual"


def live_progress(lv: dict, all_lives: list[dict], per_call: int) -> dict:
    """{"pct", "label"} for a live still being worked through: from what live.py records as it goes (no extra calls)."""
    st = lv.get("status")
    a, b = LIVE_STEPS[st]
    n = list(LIVE_STEPS).index(st) + 2  # step 1 is the download
    frac, label = 0.0, LIVE_STAGE[st]
    if st == "received":
        t = lv.get("transcribing") or {}
        rates = [x["transcribe_s"] / x["duration_s"] for x in all_lives if x.get("transcribe_s") and x.get("duration_s")]
        est = float(t.get("video_s") or 0) * (sorted(rates)[len(rates) // 2] if rates else TRANSCRIBE_RATE)
        took = secs_since(t.get("started"))
        if t and est:
            frac = min(0.97, took / est)
            label += f" {round(float(t['video_s']) / 60)} min of video · {mins_left(est - took)}"
        else:
            label += " · starting"
    elif st == "transcribed":
        sc = lv.get("scan") or {}
        calls = -(-int(sc.get("sheets") or 0) // per_call)
        done = len(sc.get("done") or {})
        frac = done / calls if calls else 0.0
        label += f" · {min(done * per_call, sc.get('sheets') or 0)} of {sc['sheets']} sheets" if calls else " · reading the frames"
    elif st == "scanned":
        total, done = len(lv.get("stretches") or []), len(lv.get("sets") or {})
        frac = done / total if total else 0.0
        label = f"Checking set {min(done + 1, total)} of {total} frame by frame" if total else label
    elif st == "sets_checked":
        took = secs_since(lv.get("finding_started"))
        frac = min(0.9, took / 300) if lv.get("finding_started") else 0.0
        label += " from the transcript and the checked sets"
    pct = round(100 * (a + (b - a) * frac))
    return {"pct": pct, "label": f"Step {n} of 6 · {label}"}


def lives(d: Path, cfg: dict | None = None) -> list[dict]:
    """One row per livestream (data/live.json): a bar while its moments are being found, then each candidate with the
    reviewer's decision. Everything comes from live.json and the profile's config: no Notion reads."""
    p = d / "live.json"
    if not p.exists():
        return []
    live_cfg = (cfg or {}).get("live") or {}
    view, per_call = live_cfg.get("view") or "", int(live_cfg.get("sheets_per_call") or 4)
    data = json.loads(p.read_text())
    all_lives = list(data.get("lives", {}).values())
    rows = []
    for key, r in (data.get("drive") or {}).items():  # downloading from Drive: step 1
        if r.get("fetched") or not r.get("started"):
            continue
        part = sum(f.stat().st_size for f in (d.parent / "lives").glob(f"{r.get('local') or r['name']}.part*"))
        rows.append({"id": key, "title": r["name"], "status": "Downloading from Drive", "tone": "wait", "updated": "",
                     "review": "", "candidates": [], "banked": 0, "_at": r["started"],
                     "progress": {"pct": round(5 * part / max(1, r.get("size") or 1)),
                                  "label": f"Step 1 of 6 · Downloading from Drive · {part / 1e9:.2f} of "
                                           f"{(r.get('size') or 0) / 1e9:.2f} GB"}})
    for sid, lv in data.get("lives", {}).items():
        name = re.sub(r"^drive_\d{4}-\d\d-\d\d_\d{6}_", "", lv.get("original") or "")
        st, prog, cands = lv.get("status"), None, []
        if st in LIVE_STAGE:
            label, tone = LIVE_STAGE[st], "wait"
            prog = live_progress(lv, all_lives, per_call)
        elif st == "failed":
            label, tone = "Stopped: see the Production log", "bad"
        else:
            rid = lv.get("rows") or {}
            for c in (lv.get("candidates") or []) + [x for x in lv.get("banked") or [] if x.get("handled")]:
                h = c.get("handled") or {}
                last = h[max(h, key=lambda k: h[k].get("at") or "")] if h else None
                if not last:
                    dec, card = f"Waiting on {WHO['reviewer']}", ""
                elif last.get("result") == "banked":
                    dec, card = "Banked", ""
                elif last.get("result") == "banked by production":
                    dec, card = f"Kept, then banked by production: {last.get('reason') or ''}"[:160], ""
                elif last.get("result") == "card":
                    dec, card = "Kept: card made", last.get("card") or ""
                else:
                    dec, card = f"Reworked as {last.get('result')}: waiting on {WHO['reviewer']}", ""
                span = (f"{hms(c.get('start'))}–{hms(c.get('end'))}" if c.get("start") is not None else "")
                bits = [c.get("kind") or "", span, f"{c['reps']} reps" if c.get("reps") else ""]
                cands.append({"id": c["id"], "title": c.get("title") or "", "meta": " · ".join(x for x in bits if x),
                              "decision": dec, "open": not last or last.get("result", "").startswith("v"),
                              "card": card, "row": "https://www.notion.so/" + rid[c["id"]].replace("-", "") if rid.get(c["id"]) else ""})
            open_ = sum(1 for c in cands if c["open"])
            kept = sum(1 for c in cands if c["card"])
            label = (f"Waiting on {WHO['reviewer']}: {open_} of {len(cands)} candidates" if open_ > 0
                     else f"Decided: {kept} kept as card(s)")
            tone = "wait" if open_ > 0 else "ok"
            if kept and open_ > 0:
                label += f"; {kept} kept so far"
        rows.append({"id": sid, "title": name, "status": label, "tone": tone, "progress": prog, "candidates": cands,
                     "banked": sum(1 for x in lv.get("banked") or [] if not x.get("handled")),
                     "review": view if st not in LIVE_STAGE and st != "failed" else "",
                     "updated": local(lv.get("batched") or lv.get("received")), "_at": lv.get("received") or ""})
    rows.sort(key=lambda r: r.pop("_at"), reverse=True)
    # Keep every unfinished livestream visible, even when newer completed recordings fill the history.
    active = [r for r in rows if r["progress"] is not None]
    history = [r for r in rows[:6] if r["progress"] is None]
    return active + history


def hms(t) -> str:
    try:
        t = max(0.0, float(t))
    except (TypeError, ValueError):
        return "?"
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"


WHO = {"reviewer": "the reviewer"}  # the profile's reviewer, set from the config in data()


BUCKETS = ("needs", "working", "waiting", "trouble", "done")


def _age(since: float | None, now: float) -> int | None:
    return None if since is None else max(0, int((now - since) // 60))


def board(cfg: dict, posts: list[dict], lives_: list[dict], now: float) -> dict:
    """Who acts next, from local records only. Fixed words for failures: no raw errors, media or transcripts."""
    import creative_library
    import dot_cleanup
    import dot_drive
    import dot_requests
    import logbook
    import render_incidents
    import watcher_health
    d, ose, dot = cfg["data"], common.creator(cfg), common.reviewer(cfg)
    items, sources = [], []
    unreadable = []
    try:
        recs = dot_requests.records(cfg)
    except Exception:  # noqa: BLE001
        recs = []
        unreadable.append("Requests")
    health = watcher_health.snapshot(cfg)
    owners = {"ose": ose, "dot": dot, "production": "Production", "technical": "Technical queue", "none": "Nobody"}
    bucket = {"needs_ose": "needs", "trouble": "trouble", "waiting_dot": "waiting", "delivered": "waiting",
              "done": "done", "queued": "working", "retry": "working", "confirming": "working", "held": "trouble"}

    def proof(r) -> str:
        """What is known of a delivery: checked by production is never shown as confirmed by the reviewer."""
        got = (r.get("evidence") or {}).get("delivery")
        if not got:
            return ""
        if r.get("confirmed_at"):
            return f"Playback confirmed by {dot}"
        if got.get("adapter") == "drive":
            return f"Verified in Drive, not yet confirmed by {dot}"
        return f"In the local test folder, not yet confirmed by {dot}"

    for r in recs:
        done = dot_requests.seconds(r.get("done_at"))
        stuck = (r.get("unsent") or r.get("unread")) and r["tries"] >= r.get("max_tries", 0)
        items.append({"id": r["id"], "bucket": "trouble" if stuck else bucket.get(r["state"], "trouble"),
                      "title": f"{r['id']}: {r['kind'] if r['kind'] in (*dot_requests.OPERATIONS, *creative_library.OPERATIONS) else 'request'}"
                               + (" (standing)" if r.get("standing") else ""),
                      "owner": owners.get(r["owner"], "Production"), "next": r["next_action"], "result": r["result"],
                      "age": _age(dot_requests.seconds(r.get("received")), done or now),
                      "attempt": local(r.get("next_try")), "revision": r["revision"], "proof": proof(r), "alert": False, "system": False,
                      "link": "https://app.notion.com/p/" + dot_requests.page_id(r["row"]),
                      "timeline": [{"when": local(e["at"]), "what": e["step"], "note": e["note"],
                                    "revision": e["revision"]} for e in r["timeline"][-30:]]})

    def plain_item(key, bucket_, title, owner, next_, since=None, link="", result="", alert=False, system=False):
        items.append({"id": key, "bucket": bucket_, "title": title, "owner": owner, "next": next_, "result": result,
                      "age": _age(since, now), "attempt": "", "revision": None, "link": link, "timeline": [],
                      "proof": "", "alert": alert, "system": system})

    contact = logbook.contact(cfg)
    for pid, v in (health.get("decisions") or {}).items():
        # opted in, a row still with the creator has no recorded class: not every assigned row is a reserved decision
        plain_item("decision-" + pid, "needs", v.get("entry") or "Decision in the Production log", ose,
                   "unclassified: see the row in the Production log" if contact["on"] else
                   "decide in the Production log", v.get("since"), "https://app.notion.com/p/" + pid)
    if contact["on"]:
        for pid, v in (health.get("contacts") or {}).items():
            kind = {"owner-relay": ("waiting", "Owner decision to relay", v["to"], f"relay to {ose}; only {ose} decides"),
                    "operational": ("waiting", "Reviewer follow-up", v["to"], "follow up"),
                    "technical": ("trouble", "Technical work", "Technical queue", f"Production's to fix; {v['to']} follows up")
                    }.get(v.get("class"))
            if kind:
                plain_item("contact-" + pid, kind[0], f"{kind[1]}: {v.get('entry') or 'Production log row'}", kind[2],
                           kind[3], v.get("since"), "https://app.notion.com/p/" + pid)
        if contact["problem"]:
            plain_item("contact-config", "trouble", f"Reviewer contact is off: {contact['problem']}. Notices go to "
                       f"{ose}.", "Technical queue", "fix the profile's people", system=True)
    for i in health.get("incidents") or []:
        if i["key"].startswith(("request:", "decision:", "trouble:")):
            continue
        plain_item(i["key"], "needs" if i["needs"] else "trouble", i["message"], ose if i["needs"] else
                   i.get("owner") or "Technical queue", i.get("next") or "see the message", alert=True, system=True)
    # a decision or request incident is about a row already listed: that row is the alert
    listed = {x["id"]: x for x in items}
    for i in health.get("incidents") or []:
        kind, _, ref = i["key"].partition(":")
        if kind not in ("decision", "request"):
            continue
        row = listed.get("decision-" + ref if kind == "decision" else ref)
        if row is None:
            plain_item(i["key"], "needs", i["message"], ose, "see the message", alert=True, system=True)
        elif row["bucket"] != "done":
            row["alert"] = True
    for k, a in (health.get("alerts") or {}).items():
        if not a.get("delivered"):
            plain_item("alert-" + k, "trouble", "A notification couldn't be shown: " + a.get("message", ""),
                       "Technical queue", "it is tried again", a.get("at"), alert=True, system=True)
    for t in watcher_health.trouble_items(cfg):
        who, why, step = dot_requests.BLOCKERS[t["category"]]
        plain_item("trouble-" + t["key"], "needs" if who == "ose" else "trouble", f"{t['what']}: {why}",
                   ose if who == "ose" else "Technical queue", step, t["since"],
                   result=t.get("detail", ""), alert=True, system=True)

    # held and stalled renders as their own diagnosis recorded them (read only; nothing unless the profile has it on)
    try:
        renders = render_incidents.view(cfg)
    except Exception:  # noqa: BLE001
        renders = []
        unreadable.append("Render incidents")
    titles = {p["id"]: p["title"] for p in posts}
    for r in renders:
        plain_item("render-" + r["id"], {"reviewer": "waiting", "owner": "needs"}.get(r["route"], "trouble"),
                   f"{titles.get(r['job'], r['job'])} v{r['revision']}: {r['what']}", r["owner"], r["next"], r["first"],
                   result=r["detail"], alert=True, system=True)

    stale_min = watcher_health.rules(cfg)["heartbeat_stale_min"]
    logbook.beat(cfg, "dashboard")
    for label, name, limit in (("Production log read", "inbox-read", 30), ("Reply written", "reply-write", None),
                               ("Dashboard refreshed", "dashboard", 3), ("Watcher heartbeat", "watch", stale_min)):
        at = logbook.beat_at(cfg, name)
        mins = _age(at, now)
        state = "unavailable" if at is None else "stale" if limit and mins > limit else "ok"
        sources.append({"what": label, "at": at, "limit": limit, "state": state})
    sources += [{"what": x, "at": None, "limit": None, "state": "unavailable"} for x in unreadable]

    def mean(a: str, b: str) -> int | None:
        spans = [dot_requests.seconds(r[b]) - dot_requests.seconds(r[a]) for r in recs if r.get(a) and r.get(b)]
        return round(sum(spans) / len(spans) / 60) if spans else None

    items.sort(key=lambda x: (x["bucket"] == "done", -(x["age"] or 0)))
    finished = [x for x in items if x["bucket"] == "done"]
    items = [x for x in items if x["bucket"] != "done"] + sorted(finished, key=lambda x: x["age"] or 0)[:15]
    try:
        base = dot_requests.baseline(cfg)
    except Exception:  # noqa: BLE001
        base = None
    return {"names": {"needs": f"Needs {ose}", "working": "Working", "waiting": f"Waiting for {dot}",
                      "trouble": "Technical trouble", "done": "Completed"},
            "items": items, "sources": sources,
            "reviews": {"posts": sum(1 for p in posts if p.get("_waiting")),
                        "candidates": sum(1 for x in lives_ for c in x["candidates"] if c["open"])},
            "baseline": base, "cleanup": dot_cleanup.last(cfg),
            "remote": dot_drive.inventory(cfg), "inventory": cfg.get("_inventory"),
            "test_alert": health.get("test_alert"),
            "metrics": {"ack_min": mean("received", "ack_at"), "delivery_min": mean("received", "delivered_at"),
                        "unresolved": None if unreadable else sum(1 for r in recs if r["state"] != "done"),
                        **watcher_health.metrics(health)}}


def dashboard_on(cfg: dict) -> bool:
    section = cfg.get("dashboard")
    return isinstance(section, dict) and section.get("enabled") is True


def broll_waiting(log: Path, now: float) -> str:
    """The B-roll clips the watcher last logged as holding scripts back: recorded, never counted here."""
    last = None
    if log.exists():
        with open(log, "rb") as fh:
            fh.seek(max(0, log.stat().st_size - 60000))
            last = re.findall(rb"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) scripts wait: (\d{1,6}) B-roll clip\(s\) still being tagged\r?$",
                              fh.read(), re.M)
    if not last:
        return "Pending B-roll clips: unknown (no recent count in the watcher log)."
    when, n = (x.decode() for x in last[-1])
    try:
        old = now - datetime.strptime(when, "%Y-%m-%d %H:%M:%S").timestamp() > 600
    except ValueError:
        return "Pending B-roll clips: unknown (no recent count in the watcher log)."
    return f"Pending B-roll clips at {local(when)}: {n}" + (" (stale: not recorded since)." if old else ".")


def model_settings(cfg: dict, now: float) -> dict | None:
    """The owner's model choices as recorded, when the profile's switch is on (docs/model-controls.md): a read-only
    look at the settings store, no service call or process. The link holds only a fixed local path. Nothing with
    dashboard.enabled false; a malformed switch gets a fixed warning and the store isn't read."""
    try:
        import model_policy
        section, on = cfg.get("dashboard"), model_policy.enabled(cfg)
        if on is False or (isinstance(section, dict) and section.get("enabled") is False):
            return None
    except Exception:  # noqa: BLE001  (never breaks the page)
        return None
    out = {"generated": datetime.now().strftime("%b %-d, %-I:%M %p"), "link": "", "problem": None, "tasks": [],
           "broll": "", "other": [], "no_model": list(model_policy.NO_MODEL)}
    if on is None:
        out["problem"] = model_policy.REASONS["policy_flag_malformed"]
        return out
    try:
        import model_controls
        out["link"] = model_controls.open_page(cfg["name"]).as_uri()
    except Exception:  # noqa: BLE001
        pass
    try:
        snap = model_policy.snapshot(cfg)
        if snap["problem"]:
            out["problem"] = model_policy.REASONS[snap["problem"]]
        try:  # the recorded usage rows and planner receipts, read locally: no catalog, process or service
            hist = model_controls.history(cfg)
        except Exception:  # noqa: BLE001
            hist = {"problem": "unreadable", "last": {}}
        for t in snap["tasks"]:
            a = t["advice"]
            label = {"title": t["title"], "complexity": a["complexity"], "control": a["control"], "note": a["note"],
                     "recommended": a["recommended"] or "", "actual": model_controls.last_actual(hist, t["key"])}
            if a["recommended"] and a["recommended"] not in model_policy.MODELS:
                label["recommended"] += " (unavailable)"
            if not t["eligible"]:
                out["other"].append(dict(label, why="fixed"))
                continue
            model = ("unknown" if snap["problem"] else t["selected"]
                     or (f"profile baseline {t['baseline']}" if t["baseline"] else "Claude Code default"))
            if not t["active"]:  # configured, not running: no CLI is asked whether it could launch
                out["other"].append(dict(label, why=t["inactive_reason"], model=model))
                continue
            held = (f"Held: {model_policy.REASONS[t['hold']['reason']]}" if t["hold"] else
                    f"{'Uncertain' if t['marker']['reason'] == 'uncertain' else 'Running'}: {t['marker']['message']}"
                    if t["marker"] else "")
            out["tasks"].append(dict(label, model=model, state=held))
            if t["key"] == "broll-tag-refine" and held:
                out["broll"] = broll_waiting(cfg["data"] / "watch.log", now)
    except Exception:  # noqa: BLE001
        out["problem"] = "the model settings can't be read"
    return out


def skill_approvals(cfg: dict, now: float) -> dict | None:
    """How many skills wait for the owner, when the profile's switch is on (docs/owner-decisions.md): a read-only look,
    with no names. Unreadable or unverified is "unavailable", never zero. The link holds only a fixed local path."""
    try:
        import owner_approvals
        if not owner_approvals.enabled(cfg):
            return None
        out = owner_approvals.summary(cfg, now)
    except Exception:  # noqa: BLE001  (never breaks the page)
        out = {"pending": None, "problem": "unavailable"}
    try:
        import model_controls
        out["link"] = model_controls.open_page(cfg["name"]).as_uri()
    except Exception:  # noqa: BLE001
        out["link"] = ""
    return out


def engineering_approvals(cfg: dict, now: float) -> dict | None:
    """How many engineering requests are recorded as waiting, when that switch is on: the approvals store only, no Git,
    plan file or process. Unreadable or without a current lead record is "unavailable", never zero."""
    try:
        import engineering_approvals as ea
        if not ea.enabled(cfg):
            return None
        out = ea.summary(cfg, now)
        if ea.auto_enabled(cfg):
            from approved_deploy import summary
            auto = summary(cfg, now)
            counts = (out, auto)
            if all(isinstance(c, dict) and not c.get("problem") and type(c.get("pending")) is int
                   and c["pending"] >= 0 for c in counts):
                out = {"pending": sum(c["pending"] for c in counts), "problem": None}
            else:
                out = {"pending": None, "problem": "unavailable"}
    except Exception:  # noqa: BLE001  (never breaks the page)
        out = {"pending": None, "problem": "unavailable"}
    try:
        import model_controls
        out["link"] = model_controls.open_page(cfg["name"]).as_uri()
    except Exception:  # noqa: BLE001
        out["link"] = ""
    return out


def usage_by_task() -> dict | None:
    """The local usage log by task and actual model (today and the last 7 days); None when it can't be worked out."""
    try:
        import learning_metrics
        if not common.USAGE_LOG.exists():
            return {"today": [], "week": [], "skipped": 0}
        now = datetime.now()
        return learning_metrics.usage_groups(common.USAGE_LOG, f"{now:%Y-%m-%d}", f"{now - timedelta(days=6):%Y-%m-%d}")
    except Exception:  # noqa: BLE001  (a log that can't be read never breaks the page)
        return None


# a recorded block's headline (its start) → the only words the page says for it
HEADLINES = (
    ("Not rendered after approval", "Not rendered after approval: the approval asks for something production can't do"),
    ("Not rendered, the clip's length", "Not rendered: the clip's length doesn't match its plan"),
    ("Approved but not rendered", "Approved but not rendered: the opener is held"),
    ("Not approved for rendering yet", "Waiting for the approval line"),
    ("Post copy incomplete", "Post copy incomplete"), ("Changes requested, but none given", "Changes requested, none written"),
    ("Nothing to change found", "Nothing to change found in the request"),
    ("Bank or change?", "Unclear whether to bank or change"), ("Bank not applied", "Bank not applied"),
    ("Render failed", "Render failed"), ("The format can't be used", "The chosen format can't be used"),
    ("The card holds something", "The card holds something unexpected"),
    ("The card of", "The card can't be matched to its plan"), ("Two instructions conflict", "Two instructions conflict"),
    ("No release package yet", "No release package yet"), ("Release package held", "Release package held"),
    ("Live highlight held", "Held for reconciliation in Metricool"), ("No plan yet", "No plan yet"),
    ("No script written", "No script written"), ("Not sent to Metricool", "Not sent to Metricool"),
    ("New render not in Metricool", "New render not in Metricool"),
    ("Changed after it was queued", "Changed after it was queued"),
    ("Automatic release stopped", "Automatic release stopped"), ("No automatic release", "No automatic release"),
    ("No hand-off", "No hand-off"), ("Signed off, but", "Signed off, but not scheduled"))
NETWORKS = {"tiktok": "TikTok", "youtube": "YouTube", "instagram": "Instagram"}


def headline(entry: str) -> str | None:
    return next((said for start, said in HEADLINES if entry.startswith(start)), None)


def recorded_reason(h: dict) -> str:
    """A recorded block in the page's own words: a known headline and known reasons found on its log row. Nothing from
    the row or the entry is copied, so no error text, path, link or credential can reach the page."""
    head = headline(h["entry"])
    if not head:
        return "Held: see the Production log"
    text = h["details"].split("\nTo unblock:")[0]
    why = []
    if not head.startswith("Render failed"):
        for net, fields in re.findall(r"(?i)\bhas no (tiktok|youtube|instagram) ((?:title|text|description)"
                                      r"(?: or (?:title|text|description))*)", text):
            why.append(f"{NETWORKS[net.lower()]} {fields.lower()} missing")
        for said, pattern in (("a platform title is too long", r"title is \d+ characters"),
                              ("the card has no Publish time", r"(?i)card has no Publish time"),
                              ("the Publish time needs fixing", r"(?i)Publish time \(|happens twice|doesn't exist in"),
                              ("no passed playback check", r"no passed playback check"),
                              ("approval line needed", r"(?i)isn't approved for rendering|approval line")):
            if re.search(pattern, text):
                why.append(said)
    return f"{head} ({'; '.join(dict.fromkeys(why))})" if why else head


def package_state(cfg: dict, ref: str, version, meta: dict) -> tuple[str, str]:
    """A release package record as it stands: ("none" | "invalid" | "passed" | "current", its publish time). Current only
    for exactly this post and version, an intact digest, a real time, under the profile's release rules of now."""
    pk = meta.get("package")
    if pk is None:
        return "none", ""
    try:
        if (meta.get("render") or {}).get("superseded") or pk["ref"] != ref or pk["version"] != version \
                or pk["digest"] != common.digest({k: v for k, v in pk.items() if k != "digest"}) \
                or pk.get("signoff") != common.signoff_policy(cfg) or pk.get("release") != common.release_mode(cfg):
            return "invalid", ""
        slot = datetime.strptime(pk["slot"], "%Y-%m-%dT%H:%M")
        passed = slot.replace(tzinfo=ZoneInfo(pk["timezone"])) <= datetime.now(timezone.utc)
    except Exception:  # noqa: BLE001  (a record that can't be checked is never current)
        return "invalid", ""
    return ("passed" if passed else "current"), local(pk["slot"])


def moment(value) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d.astimezone()
    except ValueError:
        return None


VO_REASONS = {"blocked": "Voiceover held", "held": "Voiceover held", "failed": "The recording couldn't be read",
              "unmatched": "No card matched the recording", "ambiguous": "More than one card fits the recording",
              "incomplete": "The recording doesn't end with the sign-off"}


def overview(cfg: dict, scripts: list | None, records: dict, vos: list | None, lives_: list | None,
             queued: set | None, board_: dict) -> dict:
    """The first screen: what needs the owner, what waits on the reviewer, what is ready or held and why. From local
    records only; anything that can't be read is None ("unknown"), never zero. It decides and changes nothing."""
    import watcher_health
    ose, dot = common.creator(cfg), common.reviewer(cfg)
    states = {x["what"]: x["state"] for x in board_["sources"]}
    mine = [x for x in board_["items"] if x["bucket"] == "needs"]
    recorded = watcher_health.holds(cfg)
    held = {h["ref"]: h for h in recorded or [] if not h["entry"].startswith("Stuck:")}
    posts = {r["id"]: dict(r, state=r["status"], kind="post") for r in scripts or []}
    for r in vos or []:  # one row a source ID
        posts.setdefault(r["id"], {"id": r["id"], "v": r["v"], "title": r["title"], "state": r["_state"], "note": "",
                                   "updated": r["_rendered"], "kind": "voiceover"})
    actions, seen, proven = [], set(), 0

    def act(ref, title, who, why, note=""):
        if ref not in seen:
            seen.add(ref)
            actions.append({"id": ref, "title": str(title)[:140], "who": who, "why": why, "note": note})

    for ref, h in held.items():
        to = watcher_health.delivered_to(h)
        proven += to == dot
        intended = f", for {h['for']}" if h["for"] else ""
        note = f"sent in the Production log to {to}" if to else {
            "queued": f"NOT SENT yet (queued{intended})", "unknown": "DELIVERY CAN'T BE CONFIRMED from the log records"
        }.get(h["delivery"], "NO DELIVERY RECORD")
        pub, meta = records.get(ref, ("", {}))
        if pub == "package" and package_state(cfg, ref, posts.get(ref, {}).get("v"), meta)[0] not in ("current",
                                                                                                      "passed"):
            note += " · publish time unknown"
        title = posts.get(ref, {}).get("title") or "Item without a recorded title"  # never the block's own text
        act(ref, title, to or "Production", recorded_reason(h), note)
    counts = dict.fromkeys(("reviews", "queued", "rendered", "copy", "package", "scheduled", "published"), 0)
    latest = None
    for ref, r in posts.items():
        st, title = r["state"], r["title"]
        pub, meta = records.get(ref, ("", {}))
        if pub in ("scheduled", "published"):
            counts[pub] += 1
        if st in ("pending", "posted"):
            if queued is not None and ref in queued:
                counts["queued"] += 1
            elif ref not in held:
                counts["reviews"] += 1
        elif st == "rendered":
            at = moment(r["updated"]) if r["updated"] else None
            latest = max(filter(None, (latest, at)), default=None)
            if pub in ("copy", "package"):
                counts[pub] += 1
            elif pub in ("", "draft", "preview_hold"):
                counts["rendered"] += 1
            if pub == "package":
                state, slot = package_state(cfg, ref, r["v"], meta)
                if state == "current":
                    who = str((meta["package"].get("signoff") or {}).get("final") or ose)
                    act(ref, title, who, "Release package posted: no release recorded yet", f"publish time {slot}")
                elif state == "passed":
                    act(ref, title, "Production", "The release package's publish time has passed", f"was {slot}")
                elif state == "none":
                    act(ref, title, "Unknown", "Release package not made yet: publish time unknown", "no reason recorded")
                else:
                    act(ref, title, "Unknown", "The release package record can't be verified", "publish time unknown")
            elif pub == "copy":
                act(ref, title, dot, "Rendered: waiting for post copy")
            elif pub == "failed":
                act(ref, title, "Production", "Rendered, but not in Metricool")
            elif pub == "gone":
                act(ref, title, "Unknown", "Removed from Metricool", "see the Production log")
        elif r["kind"] == "voiceover" and st in VO_REASONS:
            act(ref, title, "Production", VO_REASONS[st], "see the Production log")
        elif r["kind"] == "post" and st == "held" and not r["note"].startswith("banked"):
            act(ref, title, "Unknown", "Held: no reason recorded here")
    actions.sort(key=lambda a: (a["who"] != ose, not a["note"].startswith(("NOT", "NO ", "DELIVERY")), a["who"] != dot))
    bank = None
    live_records = common.read_json(cfg["data"] / "live.json", {}).get("lives")
    if isinstance(live_records, dict) and isinstance(board_["baseline"], dict):
        bank = dict(board_["baseline"])
    limit = None
    if cfg.get("live"):
        try:
            import live
            limit = int(live.rules(cfg)["max_candidates"])
        except Exception:  # noqa: BLE001
            limit = None
    unreadable = [what for what, bad in (
        ("Posts", scripts is None), ("Voiceovers", vos is None), ("Lives", lives_ is None),
        ("Recorded holds", recorded is None), ("Render queue", queued is None),
        ("Log delivery records", any(h["delivery"] == "unknown" for h in held.values()))) if bad]
    known = scripts is not None and vos is not None
    ready = {k: (counts[k] if known else None) for k in ("queued", "rendered", "copy", "package", "scheduled", "published")}
    if queued is None:
        ready["queued"] = None
    return {"ose": ose, "dot": dot,
            "needs": {"count": len(mine) if mine or states.get("Production log read") == "ok" else None,
                      "items": [str(x["title"])[:140] for x in mine[:3]]},
            "waiting": {"reviews": counts["reviews"] if known and queued is not None else None,
                        "candidates": None if lives_ is None else sum(1 for x in lives_ for c in x["candidates"] if c["open"]),
                        "holds": proven if recorded is not None and not any(
                            h["delivery"] == "unknown" for h in held.values()) else None},
            "ready": dict(ready, latest=local(latest.isoformat()) if latest else ""),
            "work": {"heartbeat": states.get("Watcher heartbeat", "unavailable"),
                     "trouble": sum(x["bucket"] == "trouble" for x in board_["items"])},
            "actions": actions[:8], "more": max(0, len(actions) - 8), "unreadable": unreadable,
            "bank": bank, "limit": limit, "held": sorted(held)}


def data(cfg: dict) -> dict:
    WHO["reviewer"] = common.reviewer(cfg)
    d, root = cfg["data"], Path(__file__).resolve().parents[1]
    log, now = d / "watch.log", datetime.now().timestamp()
    stamps = [("Last activity", log), ("Cards checked", d / ".scripts-checked"),
              ("Production log synced", d / ".sync-inbox"), ("Metricool checked", d / ".sync-metricool")]
    out = {"name": cfg.get("display_name", cfg["name"]), "updated": datetime.now().strftime("%-I:%M:%S %p"),
           "at": int(now),
           "now": running(root), "busy": (root / "workspace" / ".render.lock").exists(), "progress": progress(root),
           "beat": [{"what": k, "min": int((now - p.stat().st_mtime) // 60)} for k, p in stamps if p.exists()],
           "posts": [], "ready": [], "broll": [], "activity": []}
    if note := common.privacy_note(cfg):
        out["privacy"] = f"Export checks are technical only; {note}."
    db = d / "studio.db"
    scripts, records = None, {}  # scripts None: the posts can't be read, which is never "none waiting"
    if db.exists():
        try:
            con = sqlite3.connect(db)
            scripts = []
            if con.execute("select name from sqlite_master where name='publish'").fetchone():
                for sid, st, meta in con.execute("select source_id, status, meta from publish"):
                    try:
                        meta = json.loads(meta or "{}")
                    except ValueError:
                        meta = None
                    records[sid] = (st, meta if isinstance(meta, dict) else {"package": False})  # damaged: unverifiable
            pubs = {k: v[0] for k, v in records.items()}
            outs = dict(con.execute("select source_id, output from drafts where output is not null").fetchall())
            today = datetime.now().astimezone().isoformat()[:10]
            for sid, v, st, page, plan_s, upd, note in con.execute(
                    "select source_id, version, status, page_url, plan, updated_at, note from scripts "
                    "where status != 'superseded' order by updated_at desc"):
                label, tone = plain(st, note, v, pubs.get(sid))
                try:
                    title = json.loads(plan_s or "{}").get("title") or sid
                except (ValueError, AttributeError):
                    title = sid
                scripts.append({"id": sid, "v": v, "status": st, "note": note or "", "title": title, "updated": upd or ""})
                if tone == "off" and (upd or "") < today:
                    continue  # banked or finished before today: off the board
                out["posts"].append({"id": sid, "v": v, "_waiting": st == "pending", "title": title, "status": label, "tone": tone,
                                     "file": (outs.get(sid) or "").rsplit("/", 1)[-1] if st == "rendered" else "",
                                     "updated": local(upd), "card": (page or "").split("?")[0]})
            con.close()
        except (sqlite3.Error, ValueError, TypeError, OSError):
            scripts, records, out["posts"] = None, {}, []
    unread = set()
    for key, read in (("voiceovers", lambda: voiceovers(d)), ("lives", lambda: lives(d, cfg))):
        try:
            out[key] = read()
        except Exception:  # noqa: BLE001  (one bad record never takes the page down)
            out[key] = []
            unread.add(key)
    pr, rows = out["progress"], out["posts"] + out["voiceovers"]
    try:
        queued, queue_read = approved(d, rows), True
    except Exception:  # noqa: BLE001
        queued, queue_read = set(), False
    out["unread"] = sorted(unread | ({"posts"} if scripts is None else set()))
    if dashboard_on(cfg):
        out["board"] = board(cfg, out["posts"], out["lives"], now)
        out["overview"] = overview(cfg, scripts, records, None if "voiceovers" in unread else out["voiceovers"],
                                   None if "lives" in unread else out["lives"], queued if queue_read else None,
                                   out["board"])
        held = set(out["overview"].pop("held"))
        for row in out["posts"]:
            if row["id"] in held and row["_waiting"] and row["id"] not in queued:
                row.update(status=f"Held at review (v{row['v']}): the reason is above", tone="bad")
    models = model_settings(cfg, now)
    if models:
        out["models"] = models
    waiting = skill_approvals(cfg, now)
    if waiting:
        out["approvals"] = waiting
    waiting = engineering_approvals(cfg, now)
    if waiting:
        out["engineering"] = waiting
    from approved_deploy import guard_status, summary as deployments
    out["deployment_guard"] = guard_status()
    if deployment_jobs := deployments(cfg, now):
        out["auto_deploy"] = deployment_jobs
    for row in rows:
        if pr and pr.get("post") and (row["id"] == pr["post"] or str(row["id"]).startswith(pr["post"] + "#")):
            row.update(status="Rendering" + (f" v{row['v']}" if row.get("v") else ""), tone="wait")  # rendering now
        elif not queue_read and row["_waiting"] and row["tone"] != "bad":
            row.update(status="Waiting; approval state unknown (render queue can't be read)", tone="wait")
        elif row["id"] in queued:  # approved, not rendering yet
            row.update(status="Waiting in Render Queue" + (f" (v{row['v']})" if row.get("v") else ""), tone="wait")
        for private in ("_waiting", "_approved", "_state", "_rendered"):
            row.pop(private, None)
    from common import usage_summary
    try:
        out["usage"] = dict(usage_summary(), by_task=usage_by_task())
    except Exception:  # noqa: BLE001
        out["usage"] = None
    od = d.parent / "out"
    if od.is_dir():
        out["ready"] = [{"file": p.name, "min": int((now - p.stat().st_mtime) // 60)}
                        for p in sorted(od.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]]
    lp = d / "broll-library.json"
    if lp.exists():
        try:
            clips = [c for c in json.loads(lp.read_text()).get("clips", []) if not c.get("archived")]
            out["broll"] = [{"file": c["file"], "what": c.get("exercise") or c.get("outfit") or "?",
                             "usable": len(c["segments"] or []) if "segments" in c else None} for c in clips[-8:][::-1]]
        except Exception:  # noqa: BLE001
            out["unread"].append("broll")
    if log.exists():
        try:
            with open(log, "rb") as fh:
                fh.seek(max(0, log.stat().st_size - 60000))
                lines = fh.read().decode("utf-8", "replace").splitlines()[1:]
        except OSError:
            lines = []
            out["unread"].append("activity")
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln or re.match(r"^[A-Z_]+=\d+$", ln) or not KEEP.search(ln):
                continue
            m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d):\d\d (.*)", ln)
            when, text = (local(m[1]), m[2]) if m else ("", ln)
            text = re.sub(r"(log: )?src_\w+(#c\d+)?: ", "", text.replace("\\_", "_"))
            if dashboard_on(cfg) and re.search(r"FAILED|Traceback|Error", text):
                text = "A step failed; details are in the watcher log"
            out["activity"].append({"when": when, "text": text[:260]})
            if len(out["activity"]) >= 25:
                break
    return out


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Watcher status</title>
<style>
:root{color-scheme:light dark;--page:light-dark(#f3f5fb,#090c16);--card:light-dark(#fff,#11162a);--ink:light-dark(#0d1020,#e9ecf5);
--mute:light-dark(#4a4f5c,#a9b0c6);--zone:light-dark(#e9eeff,#1a2142);--line:light-dark(#d5dcf3,#2a3360);--rule:light-dark(#e8ebf6,#1e2644);
--cob:light-dark(#1240e0,#8aa2ff);--oncob:light-dark(#fff,#090c16);--ok:light-dark(#08703a,#4fd18b);--bad:light-dark(#b8130b,#ff7a70);
--wait:light-dark(#8a5200,#ffb84d);--s1:light-dark(#1240e0,#5b7cf0);--s2:light-dark(#00957f,#12998c);--s3:light-dark(#c2620a,#c2701c)}
*{box-sizing:border-box;min-width:0}[hidden]{display:none!important}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 -apple-system,system-ui,sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
::selection{background:var(--cob);color:var(--oncob)}
a{color:var(--cob);text-underline-offset:3px}a:hover{text-decoration-thickness:2px}
:focus-visible{outline:2px solid var(--cob);outline-offset:2px}
header{background:#1240e0;color:#fff;padding:16px 20px}header :focus-visible{outline-color:#fff}
header>div{max-width:1280px;margin:0 auto;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 24px}
.brand{display:flex;align-items:center;gap:12px}.brand svg{flex:none}
h1{margin:0;font-size:24px;letter-spacing:-.02em;line-height:1.2}header p{margin:0;color:#dfe6ff;font-size:13px}
h2{font-size:19px;margin:0 0 10px;letter-spacing:-.015em;line-height:1.25}h3{font-size:14px;margin:0}
main{max-width:1320px;margin:0 auto;padding:20px 20px 40px;display:grid;grid-template-columns:minmax(0,1fr);gap:16px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 20px}
#alarm{background:var(--bad);color:var(--page);padding:10px 20px;font-weight:600}
ul{list-style:none;margin:0;padding:0}small,.mute{color:var(--mute);font-size:13px}p{margin:8px 0 0}
.now-head{display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:4px 16px}.now-head h2{margin:0}
#o-work{display:flex;gap:4px 12px;flex-wrap:wrap;font-size:13px}#o-work p{margin:0}
#now{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:8px 20px;margin-top:8px}
#now>li{border-top:1px solid var(--rule);padding:8px 0 4px;align-self:start}#now>li:only-child.idle{border:0;padding:4px 0}
#now .task-title{display:block;font-size:15px;font-weight:600;margin-bottom:3px}#now .task-note{display:block;color:var(--mute);font-size:13px}
.now-checks{margin-top:6px;color:var(--mute);font-size:13px}.now-checks summary{min-height:24px}.beat{margin-top:4px}
.now{font-size:15px;font-weight:600;display:flex;align-items:center;gap:10px;flex-wrap:wrap}.now small{font-weight:400}
.idle{color:var(--mute);font-weight:500;font-size:16px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--cob);animation:p 1.4s infinite}@keyframes p{50%{opacity:.3}}
.beat li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;font-size:13px}.beat span{color:var(--mute);text-align:right}
.over{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;align-items:stretch}.over.solo{grid-template-columns:minmax(0,1fr)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px}.card h2,#s-why h2{font-size:15px;margin-bottom:6px}
.card li{margin-top:4px;font-size:13px}.num{font-size:30px;font-weight:700;letter-spacing:-.02em;line-height:1.15;margin-right:8px}
.card.hot{border-color:var(--bad);border-width:2px}
.acts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(440px,100%),1fr));gap:0 28px}
.acts li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:0 12px;padding:6px 0;border-bottom:1px solid var(--rule);align-content:start}
.acts b{font-size:14px}.acts .by{font-size:13px;font-weight:600;color:var(--cob)}.acts span.why{grid-column:1/-1;font-size:13px}
.acts small{grid-column:1/-1}
#o-bank{margin:0;padding:10px 16px}
.apps{background:var(--card);border:2px solid var(--bad);border-radius:12px;padding:8px 16px;font-weight:600}
.apps a{margin-left:12px}
#board h2{font-size:22px}
button,input{font:inherit;color:inherit;border:1px solid var(--line);background:var(--card);border-radius:8px;min-height:32px;padding:4px 12px}
button{cursor:pointer}button:hover{border-color:var(--cob);color:var(--cob)}button:active{background:var(--zone)}
.tools{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:flex-end;justify-content:space-between;border-bottom:1px solid var(--line)}
#filters{display:flex;flex-wrap:wrap;gap:0 2px}
#filters button{border:0;border-bottom:3px solid transparent;border-radius:0;background:none;padding:6px 8px;color:var(--mute);font-size:13px}
#filters button:hover{color:var(--ink);border-bottom-color:var(--line)}
#filters button[aria-pressed=true]{color:var(--cob);border-bottom-color:var(--cob);font-weight:600}#filters b{margin-left:3px;color:var(--ink)}
.search{position:relative;flex:1 1 200px;max-width:280px;margin-bottom:6px}.search svg{position:absolute;left:10px;top:50%;transform:translateY(-50%);color:var(--mute);pointer-events:none}
input{width:100%;padding-left:32px;caret-color:var(--cob)}input::placeholder{color:var(--mute)}
#alerts{display:flex;flex-wrap:wrap;align-items:center;gap:6px 16px;background:var(--card);border:1px solid var(--bad);border-radius:8px;padding:8px 12px;margin-bottom:10px}
#alerts>div{flex:1 1 240px}#alerts strong{color:var(--bad)}#alerts li{font-size:13px}
.group{display:flex;align-items:center;gap:8px;padding:22px 0 6px;border-bottom:2px solid var(--line)}
.group h3{color:var(--cob)}.group button{font-weight:700;border:0;padding:0;background:none;color:var(--cob)}
.group b.count,.group button b{display:inline-block;min-width:24px;text-align:center;background:var(--zone);color:var(--ink);border-radius:6px;padding:0 6px;font-size:12px;margin-left:4px}
.q{display:grid;grid-template-columns:minmax(0,1fr) 72px;gap:0 12px;align-items:start;border-bottom:1px solid var(--rule)}
.q summary{cursor:pointer;list-style-position:outside;padding:10px 0;margin-left:16px}.q summary:hover .t{color:var(--cob)}
.sum{display:grid;grid-template-columns:minmax(0,1fr) 148px;gap:2px 16px}
.t{font-weight:600;font-size:15px;grid-column:1}.q details:not([open]) .t{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden}
.next{grid-column:1;font-size:13px}.who{grid-column:2;grid-row:1/span 2;color:var(--mute);font-size:13px;text-align:right}.who b{display:block;color:var(--ink);font-weight:500}
.q.alert .t::before{content:"Alert · ";color:var(--bad)}
.open{padding:10px 0;white-space:nowrap;font-size:13px;text-align:right}.body{padding:0 0 12px 16px}.body li{margin-top:3px}
.empty{padding:20px 0;color:var(--mute)}
#rail{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr));gap:16px 32px;margin:12px 0 24px;align-items:start}
#rail h2{font-size:16px;margin-bottom:8px}#diag>summary{font-weight:600;min-height:32px}
.panel>details>summary>h2{display:inline;margin:0}.panel>details>summary h2 small{display:inline}.panel>details[open]>summary{margin-bottom:12px}.acts details{grid-column:1/-1}.acts details summary{font-size:12px;color:var(--mute)}
.none thead,.none small,#board.none #shown{display:none}.none h2,#board.none h2{margin:0;font-size:15px}.none td{border:0;padding-bottom:0}
#board.none .empty{padding:4px 0 0}.nowp .now{display:block}.nowp .dot{display:inline-block;margin-right:8px}
#models li{margin-top:8px}#s-models{grid-column:1/-1}.tasks{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr));gap:4px 24px;align-items:start}
#sources li{display:grid;grid-template-columns:8px minmax(0,1fr) 78px 76px;gap:8px;align-items:center;padding:3px 0;font-size:13px}
#sources i{width:8px;height:8px;border-radius:50%;background:var(--ok)}#sources .stale i{background:var(--wait);border-radius:1px}#sources .unavailable i{background:var(--bad);border-radius:0;transform:rotate(45deg)}
#sources .age{text-align:right;color:var(--mute)}#sources .state{color:var(--ok)}#sources .stale .state{color:var(--wait)}#sources .unavailable .state{color:var(--bad)}
dl{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;margin:0}dt{color:var(--mute)}dd{margin:0;text-align:right;font-weight:600}
.big{font-size:20px;letter-spacing:-.01em}
.stack{display:block;width:100%;height:12px;margin:6px 0 10px}.stack rect{stroke:var(--card);stroke-width:2}
.key{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}.s1{background:var(--s1);fill:var(--s1)}.s2{background:var(--s2);fill:var(--s2)}.s3{background:var(--s3);fill:var(--s3)}
summary{cursor:pointer}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:9px 10px 9px 0;border-bottom:1px solid var(--rule);vertical-align:top}
th{font-size:12px;color:var(--mute);font-weight:600;border-bottom-color:var(--line)}.n{white-space:nowrap}#steps td,#steps th{padding:4px 6px 4px 0;font-size:13px}#bytask td,#bytask th{padding:4px 6px 4px 0;font-size:13px}
.ok{color:var(--ok)}.bad{color:var(--bad)}.wait{color:var(--wait)}.off{color:var(--mute)}.st{font-weight:600}
.file{font:12px ui-monospace,Menlo,monospace;overflow-wrap:anywhere;color:var(--mute)}
.bar{display:block;width:100%;height:8px;background:var(--card);border:1px solid var(--line);border-radius:4px;margin:4px 0;overflow:hidden}.bar rect{fill:var(--cob);transition:width .25s ease-out}
.nowbar{width:100%;font-size:13px;font-weight:400}
.cand td:first-child{padding-left:20px}
.three{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:32px;align-items:start}.three li{margin-bottom:7px}.three h2{font-size:16px}
@media(max-width:980px){.three{grid-template-columns:minmax(0,1fr)}}
@media(max-width:700px){.over{grid-template-columns:repeat(2,minmax(0,1fr))}.over.solo,#o-c3,.nowp{grid-column:1/-1}.now-head{align-items:flex-start}.now-checks summary{min-height:44px}.over.solo{grid-template-columns:minmax(0,1fr)}.card{padding:10px 12px}.card a,.apps a{display:inline-flex;align-items:center;min-height:44px}.apps a{margin-left:0}main{padding:12px;gap:12px}header{padding:12px}.panel{padding:14px}button,input,#filters button{min-height:44px}.search{max-width:none}
thead{display:none}tbody tr{display:grid;padding:8px 0;border-bottom:1px solid var(--rule)}td{border:0;padding:1px 0}td:empty{display:none}
td a{display:inline-flex;align-items:center;min-height:44px;min-width:44px}summary{min-height:44px}
.cand td{padding-left:12px}.cand td:first-child{padding-left:12px}
#steps thead{display:table-header-group}#steps tr{display:table-row}#steps td{display:table-cell;border-bottom:1px solid var(--rule)}
#bytask thead{display:table-header-group}#bytask tr{display:table-row}#bytask td{display:table-cell;border-bottom:1px solid var(--rule)}
.q{grid-template-columns:minmax(0,1fr)}.sum{grid-template-columns:minmax(0,1fr)}.who{grid-column:1;grid-row:auto;text-align:left}.who b{display:inline;margin-right:6px}
.open{padding:0 0 4px 16px;text-align:left}.open a{display:inline-flex;align-items:center;min-height:44px;min-width:88px}}
@media(prefers-reduced-motion:reduce){.dot{animation:none}.bar rect{transition:none}}
@media(max-width:359px){.over{grid-template-columns:minmax(0,1fr)}}
</style></head><body>
<header><div><div class=brand><svg width=34 height=30 viewBox="0 0 34 30" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round aria-hidden=true><rect x=2 y=3 width=30 height=20 rx=4 /><path d="M7 13h4l3-6 5 12 3-6h5M12 27h10"/></svg><h1 id=title>Watcher status</h1></div><p id=upd>Loading…</p></div></header>
<div id=alarm role=alert hidden></div>
<main>
<div class=apps id=apps role=status hidden></div>
<div class=apps id=deployguard role=alert hidden></div>
<section class="panel nowp" aria-labelledby=nowh><div class=now-head><h2 id=nowh tabindex=-1>Right now</h2><div id=o-work></div></div><p class=mute id=privacy hidden></p><ul id=now></ul><details class=now-checks><summary>Watcher checks</summary><ul class=beat id=beat aria-label="Age of each check"></ul></details></section>
<section class=panel id=s-deploy hidden><h2 tabindex=-1>Approved deployments</h2><ul class=acts id=deployjobs></ul><div id=deploymore></div></section>
<div class="over solo" id=over>
<section class=card id=o-c1 hidden><h2 id=o-needsh tabindex=-1>Needs you</h2><div id=o-needs></div></section>
<section class=card id=o-c2 hidden><h2 id=o-waith tabindex=-1>Waiting on the reviewer</h2><div id=o-wait></div></section>
<section class=card id=o-c3 hidden><h2 tabindex=-1>Ready and release</h2><div id=o-ready></div></section>
</div>
<section class=panel id=s-why hidden><h2 tabindex=-1>Waiting &amp; blocked</h2><ul class=acts id=o-actions></ul><div id=o-more></div></section>
<p class=panel id=o-bank hidden></p>
<div id=work>
<section class=panel id=board hidden aria-labelledby=qh><h2 id=qh tabindex=-1>Queue</h2>
<div id=alerts hidden></div>
<div class=tools id=tools><div id=filters role=group aria-label="Filter the queue"></div><div class=search><svg width=15 height=15 viewBox="0 0 16 16" fill=none stroke=currentColor stroke-width=1.8 stroke-linecap=round aria-hidden=true><circle cx=7 cy=7 r=4.5 /><path d="M10.5 10.5 14 14"/></svg><input id=q type=search aria-label="Search the queue" placeholder="Search the queue"></div></div>
<p class=mute id=shown role=status></p><ul id=items></ul></section></div>
<section class=panel id=s-posts><details><summary><h2 tabindex=-1>Posts <small id=n-posts></small></h2></summary><table><thead><tr><th>Post</th><th>Status</th><th>Updated</th><th>Link</th></tr></thead><tbody id=posts></tbody></table>
<small>Card changes appear after the next check.</small></details></section>
<section class=panel id=s-vo><details><summary><h2 tabindex=-1>Voiceovers <small id=n-vo></small></h2></summary><table><thead><tr><th>Card</th><th>Status</th><th>Updated</th><th>Link</th></tr></thead><tbody id=vo></tbody></table>
</details></section>
<section class=panel id=s-live><details><summary><h2 tabindex=-1>Livestreams <small id=n-live></small></h2></summary><table><thead><tr><th>Livestream</th><th>Status</th><th>Updated</th><th>Link</th></tr></thead><tbody id=lives></tbody></table>
</details></section>
<details class=panel id=diag><summary>Diagnostics &amp; usage</summary>
<aside id=rail>
<section id=s-approvals hidden><h2 tabindex=-1>Skill approvals</h2><div id=approvals></div></section>
<section id=s-engineering hidden><h2 tabindex=-1>Engineering approvals</h2><div id=engineering></div></section>
<section id=s-models hidden><h2 tabindex=-1>Model settings</h2><div id=models></div></section>
<section id=s-backlog hidden><h2 tabindex=-1>Recorded review backlog</h2><div id=backlog></div></section>
<section id=s-sources hidden><h2 tabindex=-1>Watcher checks</h2><ul id=sources></ul></section>
<section><h2 tabindex=-1>Claude usage</h2><div id=use></div><details><summary><small>Today by step</small></summary><table id=steps></table></details>
<details><summary><small>By task and model</small></summary><table id=bytask></table>
<p><small id=bytasknote></small></p></details>
<p><small>Cost is Claude Code's API-price estimate for the watcher's headless calls, not your bill.</small></p></section>
<section id=s-bank hidden><h2 tabindex=-1>Bank breakdown</h2><div id=bank></div></section>
<section id=s-play hidden><h2 tabindex=-1>Playback</h2><ul id=playback></ul></section>
<section id=s-store hidden><h2 tabindex=-1>Storage and cleanup</h2><p id=remote></p><p id=cleanup></p></section>
<section id=s-alerts hidden><h2 tabindex=-1>Response and alerts</h2><div id=totals></div></section>
</aside>
<div class=three><section class=panel><h2 tabindex=-1>Recent activity</h2><ul id=act></ul></section>
<section class=panel><h2 tabindex=-1>Ready folder</h2><ul id=ready></ul></section>
<section class=panel><h2 tabindex=-1>B-roll library, newest</h2><ul id=broll></ul></section></div>
</details>
</main>
<script>
{
  const $ = i => document.getElementById(i);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
  const dur = m => m < 1 ? "under 1 min" : m < 60 ? m + " min" : m < 1440 ? Math.floor(m / 60) + " h " + (m % 60) + " min"
    : Math.floor(m / 1440) + " d " + Math.floor(m % 1440 / 60) + " h";
  const ago = m => m < 1 ? "just now" : dur(m) + " ago";
  const isNum = n => typeof n === "number" && Number.isFinite(n);
  const size = n => n >= 1e9 ? (n / 1e9).toFixed(2) + " GB" : n >= 1e6 ? (n / 1e6).toFixed(1) + " MB" : n >= 1e3 ? (n / 1e3).toFixed(1) + " kB" : n + " B";
  const https = u => typeof u === "string" && /^https:\/\/\S+$/i.test(u);
  const link = (u, text, ok = https) => !u ? "" : ok(u)
    ? `<a href="${esc(u)}" rel="noopener noreferrer">${esc(text)}</a>` : `<span class=mute>${esc(u)}</span>`;
  const notion = u => https(u) && u.startsWith("https://app.notion.com/p/");
  const keys = () => { const seen = new Map(); return k => {
    const n = (seen.get(String(k)) || 0) + 1; seen.set(String(k), n);
    return ` data-k="${esc(n > 1 ? k + "#" + n : k)}"`; }; };

  // patch the page in place, so focus, selection, open details and scroll survive a refresh
  const keyOf = n => n.nodeType === 1 ? n.getAttribute("data-k") : null;
  const morph = (a, b) => {
    const want = [...b.childNodes], wanted = new Set(want.map(keyOf).filter(Boolean));
    [...a.childNodes].forEach(n => { const k = keyOf(n); if (k && !wanted.has(k)) a.removeChild(n); });
    const have = new Map(); a.childNodes.forEach(n => { const k = keyOf(n); if (k) have.set(k, n); });
    want.forEach((w, i) => {
      const k = keyOf(w);
      let h = k ? have.get(k) : a.childNodes[i];
      if (h && ((!k && keyOf(h)) || h.nodeType !== w.nodeType || h.nodeName !== w.nodeName)) h = null;
      if (!h) { a.insertBefore(w, a.childNodes[i] || null); return; }
      if (h !== a.childNodes[i]) a.insertBefore(h, a.childNodes[i] || null);
      if (h.nodeType !== 1) { if (h.data !== w.data) h.data = w.data; return; }
      [...w.attributes].forEach(x => { if (h.getAttribute(x.name) !== x.value) h.setAttribute(x.name, x.value); });
      [...h.attributes].forEach(x => {  // "open" is the reader's choice, never the data's
        if (!w.hasAttribute(x.name) && !(x.name === "open" && h.nodeName === "DETAILS")) h.removeAttribute(x.name); });
      morph(h, w);
    });
    while (a.childNodes.length > want.length) a.removeChild(a.childNodes[want.length]);
  };
  window.morph = morph;
  const put = (id, html) => {
    const el = $(id);
    if (!el.childNodes) { el.innerHTML = html; return; }
    const t = document.createElement("template");
    t.innerHTML = html;
    morph(el, t.content);
  };
  const text = (id, s) => { const el = $(id); if (el.textContent !== s) el.textContent = s; };

  let last = null, failed = false, broken = false, signedOut = false, filter = "all", search = "", showDone = false, shows = 0;
  const loadedAt = Date.now();
  const snapAge = () => {  // seconds, or null when the snapshot's own timestamp can't be trusted
    if (!last || !isNum(last.at) || last.at <= 0) return null;
    const s = Date.now() / 1000 - last.at;
    return s < -60 ? null : Math.max(0, s);
  };
  const elapsedMin = () => Math.floor((snapAge() ?? 0) / 60);
  const stale = () => {  // judged from when the data was written, so an old snapshot reloaded stays stale
    const s = snapAge();
    const msg = signedOut ? "SIGNED OUT: this view has stopped updating. " + (document.body.dataset.signin || "")
      : broken ? "UNREADABLE: this page can't show the newest data. Reload the page."
      : !last ? (failed || Date.now() - loadedAt > 60000 ? "UNAVAILABLE: no status data could be loaded." : "")
      : !isNum(last.at) || last.at <= 0 ? "UNKNOWN AGE: this data has no valid timestamp, so it may be old."
      : s === null ? "UNKNOWN AGE: the data's timestamp is in the future. Check the Mac's clock."
      : s > 180 ? "STALE: the data has stopped updating. Is the watcher running?" + (failed ? " The last reload failed." : "")
      : failed ? "RELOAD FAILED: showing the last data that loaded." : "";
    const a = $("alarm");
    a.hidden = !msg;
    text("alarm", msg);  // only on a change, so it isn't announced again every refresh
    if (last) text("upd", (s === null ? "Snapshot age unknown" : "Snapshot " + (s < 60 ? "under 1 min" : dur(Math.floor(s / 60))) + " old") + " · " + (last.updated || "time unknown"));
    else if (msg) text("upd", "No snapshot loaded");
    text("nowh", !msg ? "Right now" : "At the last snapshot");
  };

  const bar = (pct, label, what) => `<svg class="bar" role="progressbar" aria-label="${esc(what)}" aria-valuenow="${esc(pct)}" aria-valuemin="0" aria-valuemax="100">` +
    `<rect width="${Number(pct) || 0}%" height="100%"></rect></svg><small><b>${esc(pct)}%</b> · ${esc(label)}</small>`;

  const queue = b => {
    const order = ["needs", "trouble", "working", "waiting", "done"], q = search.trim().toLowerCase();
    const isAlert = x => x.alert || x.bucket === "trouble";
    const match = x => (filter === "all" || filter === x.bucket || (filter === "alerts" && isAlert(x)))
      && (x.bucket !== "done" || showDone || filter === "done" || q)
      && (!q || [x.title, x.owner, x.next].join(" ").toLowerCase().includes(q));
    // the alert summary sits outside the list, so no filter or search can take it away
    const alerts = b.items.filter(isAlert), outside = alerts.filter(x => !match(x)).length;
    const mine = alerts.filter(x => x.bucket === "needs").length;
    const named = alerts.filter(x => x.system || x.bucket === "trouble");
    $("alerts").hidden = !alerts.length;
    put("alerts", !alerts.length ? "" : `<div data-k=sum><strong>${alerts.length} alert${alerts.length === 1 ? "" : "s"}</strong>` +
      ` · ${mine} in ${esc(b.names.needs)}, ${alerts.length - mine} other` + (outside ? ` · ${outside} not in these results` : "") +
      `<ul>${named.map((x, i) => `<li data-k="a${i}">${esc(x.title)}</li>`).join("")}</ul></div>` +
      `<button type=button data-k=view data-alerts aria-pressed="${filter === "alerts"}">${filter === "alerts" ? "Back to all items" : "View affected items"}</button>`);
    const count = k => b.items.filter(x => x.bucket === k).length;
    put("filters", ["all", ...order].map(k => `<button type=button data-k="${k}" data-f="${k}" aria-pressed="${filter === k}">` +
      `${esc(k === "all" ? "All" : b.names[k])} <b>${k === "all" ? b.items.length : count(k)}</b></button>`).join(""));
    const key = keys();
    let visible = 0;
    const rows = order.map(k => {
      const list = b.items.filter(x => x.bucket === k);
      if (!list.length) return "";
      const forced = filter === "done" || !!q;  // then there is nothing to toggle
      const head = k === "done"
        ? `<li class=group${key("h:done")}${(forced ? list.some(match) : filter === "all") ? "" : " hidden"}><h3>` +
          (forced ? esc(b.names[k]) : `<button type=button data-done aria-expanded="${showDone}">${esc(b.names[k])} <b>${list.length}</b></button>`) +
          `</h3><small>newest 15 at most</small></li>`
        : `<li class=group${key("h:" + k)}${list.some(match) ? "" : " hidden"}><h3>${esc(b.names[k])}</h3><b class=count>${list.length}</b></li>`;
      return head + list.map(x => {
        const show = match(x);
        visible += show;
        const min = isNum(x.age) ? x.age + (k === "done" ? 0 : elapsedMin()) : null;
        const age = min === null ? "age unknown" : (k === "done" ? "took " : k === "needs" || k === "waiting" ? "waiting " : "open ") + dur(min);
        return `<li class="q${isAlert(x) ? " alert" : ""}"${key("i:" + x.id)}${show ? "" : " hidden"}><details><summary>` +
          `<span class=sum><span class=t>${esc(x.title)}</span><span class=next>Next: ${esc(x.next || "unknown")}` +
          `${x.attempt ? " · next try " + esc(x.attempt) : ""}</span><span class=who><b>${esc(x.owner || "owner unknown")}</b>${age}</span></span></summary><div class=body>` +
          (x.proof ? `<div><b>${esc(x.proof)}</b></div>` : "") + (x.result ? `<div>Latest: ${esc(x.result)}</div>` : "") +
          (x.revision === null || x.revision === undefined ? "" : `<small>Revision ${esc(x.revision)}</small>`) +
          `<ul>${(x.timeline || []).map(t => `<li><small>${esc(t.when)} · revision ${esc(t.revision)}</small> ${esc(t.what)}` +
          `${t.note ? ": " + esc(t.note) : ""}</li>`).join("")}</ul></div></details>` +
          (x.link ? `<span class=open>${link(x.link, "Open row", notion)}</span>` : "") + "</li>";
      }).join("");
    }).join("");
    const filtered = filter !== "all" || !!q;
    put("items", rows + (!b.items.length ? `<li class=empty${key("empty")}>No queue items recorded.</li>`
      : !visible && filtered ? `<li class=empty${key("empty")}>No items match this filter. <button type=button data-clear>Clear filter</button></li>` : ""));
    const unread = (b.sources || []).some(s => s.what === "Requests" && s.state === "unavailable");
    text("shown", (filtered ? `${visible} match${visible === 1 ? "" : "es"} of ${b.items.length} recorded items`
      : `${b.items.length} recorded items`) + (unread ? ". Requests couldn't be read, so counts are incomplete." : ""));
  };

  const showBoard = b => {
    $("board").hidden = !b;
    ["s-backlog", "s-sources", "s-bank", "s-play", "s-store", "s-alerts"].forEach(i => $(i).hidden = !b);
    $("work").className = b ? "work" : "work noboard";
    if (!b) return;
    $("tools").hidden = !b.items.length;
    $("board").className = b.items.length ? "panel" : "panel none";
    queue(b);
    const rv = b.reviews || {}, v = n => isNum(n) ? n : "unknown", seen = n => !isNum(n) ? "unknown" : n ? n + " recorded" : "none recorded";
    put("backlog", `<dl><dt>Posts waiting for review</dt><dd>${seen(rv.posts)}</dd>` +
      `<dt>Open candidates in listed lives</dt><dd>${seen(rv.candidates)}</dd></dl>`);
    put("sources", (b.sources || []).map((s, i) => {  // ages are worked out now, not when written
      const d = isNum(s.at) ? Date.now() / 1000 - s.at : null;
      const min = d === null || d < -60 ? null : Math.max(0, Math.floor(d / 60));
      const state = min !== null && s.limit !== null && min > s.limit ? "stale" : s.state;
      return `<li data-k="s${i}" class="${esc(state)}"><i aria-hidden=true></i><b>${esc(s.what)}</b><span class=age>${min === null ? "time unknown" : ago(min)}</span><span class=state>${esc(state)}</span></li>`;
    }).join(""));
    const base = b.baseline;
    let bank = "<small>Unknown: no baseline recorded.</small>";
    if (base && isNum(base.rows)) {
      const parts = [["s1", "Banked", base.banked], ["s2", "Carded", base.carded], ["s3", "Undecided", base.undecided_proposals]];
      const whole = parts.every(p => isNum(p[2])) && parts.reduce((n, p) => n + p[2], 0) === base.rows;
      const said = parts.map(p => `${v(p[2])} ${p[1].toLowerCase()}`).join(", ");
      let x = 0;
      const segment = p => {
        const w = p[2] / base.rows * 100, at = x;
        x += w;
        return `<rect class="${p[0]}" x="${at}%" width="${w}%" height="100%"><title>${esc(p[1] + ": " + p[2])}</title></rect>`;
      };
      bank = !base.rows ? "<small>No historical rows recorded.</small>" : `<p><b class=big>${base.rows}</b> historical rows</p>` +
        (whole ? `<svg class="stack" role="img" aria-label="${esc(said)}">` + parts.filter(p => p[2]).map(segment).join("") + "</svg>" : "") +
        "<dl>" + parts.map(p => `<dt><span class="key ${p[0]}"></span>${p[1]}</dt><dd>${v(p[2])}</dd>`).join("") +
        `<dt>Banked explicitly</dt><dd>${v(base.banked_explicitly)}</dd><dt>Banked by production</dt><dd>${v(base.banked_by_production)}</dd>` +
        `<dt>Duplicate banked ranges</dt><dd>${v(base.duplicate_ranges)}</dd></dl>`;
      bank += `<p><small>New discoveries, counted apart: ${v(base.new_discoveries)}</small></p>`;
    }
    put("bank", bank);
    const played = (b.items || []).filter(x => x.proof);
    put("playback", played.map(x => `<li data-k="${esc(x.id)}"><b>${esc(x.proof)}</b><br><small>${esc(x.title)}</small></li>`).join("")
      || "<li><small>No delivery recorded in the listed requests.</small></li>");
    const r = b.remote || [], inv = b.inventory, c = b.cleanup, t = b.test_alert;
    put("remote", "<b>Drive copies recorded:</b> " + (r.map(x => `${esc(x.name)} (${x.bytes > 0 ? size(x.bytes) : "size unknown"}, ${esc(x.state || "state unknown")}` +
      `${x.verified_at ? ", verified " + esc(x.verified_at) : ""})`).join("; ") || "none recorded") + ". Cleanup never removes them.");
    put("cleanup", (!c ? "Cleanup: no run recorded." : c.unavailable ? "Cleanup: record unavailable."
      : `<b>Cleanup (${esc(c.mode)})</b> ${esc(c.at)}: removed ${v(c.removed)} file(s), ${isNum(c.bytes) ? size(c.bytes) : "size unknown"}; ` +
        `${v(c.eligible)} eligible, ${v(c.errors)} error(s). Kept: ` +
        (Object.entries(c.skipped || {}).map(([k, n]) => `${esc(n)} ${esc(k)}`).join(", ") || "none") + ".") +
      (inv ? ` Dry run: ${v(inv.eligible)} local file(s), ${isNum(inv.eligible_bytes) ? size(inv.eligible_bytes) : "size unknown"} eligible; ` +
        `${v(inv.listed)} listed. Nothing removed.` : ""));
    const m = b.metrics || {}, mins = n => isNum(n) ? n + " min" : "not measured";
    put("totals", `<dl><dt>Unresolved requests</dt><dd>${seen(m.unresolved)}</dd><dt>Average acknowledgement</dt><dd>${mins(m.ack_min)}</dd>` +
      `<dt>Average delivery</dt><dd>${mins(m.delivery_min)}</dd><dt>Notifications sent</dt><dd>${seen(m.alerts_sent)}</dd>` +
      `<dt>Founder interventions</dt><dd>${seen(m.interventions)}</dd><dt>Alerts marked false</dt><dd>${seen(m.false_alerts)}</dd></dl>` +
      (t ? `<p>Test notification ${t.accepted ? "accepted by macOS" : "failed"}.</p>` : ""));
  };

  // the owner's signed-in service serves this view too: it sets each link to one of its own tabs
  const served = !!(document.body && document.body.dataset && document.body.dataset.snapshot);
  let guardSeen = false;
  const guardBanner = g => {
    const box = $("deployguard");
    box.hidden = !(g && g.paused === true);
    box.textContent = box.hidden ? "" : String(g.reason || "Production recovery needed: the Watcher is paused.");
  };
  window.showGuard = g => {
    if (g && typeof g.paused === "boolean" && typeof g.reason === "string") {
      guardSeen = true;
      guardBanner(g);
    }
  };
  const settingsPage = u => typeof u === "string"
    && (served ? /^\/[a-z]+$/ : /^file:\/\/\/[^\s"'<>]+\/open\.html$/).test(u);
  const deploymentJobs = d => {
    const a = d.auto_deploy;
    if (served || !guardSeen) guardBanner(d.deployment_guard || {paused: !!(a && a.paused), reason: a && a.paused});
    const jobs = a && Array.isArray(a.jobs) ? a.jobs : [];
    $("s-deploy").hidden = !(a && (a.problem || jobs.length));
    if ($("s-deploy").hidden) return;
    const active = jobs.filter(j => !["applied", "present"].includes(j.state));
    const recent = jobs.filter(j => ["applied", "present"].includes(j.state)).slice(-1);
    const rows = [...active, ...recent].slice(0, 4);
    put("deployjobs", (a.problem ? '<li class="bad">Deployment job records unavailable.</li>' : "") +
      rows.map(j => '<li><b>' + esc(({intent:"Queued", waiting:"Waiting", applying:"Applying", applied:"Applied", present:"Already present", blocked:"Blocked"})[j.state] || "Unknown") + '</b>' +
        '<span class=by>' + esc(j.at || "") + '</span><span class=why>' + esc(j.reason || "") + (j.refresh ? " · Owner service refresh needed" : "") + '</span>' +
        '<details><summary>Details</summary><small>' + (j.candidate ? "Commit " + esc(String(j.candidate).slice(0,12)) + " · " : "") + esc(j.next || "") + '</small></details></li>').join(""));
    put("deploymore", d.engineering && d.engineering.link ? link(d.engineering.link, "Engineering approvals", settingsPage) : "");
  };
  const models = m => {
    $("s-models").hidden = !m;
    if (!m) return;
    const labels = t => t.complexity ? `Complexity: ${t.complexity}${t.control ? " · control-sensitive, fixed" : ""}` : "";
    const actual = t => t.actual ? "Last recorded actual: " + t.actual : "";
    const other = m.other || [];
    put("models", (m.link ? `<p>${link(m.link, "Open model settings", settingsPage)} <small>configured</small></p>` : "") +
      (m.problem ? `<p class=bad>Model tasks are held: ${esc(m.problem)}.</p>` : "") +
      `<ul class=tasks>${(m.tasks || []).map(t => `<li><b>${esc(t.title)}</b><br><small>${esc(labels(t))}</small><br>` +
        `<small>${t.recommended ? "Suggested: " + esc(t.recommended) + " · " : ""}Chosen: ${esc(t.model)}</small><br>` +
        `<small>${esc(actual(t))}</small>${t.note ? `<br><small>${esc(t.note)}</small>` : ""}` +
        `${t.state ? `<br><span class=bad>${esc(t.state)}</span>` : ""}</li>`).join("") || "<li><small>No selectable task runs in this profile.</small></li>"}</ul>` +
      (other.length ? `<details><summary><small>Fixed and inactive tasks (${other.length})</small></summary><ul class=tasks>` +
        other.map(t => `<li><b>${esc(t.title)}</b> <small>(${esc(t.why)})</small><br><small>${esc(labels(t))}` +
          `${t.recommended ? " · Suggested: " + esc(t.recommended) : ""}</small><br>` +
          `${t.model ? `<small>Chosen: ${esc(t.model)} · availability not checked here</small><br>` : ""}<small>${esc(t.note)}</small><br>` +
          `<small>${esc(actual(t))}</small></li>`).join("") + "</ul></details>" : "") +
      (m.no_model ? `<p><small>No model: ${esc(m.no_model.join(", "))}.</small></p>` : "") +
      (m.broll ? `<p><small>${esc(m.broll)}</small></p>` : "") + `<p><small>Recorded ${esc(m.generated)}.</small></p>`);
  };

  const approvals = a => {
    $("s-approvals").hidden = !a;
    if (!a) return;
    put("approvals", (a.problem || !isNum(a.pending) ? "<p class=bad>Unavailable: the waiting count can't be verified.</p>"
      : `<p><b class=big>${a.pending}</b> waiting for your decision</p>`) +
      (a.link ? `<p>${link(a.link, "Open the approvals page", settingsPage)}${served ? "" : " <small>then Skill approvals</small>"}</p>` : ""));
  };

  const engineering = a => {
    $("s-engineering").hidden = !a;
    if (!a) return;
    put("engineering", (a.problem || !isNum(a.pending) ? "<p class=bad>Unavailable: the recorded count can't be read.</p>"
      : `<p><b class=big>${a.pending}</b> recorded as pending</p><p><small>Checked when you open the page.</small></p>`) +
      (a.link ? `<p>${link(a.link, "Open the approvals page", settingsPage)}${served ? "" : " <small>then Engineering approvals</small>"}</p>` : ""));
  };

  const usage = u => {
    const tok = n => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? Math.round(n / 1e3) + "k" : String(n);
    // a call that didn't report a figure is never counted as zero
    const part = (v, n, missing, f) => !v || !isNum(n) || (v.calls && missing >= v.calls && !n) ? "unknown" : (missing ? "at least " : "") + f(n);
    const usd = v => part(v, v && v.cost_usd, v && v.cost_unknown, n => "$" + n.toFixed(2));
    const toks = v => part(v, v && v.tokens, v && v.tokens_unknown, tok);
    const row = (name, v) => v && !v.calls ? `<dt>${name}</dt><dd>none recorded</dd><dt></dt><dd></dd>`
      : `<dt>${name}</dt><dd class=big>${usd(v)}</dd><dt><small>${v ? esc(v.calls) : "unknown"} calls · ${toks(v)} tokens` +
        `${v && v.cost_unknown ? " · " + esc(v.cost_unknown) + " without a cost" : ""}</small></dt><dd></dd>`;
    put("use", "<dl>" + row("Today", u && u.today) + row("Last 7 days", u && u.week) + "</dl>");
    const steps = Object.entries((u && u.steps) || {}).sort((a, b) => b[1].cost_usd - a[1].cost_usd), key = keys();
    put("steps", steps.length ? "<thead><tr><th>Step</th><th>Calls</th><th>Tokens</th><th>Est. cost</th></tr></thead><tbody>" +
      steps.map(([k, v]) => `<tr${key(k)}><td>${esc(k)}</td><td>${esc(v.calls)}</td><td>${toks(v)}</td><td>${usd(v)}</td></tr>`).join("") + "</tbody>"
      : "<tbody><tr><td><small>No calls recorded today.</small></td></tr></tbody>");
    const g = u && u.by_task, seen = keys();
    const group = (title, list) => `<tr${seen("h:" + title)}><th colspan=5>${title}</th></tr>` + (list.length ? list.map(x =>
      `<tr${seen(title + "|" + x.task + "|" + x.model)}><td>${esc(x.task)}<br><small>${esc(x.model === "unknown" ? "model unknown"
        : x.model === "multiple" ? "multiple models" : x.model)}${x.alternate ? " · " + esc(x.alternate) + " assigned alternate" : ""}</small></td>` +
      `<td>${esc(x.attempts)}</td><td>${isNum(x.tokens) ? (x.tokens_incomplete ? "at least " : "") + tok(x.tokens) : "unknown"}</td>` +
      `<td>${isNum(x.cost_usd) ? (x.cost_unknown ? "at least " : "") + "$" + x.cost_usd.toFixed(2) : "unknown"}</td>` +
      `<td>${isNum(x.seconds) ? esc(x.seconds) + " s <small>(n=" + esc(x.seconds_n) + ")</small>" : "unknown"}</td></tr>`).join("")
      : `<tr${seen("none:" + title)}><td colspan=5><small>No calls recorded.</small></td></tr>`);
    put("bytask", g ? "<thead><tr><th>Task and model</th><th>Attempts</th><th>Tokens</th><th>Est. cost</th><th>Median time</th></tr></thead><tbody>" +
      group("Today", g.today || []) + group("Last 7 days", g.week || []) + "</tbody>"
      : "<tbody><tr><td><small>Not available: the local usage log couldn't be read.</small></td></tr></tbody>");
    text("bytasknote", "This Mac's local log, shared by every pipeline. Cost is Claude Code's estimate, not a bill. " +
      "Older or unlabelled calls are Unclassified." + (g && g.skipped ? ` ${g.skipped} log line(s) couldn't be used and are left out.` : ""));
  };

  const overview = d => {
    const o = d.overview;
    ["o-c1", "o-c2", "o-c3", "s-why", "o-bank"].forEach(i => $(i).hidden = !o);
    $("over").hidden = !o;
    $("over").className = o ? "over" : "over solo";
    put("o-work", "");
    if (!o) return;
    const n = v => isNum(v) ? v : "unknown", plural = (v, one, many) => v === 1 ? one : many;
    const lines = list => `<ul>${list.filter(Boolean).map((x, i) => `<li data-k="l${i}">${x}</li>`).join("")}</ul>`;
    const waits = [d.engineering, d.approvals].filter(Boolean);
    const pending = waits.reduce((s, a) => s + (!a.problem && isNum(a.pending) ? a.pending : 0), 0);
    const mine = o.needs.count, all = isNum(mine) && waits.every(a => !a.problem && isNum(a.pending));
    const known = (isNum(mine) ? mine : 0) + pending;
    text("o-needsh", "Needs " + o.ose);
    $("o-c1").className = "card" + (known ? " hot" : "");
    put("o-needs", `<p><span class=num>${all ? known : known ? "at least " + known : "unknown"}</span>` +
      `${all && !known ? "Clear" : ""}</p>` + lines([
        !isNum(mine) ? "Decision count unavailable" : "",
        pending ? `${pending} ${plural(pending, "approval", "approvals")}` : "",
        ...o.needs.items.map(esc), !all && isNum(mine) ? "Approval count unavailable" : ""]));
    const w = o.waiting;
    text("o-waith", "Waiting on " + o.dot);
    put("o-wait", `<p><span class=num>${[w.reviews, w.candidates, w.holds].every(isNum) ? w.reviews + w.candidates + w.holds : "unknown"}</span></p>` +
      lines([`${n(w.reviews)} ${plural(w.reviews, "script", "scripts")}`,
        `${n(w.candidates)} open live ${plural(w.candidates, "candidate", "candidates")}`,
        `${n(w.holds)} ${plural(w.holds, "hold", "holds")} sent`]));
    const r = o.ready, some = (v, label) => v === 0 ? "" : `${n(v)} ${label}`;
    const none = ["queued", "rendered", "copy", "package", "scheduled", "published"].every(k => r[k] === 0);
    put("o-ready", lines(none ? ["Nothing queued"] : [some(r.queued, "queued"),
      some(r.rendered, "rendered"), some(r.copy, "awaiting copy"),
      some(r.package, "awaiting package"), some(r.scheduled, "scheduled"), some(r.published, "published")]) +
      `<p><small>Last render: ${esc(r.latest || "none")}</small></p>`);
    const k = o.work;
    put("o-work", `<p class="${k.heartbeat === "ok" ? "ok" : "bad"}"><b>${k.heartbeat === "ok" ? "Heartbeat current"
      : k.heartbeat === "stale" ? "Heartbeat stale" : "Heartbeat unknown"}</b></p>` +
      `<p><small>${k.trouble ? esc(k.trouble) + " technical " + plural(k.trouble, "issue", "issues") : "No recorded technical issues"}</small></p>`);
    const unread = o.unreadable.length ? `<li class=bad data-k=unread>Unavailable: ${o.unreadable.map(esc).join(", ")}.</li>` : "";
    const key = keys();
    put("o-actions", unread + (o.actions.map(a => {
      const reason = String(a.why || "").replace("Not rendered after approval: the approval asks for something production can't do", "Unsupported edit request");
      const warning = a.note && /NOT SENT|NO DELIVERY|NO ROUTE|DELIVERY CAN'T BE CONFIRMED/i.test(a.note);
      const extra = reason !== a.why || a.note;
      return `<li${key(a.id)}><b>${esc(a.title)}</b><span class=by>Next: ${esc(a.who)}</span>` +
        `<span class=why>${esc(reason)}${warning ? " · Delivery unconfirmed" : ""}</span>` +
        (extra ? `<details><summary>Details</summary><small>${esc(a.why)}${a.note ? " · " + esc(a.note) : ""}</small></details>` : "") + "</li>";
    }).join("") || (unread ? "" : "<li><span class=why>No blocked content.</span></li>")));
    put("o-more", o.more ? `<p><small>${esc(o.more)} more below.</small></p>` : "");
    const b = o.bank;
    put("o-bank", "<b>Live bank</b> " + (!b || !isNum(b.rows) ? "unknown" : (b.rows ? `(history): ` +
      `${n(b.banked_by_production)} banked by Production · ${n(b.banked_explicitly)} banked by ${esc(o.dot)} · ` +
      `${n(b.carded)} carded · ${n(b.undecided_proposals)} undecided` : "(history): empty") +
      (b.new_discoveries ? ` · ${n(b.new_discoveries)} newer, counted apart` : "")) +
      (isNum(o.limit) ? ` · max ${o.limit}/live` : ""));
  };

  const topApprovals = d => {
    const list = [[d.engineering, "engineering"], [d.approvals, "skill"]].filter(([a]) => a);
    const bad = a => a.problem || !isNum(a.pending);
    const show = list.filter(([a]) => bad(a) || a.pending > 0);
    $("apps").hidden = !show.length;
    const link_ = (show.find(([a]) => a.link) || [{}])[0].link;
    put("apps", show.map(([a, what]) => {
      const label = bad(a) ? `${what} count unavailable` : `${a.pending} ${what} ${a.pending === 1 ? "approval" : "approvals"}`;
      return served && a.link ? link(a.link, label, settingsPage) : esc(label);
    }).join(" · ") + (!served && link_ ? " " + link(link_, "Open approvals", settingsPage) : ""));
  };

  const badges = d => [["n-engineering", d.engineering], ["n-skills", d.approvals]].forEach(([i, a]) => {
    const el = $(i);
    if (!el) return;
    const n = !a ? 0 : a.problem || !isNum(a.pending) ? null : a.pending;
    el.hidden = n === 0;
    el.innerHTML = n === 0 ? "" : n === null ? "?<span class=sr> count unavailable</span>" : `${Number(n)}<span class=sr> waiting</span>`;
  });

  const render = d => {
    topApprovals(d);
    if (served) badges(d);
    showBoard(d.board);
    overview(d);
    models(d.models); deploymentJobs(d);
    approvals(d.approvals);
    engineering(d.engineering);
    usage(d.usage);
    text("title", (d.name || "Unnamed") + " watcher");
    document.title = (d.name || "Unnamed") + " watcher";
    $("privacy").hidden = !d.privacy;
    text("privacy", d.privacy || "");
    const pr = d.progress;
    const prog = p => pr && pr.post && (p.id === pr.post || String(p.id).startsWith(pr.post + "#"));
    const rendering = [...(d.posts || []), ...(d.voiceovers || [])].find(prog);
    const activeKey = keys();
    const widget = (id, title, detail, progress, running = false) => `<li${activeKey(id)}>` +
      `<span class=task-title>${running ? '<span class=dot aria-hidden=true></span>' : ''}${esc(title)}</span>` +
      (detail ? `<span class=task-note>${esc(detail)}</span>` : "") + (progress || "") + `</li>`;
    const work = Array.isArray(d.now) ? d.now : null;
    const widgets = [];
    if (pr) widgets.push(widget("render", rendering ? rendering.title : "Rendering", "",
      `<div class=nowbar>${bar(pr.pct, pr.label, "Render progress")}</div>`));
    for (const live of d.lives || []) {
      if (live.progress) widgets.push(widget("live:" + live.id, live.title, "",
        `<div class=nowbar>${bar(live.progress.pct, live.progress.label, "Livestream progress")}</div>`));
    }
    for (const task of work || []) widgets.push(widget("run:" + task.what, task.what,
      task.since ? "Since " + task.since : "", "", true));
    for (const task of (d.board && d.board.items || []).filter(t => t.bucket === "working")) {
      widgets.push(widget("queue:" + task.id, task.title, task.next || "Queued", ""));
    }
    if (!work) widgets.push(widget("unknown", "Current work unknown", "", ""));
    else if (d.busy && !widgets.length) widgets.push(widget("busy", "Busy", "", "", true));
    put("now", widgets.join("") || "<li class='now idle'>Idle: waiting for new videos, card changes or replies</li>");
    const el = elapsedMin();
    put("beat", (d.beat || []).map((b, i) => `<li data-k="b${i}"><b>${esc(b.what)}</b><span>${isNum(b.min) ? ago(b.min + el) : "time unknown"}</span></li>`).join(""));
    const under = (p, key) => prog(p) ? `<tr${key("p:" + p.id)}><td colspan=4>${bar(pr.pct, pr.label, "Render progress")}</td></tr>` : "";
    const none = what => `<tr><td colspan=4>${what}</td></tr>`;
    const lost = k => (d.unread || []).includes(k);
    const status = p => `<span class="st ${esc(p.tone)}">${esc(p.status)}</span>`;
    let key = keys();
    put("posts", (d.posts || []).map(p => `<tr${key(p.id + "/" + p.v)}><td>${esc(p.title)}</td><td>${status(p)}` +
      (p.file ? `<div class=file>${esc(p.file)}</div>` : "") + `</td><td class=n>${esc(p.updated)}</td><td>${link(p.card, "card")}</td></tr>` +
      under(p, key)).join("") || none(lost("posts") ? "Posts can't be read." : "No posts recorded."));
    key = keys();
    put("vo", (d.voiceovers || []).map(p => `<tr${key(p.id)}><td>${esc(p.title)}<div class=file>${esc(p.file)}</div></td><td>${status(p)}</td>` +
      `<td class=n>${esc(p.updated)}</td><td>${link(p.card, "card")}</td></tr>` + under(p, key)).join("") || none(lost("voiceovers") ? "Voiceovers can't be read." : "No voiceovers recorded."));
    key = keys();
    put("lives", (d.lives || []).map(p => `<tr${key(p.id)}><td>${esc(p.title)}</td><td>${status(p)}</td><td class=n>${esc(p.updated)}</td>` +
      `<td>${link(p.review, "review")}</td></tr>` +
      (p.progress ? `<tr${key("p:" + p.id)}><td colspan=4>${bar(p.progress.pct, p.progress.label, "Livestream progress")}</td></tr>` : "") +
      (p.candidates || []).map(c => `<tr class=cand${key("c:" + p.id + ":" + c.id)}><td><b>${esc(c.id)}</b> ${esc(c.title)}<div class=file>${esc(c.meta)}</div></td>` +
        `<td><span class="st ${c.open ? "wait" : "ok"}">${esc(c.decision)}</span></td><td></td>` +
        `<td>${c.card ? link(c.card, "card") : link(c.row, "row")}</td></tr>`).join("") +
      (p.banked ? `<tr class=cand${key("b:" + p.id)}><td colspan=4><small>${esc(p.banked)} more moment(s) banked by production, with reasons in Live candidates</small></td></tr>` : "")
    ).join("") || none(lost("lives") ? "Lives can't be read." : "No livestreams recorded."));
    [["s-posts", "n-posts", "posts", d.posts], ["s-vo", "n-vo", "voiceovers", d.voiceovers],
     ["s-live", "n-live", "lives", d.lives]].forEach(([i, count, source, rows]) => {
      $(i).className = (rows || []).length ? "panel" : "panel none";
      text(count, lost(source) || !Array.isArray(rows) ? "Unavailable" : String(rows.length));
    });
    key = keys();
    put("act", (d.activity || []).map(a => `<li${key(a.when + " " + a.text)}><small>${esc(a.when)}</small> ${esc(a.text)}</li>`).join("") || "<li>No activity recorded.</li>");
    key = keys();
    put("ready", (d.ready || []).map(r => `<li${key(r.file)}><span class=file>${esc(r.file)}</span> <small>${isNum(r.min) ? ago(r.min + el) : "time unknown"}</small></li>`).join("") || "<li>None recorded.</li>");
    key = keys();
    put("broll", (d.broll || []).map(c => `<li${key(c.file)}>${esc(c.file)}: ${esc(c.what)} <small>${isNum(c.usable) ? c.usable + " usable" : "usable ranges unknown"}</small></li>`).join("") || "<li>None recorded.</li>");
  };

  const paint = () => {
    if (last) {
      const had = document.activeElement, home = had && had.closest && had.closest("section");
      try { render(last); broken = false; } catch (e) { broken = true; console.error(e); }
      if (had && home) {  // a refresh never drops the keyboard: same control, else its section's heading
        if (!had.isConnected || had.closest("[hidden]")) home.querySelector("h2").focus({preventScroll: true});
        else if (document.activeElement !== had) had.focus({preventScroll: true});
      }
    }
    stale();
  };

  $("filters").addEventListener?.("click", e => {
    const b = e.target.closest("[data-f]");
    if (b) { filter = b.dataset.f; paint(); }
  });
  $("alerts").addEventListener?.("click", e => {
    if (!e.target.closest("[data-alerts]")) return;
    filter = filter === "alerts" ? "all" : "alerts"; search = ""; $("q").value = ""; paint();
  });
  $("items").addEventListener?.("click", e => {
    if (e.target.closest("[data-done]")) { showDone = !showDone; paint(); }
    else if (e.target.closest("[data-clear]")) { filter = "all"; search = ""; $("q").value = ""; paint(); }
  });
  $("q").addEventListener?.("input", e => { search = e.target.value; paint(); });

  window.showStatus = d => {
    if (!d || typeof d !== "object") return;
    shows++; last = d; failed = false;
    paint();
  };
  const load = () => {  // reload only the data file; the page itself stays
    if (served) {  // signed in: OWNER_SCRIPT asks this service for the same data; null means signed out
      if (!signedOut) window.ownerSnapshot(document.body.dataset.snapshot)
        .then(d => { if (d !== null) return window.showStatus(d); signedOut = true; stale(); })
        .catch(() => { failed = true; stale(); });
      stale();
      return;
    }
    const s = document.createElement("script"), before = shows;
    s.src = "status-data.js?t=" + Date.now();
    const end = () => { s.remove(); if (shows === before) { failed = true; stale(); } };
    s.onload = s.onerror = end;
    document.body.appendChild(s);
    stale();
  };
  const loadGuard = () => {
    if (served) return;
    const s = document.createElement("script");
    s.src = "../.deploy-guard/guard-status.js?t=" + Date.now();
    s.onload = s.onerror = () => s.remove();
    document.body.appendChild(s);
  };
  load();
  // Existing file-only fallback; the signed-in Overview uses authenticated JSON instead.
  if (!served) loadGuard();
  setInterval(load, 30000);
  if (!served) setInterval(loadGuard, 30000);
  setInterval(paint, 10000);
}
</script>
</body></html>
"""


def encode(d: dict) -> str:
    """The data file's one statement. Characters that could end a script or a line are written as JSON escapes."""
    text = json.dumps(d, ensure_ascii=False)
    for c in "<>&\u2028\u2029":
        text = text.replace(c, f"\\u{ord(c):04x}")
    return f"showStatus({text});\n"


SNAPSHOT_MAX = 2 * 1024 * 1024
# only the signed-in view gets this: the data as JSON, never run as a script. PAGE itself makes no request but its file
OWNER_SCRIPT = """
window.ownerSnapshot = url => fetch(url, {credentials: "same-origin", cache: "no-store", redirect: "error"}).then(r => {
  if (r.status === 401) return null;
  if (!r.ok) throw new Error("status " + r.status);
  return r.json();
});
"""


def snapshot(path: Path) -> dict | None:
    """The data file write() left, parsed as data for the owner's signed-in view and never run: one showStatus(object)
    statement in this user's own regular file, within SNAPSHOT_MAX. None for anything else."""
    def number(text: str) -> float | None:
        value = float(text)
        return value if math.isfinite(value) else None

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
                return None
            with os.fdopen(fd, "rb", closefd=False) as f:
                raw = f.read(SNAPSHOT_MAX + 1)
        finally:
            os.close(fd)
        if len(raw) > SNAPSHOT_MAX:
            return None
        text = raw.decode("utf-8")
        if not (text.startswith("showStatus(") and text.endswith(");\n")):
            return None
        out = json.loads(text[len("showStatus("):-len(");\n")], parse_float=number, parse_constant=lambda _: None)
    except (OSError, ValueError, RecursionError):
        return None
    return out if isinstance(out, dict) else None


def owner_page(nonce: str, header: str, css: str, signin: str) -> str:
    """PAGE inside the owner's signed-in shell (model_controls.py): its header and tabs, this response's nonce, and the
    data from one same-origin request instead of the data script."""
    head, rest = PAGE.split("<header>", 1)
    rest = rest.split("</header>", 1)[1]
    head = head.replace("<style>", f'<style nonce="{nonce}">', 1).replace("</style>", css + "</style>", 1)
    head = head.replace("<body>", f'<body data-snapshot="/overview.json" data-signin="{html.escape(signin)}">', 1)
    scripts = f'<script nonce="{nonce}">{OWNER_SCRIPT}</script><script nonce="{nonce}">'
    return head + header + rest.replace("<script>", scripts, 1)


def write(p: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix="." + p.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    except BaseException:  # a full disk: the last good file stays (and ages visibly); only this call's temp file goes
        Path(tmp).unlink(missing_ok=True)
        raise


def main() -> None:
    cfg = pipeline(sys.argv[1])
    base = cfg["data"].parent
    page = base / "status.html"
    if not page.exists() or page.read_text(encoding="utf-8") != PAGE:  # the page is written once (and again only if the code changes it)
        write(page, PAGE)
    write(base / "status-data.js", encode(data(cfg)))
    print(page)


if __name__ == "__main__":
    main()

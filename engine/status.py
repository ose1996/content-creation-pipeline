#!/usr/bin/env python3
"""Status page: one page, workspace/<name>/status.html, written once; watch.sh only updates its data
(workspace/<name>/status-data.js) every minute, and the open page reloads that data every 30 seconds by itself.

Shows what the watcher is doing right now, where every post stands (from production's own records, not a live card
read), the renders in the ready folder, the newest B-roll and recent activity. Read-only: it never changes anything.
Usage: python3 engine/status.py <pipeline>
"""
from __future__ import annotations

import json
import time
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import pipeline  # noqa: E402

STEPS = {"script.py": {"check": "Reading cards; rendering approved versions", "new": "Writing scripts for new videos"},
         "sync.py": "Syncing the Production log and Metricool", "revise.py": "Checking cards for brief changes",
         "broll.py": "Tagging new B-roll", "intake.py": "Receiving or transcribing videos",
         "publish.py": "Sending drafts to Metricool", "ingest.py": "Transcribing a video",
         "live.py": {"run": "Working on a livestream (see Lives)", "pending": "Checking for new livestreams"}}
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
    r = subprocess.run(["ps", "-axo", "lstart=,command="], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        m = re.search(r"engine/(\w+\.py)\s+\S+\s*(\w+)?", line)
        if not m or m[1] == "status.py" or str(root) not in line:
            continue
        step = STEPS.get(m[1], m[1])
        if isinstance(step, dict):
            step = step.get(m[2] or "", m[1])
        out.append({"what": step, "since": " ".join(line.split()[1:4])[:-3]})
    return out


RENDER_RATE = 18.0  # seconds of rendering per second of video on this Mac (past renders, Dec 2026: 15-19)


def progress(root: Path) -> dict | None:
    """The render in progress, for the bar under its row: {"post", "pct", "label"}. From Remotion's own frame count
    (autoedit.PROGRESS) while it renders; for a render started before that record existed, an estimate from the video's
    length and past render speed. None when nothing is rendering."""
    lock = root / "workspace" / ".render.lock"
    if not lock.exists():
        return None
    f, now, p = root / "workspace" / ".render-progress.json", time.time(), None
    try:
        p = json.loads(f.read_text()) if f.exists() else None
        if p:
            os.kill(int(p["pid"]), 0)  # the render's process is still there
    except (OSError, ValueError, KeyError, TypeError):
        p = None
    if not p:
        jobs = [j for j in (root / "render" / "public" / "jobs").glob("*/*/job.json")
                if j.stat().st_mtime >= lock.stat().st_mtime]
        if not jobs:
            return None
        j = max(jobs, key=lambda x: x.stat().st_mtime)
        try:
            p = {"post": j.parent.name, "video_s": json.loads(j.read_text()).get("durationInSeconds"),
                 "started": j.stat().st_mtime, "stage": "estimate"}
        except (OSError, ValueError):
            return None
    est = float(p.get("video_s") or 0) * RENDER_RATE
    took = now - float(p.get("started") or now)
    stage, done, total = p.get("stage"), int(p.get("done") or 0), int(p.get("total") or 0)
    left = lambda s: f"about {max(1, round(s / 60))} min left" if s > 0 else "taking longer than usual"  # noqa: E731
    if stage == "rendered" and total:
        pct = 0.9 * done / total
        label = f"Rendering frame {done} of {total}" + (f" · {p['eta']} left" if p.get("eta") else "")
    elif stage == "stitched" and total:
        pct = 0.9 + 0.08 * done / total
        label = f"Encoding the video · {done} of {total}"
    elif stage == "checking":
        pct, label = 0.98, "Rendered · checking the export by ear"
    elif stage == "starting":
        pct, label = 0.01, "Starting the render"
    else:  # estimated
        pct = min(took / est, 0.99) if est else 0.5
        label = f"Rendering · estimated from past renders · {left(est - took)}"
    return {"post": p.get("post") or "", "pct": max(1, min(99, round(pct * 100))), "label": label}


def approved(d: Path, rows: list[dict]) -> set[str]:
    """Ids of rows still waiting on review that the watcher's own card check already saw Approved for that version
    (data/render-queue.json for talking heads, the take's "approved" for voiceovers). No Notion reads here: an
    approval shows once the watcher has checked the card."""
    try:
        q = json.loads((d / "render-queue.json").read_text()) if (d / "render-queue.json").exists() else {}
    except ValueError:
        q = {}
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
                     "card": m.get("card") or "", "_at": t.get("received") or ""})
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
    return rows[:6]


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
    import dot_cleanup
    import dot_drive
    import dot_requests
    import logbook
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
                      "title": f"{r['id']}: {r['kind'] if r['kind'] in dot_requests.OPERATIONS else 'request'}"
                               + (" (standing)" if r.get("standing") else ""),
                      "owner": owners.get(r["owner"], "Production"), "next": r["next_action"], "result": r["result"],
                      "age": _age(dot_requests.seconds(r.get("received")), done or now),
                      "attempt": local(r.get("next_try")), "revision": r["revision"], "proof": proof(r),
                      "link": "https://app.notion.com/p/" + dot_requests.page_id(r["row"]),
                      "timeline": [{"when": local(e["at"]), "what": e["step"], "note": e["note"],
                                    "revision": e["revision"]} for e in r["timeline"][-30:]]})

    def plain_item(key, bucket_, title, owner, next_, since=None, link="", result=""):
        items.append({"id": key, "bucket": bucket_, "title": title, "owner": owner, "next": next_, "result": result,
                      "age": _age(since, now), "attempt": "", "revision": None, "link": link, "timeline": [],
                      "proof": ""})

    for pid, v in (health.get("decisions") or {}).items():
        plain_item("decision-" + pid, "needs", v.get("entry") or "Decision in the Production log", ose,
                   "decide in the Production log", v.get("since"), "https://app.notion.com/p/" + pid)
    for i in health.get("incidents") or []:
        if i["key"].startswith(("request:", "decision:", "trouble:")):
            continue
        plain_item(i["key"], "needs" if i["needs"] else "trouble", i["message"], ose if i["needs"] else
                   "Technical queue", "see the message")
    for k, a in (health.get("alerts") or {}).items():
        if not a.get("delivered"):
            plain_item("alert-" + k, "trouble", "A notification couldn't be shown: " + a.get("message", ""),
                       "Technical queue", "it is tried again", a.get("at"))
    for t in watcher_health.trouble_items(cfg):
        who, why, step = dot_requests.BLOCKERS[t["category"]]
        plain_item("trouble-" + t["key"], "needs" if who == "ose" else "trouble", f"{t['what']}: {why}",
                   ose if who == "ose" else "Technical queue", step, t["since"])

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
                        "unresolved": sum(1 for r in recs if r["state"] != "done"),
                        **watcher_health.metrics(health)}}


def dashboard_on(cfg: dict) -> bool:
    return (cfg.get("dashboard") or {}).get("enabled") is True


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
    db = d / "studio.db"
    if db.exists():
        con = sqlite3.connect(db)
        pubs = dict(con.execute("select source_id, status from publish").fetchall()) \
            if con.execute("select name from sqlite_master where name='publish'").fetchone() else {}
        outs = dict(con.execute("select source_id, output from drafts where output is not null").fetchall())
        today = datetime.now().astimezone().isoformat()[:10]
        for sid, v, st, page, plan_s, upd, note in con.execute(
                "select source_id, version, status, page_url, plan, updated_at, note from scripts "
                "where status != 'superseded' order by updated_at desc"):
            label, tone = plain(st, note, v, pubs.get(sid))
            if tone == "off" and (upd or "") < today:
                continue  # banked or finished before today: off the board
            out["posts"].append({"id": sid, "v": v, "_waiting": st == "pending", "title": json.loads(plan_s or "{}").get("title") or sid, "status": label, "tone": tone,
                                 "file": (outs.get(sid) or "").rsplit("/", 1)[-1] if st == "rendered" else "",
                                 "updated": local(upd), "card": (page or "").split("?")[0]})
        con.close()
    out["voiceovers"] = voiceovers(d)
    out["lives"] = lives(d, cfg)
    pr, rows = out["progress"], out["posts"] + out["voiceovers"]
    queued = approved(d, rows)
    if dashboard_on(cfg):
        out["board"] = board(cfg, out["posts"], out["lives"], now)
    for row in rows:
        if pr and pr.get("post") and (row["id"] == pr["post"] or str(row["id"]).startswith(pr["post"] + "#")):
            row.update(status="Rendering" + (f" v{row['v']}" if row.get("v") else ""), tone="wait")  # rendering now
        elif row["id"] in queued:  # approved, not rendering yet
            row.update(status="Waiting in Render Queue" + (f" (v{row['v']})" if row.get("v") else ""), tone="wait")
        row.pop("_waiting", None), row.pop("_approved", None)
    from common import usage_summary
    out["usage"] = usage_summary()
    od = d.parent / "out"
    if od.is_dir():
        out["ready"] = [{"file": p.name, "min": int((now - p.stat().st_mtime) // 60)}
                        for p in sorted(od.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]]
    lp = d / "broll-library.json"
    if lp.exists():
        clips = [c for c in json.loads(lp.read_text()).get("clips", []) if not c.get("archived")]
        out["broll"] = [{"file": c["file"], "what": c.get("exercise") or c.get("outfit") or "?",
                         "usable": len(c.get("segments") or [])} for c in clips[-8:][::-1]]
    if log.exists():
        with open(log, "rb") as fh:
            fh.seek(max(0, log.stat().st_size - 60000))
            lines = fh.read().decode("utf-8", "replace").splitlines()[1:]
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


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Watcher status</title>
<style>
:root{color-scheme:light dark;--bg:light-dark(#fff,#0a0d18);--ink:light-dark(#0b0b0f,#e9ecf5);--mute:light-dark(#4a4f5c,#a3aac0);
--zone:light-dark(#eef2ff,#141a33);--line:light-dark(#c9d2f2,#2a3360);--cob:light-dark(#1240e0,#7a95ff);--ok:light-dark(#0a7a3d,#4fd18b);
--bad:light-dark(#c4150c,#ff6b61);--wait:light-dark(#9a5b00,#ffb84d)}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,Inter,system-ui,sans-serif}
header{background:#1240e0;color:#fff;padding:20px max(4vw,16px)}h1{margin:0;font-size:28px;letter-spacing:-.02em}
header p{margin:4px 0 0;color:#dfe6ff}main{max-width:1180px;margin:0 auto;padding:20px max(4vw,16px);display:grid;gap:22px}
h2{font-size:18px;margin:0 0 8px}.now{font-size:20px;font-weight:600;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.now small{font-weight:400;color:var(--mute);font-size:14px}.idle{color:var(--mute);font-weight:500;font-size:17px}
.dot{width:12px;height:12px;border-radius:50%;background:var(--cob);animation:p 1.4s infinite}
@keyframes p{50%{opacity:.3}}@media(prefers-reduced-motion:reduce){.dot{animation:none}}
.beat{display:flex;flex-wrap:wrap;gap:4px 20px;list-style:none;padding:0;margin:8px 0 0;color:var(--mute);font-size:14px}
.beat b{color:var(--ink);font-weight:500}.panel{background:var(--zone);padding:16px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:13px;color:var(--mute);font-weight:600}.n{white-space:nowrap}
.ok{color:var(--ok)}.bad{color:var(--bad)}.wait{color:var(--wait)}.off{color:var(--mute)}.st{font-weight:600}
.file{font:13px ui-monospace,Menlo,monospace;overflow-wrap:anywhere;color:var(--mute)}a{color:var(--cob)}
ul.l{margin:0;padding-left:18px}ul.l li{margin-bottom:4px}small{color:var(--mute)}.stale{color:var(--bad)}
.use{display:flex;flex-wrap:wrap;gap:8px 36px;margin-bottom:8px}.use b{font-size:24px;display:block;letter-spacing:-.01em}
.use span{color:var(--mute);font-size:14px}#steps td,#steps th{padding:4px 8px}
.prog td{padding:0 8px 10px;border-bottom:1px solid var(--line)}.bar{height:10px;background:var(--zone);border:1px solid var(--line);margin:2px 0 4px}
.bar i{display:block;height:100%;background:var(--cob);transition:width 1s}.prog small b{color:var(--ink)}
.cand td{font-size:14px;padding-top:4px;padding-bottom:4px}.cand td:first-child{padding-left:22px}
.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}
.counts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:8px 0}.counts b{font-size:28px;display:block}
.item{border-bottom:1px solid var(--line);padding:6px 0}.item summary{cursor:pointer;overflow-wrap:anywhere}
#alarm{background:var(--bad);color:var(--bg);padding:12px max(4vw,16px);font-weight:600}
@media(max-width:760px){.counts{grid-template-columns:repeat(2,minmax(0,1fr))}.two{grid-template-columns:minmax(0,1fr)}thead{display:none}tr{display:grid;padding:8px 0;border-bottom:1px solid var(--line)}
td{border:0;padding:2px 0}}
</style></head><body>
<header><h1 id=title>Watcher status</h1><p id=upd>Loading…</p></header>
<div id=alarm role=alert hidden></div>
<main>
<section id=board hidden><div class=counts id=counts></div><div id=items></div><ul class=beat id=sources></ul>
<small id=totals></small><br><small id=cleanup></small><br><small id=remote></small></section>
<section class=panel><h2>Right now</h2><div id=now></div><ul class=beat id=beat></ul></section>
<section class=panel><h2>Claude usage</h2><div class=use id=use></div><table id=steps></table>
<small>Every headless Claude call the watcher makes, as Claude Code reports it. Cost is Claude Code's API-price estimate,
not your bill; on a subscription it shows how much of your usage the watcher is taking.</small></section>
<section><h2>Posts</h2><table><thead><tr><th>Post</th><th>Status</th><th>Updated</th><th></th></tr></thead><tbody id=posts></tbody></table>
<small>From production's records. The reviewer's latest card change shows here after the next card check (every 10 min).</small></section>
<section><h2>Voiceovers</h2><table><thead><tr><th>Card</th><th>Status</th><th>Updated</th><th></th></tr></thead><tbody id=vo></tbody></table>
<small>Recordings from the voiceover folder, matched to their cards.</small></section>
<section><h2>Lives</h2><table><thead><tr><th>Livestream</th><th>Status</th><th>Updated</th><th></th></tr></thead><tbody id=lives></tbody></table>
<small>Livestreams from the lives folder: moments found, then the reviewer's keep, rework or bank in Live candidates.</small></section>
<div class=two><section><h2>Recent activity</h2><ul class=l id=act></ul></section>
<div><section><h2>Ready folder</h2><ul class=l id=ready></ul></section>
<section style="margin-top:22px"><h2>B-roll library, newest</h2><ul class=l id=broll></ul></section></div></div>
</main>
<script>
{
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}[c]));
  const ago = m => m < 1 ? "just now" : m < 60 ? m + " min ago" : Math.floor(m / 60) + " h " + (m % 60) + " min ago";
  let at = 0, loadedAt = Date.now();
  const opened = new Set();
  const stale = () => {  // judged from when the data was written, so an old snapshot reloaded stays stale
    const a = document.getElementById("alarm");
    const old = at ? Date.now() / 1000 - at > 180 : Date.now() - loadedAt > 60000;
    a.hidden = !old;
    a.textContent = !old ? "" : at
      ? "STALE: this data is " + Math.floor((Date.now() / 1000 - at) / 60) + " minutes old. Is the watcher running?"
      : "UNAVAILABLE: no status data could be loaded.";
  };
  const showBoard = b => {
    document.getElementById("board").hidden = !b;
    if (!b) return;
    document.querySelectorAll("#items details").forEach(x => x.open ? opened.add(x.dataset.id) : opened.delete(x.dataset.id));
    document.getElementById("counts").innerHTML = ["needs", "working", "waiting", "trouble"].map(k =>
      `<div class=panel><b>${b.items.filter(x => x.bucket === k).length}</b>${esc(b.names[k])}</div>`).join("");
    const safe = u => String(u).startsWith("https://app.notion.com/p/") ? u : "";
    document.getElementById("items").innerHTML = ["needs", "working", "waiting", "trouble", "done"].map(k => {
      const list = b.items.filter(x => x.bucket === k);
      return `<h2>${esc(b.names[k])}</h2>` + (list.map(x =>
        `<details class=item data-id="${esc(x.id)}"${opened.has(x.id) ? " open" : ""}><summary><b>${esc(x.title)}</b> ` +
        `<small>${esc(x.owner)}${x.age === null ? "" : " · " + ago(x.age).replace(" ago", "")}` +
        `${x.attempt ? " · next try " + esc(x.attempt) : ""}</small></summary>` +
        (x.proof ? `<div><b>${esc(x.proof)}</b></div>` : "") +
        `<div>Next: ${esc(x.next)}${x.result ? " · Latest: " + esc(x.result) : ""}` +
        `${safe(x.link) ? ` · <a href="${esc(safe(x.link))}">Notion row</a>` : ""}</div>` +
        `<ul class=l>${x.timeline.map(t => `<li><small>${esc(t.when)} · revision ${esc(t.revision)}</small> ${esc(t.what)}` +
        `${t.note ? ": " + esc(t.note) : ""}</li>`).join("")}</ul></details>`).join("") || "<p><small>Nothing.</small></p>");
    }).join("");
    document.getElementById("sources").innerHTML = b.sources.map(s => {  // ages are worked out now, not when written
      const min = s.at === null ? null : Math.max(0, Math.floor((Date.now() / 1000 - s.at) / 60));
      const state = min !== null && s.limit !== null && min > s.limit ? "stale" : s.state;
      return `<li class="${state === "ok" ? "" : "stale"}"><b>${esc(s.what)}</b> ${min === null ? "" : ago(min)} ${esc(state)}</li>`;
    }).join("");
    const m = b.metrics, n = v => v === null ? "not measured" : v + " min";
    document.getElementById("totals").textContent = `Waiting for review: ${b.reviews.posts} post(s), ` +
      `${b.reviews.candidates} candidate(s). Unresolved requests: ${m.unresolved}. Average acknowledgement ${n(m.ack_min)}, ` +
      `delivery ${n(m.delivery_min)}. Notifications sent: ${m.alerts_sent}. Founder interventions recorded: ` +
      `${m.interventions}. Alerts marked false: ${m.false_alerts}.` + (b.baseline && b.baseline.rows
        ? ` Baseline: ${b.baseline.banked} banked of ${b.baseline.rows} (${b.baseline.duplicate_ranges} duplicate ranges); ` +
          `${b.baseline.undecided_proposals} undecided proposals; ${b.baseline.new_discoveries} new discoveries.` : "");
    const c = b.cleanup;
    document.getElementById("cleanup").textContent = !c ? "Cleanup: no run recorded." : c.unavailable
      ? "Cleanup: record unavailable." : `Cleanup (${c.mode}) ${c.at}: removed ${c.removed} file(s), ${c.bytes} bytes; ` +
        `${c.eligible} eligible, ${c.errors} error(s). Kept: ` +
        (Object.entries(c.skipped).map(([k, v]) => `${v} ${k}`).join(", ") || "none") + ".";
    const r = b.remote || [], inv = b.inventory, t = b.test_alert;
    document.getElementById("remote").textContent = `Drive copies recorded: ` +
      (r.map(x => `${x.name} (${x.bytes} bytes, ${x.state}${x.verified_at ? " " + x.verified_at : ""})`).join("; ") || "none") +
      `. Cleanup never removes them.` +
      (inv ? ` Dry run: ${inv.eligible} local file(s), ${inv.eligible_bytes} bytes eligible; ${inv.listed} listed. Nothing removed.` : "") +
      (t ? ` Test notification ${t.accepted ? "accepted by macOS" : "failed"}.` : "");
  };
  window.showStatus = d => {
    at = d.at || 0;
    showBoard(d.board);
    stale();
    document.getElementById("title").textContent = d.name + " watcher";
    document.title = d.name + " watcher";
    document.getElementById("upd").textContent = "Data from " + d.updated + "; checks for new data every 30 seconds.";
    document.getElementById("now").innerHTML = d.now.length
      ? d.now.map(x => `<div class=now><span class=dot></span>${esc(x.what)} <small>since ${esc(x.since)}</small></div>`).join("")
      : d.busy ? "<div class=now><span class=dot></span>Busy</div>"
      : "<div class='now idle'>Idle: waiting for new videos, card changes or replies</div>";
    document.getElementById("beat").innerHTML = d.beat.map(b => `<li><b>${esc(b.what)}</b> ${ago(b.min)}</li>`).join("");
    const pr = d.progress;  // the render in progress: a bar under its row
    const bar = p => pr && pr.post && (p.id === pr.post || String(p.id).startsWith(pr.post + "#"))
      ? `<tr class=prog><td colspan=4><div class=bar role=progressbar aria-valuenow=${pr.pct} aria-valuemin=0 aria-valuemax=100><i style="width:${pr.pct}%"></i></div>` +
        `<small><b>${pr.pct}%</b> · ${esc(pr.label)}</small></td></tr>` : "";
    document.getElementById("posts").innerHTML = d.posts.map(p =>
      `<tr><td>${esc(p.title)}</td><td><span class="st ${esc(p.tone)}">${esc(p.status)}</span>` +
      (p.file ? `<div class=file>${esc(p.file)}</div>` : "") + `</td><td class=n>${esc(p.updated)}</td>` +
      `<td>${p.card ? `<a href="${esc(p.card)}">card</a>` : ""}</td></tr>` + bar(p)).join("") || "<tr><td colspan=4>No posts yet.</td></tr>";
    const u = d.usage || {today: {calls: 0, cost_usd: 0, tokens: 0}, week: {calls: 0, cost_usd: 0, tokens: 0}, steps: {}};
    const tok = n => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? Math.round(n / 1e3) + "k" : String(n);
    const usd = n => "$" + Number(n).toFixed(2);
    document.getElementById("use").innerHTML =
      `<div><b>${usd(u.today.cost_usd)}</b><span>today · ${u.today.calls} calls · ${tok(u.today.tokens)} tokens</span></div>` +
      `<div><b>${usd(u.week.cost_usd)}</b><span>last 7 days · ${u.week.calls} calls · ${tok(u.week.tokens)} tokens</span></div>`;
    const steps = Object.entries(u.steps).sort((a, b) => b[1].cost_usd - a[1].cost_usd);
    document.getElementById("steps").innerHTML = steps.length
      ? "<thead><tr><th>Today by step</th><th>Calls</th><th>Tokens</th><th>Est. cost</th></tr></thead><tbody>" +
        steps.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${v.calls}</td><td>${tok(v.tokens)}</td><td>${usd(v.cost_usd)}</td></tr>`).join("") + "</tbody>"
      : "";
    document.getElementById("vo").innerHTML = (d.voiceovers || []).map(p =>
      `<tr><td>${esc(p.title)}<div class=file>${esc(p.file)}</div></td><td><span class="st ${esc(p.tone)}">${esc(p.status)}</span></td>` +
      `<td class=n>${esc(p.updated)}</td><td>${p.card ? `<a href="${esc(p.card)}">card</a>` : ""}</td></tr>` + bar(p)).join("")
      || "<tr><td colspan=4>No voiceovers yet.</td></tr>";
    document.getElementById("lives").innerHTML = (d.lives || []).map(p =>
      `<tr><td>${esc(p.title)}</td><td><span class="st ${esc(p.tone)}">${esc(p.status)}</span></td><td class=n>${esc(p.updated)}</td>` +
      `<td>${p.review ? `<a href="${esc(p.review)}">review</a>` : ""}</td></tr>` +
      (p.progress ? `<tr class=prog><td colspan=4><div class=bar role=progressbar aria-valuenow=${p.progress.pct} aria-valuemin=0 aria-valuemax=100>` +
        `<i style="width:${p.progress.pct}%"></i></div><small><b>${p.progress.pct}%</b> · ${esc(p.progress.label)}</small></td></tr>` : "") +
      (p.candidates || []).map(c =>
        `<tr class=cand><td><b>${esc(c.id)}</b> ${esc(c.title)}<div class=file>${esc(c.meta)}</div></td>` +
        `<td><span class="st ${c.open ? "wait" : "ok"}">${esc(c.decision)}</span></td><td></td>` +
        `<td>${c.card ? `<a href="${esc(c.card)}">card</a>` : c.row ? `<a href="${esc(c.row)}">row</a>` : ""}</td></tr>`).join("") +
      (p.banked ? `<tr class=cand><td colspan=4><small>${p.banked} more moment(s) banked by production, with reasons in Live candidates</small></td></tr>` : "")
    ).join("") || "<tr><td colspan=4>No livestreams yet.</td></tr>";
    document.getElementById("act").innerHTML = d.activity.map(a => `<li><small>${esc(a.when)}</small> ${esc(a.text)}</li>`).join("") || "<li>Nothing yet.</li>";
    document.getElementById("ready").innerHTML = d.ready.map(r => `<li><span class=file>${esc(r.file)}</span> <small>${ago(r.min)}</small></li>`).join("") || "<li>Empty.</li>";
    document.getElementById("broll").innerHTML = d.broll.map(c => `<li>${esc(c.file)}: ${esc(c.what)} <small>${c.usable} usable</small></li>`).join("") || "<li>Empty.</li>";
  };
  const load = () => {  // reload only the data file; the page itself stays
    const s = document.createElement("script");
    s.src = "status-data.js?t=" + Date.now();
    s.onload = s.onerror = () => s.remove();
    document.body.appendChild(s);
    stale();
  };
  load();
  setInterval(load, 30000);
}
</script>
</body></html>
"""


def write(p: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix="." + p.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, p)
    except OSError:  # a full disk: the last good file stays (and ages visibly); only this call's temp file goes
        Path(tmp).unlink(missing_ok=True)
        raise


def main() -> None:
    cfg = pipeline(sys.argv[1])
    base = cfg["data"].parent
    page = base / "status.html"
    if not page.exists() or page.read_text() != PAGE:  # the page is written once (and again only if the code changes it)
        write(page, PAGE)
    write(base / "status-data.js", "showStatus(" + json.dumps(data(cfg), ensure_ascii=False) + ");\n")
    print(page)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""The profile's Recording Inventory in Notion: one row per original Drive recording, kept up to date by the watcher.

Usage: inventory.py <pipeline> sync [--force]     (run by watch.sh; at most every INVENTORY_EVERY_MIN unless --force)
       inventory.py <pipeline> show               (what a sync would write; writes nothing)

Every file in the three intake folders and their Processed/Archive subfolders is listed through rclone with its Drive
file ID, which is the row's key: a rename or a move to Processed updates the same row, never adds one. What a row says
comes from production's own records, read by code:
  - Voiceover lane (voiceover.json): received → Processed; plan posted → Plan pending / Changes requested / Private
    render approved (the card's Pre-edit review at that version); rendered → Preview ready; any blocker → Held.
  - Talking head lane (studio.db): each post cut from the take, by the same rule; the take's row shows its furthest post.
  - Reference footage: Available, with its exercise tag. It never starts a post.
A file still waiting at the top of an intake folder is Available. Only what has happened is written: nothing queued or
assumed. Rows are written only when something changed (and then "Watcher updated" is set).
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402
import notion_api  # noqa: E402

EVERY_MIN = 5
VIDEO_AUDIO = {".mov", ".mp4", ".m4v", ".m4a", ".jpg", ".jpeg", ".png", ".heic"}
ORDER = ["Held", "Available", "Processed", "Plan pending", "Changes requested", "Private render approved",
         "Preview ready"]  # how far a recording has got; the row shows its furthest post


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def inventory_db(cfg: dict) -> str | None:
    return (cfg.get("notion") or {}).get("inventory_db")


def folders(cfg: dict) -> list[tuple[str, str, str, bool]]:
    """(Drive path, the row's 'Current folder', intake lane, is the top of an intake folder)."""
    vo = (cfg.get("voiceover") or {}).get("drive_folder")
    inbox = (cfg.get("drive") or {}).get("inbox")
    br = (cfg.get("broll") or {}).get("drive_folder")
    name = cfg.get("display_name") or cfg.get("name") or ""
    out = []  # only the folders this profile has
    if vo:
        out += [(vo, f"{name} Voiceover", "Voiceover", True), (f"{vo}/Processed", "Voiceover / Processed", "Voiceover", False)]
    if inbox:
        out += [(inbox, f"{name} Inbox", "Talking head", True),
                (f"{inbox}/Processed", "Inbox / Processed", "Talking head", False)]
    lives = (cfg.get("drive") or {}).get("lives") if cfg.get("live") else None
    if lives:
        out += [(lives, f"{name} Lives", "Live", True), (f"{lives}/Processed", "Lives / Processed", "Live", False)]
    if br:
        out += [(br, f"{name} B-roll", "Reference footage", False),
                (f"{br}/Archive", "B-roll / Archive", "Reference footage", False)]
    return out


def drive_files(cfg: dict) -> list[dict]:
    """Every recording in the intake folders, with its Drive file ID (rclone)."""
    from broll import rclone
    remote = cfg["env"].get("RCLONE_REMOTE")
    if not remote:
        raise RuntimeError("RCLONE_REMOTE isn't set: the inventory needs Drive file IDs")
    out = []
    for path, folder, lane, top in folders(cfg):
        r = subprocess.run([rclone(), "lsjson", "-M", "--files-only", f"{remote}:{path}"], capture_output=True,
                           text=True, timeout=180)
        if r.returncode:
            if "directory not found" in (r.stderr or "").lower():
                continue
            raise RuntimeError(f"rclone couldn't list {path}: {(r.stderr or r.stdout).strip()[-200:]}")
        for x in json.loads(r.stdout or "[]"):
            if x["Name"].startswith(".") or Path(x["Name"]).suffix.lower() not in VIDEO_AUDIO or not x.get("ID"):
                continue
            out.append({"id": x["ID"], "name": x["Name"], "size": int(x.get("Size") or 0), "folder": folder,
                        "lane": lane, "top": top, "uploaded": (x.get("Metadata") or {}).get("btime") or x.get("ModTime")})
    return out


def quiet(text: str) -> str:
    """A blocker for the Notes column: what is wrong, without the recording's words (no scripts or contents)."""
    return re.sub(r"\"[^\"]*\"|“[^”]*”", "(lines)", str(text or ""))[:220]


class Cards:
    """Each card's Pre-edit review and Script version, read once per sync."""
    def __init__(self, cfg: dict):
        self.cfg, self.seen = cfg, {}

    def __call__(self, url: str) -> dict:
        if url not in self.seen:
            try:
                self.seen[url] = notion_api.card(self.cfg, url)
            except notion_api.NotionError:
                self.seen[url] = {}
        return self.seen[url]


def review_state(card: dict, version: int | None) -> str:
    if card.get("script_version") != version:
        return "Plan pending"
    return {"Approved": "Private render approved", "Changes requested": "Changes requested"}.get(card.get("review"),
                                                                                                 "Plan pending")


def voiceover_state(cfg: dict, f: dict, takes: dict, cards: Cards) -> tuple[str, list[str], str]:
    """(state, card links, note) for a voiceover recording."""
    t = next((t for t in takes.values() if t.get("drive_id") == f["id"]), None) or \
        next((t for t in takes.values() if t.get("original") == f["name"] and t.get("bytes") in (None, f["size"])), None)
    if f["top"]:
        return "Available", [], "Waiting in the folder; production picks it up on its next run."
    if not t:
        return "Processed", [], "In Processed, but production has no record of receiving it."
    m, plan = t.get("match") or {}, t.get("plan") or {}
    link = [m["card"]] if m.get("card") else []
    st = t["status"]
    if st in ("received", "prepared", "matched", "planned"):
        return "Processed", link, f"Received {t['received'][:10]}; " + (f"matched to '{m['card_title']}'." if link
                                                                       else "matching to a card.")
    if st == "posted":
        c = cards(m["card"])
        return review_state(c, t.get("version")), link, \
            f"Plan v{t['version']} (plan {plan.get('hash')}) on '{m.get('card_title')}', matched by {m.get('by')}."
    if st == "set_aside":
        return "Processed", link, f"Set aside: {t.get('why') or 'not for review'}."
    if st == "rendered":
        return "Preview ready", link, f"Rendered v{t['version']} and passed its playback checks: {Path(t['output']).name}."
    why = (plan.get("blockers") or [None])[0] or m.get("why") or t.get("why") or st
    return "Held", link, f"Held ({st}): {quiet(why)}"


def source_name(filename: str) -> str:
    """The Drive name of a talking head as received ('drive_2026-12-09_232226_IMG_0253.MOV' → 'IMG_0253.MOV')."""
    return re.sub(r"^drive_\d{4}-\d\d-\d\d_\d{6}_", "", filename or "")


def talking_head_state(cfg: dict, f: dict, con: sqlite3.Connection | None, cards: Cards) -> tuple[str, list[str], str]:
    if f["top"]:
        return "Available", [], "Waiting in the folder; production picks it up on its next run."
    if con is None:
        return "Processed", [], ""
    sids = [sid for sid, fn in con.execute("select id, filename from sources") if source_name(fn) == f["name"]]
    if not sids:
        return "Processed", [], "In Processed, but production has no record of receiving it."
    states, links, notes = [], [], []
    for sid in sids:
        for key, ver, st, page, plan_s in con.execute(
                "select source_id, version, status, page_url, plan from scripts where source_id like ? "
                "and status not in ('superseded')", (sid + "#%",)):
            title = (json.loads(plan_s or "{}").get("title") or key)[:60]
            if page:
                links.append(page.split("?")[0])
            if st == "rendered":
                s = "Preview ready"
            elif st == "held":
                s = "Held"
            elif st in ("banked", "manual"):
                notes.append(f"'{title}': {st}")
                continue
            else:
                s = review_state(cards(page), ver) if page else "Plan pending"
            states.append(s)
            notes.append(f"'{title}' v{ver}: {s.lower()}")
    if not states:
        return "Processed", sorted(set(links)), "; ".join(notes) or "Transcribed; no post planned from it."
    return max(states, key=ORDER.index), sorted(set(links)), "; ".join(notes)


LIVE_STAGE = {"received": "transcribing", "transcribed": "scanning the footage for lifts",
              "scanned": "checking each set frame by frame", "sets_checked": "finding the moments",
              "found": "posting the batch"}


def live_state(f: dict, lives: dict) -> tuple[str, list[str], str]:
    """(state, card links, note) for a livestream (live.json)."""
    if f["top"]:
        return "Available", [], "Waiting in the folder; production picks it up on its next run."
    lv = next((x for x in lives.values() if x.get("drive_id") == f["id"]), None)
    if not lv:
        return "Processed", [], "In Processed, but production has no record of receiving it."
    if lv["status"] in LIVE_STAGE:
        return "Processed", [], f"Received {lv['received'][:10]}; {LIVE_STAGE[lv['status']]}."
    if lv["status"] == "failed":
        return "Held", [], f"Stopped: {quiet(lv.get('error') or 'see the Production log')}"
    cands = lv.get("candidates") or []
    cards = [h["card"] for c in cands + (lv.get("banked") or []) for h in (c.get("handled") or {}).values()
             if h.get("card")]
    return ("Plan pending" if cards else "Processed"), sorted(set(cards)), \
        f"Live highlights: {len(cands)} candidate(s), {len(lv.get('banked') or [])} banked by production, " \
        f"{len(cards)} kept as card(s); the rest wait on the reviewer in Live candidates."


def reference_state(f: dict, lib: dict) -> tuple[str, list[str], str]:
    c = lib.get(f["name"])
    if not c:
        return "Available", [], "Archived; not in the library." if f["folder"] == "B-roll / Archive" else "Not tagged yet."
    what = c.get("exercise") or ("physique capture" if c.get("shirtless") else c.get("outfit") or "untagged")
    return "Available", [], f"Reference only: {what}; {len(c.get('segments') or [])} usable range(s)."[:220]


# ---------- Analysis: a compact summary from what production already saved (no transcription, no model call) ----------

ANALYSIS_MAX = 1900
FULL_SET = re.compile(r"full set|whole set|one continuous set|unrack|\bfirst\b.*\b(?:last|final|re-?rack|set(?:ting)? (?:it |the bar )?down)\b", re.I)
FINAL_REPS = re.compile(r"final reps|last (?:\d+ |few )?reps|continuous end|end of the set", re.I)


def mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def thoughts(words: list[dict]) -> list[tuple[float, float, str]]:
    """Complete thoughts (sentences, by the transcript's end punctuation) as (start, end, text). A trailing stretch with
    no end punctuation is kept as the last item, marked by its text not ending in . ? or !."""
    out, cur = [], []
    for w in words:
        cur.append(w)
        if re.search(r"[.?!][\"')\]]*$", str(w.get("w") or "")):
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return [(float(c[0]["start"]), float(c[-1]["end"]), " ".join(str(x["w"]).strip() for x in c)) for c in out if c]


def speech_analysis(words: list[dict], topic: str = "") -> str:
    th = thoughts(words)
    if not th:
        return ""
    hook = th[0][2]
    last = th[-1]
    complete = bool(re.search(r"[.?!][\"')\]]*$", last[2]))
    tail = " ".join(last[2].split()[-6:])
    shown = th[:24]
    ranges = ", ".join(f"{mmss(a)}–{mmss(b)}" for a, b, _ in shown) + (f" (+{len(th) - len(shown)} more)"
                                                                         if len(th) > len(shown) else "")
    return (f"Speech. Hook: \"{hook[:160]}\" ({mmss(th[0][0])}–{mmss(th[0][1])}).\n"
            f"Topic: {topic[:130]}\n"
            f"Complete thoughts ({len(th)}): {ranges}.\n"
            f"Ending: {mmss(last[1])} on \"…{tail}\"" + ("" if complete else " (stops mid-thought)") + ".")


def set_kind(kind: str) -> str:
    return "full set" if FULL_SET.search(kind or "") else "final reps" if FINAL_REPS.search(kind or "") else "set"


def lifting_analysis(entries: list[dict], scenes: tuple = ()) -> str:
    out = []
    for c in entries:
        segs = c.get("segments") or []
        what = str(c.get("exercise") or "")
        if any(what.lower().startswith(s.lower()) for s in scenes):  # non-lift footage (broll.scenes): no sets
            rng = "; ".join(f"{mmss(x['in'])}–{mmss(x['out'])}" for x in segs)
            out.append(f"Footage: {what}.\nUsable: {rng or 'none'}.")
            continue
        rng = "; ".join(f"{set_kind(x.get('kind', ''))} {mmss(x['in'])}–{mmss(x['out'])}" for x in segs)
        skip = "; ".join(f"{mmss(x['in'])}–{mmss(x['out'])} {str(x.get('why') or '')[:50]}"
                         for x in (c.get("excluded") or [])[:4])
        out.append(f"Lifting: {c.get('exercise') or 'exercise not tagged'}.\n"
                   f"Usable at normal speed: {rng or 'none'}." + (f"\nNot usable: {skip}." if skip else ""))
    return "\n".join(out)


def physique_analysis(entries: list[dict], uploaded: str | None) -> str:
    views: dict[str, list[str]] = {}
    for c in entries:
        for x in c.get("segments") or []:
            k = (x.get("kind") or "").lower()
            v = c.get("view") or ("back" if "back" in k or str(c.get("file", "")).endswith("#back") else
                                  "front" if "front" in k else "other")
            views.setdefault(v, []).append(f"{mmss(x['in'])}–{mmss(x['out'])}")
    poses = "; ".join(f"{v} {', '.join(r)}" for v, r in views.items()) or "no usable pose range"
    return f"Physique. Moving poses: {poses}.\nUploaded {(uploaded or '')[:10] or 'date unknown'}."


def take_for(f: dict, takes: dict) -> dict | None:
    return next((t for t in takes.values() if t.get("drive_id") == f["id"]), None) or \
        next((t for t in takes.values() if t.get("original") == f["name"] and t.get("bytes") in (None, f["size"])), None)


def read_words(path: str | None) -> list[dict]:
    try:
        return json.loads(Path(path).read_text()).get("words") or [] if path else []
    except (OSError, ValueError):
        return []


def analysis(f: dict, takes: dict, con: sqlite3.Connection | None, lib_all: list[dict], scenes: tuple = ()) -> str:
    """The row's Analysis, from cached transcripts and footage tags only; "" when nothing is saved for it yet."""
    text = ""
    if f["lane"] == "Voiceover":
        t = take_for(f, takes)
        if t:
            m = t.get("match") or {}
            topic = t.get("topic") or (m.get("card_title") if m.get("status") == "matched" or t.get("status") in
                                       ("posted", "rendered", "planned", "blocked") else "") or ""
            text = speech_analysis(read_words(t.get("transcript")), topic)
    elif f["lane"] == "Talking head" and con is not None:
        for sid, fn, man in con.execute("select id, filename, manifest from sources"):
            if source_name(fn) != f["name"]:
                continue
            try:
                mj = json.loads(Path(man).read_text()) if man else {}
            except (OSError, ValueError):
                mj = {}
            titles = [json.loads(pl or "{}").get("title") for (pl,) in con.execute(
                "select plan from scripts where source_id like ? and status not in ('superseded')", (sid + "#%",))]
            topic = ""
            for x in dict.fromkeys(x for x in titles if x):
                if len(topic) + len(x) > 120:
                    break
                topic = f"{topic}; {x}" if topic else x
            text = speech_analysis((mj.get("transcript") or {}).get("words") or [], topic)
            break
    else:
        ents = [c for c in lib_all if str(c.get("file", "")).split("#")[0] == f["name"]]
        if ents and any(c.get("shirtless") for c in ents):
            text = physique_analysis([c for c in ents if c.get("shirtless")], f.get("uploaded"))
        elif ents:
            text = lifting_analysis(ents, scenes)
    return text[:ANALYSIS_MAX]


def wanted(cfg: dict, files: list[dict]) -> dict:
    """Drive file ID → the row as it should read."""
    takes = json.loads((cfg["data"] / "voiceover.json").read_text()).get("takes", {}) \
        if (cfg["data"] / "voiceover.json").exists() else {}
    db = cfg["data"] / "studio.db"
    con = sqlite3.connect(db) if db.exists() else None
    lp = cfg["data"] / "broll-library.json"
    lib_all = json.loads(lp.read_text()).get("clips", []) if lp.exists() else []
    lib = {c["file"]: c for c in lib_all}
    cards = Cards(cfg)
    lp2 = cfg["data"] / "live.json"
    lives = json.loads(lp2.read_text()).get("lives", {}) if lp2.exists() else {}
    out = {}
    for f in files:
        if f["lane"] == "Live":
            st, links, note = live_state(f, lives)
        elif f["lane"] == "Voiceover":
            st, links, note = voiceover_state(cfg, f, takes, cards)
        elif f["lane"] == "Talking head":
            st, links, note = talking_head_state(cfg, f, con, cards)
        else:
            st, links, note = reference_state(f, lib)
        out[f["id"]] = {"file": f, "state": st, "links": links, "note": note,
                        "analysis": analysis(f, takes, con, lib_all,
                                             tuple(((cfg.get("broll") or {}).get("scenes") or {}).keys()))}
    if con:
        con.close()
    return out


def row_props(w: dict, existing: dict | None) -> dict:
    f = w["file"]
    have = {x["id"].replace("-", "") for x in (notion_api.prop(existing, "Post drafts") or [])} if existing else set()
    rel = [{"id": i} for i in sorted(have | {notion_api.page_id(u) for u in w["links"]})]  # never drops a link
    p = {"Recording": {"title": notion_api.rt(f["name"])}, "Drive file ID": {"rich_text": notion_api.rt(f["id"])},
         "Drive file": {"url": f"https://drive.google.com/file/d/{f['id']}/view"},
         "Current folder": {"select": {"name": f["folder"]}}, "Intake lane": {"select": {"name": f["lane"]}},
         "Recording state": {"select": {"name": w["state"]}}, "Notes": {"rich_text": notion_api.rt(w["note"][:500])},
         "Post drafts": {"relation": rel}}
    if w.get("analysis") or (existing and notion_api.prop(existing, "Analysis")):
        p["Analysis"] = {"rich_text": notion_api.rt(w.get("analysis") or "")}
    if f.get("uploaded") and not (existing and notion_api.prop(existing, "Uploaded to Drive")):
        p["Uploaded to Drive"] = {"date": {"start": f["uploaded"]}}
    if existing and (notion_api.prop(existing, "Drive file") or "").split("?")[0].rsplit("/", 1)[0] == \
            p["Drive file"]["url"].rsplit("/", 1)[0]:
        p.pop("Drive file")  # keep the original link as it was written
    return p


def changed(existing: dict, p: dict) -> bool:
    for k, v in p.items():
        cur = notion_api.prop(existing, k)
        if k == "Post drafts":
            if {x["id"].replace("-", "") for x in cur or []} != {x["id"].replace("-", "") for x in v["relation"]}:
                return True
        elif k in ("Current folder", "Intake lane", "Recording state"):
            if cur != v["select"]["name"]:
                return True
        elif k == "Uploaded to Drive":
            return True
        elif k in ("Recording", "Drive file ID", "Notes", "Analysis"):
            if (cur or "") != "".join(x["text"]["content"] for x in v.get("title") or v.get("rich_text") or []):
                return True
        elif k == "Drive file" and cur != v["url"]:
            return True
    return False


def sync(cfg: dict, write: bool = True) -> dict:
    db = inventory_db(cfg)
    if not db:
        print("INVENTORY not set up (notion.inventory_db)")
        return {}
    files = drive_files(cfg)
    rows = notion_api.query(cfg, db)
    by_id: dict[str, list] = {}
    for r in rows:
        by_id.setdefault((notion_api.prop(r, "Drive file ID") or "").strip(), []).append(r)
    counts = {"created": 0, "updated": 0, "unchanged": 0, "duplicates": 0}
    for fid, w in wanted(cfg, files).items():
        have = by_id.get(fid) or []
        if len(have) > 1:
            counts["duplicates"] += 1  # an earlier duplicate is reported, never deleted: the oldest row is kept current
            have.sort(key=lambda r: r.get("created_time") or "")
        p = row_props(w, have[0] if have else None)
        if have and not changed(have[0], p):
            counts["unchanged"] += 1
            continue
        p["Watcher updated"] = {"date": {"start": now()}}
        tag = "updated" if have else "created"
        counts[tag] += 1
        print(f"{tag}: {w['file']['name']} · {w['file']['folder']} · {w['state']}" + ("" if write else " (dry run)"))
        if not write:
            continue
        if have:
            notion_api.write(cfg, f"pages/{have[0]['id']}", {"properties": p})
        else:
            notion_api.create_page(cfg, db, p)
    print("INVENTORY " + " ".join(f"{k}={v}" for k, v in counts.items()))
    return counts


def main() -> None:
    cfg = pipeline(sys.argv[1])
    cmd = sys.argv[2] if len(sys.argv) > 2 else "sync"
    stamp = cfg["data"] / ".inventory-synced"
    if cmd == "show":
        sync(cfg, write=False)
    elif cmd == "sync":
        if "--force" not in sys.argv and stamp.exists() and \
                datetime.now().timestamp() - stamp.stat().st_mtime < EVERY_MIN * 60:
            return
        stamp.touch()
        sync(cfg)
    else:
        raise SystemExit("usage: inventory.py <pipeline> sync [--force] | show")


if __name__ == "__main__":
    main()

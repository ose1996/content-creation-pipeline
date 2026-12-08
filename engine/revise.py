#!/usr/bin/env python3
"""Revise stage: keep unpublished drafts in step with the planner's brief in Notion.

For every rendered draft that is still unpublished (no Metricool record yet, or a Metricool draft), re-read its
brief. If anything that changes the video changed (on-screen title/subtitle, data card, edit notes, or a brief
now matches where none did), write the next pre-edit script version for the reviewer (engine/script.py).
Nothing is re-rendered here: once the reviewer approves the new version, script.py renders it, deletes the
previous version and swaps the video inside the existing Metricool draft (swap_into_metricool below), keeping
the captions, networks and date the reviewer set there.

Usage: python3 engine/revise.py <pipeline> --ready-dir DIR [--only src_xxx] [--max-age-days 30]
Prints REVISED=<n> (new script versions posted).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autoedit import brief_sig  # noqa: E402
from brief import get_brief  # noqa: E402
from common import pipeline  # noqa: E402
from publish import drive_link, share_anyone_with_link, swap_media  # noqa: E402


def swap_into_metricool(cfg: dict, con: sqlite3.Connection, sid: str, res: dict, ready_dir: Path) -> None:
    """Put a re-rendered draft's video into its existing Metricool draft."""
    mc = cfg.get("metricool") or {}
    row = con.execute("select meta from publish where source_id = ?", (sid,)).fetchone()
    p = json.loads((row or [None])[0] or "{}")
    allm = p.get("metricool") or {}
    entries = allm if p.get("per_network") else {"all": allm}  # one entry per network (new) or one shared (old)
    copy = ready_dir / Path(res["output"]).name
    try:
        link = drive_link(copy, 900)
        if not link:
            raise RuntimeError("new version did not finish uploading to Drive")
        share_anyone_with_link(cfg, copy)
        gone = 0
        for net, m in entries.items():
            old_media = next((u for u in [m.get("media"), m.get("plannerUrl")] if u and "static.metricool.com" in u), None)
            sw = swap_media(str(mc["brand_id"]), mc.get("timezone", "America/New_York"), link,
                            uuid=m.get("uuid"), old_media=old_media)
            if sw["status"] == "not_found":
                gone += 1
                print(f"{sid}: {net} Metricool draft no longer there (deleted or published); left as is")
            else:
                m.update({k: sw.get(k) for k in ("uuid", "id", "media") if sw.get(k)})
                print(f"{sid}: {net} Metricool draft now uses the new version")
        if gone == len(entries):
            con.execute("update publish set status = 'gone' where source_id = ?", (sid,))
        else:
            p.update({"metricool": allm if p.get("per_network") else entries["all"], "video": link,
                      "revised_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(p), sid))
    except Exception as e:  # noqa: BLE001
        print(f"{sid}: FAILED Metricool swap {str(e)[-300:]}")
    con.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("--ready-dir", type=Path, required=True)
    ap.add_argument("--only")
    ap.add_argument("--max-age-days", type=int, default=30)
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    from script import new_version_for, table  # noqa: E402 (script imports autoedit; avoid a cycle at import time)
    con = sqlite3.connect(cfg["data"] / "studio.db")
    table(con)
    con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
    since = (datetime.now(timezone.utc) - timedelta(days=a.max_age_days)).isoformat(timespec="seconds")
    rows = con.execute(
        "select d.source_id, d.meta, s.manifest from drafts d join sources s on s.id = (case when instr(d.source_id,'#') > 0 then substr(d.source_id, 1, instr(d.source_id,'#') - 1) else d.source_id end) "
        "left join publish p on p.source_id = d.source_id left join scripts sc on sc.source_id = d.source_id "
        "where d.status = 'ready' and (p.status is null or p.status = 'draft') "
        "and (sc.status is null or sc.status = 'rendered') and d.created_at >= ?", (since,)).fetchall()
    if a.only:
        rows = [r for r in rows if r[0] == a.only]
    revised = 0
    for sid, dmeta, mpath in rows:
        man = json.loads(Path(mpath).read_text())
        old_sig = ((json.loads(dmeta or "{}").get("meta") or {}).get("brief") or {}).get("sig") or brief_sig({})
        cached = cfg["data"] / "drafts" / sid.split("#")[0] / "brief.json"
        if cached.exists() and not json.loads(cached.read_text()).get("matched"):
            continue  # no card matched at recording time: re-matching every 30 min only burns Notion's query quota
        b = get_brief(cfg, sid.split("#")[0], (man.get("transcript") or {}).get("text", ""), refresh=True)
        if b.get("status") == "Published":  # already out: never re-script a published video
            con.execute("update publish set status = 'published' where source_id = ?", (sid,))
            con.commit()
            print(f"{sid}: card is Published; no new version")
            continue
        if brief_sig(b) == old_sig:
            continue
        print(f"{sid}: brief changed ({b.get('name') or 'no match'}) — new script version for the reviewer", flush=True)
        try:
            new_version_for(cfg, con, sid, f"the Notion brief changed ({b.get('name') or 'no match'})")
            revised += 1
        except Exception as e:  # noqa: BLE001
            # report a failure once per brief version, not every 30 minutes; retried when the brief changes again
            seen = cfg["data"] / "drafts" / sid.split("#")[0] / f"revise-failed{('#' + sid.split('#')[1]) if '#' in sid else ''}.txt"
            key = brief_sig(b) + "|" + str(e)[-300:]
            if seen.exists() and seen.read_text() == key:
                print(f"{sid}: new script version still blocked (already reported): {str(e)[-200:]}")
                continue
            seen.write_text(key)
            print(f"{sid}: FAILED new script version {str(e)[-300:]}")
            try:
                from logbook import card_for, emit
                emit(cfg, sid, "Held", f"Couldn't write a new script version after the brief changed: {b.get('name') or sid}",
                     f"The card's brief changed, but the new script failed a check: {str(e)[-600:]}. Nothing was "
                     "re-rendered or sent. Fix the brief or reply here; production retries when the brief changes again.",
                     card=card_for(con, sid), status="Open", for_="Dot")
            except Exception:  # noqa: BLE001
                pass
    print(f"REVISED={revised}")


if __name__ == "__main__":
    main()

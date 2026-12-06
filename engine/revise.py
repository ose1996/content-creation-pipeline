#!/usr/bin/env python3
"""Revise stage: keep unpublished drafts in step with the planner's brief in Notion.

For every draft that is still unpublished (no Metricool record yet, or a Metricool draft), re-read its brief.
If anything that changes the video changed (on-screen title/subtitle, data card, edit notes, or a brief now
matches where none did), re-render it, delete the previous version (local + Drive ready folder) and swap the
video inside the existing Metricool draft, keeping the captions, networks and date the reviewer set there.
Copy-only changes don't trigger a re-render: captions in Metricool belong to the reviewer.

Usage: python3 engine/revise.py <pipeline> --ready-dir DIR [--only src_xxx] [--force] [--max-age-days 30]
  --force   re-render --only's draft even if the brief did not change
Prints REVISED=<n>.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autoedit import brief_sig, make_draft  # noqa: E402
from brief import get_brief  # noqa: E402
from common import pipeline  # noqa: E402
from publish import drive_link, share_anyone_with_link, swap_media  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("--ready-dir", type=Path, required=True)
    ap.add_argument("--only")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--max-age-days", type=int, default=30)
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    mc = cfg.get("metricool") or {}
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
    since = (datetime.now(timezone.utc) - timedelta(days=a.max_age_days)).isoformat(timespec="seconds")
    rows = con.execute(
        "select d.source_id, d.meta, s.manifest, p.status, p.meta from drafts d join sources s on s.id = d.source_id "
        "left join publish p on p.source_id = d.source_id "
        "where d.status = 'ready' and (p.status is null or p.status = 'draft') and d.created_at >= ?", (since,)).fetchall()
    if a.only:
        rows = [r for r in rows if r[0] == a.only]
    revised = 0
    for sid, dmeta, mpath, pstatus, pmeta in rows:
        man = json.loads(Path(mpath).read_text())
        old_sig = ((json.loads(dmeta or "{}").get("meta") or {}).get("brief") or {}).get("sig") or brief_sig({})
        b = get_brief(cfg, sid, (man.get("transcript") or {}).get("text", ""), refresh=True)
        if brief_sig(b) == old_sig and not (a.force and a.only):
            continue
        print(f"{sid}: brief changed ({b.get('name') or 'no match'}) — re-rendering", flush=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            res = make_draft(cfg, sid, man, False, a.ready_dir)
        except Exception as e:  # noqa: BLE001
            print(f"{sid}: FAILED re-render {str(e)[-300:]}")
            continue
        con.execute("update drafts set title = ?, output = ?, meta = ? where source_id = ?",
                    (res.get("title"), res.get("output"), json.dumps(res), sid))
        con.commit()
        print(f"{sid}: new version {Path(res['output']).name}; removed {', '.join(res.get('replaced') or []) or 'nothing'}")
        if pstatus == "draft" and mc.get("brand_id"):  # swap the video inside the reviewer's Metricool draft
            p = json.loads(pmeta or "{}")
            m = p.get("metricool") or {}
            old_media = next((u for u in [m.get("media"), m.get("plannerUrl")] if u and "static.metricool.com" in u), None)
            copy = a.ready_dir / Path(res["output"]).name
            try:
                link = drive_link(copy, 900)
                if not link:
                    raise RuntimeError("new version did not finish uploading to Drive")
                share_anyone_with_link(cfg, copy)
                sw = swap_media(str(mc["brand_id"]), mc.get("timezone", "America/New_York"), link,
                                uuid=m.get("uuid"), old_media=old_media)
                if sw["status"] == "not_found":
                    con.execute("update publish set status = 'gone' where source_id = ?", (sid,))
                    print(f"{sid}: Metricool draft no longer there (deleted or published); left as is")
                else:
                    m.update({k: sw.get(k) for k in ("uuid", "id", "media") if sw.get(k)})
                    p.update({"metricool": m, "video": link, "revised_at": now})
                    con.execute("update publish set meta = ? where source_id = ?", (json.dumps(p), sid))
                    print(f"{sid}: Metricool draft now uses the new version")
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED Metricool swap {str(e)[-300:]}")
            con.commit()
        revised += 1
    print(f"REVISED={revised}")


if __name__ == "__main__":
    main()

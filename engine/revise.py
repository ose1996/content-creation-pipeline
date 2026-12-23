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
from brief import page_key, post_brief  # noqa: E402
import common  # noqa: E402
import preview_delivery  # noqa: E402
from common import pipeline  # noqa: E402
from publish import (build_info, card_copy_of, copy_problems, drive_link, share_anyone_with_link,  # noqa: E402
                     swap_media)


class FromCard(dict):
    """new_copy that was read off the card, not approved on a script: the card stays its authority."""


def _copy_state(cfg: dict, con: sqlite3.Connection, sid: str, card: str | None, nets: list[str],
                new_copy: dict | None) -> tuple[str | None, tuple | None]:
    """(why there is no approved post copy for these drafts, or None; (source, the approved copy, what was
    supplied)). The source is the new or script copy, else the card's. A FromCard new_copy is checked against a
    fresh read of the card, which must still say exactly that."""
    if nets == ["all"]:
        nets = (cfg.get("metricool") or {}).get("networks", ["tiktok"])
    try:
        plan = con.execute("select plan from scripts where source_id = ?", (sid,)).fetchone()
        from_card = isinstance(new_copy, FromCard)
        given = {} if from_card else new_copy or (json.loads((plan or ["{}"])[0] or "{}").get("copy")) or {}
        source, caps, differ = "new" if new_copy else "plan", given, []
        if not all(caps.get(n) for n in nets):
            source = "card"
            caps, gaps = card_copy_of(cfg, card, nets)
            if gaps:
                return "; ".join(gaps), None
            differ = [n for n in nets if given.get(n) and given[n] != caps[n]]
            if from_card and any(caps[n] != new_copy.get(n) for n in nets):
                return "the approved post copy changed", None
        why = "; ".join(copy_problems(cfg, caps))
        if differ:
            why = f"the card's copy for {', '.join(differ)} differs from the copy that would be written"
        return why or None, (source, {n: caps[n] for n in nets}, {n: given[n] for n in nets if given.get(n)})
    except Exception as e:  # noqa: BLE001
        return f"the approved post copy couldn't be read ({str(e)[-200:]})", None


def _hold_swap(cfg: dict, con: sqlite3.Connection, sid: str, p: dict, res: dict, card: str | None, why: str,
               scheduled: bool) -> None:
    from logbook import emit  # noqa: E402
    pend = p.get("swap_pending") or {}
    if pend.get("held") != why:
        print(f"{sid}: Metricool swap held: {why[:200]}")
        if scheduled:
            emit(cfg, sid, "Held", f"New render held for release: {res.get('title') or Path(res['output']).stem}",
                 f"Nothing more in Metricool is changed. Before it can be swapped in: {why}", card=card,
                 status="Open", for_="reviewer")
    p["swap_pending"] = {"output": res["output"], "title": res.get("title"), "tries": pend.get("tries", 0),
                         "held": why}
    con.execute("update publish set meta = ? where source_id = ?", (json.dumps(p), sid))
    con.commit()


def swap_into_metricool(cfg: dict, con: sqlite3.Connection, sid: str, res: dict, ready_dir: Path,
                        new_copy: dict | None = None) -> None:
    """Put a re-rendered draft's video into its existing Metricool draft, and tell the reviewer what happened.
    new_copy: approved per-platform copy to write in the same update (else the script's approved copy, if any).
    A FromCard new_copy is the card's copy, not the script's.

    "Not found" is only believed when the last Metricool snapshot (engine/sync.py) agrees the draft is gone; if the
    snapshot still lists it as an unpublished draft, the lookup is wrong, so nothing is marked gone and it's reported.

    A post carrying a release package that production no longer routes as one (logbook.package_held) is never swapped:
    nothing is shared, read, written or recorded for it, whoever asked."""
    from logbook import card_for, drive_id_of, emit, hold_package, package_held  # noqa: E402
    if package_held(cfg, con, sid):
        hold_package(cfg, con, sid, "swapped in Metricool")
        return
    mc = cfg.get("metricool") or {}
    row = con.execute("select meta from publish where source_id = ?", (sid,)).fetchone()
    p = json.loads((row or [None])[0] or "{}")
    allm = p.get("metricool") or {}
    entries = allm if p.get("per_network") else {"all": allm}  # one entry per network (new) or one shared (old)
    copy = ready_dir / Path(res["output"]).name
    snap_p = cfg["data"] / "metricool-snapshot.json"
    snap = json.loads(snap_p.read_text()) if snap_p.exists() else {}
    swapped, gone, missed, problem = [], [], [], ""
    gated = preview_delivery.active(cfg)  # the private Ready original is then never shared
    if gated:
        card = card_for(con, sid)
        try:
            why, scheduled, private = preview_delivery.release_gate(cfg, sid, card, Path(res["output"]))
        except Exception as e:  # noqa: BLE001
            why, scheduled, private = f"the release checks couldn't be read ({str(e)[-200:]})", False, None
        copy_now = None
        if not why:  # the copy that would go with it is approved and within the rules
            why, copy_now = _copy_state(cfg, con, sid, card, list(entries), new_copy)
        if why:  # not a failed swap: no try is used, and it is said once per reason
            _hold_swap(cfg, con, sid, p, res, card, why, scheduled)
            return
    try:
        link = drive_link(copy, 900)
        if not link:
            raise RuntimeError("new version did not finish uploading to Drive")
        if gated:
            if drive_id_of(private) != drive_id_of(link):
                raise RuntimeError("the synced Ready file isn't the verified private preview")
        else:
            share_anyone_with_link(cfg, copy)
        import release
        from logbook import render_record
        want = render_record(cfg, con, sid, link)  # the exact bytes Metricool must end up with
        dp = release.drive_check(cfg, want)
        if dp:  # Drive can still serve an earlier upload under this name: Metricool would copy that
            raise RuntimeError("Drive isn't serving the new render yet: " + dp)
        media, gate = link, lambda: None
        if gated:  # only now, with every check passed, is the separate copy made
            gate = preview_delivery.release_boundary(
                cfg, sid, card, Path(res["output"]), private,
                lambda: _copy_state(cfg, con, sid, card, list(entries), new_copy) == (None, copy_now))
            media = preview_delivery.release_copy(cfg, sid, Path(res["output"]), link, gate)
        plan_row = con.execute("select plan from scripts where source_id = ?", (sid,)).fetchone()
        approved = new_copy or (json.loads((plan_row or ["{}"])[0] or "{}").get("copy")) or {}
        if gated:  # exactly what was checked, complete for every platform, never a later read
            approved = copy_now[1]
        for net, m in entries.items():
            old_media = next((u for u in [m.get("media"), m.get("plannerUrl")] if u and "static.metricool.com" in u), None)
            net_copy = None
            caps = approved if gated and net == "all" else {net: approved[net]} if net != "all" and approved.get(net) else {}
            if caps:  # the new version's approved copy goes in with its video
                info = build_info(cfg, caps, media, datetime.now(), common.tz_name(cfg))
                net_copy = {"text": info.get("text") or "", "tiktok_title": (info.get("tiktokData") or {}).get("title"),
                            "youtube_title": (info.get("youtubeData") or {}).get("title")}
                if gated and "youtubeData" in info:
                    net_copy["youtube_tags"] = info["youtubeData"]["tags"]
            gate()
            sw = swap_media(str(mc["brand_id"]), common.tz_name(cfg), media,
                            uuid=m.get("uuid"), old_media=old_media, copy=net_copy)
            if sw["status"] != "not_found":
                m.update({k: sw.get(k) for k in ("uuid", "id", "media") if sw.get(k)})
                swapped.append(net)
                print(f"{sid}: {net} Metricool draft now uses the new version")
            elif (snap.get(str(m.get("uuid"))) or {}).get("draft"):
                missed.append(net)
                print(f"{sid}: NOT SWAPPED {net} Metricool draft not found by the swap, but the planner snapshot still lists "
                      f"it as an unpublished draft (uuid {m.get('uuid')}); left as is, will not mark it gone")
            else:
                gone.append(net)
                print(f"{sid}: {net} Metricool draft no longer there (deleted or published); left as is")
        if swapped:  # read back: Metricool keeps its own copy, so check it's the render, byte for byte
            after, cache = release.read_planner(cfg) or {}, {}
            bad = [n for n in swapped if not (after.get(str(entries[n].get("uuid"))) or {}).get("media")
                   or release.media_sha256(after[str(entries[n]["uuid"])]["media"], cache) != want.get("sha256")]
            if bad:
                problem = (f"Metricool's video for {', '.join(bad)} isn't byte-identical to the render "
                           f"(SHA-256 {want.get('sha256', '')[:12]}…)")
                print(f"{sid}: {problem}")
                swapped = [n for n in swapped if n not in bad]
        if gone and not swapped and not missed:
            con.execute("update publish set status = 'gone' where source_id = ?", (sid,))
        if swapped:
            from logbook import link_preview  # noqa: E402
            if gated or new_copy:  # the copy now in those drafts
                nets = list(approved) if gated and "all" in swapped else swapped
                p["captions"] = {**(p.get("captions") or {}), **{n: approved[n] for n in nets if n in approved}}
            p.update({"metricool": allm if p.get("per_network") else entries["all"], "video": media,
                      "render": link_preview(cfg, con, sid, link),  # a changed render needs the creator's sign-off again
                      "revised_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(p), sid))
    except preview_delivery.ReleaseHeld as e:
        _hold_swap(cfg, con, sid, p, res, card, str(e), True)  # entries already swapped are swapped again, unchanged
        return
    except Exception as e:  # noqa: BLE001
        problem = str(e)[-300:]
        print(f"{sid}: FAILED Metricool swap {problem}")
    con.commit()
    # The "Rendered" row promised "Metricool drafts follow": always close that loop on the card.
    title = res.get("title") or copy.stem
    label = lambda nets: ", ".join(nets)  # noqa: E731
    if problem and not gone:  # not done (or not verified): the next script check retries
        tries = (p.get("swap_pending") or {}).get("tries", 0) + 1
        p["swap_pending"] = {"output": res["output"], "title": res.get("title"), "tries": tries, "error": problem}
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(p), sid))
        con.commit()
        if tries > 1 and tries != SWAP_STUCK_AFTER:
            return  # reported on the first failure (it says production keeps retrying) and once more if it sticks
    else:
        if p.pop("swap_pending", None) is not None:
            con.execute("update publish set meta = ? where source_id = ?",
                        (json.dumps({**json.loads(con.execute("select meta from publish where source_id = ?",
                                                              (sid,)).fetchone()[0] or "{}"), "swap_pending": None}), sid))
            con.commit()
    if swapped and not (gone or missed or problem):
        emit(cfg, sid, "Note", f"Metricool drafts updated: {title}",
             f"The new render replaced the video in the existing drafts ({label(swapped)}), with this version's "
             "approved copy. Verified in Metricool: each draft's video is byte-identical to the render. Platforms and the placeholder date are as they were. It's a changed render, so it needs the creator's sign-off before any schedule.", card=card_for(con, sid), prod_status="In Metricool")
        return
    lines = []
    if swapped:
        lines.append(f"Updated: {label(swapped)}.")
    if missed:
        lines.append(f"Not updated, lookup disagreed with the planner: {label(missed)}. The drafts still have the "
                     "previous video; production will not treat them as gone.")
    if gone:
        lines.append(f"Not in Metricool any more (deleted or published): {label(gone)}.")
    if problem:
        lines.append(f"Swap failed: {problem}")
    retrying = problem and not gone
    tries = (p.get("swap_pending") or {}).get("tries", 0)
    if not retrying or tries >= SWAP_STUCK_AFTER:  # production can't finish this by itself: blocked
        from logbook import blocked
        blocked(cfg, sid, f"New render not in Metricool: {title}",
                " ".join(lines) + f" The new video is {copy.name} in the Drive ready folder."
                + (f" The swap has failed {tries} times." if retrying else ""), card=card_for(con, sid), for_="reviewer",
                unblock=("tell the creator: the swap keeps failing; production keeps retrying on every script check."
                         if retrying else "reply in the log if the drafts should be recreated or updated by hand."))
        return
    emit(cfg, sid, "Held", f"New render not in Metricool yet: {title}",
         " ".join(lines) + f" The new video is {copy.name} in the Drive ready folder. "
         + ("Nothing in Metricool changed; production retries the swap on every script check (about every 10 "
            "minutes) and logs when it's done. The drafts stay unpublished." if retrying else
            "Reply here if the drafts should be recreated or updated by hand."),
         card=card_for(con, sid), status="Open", for_="reviewer")


SWAP_STUCK_AFTER = 3  # a Metricool swap still failing after this many tries is reported as blocked


def record_brief(con: sqlite3.Connection, sid: str, rec: dict) -> None:
    """Store the brief signature on the post's render record and its current script."""
    dm = json.loads((con.execute("select meta from drafts where source_id = ?", (sid,)).fetchone() or ["{}"])[0] or "{}")
    dm.setdefault("meta", {})["brief"] = {**(dm["meta"].get("brief") or {}), **rec}
    con.execute("update drafts set meta = ? where source_id = ?", (json.dumps(dm), sid))
    row = con.execute("select plan from scripts where source_id = ?", (sid,)).fetchone()
    if row:
        plan = json.loads(row[0] or "{}")
        plan["brief"] = {**(plan.get("brief") or {}), **rec}
        con.execute("update scripts set plan = ? where source_id = ?", (json.dumps(plan), sid))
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
        "where d.status = 'ready' and (p.status is null or p.status in ('draft', 'preview_hold')) "
        "and (sc.status is null or sc.status = 'rendered') and d.created_at >= ?", (since,)).fetchall()
    if a.only:
        rows = [r for r in rows if r[0] == a.only]
    revised = 0
    from logbook import hold_package, package_held  # noqa: E402
    for sid, dmeta, mpath in rows:
        if package_held(cfg, con, sid):  # a release package production no longer routes as one: never re-versioned here
            hold_package(cfg, con, sid, "revised from its brief")
            continue
        if common.one_pass(cfg):  # a live highlight in one pass has no recording brief: its card is read by script.py
            p = con.execute("select plan from scripts where source_id = ?", (sid,)).fetchone()
            if p and common.one_pass(cfg, json.loads(p[0] or "{}")):
                continue
        man = json.loads(Path(mpath).read_text())
        rec = (json.loads(dmeta or "{}").get("meta") or {}).get("brief") or {}
        cached = cfg["data"] / "drafts" / sid.split("#")[0] / "brief.json"
        take = json.loads(cached.read_text()) if cached.exists() else {}
        if cached.exists() and not take.get("matched"):
            continue  # no card matched at recording time: re-matching every 30 min only burns Notion's query quota
        try:  # a review in progress on the card (changes requested, a version pending) is the script check's job
            import notion_api
            pg = (con.execute("select page_url from scripts where source_id = ?", (sid,)).fetchone() or [None])[0]
            st = notion_api.card(cfg, pg) if pg else {}
            if st and st.get("review") != "Approved":
                continue
            if st and st.get("decision") in ("Bank", "Hold"):  # banked or held: nothing to re-version
                continue
        except Exception:  # noqa: BLE001
            continue  # can't read the card directly: don't guess, try next time
        # Only the card's "Recording brief" text, read by code, can start a new version. the reviewer's notes and the review
        # sections go through the script check, and a model's summary of the brief varies between reads.
        fp = notion_api.brief_fingerprint(cfg, pg)
        if not fp:
            continue
        if not rec.get("rb_sig"):  # first look under this rule: record it, not a change
            record_brief(con, sid, {"rb_sig": fp})
            print(f"{sid}: recorded the card's Recording brief; no new version")
            continue
        if fp == rec["rb_sig"]:
            continue
        # each post follows its OWN card: an edit on the card of one post cut from a take never re-versions another
        b = post_brief(cfg, con, sid, (man.get("transcript") or {}).get("text", ""), refresh=True)
        own = page_key(b.get("page_url"))
        # which card the recorded signature came from (records before Dec 10 were taken from the take's card)
        recorded_for = page_key(rec.get("sig_page") or (take.get("page_url") if rec.get("sig") else ""))
        if own and recorded_for != own:  # the brief read now is from this post's own card
            record_brief(con, sid, {"sig": brief_sig(b), "sig_page": own})
        if b.get("status") == "Published":  # already out: never re-script a published video
            con.execute("update publish set status = 'published' where source_id = ?", (sid,))
            con.commit()
            print(f"{sid}: card is Published; no new version")
            continue
        record_brief(con, sid, {"rb_sig": fp})  # answered once, even if the new version fails below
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
                from logbook import blocked, card_for
                blocked(cfg, sid, f"No new script version after the brief changed: {b.get('name') or sid}",
                        f"The new script failed a check: {str(e)[-600:]}. Nothing was re-rendered or sent.",
                        card=card_for(con, sid), for_="reviewer",
                        unblock="fix the brief or reply in the log; production tries again when the brief changes.")
            except Exception:  # noqa: BLE001
                pass
    print(f"REVISED={revised}")


if __name__ == "__main__":
    main()

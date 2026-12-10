#!/usr/bin/env python3
"""Publish stage: put each finished draft into Metricool as an UNPUBLISHED DRAFT with proposed captions,
for the pipeline's reviewer (e.g. the Dot agent) to edit, approve and schedule. Nothing is published here.

For every draft with status "ready" and no Metricool record yet:
  1. captions per network: the post copy the reviewer approved in the pre-edit script (engine/script.py), else
     proposed by Claude from the planner's Notion brief (approved copy there is used verbatim), the transcript,
     title, pipeline rules and style notes
  2. wait until the draft's copy in the Drive ready folder has synced (needs its Drive file id)
  3. create one Metricool post PER NETWORK with draft=true (video = the Drive file link) via Metricool's MCP connector:
     never several networks on one entry, never a shared caption; each entry is checked to carry only its network
  4. record the Metricool result + proposed captions + experiment tags in the drafts table and review notes
  5. link the Metricool draft on the brief's Notion calendar row (and set it to "In review")
swap_media() replaces just the video of an existing Metricool draft (used by revise.py after a re-render).

Config (pipelines/<name>/pipeline.json):
  "metricool": {"brand_id": "...", "networks": ["tiktok", "youtube"], "draft_hours_ahead": 24}
  "caption_rules": "optional extra guidance for captions"
Needs Claude Code signed in with the Metricool connector authenticated (/mcp → metricool → Authenticate).
For unattended use run `claude setup-token` once (normal sign-ins expire).
Usage: python3 engine/publish.py <pipeline> [--only src_xxx] [--ready-dir DIR]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402
from brief import as_prompt  # noqa: E402
from logbook import card_for, emit, link_preview  # noqa: E402

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
DRIVE_ID_ATTR = "com.google.drivefs.item-id#S"
# Every Metricool lookup (swap, schedule, hold, reconcile) searches this window. Drafts never auto-publish, so a draft
# whose proposed date has passed is still a live, unpublished draft: look back far enough to always find it.
PLANNER_LOOKBACK_DAYS = 30
LOOKUP_FAILED = "LOOKUP_FAILED"  # reply when getScheduledPosts can't be called: never read that as "not there"


def planner_day(offset: int) -> str:
    """Start of the day `offset` days from today, with this machine's UTC offset (Metricool requires one)."""
    d = (datetime.now() + timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.astimezone().isoformat(timespec="seconds")

CAPTION_PROMPT = """You write social captions for {display}. About the creator and audience: {creator}
{cta_rules}{brief}Video title on screen: "{title}"
Verbatim transcript of the video:
{transcript}

Propose captions for these networks: {networks}.
Each network gets its OWN copy (never one shared caption):
- tiktok: "title" (max 90 chars, the hook) and "text" (1-2 short sentences in the creator's voice + 1-3 hashtags from the
  approved set only; NO line breaks — TikTok's API strips them).
- youtube: "title" (max 70 chars, distinct from the TikTok title, searchable, the claim), "description" (1-3 searchable
  sentences, NO hashtags at all), "tags" (3-8 words).
- instagram: "text" (1-3 short sentences + 1-4 hashtags from the approved set).
Only state what the video actually says; no new claims, numbers or promises. Follow these rules too:
{rules}
Return ONLY a JSON object keyed by network name. No prose.
"""


def run_claude(prompt: str, tools: str = "", timeout: int = 300) -> str:
    cmd = [CLAUDE, "-p", "--output-format", "text"]
    if tools:
        cmd += ["--allowedTools", tools]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError("claude failed: " + (r.stderr or r.stdout)[-300:])
    return r.stdout


def json_in(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("no JSON in reply: " + text[-300:])
    return json.loads(m.group(0))


def load_brief(cfg: dict, sid: str) -> dict:
    p = cfg["data"] / "drafts" / sid / "brief.json"
    return json.loads(p.read_text()) if p.exists() else {}


def propose_captions(cfg: dict, man: dict, title: str, networks: list[str], brief: dict | None = None) -> dict:
    brief = brief or {}
    approved = (brief.get("approved_copy") or {}) if brief.get("matched") else {}
    if approved and all(approved.get(n) for n in networks):  # the planner already signed off the copy
        return {n: approved[n] for n in networks}
    notes = cfg["dir"] / "style-notes.md"
    rules = "\n".join(filter(None, [cfg.get("caption_rules", ""), notes.read_text() if notes.exists() else ""]))
    prompt = CAPTION_PROMPT.format(
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""),
        cta_rules=f"Product / call-to-action rules: {cfg['cta_rules']}\n" if cfg.get("cta_rules") else "",
        brief=as_prompt(brief), title=title, transcript=(man.get("transcript") or {}).get("text", ""), networks=", ".join(networks),
        rules=rules or "(none)")
    caps = json_in(run_claude(prompt))
    return {n: approved.get(n) or caps.get(n, {}) for n in networks}


def drive_link(path: Path, wait_s: int) -> str | None:
    """Drive for desktop sets the file's Drive id once it has uploaded."""
    deadline = time.time() + wait_s
    while True:
        r = subprocess.run(["xattr", "-p", DRIVE_ID_ATTR, str(path)], capture_output=True, text=True)
        fid = r.stdout.strip()
        if r.returncode == 0 and re.fullmatch(r"[A-Za-z0-9_-]{20,}", fid):
            return f"https://drive.google.com/file/d/{fid}/view"
        if time.time() > deadline:
            return None
        time.sleep(15)


def share_anyone_with_link(cfg: dict, copy: Path, wait_s: int = 600) -> None:
    """Metricool only fetches Drive videos shared as "anyone with the link" (view only). rclone turns that on for
    just this file. Needs RCLONE_REMOTE (an rclone Google Drive remote for the same account) in local.env."""
    remote, root = cfg["env"].get("RCLONE_REMOTE"), cfg["env"].get("DRIVE_ROOT")
    if not remote or not root:
        raise RuntimeError("RCLONE_REMOTE / DRIVE_ROOT not set in local.env; can't share the video for Metricool")
    rel = copy.relative_to(root)
    deadline = time.time() + wait_s
    while True:  # Drive for desktop can still be uploading after the file has its Drive id
        r = subprocess.run([shutil.which("rclone") or "/usr/local/bin/rclone", "link", f"{remote}:{rel}"],
                           capture_output=True, text=True, timeout=120)
        if not r.returncode:
            return
        if "not found" not in (r.stderr or r.stdout) or time.time() > deadline:
            raise RuntimeError("rclone link failed: " + (r.stderr or r.stdout)[-300:])
        time.sleep(30)


def copy_problems(cfg: dict, caps: dict) -> list[str]:
    """Each platform's own copy, checked: TikTok 1-3 hashtags and Instagram 1-4, all from the controlled set
    (core tags or an audience pair, plus at most one topic tag); YouTube Shorts no hashtags at all."""
    out = []
    ht = cfg.get("hashtags") or {}
    pairs = {frozenset(v) for v in (ht.get("core") or {}).values()}
    core_tags = set().union(*pairs) if pairs else set()
    topic = set(ht.get("topic") or [])
    for net, most in (("tiktok", 3), ("instagram", 4)):
        if net not in caps or not ht:
            continue
        tags = re.findall(r"#\w+", (caps.get(net) or {}).get("text", ""))
        core, extra = [t for t in tags if t in core_tags], [t for t in tags if t in topic]
        bad = [t for t in tags if t not in core_tags | topic]
        if (bad or not 1 <= len(tags) <= most or len(extra) > 1 or len(core) > 2
                or (len(core) == 2 and frozenset(core) not in pairs)):
            out.append(f"{NET_LABEL.get(net, net)} hashtags {tags} are outside the controlled set "
                       f"(1-{most} tags: core tags or an audience pair, plus at most one topic tag)")
    yt = caps.get("youtube")
    if yt is not None and "#" in (yt.get("title", "") + yt.get("description", "")):
        out.append("YouTube copy has hashtags; it must be hashtag-free")
    return out


def build_info(cfg: dict, caps: dict, video_url: str, when: datetime, tz: str) -> dict:
    nets = list(caps)
    tt, yt, ig = caps.get("tiktok", {}), caps.get("youtube", {}), caps.get("instagram", {})
    text = tt.get("text") or ig.get("text") or yt.get("description") or ""
    info = {
        "autoPublish": False, "draft": True, "descendants": [], "firstCommentText": "", "hasNotReadNotes": False,
        "media": [video_url], "mediaAltText": [], "providers": [{"network": n} for n in nets],
        "publicationDate": {"dateTime": when.strftime("%Y-%m-%dT%H:%M:%S"), "timezone": tz},
        "shortener": False, "smartLinkData": {"ids": []}, "text": text,
    }
    if "tiktok" in nets:
        info["tiktokData"] = {"title": tt.get("title", "")[:90], "privacyOption": "PUBLIC_TO_EVERYONE",
                              "disableComment": False, "disableDuet": False, "disableStitch": False,
                              "commercialContentThirdParty": False, "commercialContentOwnBrand": False,
                              "autoAddMusic": False, "isAigc": False}
    if "youtube" in nets:
        info["youtubeData"] = {"title": yt.get("title", "")[:100], "type": "short", "privacy": "public",
                               "tags": yt.get("tags", []), "madeForKids": False, "isAiGeneratedContent": False}
    if "instagram" in nets:
        info["instagramData"] = {"type": "REEL", "showReelOnFeed": True, "isAiGenerated": False}
    return info


def metricool_draft(brand_id: str, info: dict, when_iso: str) -> dict:
    args = {"blogId": brand_id, "date": when_iso, "info": json.dumps(info)}
    prompt = ("Call the Metricool tool createScheduledPost exactly once with exactly these arguments, unchanged. "
              "Do not call any other tool. Then reply with only the tool's JSON result.\n\n" + json.dumps(args))
    out = run_claude(prompt, tools="mcp__metricool__createScheduledPost", timeout=600)
    urls = re.findall(r"https://[^\s\"')]*metricool\.com[^\s\"')]*", out)
    if not urls:  # success always comes back with a plannerUrl; anything else is a refusal or error
        raise RuntimeError("Metricool did not create the draft: " + out.strip()[-500:])
    uuid = re.search(r'"uuid"\s*:\s*"?([0-9A-Za-z-]+)', out)
    pid = re.search(r'"id"\s*:\s*"?(\d+)', out)
    res = {"reply": out.strip()[-1500:], "uuid": uuid.group(1) if uuid else None, "id": pid.group(1) if pid else None}
    res["plannerUrl"] = (f"https://app.metricool.com/planner/calendar?blogId={brand_id}&openWithPostUuid={res['uuid']}"
                         if res["uuid"] else next((u for u in urls if "/planner/" in u and "static." not in u), urls[0]))
    want = {p["network"] for p in info["providers"]}
    got = set(re.findall(r'"network"\s*:\s*"(\w+)"', out))
    if got and got != want:
        raise RuntimeError(f"Metricool entry has networks {sorted(got)}, expected only {sorted(want)}: delete it by hand "
                           + res["plannerUrl"])
    # read it back: an unpublished draft for this one platform, auto-publish off (release turns it on after sign-off)
    from release import read_planner
    p = (read_planner({"metricool": {"brand_id": brand_id, "timezone": info["publicationDate"]["timezone"]}}) or {}).get(
        str(res["uuid"])) if res.get("uuid") else None
    if not p:
        raise RuntimeError("couldn't read the new Metricool entry back to check it: " + res["plannerUrl"])
    if not p.get("draft") or p.get("autoPublish") or set(p.get("networks") or {}) != want:
        raise RuntimeError(f"the new Metricool entry isn't a single-platform draft with auto-publish off (draft "
                           f"{p.get('draft')}, auto-publish {p.get('autoPublish')}, platforms "
                           f"{sorted(p.get('networks') or {})}); production stopped. Check it by hand: {res['plannerUrl']}")
    return res


def swap_media(brand_id: str, tz: str, new_link: str, uuid: str | None = None, old_media: str | None = None,
               copy: dict | None = None) -> dict:
    """Replace the video of an unpublished Metricool draft, keeping its networks and date as they are. copy: the
    approved text and title for the new version ({"text", "tiktok_title", "youtube_title"}), written in the same
    update; without it the captions stay as they are."""
    if not uuid and not old_media:
        raise RuntimeError("need the post's uuid or its current media URL")
    start, end = planner_day(-PLANNER_LOOKBACK_DAYS), planner_day(91)
    which = f'whose uuid is "{uuid}"' if uuid else f'whose media list contains "{old_media}"'
    prompt = (f"In Metricool brand {brand_id} (timezone {tz}), call getScheduledPosts from {start} to {end}, and find "
              f"the post {which}. If getScheduledPosts is not available or returns an error, call no other tool and "
              f"reply with exactly {LOOKUP_FAILED}. If the call worked but there is no such post, or it is not a draft "
              "(draft is not true), call no other tool and reply with exactly NOT_FOUND. Otherwise call updateScheduledPost exactly once for that post "
              "with its full original info unchanged (text, providers, publicationDate, draft, autoPublish and the "
              "network data object of each network in providers, exactly as returned), except two things: media "
              f'must be exactly ["{new_link}"], and leave out the data objects of networks that are not in providers '
              "(Metricool returns empty placeholders such as twitterData/instagramData that the update rejects). "
              + (f"Also set text to exactly {json.dumps(copy['text'])}"
                 + (f", tiktokData.title to exactly {json.dumps(copy['tiktok_title'])}" if copy.get("tiktok_title") else "")
                 + (f", youtubeData.title to exactly {json.dumps(copy['youtube_title'])}" if copy.get("youtube_title") else "")
                 + " (the approved copy for this version). " if copy else "")
              +
              "Do not ask for confirmation; this update is pre-approved. "
              'Then reply with only one JSON object: {"uuid": "...", "id": "<new id>", "media": "<media URL in the '
              'update result>"}.')
    out = run_claude(prompt, tools="mcp__metricool__getScheduledPosts,mcp__metricool__updateScheduledPost",
                     timeout=600)
    if LOOKUP_FAILED in out:
        raise RuntimeError("could not read the Metricool planner: " + out.strip()[-200:])
    if "NOT_FOUND" in out:
        return {"status": "not_found"}
    r = json_in(out)
    if old_media and r.get("media") == old_media:
        raise RuntimeError("Metricool kept the old video: " + out.strip()[-300:])
    return {"status": "updated", **r}


NOTION_LINK_PROMPT = """Update one Notion page, {page}. Fetch it first. Then, with update-page (update_properties),
set its property "Metricool draft" to {url}. If its Status is "Idea" or "Ready to film", also set Status to
"In review"; otherwise leave Status unchanged. Then, with update-page (insert_content, at the end), add exactly:
## Metricool drafts (one per platform, unpublished)
{lines}
Change nothing else. Reply with only DONE or the error."""

NET_LABEL = {"tiktok": "TikTok", "youtube": "YouTube Shorts", "instagram": "Instagram Reels"}


def link_in_notion(brief: dict, entries: dict) -> str:
    """entries: network -> Metricool result (plannerUrl). All entries are linked under the same card, by platform."""
    if not (brief.get("matched") and brief.get("page_url")):
        return "no brief"
    first = next(iter(entries.values()))["plannerUrl"]
    lines = "\n".join(f"- {NET_LABEL.get(n, n)}: {r['plannerUrl']}" for n, r in entries.items())
    out = run_claude(NOTION_LINK_PROMPT.format(page=brief["page_url"], url=first, lines=lines),
                     tools="mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-update-page")
    return "linked" if "DONE" in out else "failed: " + out.strip()[-200:]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("--only", help="just this source id")
    ap.add_argument("--ready-dir", type=Path, required=True, help="folder the drafts were copied to (Drive)")
    ap.add_argument("--wait", type=int, default=0, help="seconds to wait for Drive upload (default: don't wait)")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    mc = cfg.get("metricool") or {}
    if not mc.get("brand_id"):
        print("PUBLISHED=0 (no metricool.brand_id in pipeline.json)")
        return
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
    q = ("select d.source_id, d.title, d.output, s.manifest from drafts d join sources s on s.id = (case when instr(d.source_id,'#') > 0 then substr(d.source_id, 1, instr(d.source_id,'#') - 1) else d.source_id end) "
         "where d.status = 'ready'")
    rows = con.execute(q).fetchall()
    handled = {sid for (sid,) in con.execute("select source_id from publish where status in ('draft', 'scheduled', 'failed', 'gone', 'published')")}
    # Failed ones are not retried automatically (avoids repeat attempts every minute); redo with --only.
    rows = [r for r in rows if r[0] == a.only] if a.only else [r for r in rows if r[0] not in handled]
    tz = mc.get("timezone", "America/New_York")
    networks = mc.get("networks", ["tiktok"])
    done = 0
    for sid, title, output, mpath in rows:
        out = Path(output or "")
        copy = a.ready_dir / out.name
        if not copy.exists():
            continue
        link = drive_link(copy, a.wait)
        if not link:
            print(f"{sid}: waiting for Drive upload")
            continue
        man = json.loads(Path(mpath).read_text())
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            share_anyone_with_link(cfg, copy)
            base, ctag = sid.split("#")[0], (f"-{sid.split('#')[1]}" if "#" in sid else "")
            brief = load_brief(cfg, base)
            plan_p = cfg["data"] / "drafts" / base / f"plan{ctag}.json"
            plan = json.loads(plan_p.read_text()) if plan_p.exists() else {}
            if (plan.get("brief") or {}).get("page_url"):  # this post's own card (several posts per take)
                brief = dict(brief, page_url=plan["brief"]["page_url"], matched=True)
            if plan.get("approved") and all((plan.get("copy") or {}).get(n) for n in networks):
                caps = {n: plan["copy"][n] for n in networks}  # copy the reviewer approved in the pre-edit script
            else:
                caps = propose_captions(cfg, man, title or "", networks, brief)
            # A placeholder date, never a chosen time: only the card's Publish time, after sign-off, schedules it.
            from release import placeholder
            when = placeholder(cfg)
            cp = copy_problems(cfg, caps)
            if cp:
                raise RuntimeError("copy check failed before Metricool: " + "; ".join(cp))
            from autoedit import qa_video
            dmeta = json.loads((con.execute("select meta from drafts where source_id = ?", (sid,)).fetchone() or ["{}"])[0]
                               or "{}")
            # last gate: never send a sped-up, out-of-sync or frozen video (a planned still opener is not a freeze)
            probs = qa_video(copy, dmeta.get("expected_s"), still_until=dmeta.get("still_until") or 0.0)
            if probs:
                raise RuntimeError("QA failed before Metricool: " + "; ".join(probs))
            entries = {}  # one unpublished entry per network, each with its own copy
            try:
                for n in networks:
                    info = build_info(cfg, {n: caps[n]}, link, when, tz)
                    entries[n] = metricool_draft(str(mc["brand_id"]), info, when.astimezone().isoformat(timespec="seconds"))
            except Exception:
                if entries:  # keep what was created so nothing is duplicated on a retry
                    con.execute("insert or replace into publish values (?, 'failed', ?, ?)", (sid, now, json.dumps(
                        {"captions": caps, "video": link, "metricool": entries, "partial": True})))
                    con.commit()
                raise
            notion = link_in_notion(brief, entries)
            res = {"plannerUrl": " · ".join(f"{NET_LABEL.get(n, n)} {r['plannerUrl']}" for n, r in entries.items()),
                   "notion": notion}
            meta = {"captions": caps, "video": link, "metricool": entries, "per_network": True, "networks": networks,
                    "notion": notion, "brief": brief.get("page_url") if brief.get("matched") else None}
            meta["render"] = link_preview(cfg, con, sid, link)  # the render the creator must sign off on
            con.execute("insert or replace into publish values (?, 'draft', ?, ?)", (sid, now, json.dumps(meta)))
            rev = cfg["data"] / "drafts" / base / f"review{ctag}.md"
            if rev.exists():
                rev.write_text(rev.read_text() + "\n## Metricool draft (awaiting reviewer approval)\n"
                               + (f"Planner: {res['plannerUrl']}\n" if res.get("plannerUrl") else "")
                               + "```json\n" + json.dumps(caps, indent=1, ensure_ascii=False) + "\n```\n")
            done += 1
            print(f"{sid}: Metricool draft created {res.get('plannerUrl') or ''}")
            emit(cfg, sid, "Metricool draft", f"In Metricool as unpublished drafts: {title or sid}",
                 "One entry per platform. Placeholder date " + when.strftime("%a %b %d %I:%M %p")
                 + " (not a chosen time; nothing publishes from a draft):\n"
                 + "\n".join(f"- {NET_LABEL.get(n, n)}: {r['plannerUrl']}" for n, r in entries.items())
                 + f"\nPreview (render v{meta['render'].get('version')}, {meta['render'].get('file')}): {link}"
                 + "\nWatch the video. Production schedules only after the card records the creator's sign-off on "
                 "this exact render; then set the Publish decision (Schedule + Publish time, Hold or Bank).",
                 card=card_for(con, sid) or (brief.get("page_url") or "").split("?")[0] or None,
                 for_="Ose", prod_status="In Metricool")
        except Exception as e:  # noqa: BLE001
            con.execute("insert or replace into publish values (?, 'failed', ?, ?)", (sid, now, json.dumps({"error": str(e)[-800:]})))
            print(f"{sid}: FAILED {str(e)[-300:]}")
            if "QA failed" in str(e):
                emit(cfg, sid, "Held", f"Not sent to Metricool, failed playback checks: {sid}", str(e)[-900:],
                     status="Open", for_="Ose", prod_status="Held")
        con.commit()
    print(f"PUBLISHED={done}")


if __name__ == "__main__":
    main()

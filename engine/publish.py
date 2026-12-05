#!/usr/bin/env python3
"""Publish stage: put each finished draft into Metricool as an UNPUBLISHED DRAFT with proposed captions,
for the pipeline's reviewer (e.g. the Dot agent) to edit, approve and schedule. Nothing is published here.

For every draft with status "ready" and no Metricool record yet:
  1. propose captions per network (Claude, headless) from the transcript, title, pipeline rules and style notes
  2. wait until the draft's copy in the Drive ready folder has synced (needs its Drive file id)
  3. create a Metricool post with draft=true (video = the Drive file link) via Metricool's MCP connector
  4. record the Metricool result + proposed captions + experiment tags in the drafts table and review notes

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

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
DRIVE_ID_ATTR = "com.google.drivefs.item-id#S"

CAPTION_PROMPT = """You write social captions for {display}. About the creator and audience: {creator}
{cta_rules}Video title on screen: "{title}"
Verbatim transcript of the video:
{transcript}

Propose captions for these networks: {networks}.
- tiktok: "title" (max 90 chars, the hook) and "text" (1-2 short sentences in the creator's voice + 3-5 relevant
  hashtags; NO line breaks — TikTok's API strips them).
- youtube: "title" (max 70 chars, searchable, the claim), "description" (1-3 sentences + #Shorts), "tags" (3-8 words).
- instagram: "text" (1-3 short sentences + 3-5 hashtags).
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


def propose_captions(cfg: dict, man: dict, title: str, networks: list[str]) -> dict:
    notes = cfg["dir"] / "style-notes.md"
    rules = "\n".join(filter(None, [cfg.get("caption_rules", ""), notes.read_text() if notes.exists() else ""]))
    prompt = CAPTION_PROMPT.format(
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""),
        cta_rules=f"Product / call-to-action rules: {cfg['cta_rules']}\n" if cfg.get("cta_rules") else "",
        title=title, transcript=(man.get("transcript") or {}).get("text", ""), networks=", ".join(networks),
        rules=rules or "(none)")
    caps = json_in(run_claude(prompt))
    return {n: caps.get(n, {}) for n in networks}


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


def share_anyone_with_link(cfg: dict, copy: Path) -> None:
    """Metricool only fetches Drive videos shared as "anyone with the link" (view only). rclone turns that on for
    just this file. Needs RCLONE_REMOTE (an rclone Google Drive remote for the same account) in local.env."""
    remote, root = cfg["env"].get("RCLONE_REMOTE"), cfg["env"].get("DRIVE_ROOT")
    if not remote or not root:
        raise RuntimeError("RCLONE_REMOTE / DRIVE_ROOT not set in local.env; can't share the video for Metricool")
    rel = copy.relative_to(root)
    r = subprocess.run([shutil.which("rclone") or "/usr/local/bin/rclone", "link", f"{remote}:{rel}"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError("rclone link failed: " + (r.stderr or r.stdout)[-300:])


def build_info(cfg: dict, caps: dict, video_url: str, when: datetime, tz: str) -> dict:
    nets = list(caps)
    tt, yt, ig = caps.get("tiktok", {}), caps.get("youtube", {}), caps.get("instagram", {})
    text = tt.get("text") or ig.get("text") or yt.get("description") or ""
    info = {
        "autoPublish": True, "draft": True, "descendants": [], "firstCommentText": "", "hasNotReadNotes": False,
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
    return {"reply": out.strip()[-1500:], "plannerUrl": urls[0]}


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
    q = ("select d.source_id, d.title, d.output, s.manifest from drafts d join sources s on s.id = d.source_id "
         "where d.status = 'ready'")
    rows = con.execute(q).fetchall()
    handled = {sid for (sid,) in con.execute("select source_id from publish where status in ('draft', 'failed')")}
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
            caps = propose_captions(cfg, man, title or "", networks)
            # Placeholder time; the reviewer picks the real slot when approving.
            when = (datetime.now() + timedelta(hours=mc.get("draft_hours_ahead", 24))).replace(minute=0, second=0, microsecond=0)
            info = build_info(cfg, caps, link, when, tz)
            res = metricool_draft(str(mc["brand_id"]), info, when.astimezone().isoformat(timespec="seconds"))
            meta = {"captions": caps, "video": link, "metricool": res, "networks": networks}
            con.execute("insert or replace into publish values (?, 'draft', ?, ?)", (sid, now, json.dumps(meta)))
            rev = cfg["data"] / "drafts" / sid / "review.md"
            if rev.exists():
                rev.write_text(rev.read_text() + "\n## Metricool draft (awaiting reviewer approval)\n"
                               + (f"Planner: {res['plannerUrl']}\n" if res.get("plannerUrl") else "")
                               + "```json\n" + json.dumps(caps, indent=1, ensure_ascii=False) + "\n```\n")
            done += 1
            print(f"{sid}: Metricool draft created {res.get('plannerUrl') or ''}")
        except Exception as e:  # noqa: BLE001
            con.execute("insert or replace into publish values (?, 'failed', ?, ?)", (sid, now, json.dumps({"error": str(e)[-800:]})))
            print(f"{sid}: FAILED {str(e)[-300:]}")
        con.commit()
    print(f"PUBLISHED={done}")


if __name__ == "__main__":
    main()

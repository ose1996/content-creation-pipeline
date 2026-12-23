#!/usr/bin/env python3
"""Publish stage: put each finished draft into Metricool as an UNPUBLISHED DRAFT with proposed captions,
for the pipeline's reviewer (pipeline.json "people") to edit, approve and schedule. Nothing is published here.

For every draft with status "ready" and no Metricool record yet (scripted posts, and voiceover renders from
engine/voiceover.py, whose card, version and transcript are in the draft's meta):
  1. captions per network, only ever approved copy, used verbatim: the post copy the reviewer approved in the
     pre-edit script (engine/script.py), else copy the Notion brief marks as approved, else the card's "Approved
     post copy" section. Production never writes post copy here: without approved copy (or when it breaks the
     hashtag rules) it asks the reviewer once in the Production log and checks the card again every release.copy_recheck_min
  2. wait until the draft's copy in the Drive ready folder has synced (needs its Drive file id)
  3. create one Metricool post PER NETWORK with draft=true (video = the Drive file link) via Metricool's MCP connector:
     never several networks on one entry, never a shared caption; each entry is checked to carry only its network
  4. record the Metricool result + proposed captions + experiment tags in the drafts table and review notes
  5. link the Metricool draft on the brief's Notion calendar row (and set it to "In review")
Live highlights under the production review (pipeline.json production_review) take none of these steps: package_post()
puts one release package on the card for sign-off, and release.py releases exactly that package.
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
import common  # noqa: E402
from common import creator, pipeline, release_rules, tz_name  # noqa: E402
from brief import as_prompt  # noqa: E402
import preview_delivery  # noqa: E402
from logbook import (batch_done, blocked, card_for, drive_id_of, emit, hold_legacy, hold_package, link_preview,  # noqa: E402
                     live_route, package_held, trouble, trouble_cleared)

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


def run_claude(prompt: str, tools: str = "", timeout: int = 300, pin=None) -> str:
    cmd = [CLAUDE, "-p", "--output-format", "text"]
    if tools:
        cmd += ["--allowedTools", tools]
    from common import claude_cli
    # records the call's usage for the status page; pin: a model_policy.Pin, only from a caller that handles its hold
    r = claude_cli(cmd, prompt, timeout) if pin is None else claude_cli(cmd, prompt, timeout, pin=pin)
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


def hashtag_rules(cfg: dict) -> str:
    """The controlled hashtag set, spelled out for the caption writer (copy_problems checks the same set)."""
    ht = cfg.get("hashtags") or {}
    if not ht:
        return ""
    core = "; ".join(f"{k}: {' '.join(v)}" for k, v in (ht.get("core") or {}).items())
    return (f"Approved hashtags, the ONLY ones allowed. Core pairs (use one pair whole, or one tag of it): {core}. "
            f"Topic tags (at most one): {' '.join(ht.get('topic') or [])}. {ht.get('notes') or ''}")


def propose_captions(cfg: dict, man: dict, title: str, networks: list[str], brief: dict | None = None) -> dict:
    """Proposed captions per network, for the pre-edit script the reviewer approves (engine/script.py)."""
    brief = brief or {}
    approved = (brief.get("approved_copy") or {}) if brief.get("matched") else {}
    if approved and all(approved.get(n) for n in networks):  # the planner already signed off the copy
        return {n: approved[n] for n in networks}
    notes = cfg["dir"] / "style-notes.md"
    rules = "\n".join(filter(None, [hashtag_rules(cfg), cfg.get("caption_rules", ""),
                                     notes.read_text() if notes.exists() else ""]))
    prompt = CAPTION_PROMPT.format(
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""),
        cta_rules=f"Product / call-to-action rules: {cfg['cta_rules']}\n" if cfg.get("cta_rules") else "",
        brief=as_prompt(brief), title=title, transcript=(man.get("transcript") or {}).get("text", ""), networks=", ".join(networks),
        rules=rules or "(none)")
    caps = json_in(run_claude(prompt))
    return {n: approved.get(n) or caps.get(n, {}) for n in networks}


def drive_copy_problem(copy: Path, out: Path) -> str | None:
    """None if the ready-folder copy can be read (downloading it if Drive made it online-only) and has exactly the
    render's bytes. Reading it here also means the playback check that follows reads real bytes."""
    from logbook import fingerprint
    try:
        got = fingerprint(copy)
    except OSError as e:
        return f"{DRIVE_UNREADABLE}: {copy.name} ({e})"
    if out.is_file() and fingerprint(out)["sha256"] != got["sha256"]:
        return f"the Drive ready copy of {copy.name} doesn't have the render's bytes"
    return None


# Failures production retries on its own (a few times, spaced out): the copy couldn't be read from Drive yet.
# Anything else waits for a person (publish.py --only).
DRIVE_UNREADABLE = "the Drive ready copy couldn't be read"
# A network outage (DNS, refused or reset connections, timeouts) is retried too: the Mac was offline, nothing else.
NETWORK_DOWN = ("no such host", "dial tcp", "i/o timeout", "connection refused", "connection reset",
                "network is unreachable", "TLS handshake timeout", "Temporary failure in name resolution",
                "nodename nor servname provided")
RETRYABLE = (DRIVE_UNREADABLE, "QA failed before Metricool: missing picture", "Resource deadlock avoided",
             "release copy:") + NETWORK_DOWN


def card_copy_of(cfg: dict, card: str | None, networks: list[str], exact: bool = False) -> tuple[dict | None, list[str]]:
    """(copy, gaps): the card's complete "Approved post copy", or None and what is missing. exact: every value as typed
    (release.card_copy_exact), for a release package."""
    import notion_api
    from release import card_copy, card_copy_exact, copy_heading, copy_missing
    if not card:
        return None, ["no card is linked to this post"]
    try:
        lines = notion_api.section_lines(cfg, card, copy_heading(cfg))
    except notion_api.NotionError as e:
        return None, [f"couldn't read the card ({str(e)[:120]})"]
    if lines is None:
        return None, [f"the card has no \"{copy_heading(cfg)}\" section"]
    c = (card_copy_exact if exact else card_copy)(lines)
    gaps = copy_missing(c, networks, copy_heading(cfg))
    return (None, gaps) if gaps else ({n: c[n] for n in networks}, [])


def copy_disagrees(head: str, have: dict, planned: dict, networks: list[str], whole: bool) -> list[str]:
    """Where the card's copy (`have`) and the plan's disagree, compared exactly, whitespace included: every field the
    plan supplies must be on the card with the same value. whole: the plan's copy is complete, so a field only the
    card has is a difference too; otherwise `planned` holds only what the plan supplies, and the card fills the rest."""
    out = []
    for n in networks:
        c, p = have.get(n), planned.get(n) or {}
        if not c:
            if p:
                out.append(f"the card's \"{head}\" has no {n} block while the plan has {n} copy")
            continue
        gone = [k for k in sorted(p) if p.get(k) and not c.get(k)]
        diff = [k for k in sorted(set(p) | set(c)) if c.get(k) and p.get(k) and c.get(k) != p.get(k)]
        extra = [k for k in sorted(c) if c.get(k) and not p.get(k)] if whole else []
        if gone:
            out.append(f"the card's \"{head}\" for {n} leaves out {', '.join(gone)}, which the plan's copy has")
        if diff or extra:
            out.append(f"the card's \"{head}\" for {n} differs from the plan's copy in {', '.join(sorted(diff + extra))}")
    more = sorted(set(have) - set(networks))
    if more:
        out.append(f"the card's \"{head}\" has copy for {', '.join(more)}, which the plan doesn't post to")
    return [x + ": make the card and the plan say the same" for x in out]


def package_copy(cfg: dict, plan: dict, card: str | None, networks: list[str]) -> tuple[dict | None, list[str]]:
    """(copy, what's in the way) for a release package: the copy approved in the plan or on the card, exactly as typed
    (spaces, line breaks and blank lines kept). Two different approved texts are the reviewer's to settle, never
    production's. When the card has its own copy section, it must agree with every field the plan's copy supplies,
    even when the plan's copy is only partial: a platform missing from it, a field removed from it or any field that
    differs is in the way. Production never fills a gap on the card from the plan, or the other way round."""
    import notion_api
    from release import card_copy_exact, copy_heading, copy_missing
    planned = {n: (plan.get("copy") or {}).get(n) for n in networks}
    supplied = {n: {k: v for k, v in p.items() if v} for n, p in planned.items() if isinstance(p, dict) and any(p.values())}
    if not (networks and all(planned.values())):  # no complete copy in the plan: the card's own, complete, is the copy
        on_card, gaps = card_copy_of(cfg, card, networks, exact=True)
        if not gaps and supplied:  # what the plan does say must be exactly what the card says
            gaps = copy_disagrees(copy_heading(cfg), on_card, supplied, networks, whole=False)
        gaps = gaps or copy_problems(cfg, on_card or {}) or title_problems(on_card or {})
        return (None, gaps) if gaps else (on_card, [])
    if not card:
        return None, ["no card is linked to this post"]
    try:
        lines = notion_api.section_lines(cfg, card, copy_heading(cfg))
    except notion_api.NotionError as e:
        return None, [f"couldn't read the card ({str(e)[:120]})"]
    if lines is not None:  # the card has its own copy section: every field of every platform must match the plan
        out = copy_disagrees(copy_heading(cfg), card_copy_exact(lines), planned, networks, whole=True)
        if out:
            return None, out
    probs = [x.replace(f"the card's \"{copy_heading(cfg)}\"", "the plan's copy") for x in copy_missing(planned, networks)] \
        or copy_problems(cfg, planned) or title_problems(planned)
    return (None, probs) if probs else (planned, [])


# The longest title each platform takes. build_info() cuts a longer one for the older steps, as it always has; a release
# package never goes out with a title cut short, so for a package a longer title is the reviewer's to shorten.
TITLE_MAX = {"tiktok": 90, "youtube": 100}


def title_problems(caps: dict) -> list[str]:
    """Each platform title of a release package that is longer than the platform takes (counted in characters, exactly
    as approved, spaces included). Production never shortens approved copy."""
    out = []
    for net, most in TITLE_MAX.items():
        t = (caps.get(net) or {}).get("title") if isinstance(caps.get(net), dict) else None
        if isinstance(t, str) and len(t) > most:
            out.append(f"the {NET_LABEL.get(net, net)} title is {len(t)} characters, but {NET_LABEL.get(net, net)} takes "
                       f"at most {most}: shorten it in the approved copy (production never cuts approved copy)")
    return out


def package_post(cfg: dict, con: sqlite3.Connection, sid: str, title: str, out: Path, copy: Path, link: str, now: str) -> bool:
    """One finished live highlight → its release package on the card (release.py), or one request that names everything
    missing. The same content is never posted twice; other copy or another time is a new package. Nothing is shared by
    link and nothing goes to Metricool here. Returns whether a package was posted."""
    import notion_api
    from logbook import blocking, changed, export_check, fingerprint, is_blocked, playback, queue_update, unblocked
    from logbook import evidence_detail, evidence_problem, same_file_bytes, sha_problem
    from release import make_package, package_blocks, slot_problem, local_time, heading_places, posting_heading
    from script import approval_problem, plan_code
    row = con.execute("select version, status, plan, page_url, markdown from scripts where source_id = ?", (sid,)).fetchone()
    if not row or row[1] != "rendered":
        return False  # a newer version is being reviewed or the cut is held: that comes first
    version, plan, card = row[0], json.loads(row[2] or "{}"), (row[3] or "").split("?")[0]
    nets = list(plan.get("networks") or [])
    meta = json.loads((con.execute("select meta from publish where source_id = ?", (sid,)).fetchone() or ["{}"])[0] or "{}")

    def keep(**kw) -> None:
        meta.update(kw, at=now)
        con.execute("insert or replace into publish values (?, 'package', ?, ?)", (sid, now, json.dumps(meta)))
        con.commit()

    def inputs() -> tuple[dict, dict | None, list[str]]:
        """The card, and the copy and time on it as they are now."""
        c = notion_api.card(cfg, card)
        caps, probs = package_copy(cfg, plan, card, nets)
        sp = slot_problem(cfg, c["publish_time"])
        return c, caps, (probs or []) + ([sp] if sp else [])
    c, caps, probs = inputs()
    if c["archived"] or c["decision"] == "Bank" or c["script_version"] != version or c["review"] == "Changes requested" \
            or approval_problem(cfg, card, version, plan_code(sid, version, plan, row[4])) \
            or (preview_delivery.active(cfg) and not c["publish_time"]):  # no time yet: no release-only block
        keep()  # the card's own state says to wait (or the reviewer's approval line is gone); the script check deals with it
        return False
    prev = meta.get("package") or {}
    same_file = (prev.get("version"), prev.get("file"), prev.get("link")) == (version, out.name, link)
    if same_file and common.exact_export(cfg) and out.is_file() and fingerprint(out)["sha256"] != prev.get("sha256"):
        same_file = False  # other bytes under the same name: their own check, and another package
    probs += [] if nets else ["the plan names no platform"]
    if not same_file or not out.is_file():
        bad = drive_copy_problem(copy, out) if out.is_file() else f"the finished file {out.name} isn't on this Mac"
        if bad and DRIVE_UNREADABLE in bad:
            raise RuntimeError(bad)
        chk = export_check(cfg, sid, version) or {}
        if not bad and (chk.get("problems") or chk.get("sha256") != fingerprint(out)["sha256"]):
            bad = (f"there is no passed playback check for exactly this file (render v{version})"
                   + evidence_detail(cfg, sid, version, out))
        probs += [bad] if bad else []
    elif why := evidence_problem(cfg, sid, out, version):  # an unchanged file still needs a current pass
        probs.append(why + evidence_detail(cfg, sid, version, out))
    if probs:
        if blocked(cfg, sid, f"No release package yet: {title or sid}", "The render is finished. Before it can be "
                   f"{'posted' if common.post_mode(cfg) else 'signed off'}:\n- " + "\n- ".join(probs), card=card, key="package " + "|".join(probs),
                   unblock="put all of it on the card; production reads it again every "
                           f"{release_rules(cfg)['copy_recheck_min']:g} minutes."):
            print(f"{sid}: no package yet: {'; '.join(probs)[:300]}")
        keep()
        return False
    render = {k: prev[k] for k in ("version", "file", "drive_id", "sha256", "md5", "link")} if same_file else {
        "version": version, "file": out.name, "drive_id": drive_id_of(link), "link": link, **fingerprint(copy)}

    def build(c, caps) -> dict:
        return make_package(cfg, sid, render, nets, caps, f"{local_time(cfg, c['publish_time']):%Y-%m-%dT%H:%M}")
    pk = build(c, caps)
    def content(p: dict) -> dict:
        return {k: v for k, v in p.items() if k not in ("post", "digest")}
    # turning single_post_instruction on or off alone never issues a package again
    if pk["digest"] == prev.get("digest") or (prev and content(pk) == content(prev)
                                              and pk.get("post") != prev.get("post")):
        keep()
        return False
    c, caps, probs = inputs()  # again, right before it is written down
    if probs or build(c, caps)["digest"] != pk["digest"]:
        print(f"{sid}: the card changed while its package was being made; read again on the next check")
        return False
    # how the package is shown on the card, kept so the release compares the card with exactly these blocks
    view = {"checks": playback(export_check(cfg, sid, version), cfg), "replaces": (prev.get("digest") or "")[:12] or None}
    if common.exact_export(cfg):  # immediately before posting: the package's bytes are here now, and they passed
        bad = drive_copy_problem(copy, out)
        if bad and bad.startswith(DRIVE_UNREADABLE):
            raise RuntimeError(bad)
        if not bad:
            try:
                got = same_file_bytes(out, copy)
            except OSError as e:
                raise RuntimeError(f"{DRIVE_UNREADABLE}: {copy.name} ({e})") from None
            if not got or got["sha256"] != render["sha256"]:
                bad = "the local render and the Ready copy aren't both the bytes this package names"
        if why := bad or sha_problem(cfg, sid, version, render["sha256"]):
            print(f"{sid}: no package yet: {why[:300]}")
            return False
    blocks = package_blocks(cfg, pk, view["checks"], view["replaces"])
    if pk.get("post") and not heading_places(notion_api.children(cfg, notion_api.page_id(card)), posting_heading(pk)):
        # the empty section the instruction is typed in, once: not part of the package, and nothing is written in it
        blocks.append({"object": "block", "type": "heading_1", "heading_1": {"rich_text": notion_api.rt(posting_heading(pk))}})
    notion_api.put_blocks(cfg, f"package:{sid}:{pk['digest'][:24]}", card, blocks)
    for k in ("decision_applied", "release_reported"):
        meta.pop(k, None)
    keep(package=pk, package_view=view, render=render, networks=nets, per_network=True, video=render["link"], captions=caps, brief=card)
    if is_blocked(cfg, sid):  # the card said Blocked: it isn't any more
        rp = blocking(cfg)["reason_property"]
        queue_update(cfg, card, {"Production status": "Rendered", **({rp: ""} if rp else {})})
        unblocked(cfg, sid)
    changed(cfg, f"{title or sid} v{version} · package {pk['digest'][:12]}: {card}")
    print(f"{sid}: release package {pk['digest'][:12]} posted")
    return True


def copy_due(meta: dict, now: datetime | None = None, cfg: dict | None = None) -> bool:
    """A post waiting for approved copy whose card is due another read."""
    last = meta.get("at")
    now = now or datetime.now(timezone.utc)
    return not last or now - datetime.fromisoformat(last) >= timedelta(minutes=release_rules(cfg)["copy_recheck_min"])


def ask_for_copy(cfg: dict, con: sqlite3.Connection, sid: str, title: str, card: str | None, networks: list[str],
                 problems: list[str], now: str) -> None:
    """Wait for the reviewer's copy: asked once per distinct problem, nothing sent to Metricool."""
    from release import copy_heading
    heading, every = copy_heading(cfg), release_rules(cfg)["copy_recheck_min"]
    prev = json.loads((con.execute("select meta from publish where source_id = ? and status = 'copy'", (sid,))
                       .fetchone() or ["{}"])[0] or "{}")
    sig = "|".join(problems)
    if prev.get("asked") != sig:
        blocks = "\n".join({"tiktok": "TikTok\nTitle: …\nCaption: …", "youtube": "YouTube Shorts\nTitle: …\n"
                             "Description: …\nTags: … (optional)", "instagram": "Instagram Reels\nCaption: …"}.get(n, n)
                            for n in networks)
        emit(cfg, sid, "Question", f"Need approved post copy: {title or sid}",
             "Rendered and ready, but not sent to Metricool: production doesn't write post copy. "
             + "; ".join(problems) + f".\nPlease add a heading \"{heading}\" on the card with one block per "
             f"platform, as plain lines:\n{blocks}\nProduction reads the card every {every} minutes and "
             "sends it as unpublished drafts with exactly that copy once it's there.", card=card, status="Open",
             for_="reviewer")
    con.execute("insert or replace into publish values (?, 'copy', ?, ?)",
                (sid, now, json.dumps({"awaiting_copy": True, "at": now, "asked": sig, "problems": problems})))
    con.commit()
    print(f"{sid}: waiting for approved post copy ({'; '.join(problems)[:200]})")
def retry_due(meta: dict, now: datetime | None = None, cfg: dict | None = None) -> bool:
    """A failed send production may try again now: a retryable error, nothing created in Metricool, tries left,
    and the gap since the last try has passed."""
    if meta.get("metricool") or not any(k in (meta.get("error") or "") for k in RETRYABLE):
        return False
    r = release_rules(cfg)
    if meta.get("tries", 1) >= r["retry_tries"]:
        return False
    last = meta.get("at")
    now = now or datetime.now(timezone.utc)
    return not last or now - datetime.fromisoformat(last) >= timedelta(minutes=r["retry_gap_min"])


WAITING = ("copy", "package", "preview_hold")  # publish records read again after copy_recheck_min


def hold_release(cfg: dict, con: sqlite3.Connection, sid: str, title: str, card: str | None, why: str,
                 scheduled: bool, now: str) -> None:
    """A preview-delivery post that may not be released yet: recorded, and said once per reason only when the card
    asks to Schedule it. A record that already names Metricool entries is left as it is."""
    row = con.execute("select status, meta from publish where source_id = ?", (sid,)).fetchone()
    meta = json.loads((row[1] if row else None) or "{}")
    if meta.get("metricool"):
        return
    if meta.get("preview_hold") != why:
        print(f"{sid}: release held: {why[:200]}")
        if scheduled:
            stays = "The private preview is separate and stays. " if preview_delivery.active(cfg) else ""
            emit(cfg, sid, "Held", f"Release held: {title or sid}", f"{stays}Before this can go to Metricool: {why}",
                 card=card, status="Open", for_="reviewer")
    applied = {k: meta[k] for k in ("decision_applied",) if k in meta}
    if row and preview_delivery.unsent_draft(row[0], meta):  # an old record keeps its fields
        applied = meta
    con.execute("insert or replace into publish values (?, 'preview_hold', ?, ?)",
                (sid, now, json.dumps({**applied, "preview_hold": why, "at": now})))
    con.commit()


def pending(con: sqlite3.Connection, cfg: dict | None = None) -> int:
    """Drafts waiting to go to Metricool: never sent, or a failed send that is due a retry. A release package that
    production no longer routes as one (package_held) isn't waiting: nothing is done with it here."""
    n = 0
    for sid, st, meta in con.execute("select d.source_id, p.status, p.meta from drafts d left join publish p "
                                     "on p.source_id = d.source_id where d.status = 'ready'").fetchall():
        if st is not None and cfg is not None:
            try:
                if package_held(cfg, con, sid):
                    continue
            except Exception:  # noqa: BLE001  (a hold that can't be told is a hold, never waiting)
                continue
        try:
            m = json.loads(meta or "{}")
        except ValueError:
            m = None
        if not isinstance(m, dict):
            continue  # a record that can't be read isn't sent from here
        try:
            waiting = (*WAITING, "pending") if cfg and preview_delivery.active(cfg) else WAITING  # "pending": sync's record
            old = bool(cfg) and preview_delivery.active(cfg) and preview_delivery.unsent_draft(st, m)
            n += st is None or (st == "failed" and retry_due(m, cfg=cfg)) or \
                ((st in waiting or old) and copy_due(m, cfg=cfg))
        except (ValueError, TypeError, AttributeError):
            continue  # a field that can't be read (a malformed time) isn't sent from here
    return n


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
    from logbook import file_problem, fingerprint
    began: list = []  # the fingerprint first proven here

    def recheck() -> dict | None:  # the Ready and local render bytes and their current pass, before every attempt
        if not common.exact_export(cfg):
            return None
        try:
            got = fingerprint(copy)
        except OSError as e:
            raise RuntimeError(f"{DRIVE_UNREADABLE}: {copy.name} ({e})") from None
        if began and got["sha256"] != began[0]["sha256"]:
            raise RuntimeError("not shared: the file changed while it waited to be shared")
        if why := file_problem(cfg, copy):
            raise RuntimeError(f"not shared: {why}")
        began[:] = began or [got]
        return got
    recheck()
    remote, root = cfg["env"].get("RCLONE_REMOTE"), cfg["env"].get("DRIVE_ROOT")
    if not remote or not root:
        raise RuntimeError("RCLONE_REMOTE / DRIVE_ROOT not set in local.env; can't share the video for Metricool")
    rel = copy.relative_to(root)
    deadline = time.time() + wait_s
    while True:  # Drive for desktop can still be uploading after the file has its Drive id
        if proof := recheck():  # what gets shared is Drive's object: it must hold these bytes too
            r = subprocess.run([shutil.which("rclone") or "/usr/local/bin/rclone", "md5sum", f"{remote}:{rel}"],
                               capture_output=True, text=True, timeout=120)
            there = (r.stdout or "").split()[:1]
            if r.returncode and "not found" not in (r.stderr or r.stdout):
                raise RuntimeError("rclone md5sum failed: " + (r.stderr or r.stdout)[-300:])
            if r.returncode or there != [proof["md5"]]:  # still uploading
                if time.time() > deadline:
                    raise RuntimeError(f"{DRIVE_UNREADABLE}: Drive doesn't hold {copy.name}'s bytes yet, so it isn't shared")
                time.sleep(30)
                continue
            recheck()
        r = subprocess.run([shutil.which("rclone") or "/usr/local/bin/rclone", "link", f"{remote}:{rel}"],
                           capture_output=True, text=True, timeout=120)
        if not r.returncode:
            return
        if "not found" not in (r.stderr or r.stdout) or time.time() > deadline:
            raise RuntimeError("rclone link failed: " + (r.stderr or r.stdout)[-300:])
        time.sleep(30)


def copy_problems(cfg: dict, caps: dict) -> list[str]:
    """Each platform's own copy, checked against the profile's hashtag rules (pipeline.json "hashtags"): every tag from
    the controlled set (core tags or an audience pair, plus at most one topic tag), and per platform at most
    max_per_platform[net] tags (at least 1 where the limit is above 0; 0 = no hashtags at all). No rules: no check."""
    out = []
    ht = cfg.get("hashtags") or {}
    limits = ht.get("max_per_platform") or {}
    pairs = {frozenset(v) for v in (ht.get("core") or {}).values()}
    core_tags = set().union(*pairs) if pairs else set()
    topic = set(ht.get("topic") or [])
    for net, most in limits.items():
        if net not in caps or not most or net == "youtube":
            continue
        tags = re.findall(r"#\w+", (caps.get(net) or {}).get("text", ""))
        core, extra = [t for t in tags if t in core_tags], [t for t in tags if t in topic]
        bad = [t for t in tags if t not in core_tags | topic]
        if (bad or not 1 <= len(tags) <= most or len(extra) > 1 or len(core) > 2
                or (len(core) == 2 and frozenset(core) not in pairs)):
            out.append(f"{NET_LABEL.get(net, net)} hashtags {tags} are outside the controlled set "
                       f"(1-{most} tags: core tags or an audience pair, plus at most one topic tag)")
    yt = caps.get("youtube")
    if yt is not None and limits.get("youtube") == 0 and "#" in (yt.get("title", "") + yt.get("description", "")):
        out.append("YouTube copy has hashtags; it must be hashtag-free")
    return out


def build_info(cfg: dict, caps: dict, video_url: str, when: datetime, tz: str, exact: bool = False) -> dict:
    """exact (a release package): a title longer than the platform takes is refused (ValueError), never cut short."""
    nets = list(caps)
    if exact and title_problems(caps):
        raise ValueError("; ".join(title_problems(caps)))
    tt, yt, ig = caps.get("tiktok", {}), caps.get("youtube", {}), caps.get("instagram", {})
    text = tt.get("text") or ig.get("text") or yt.get("description") or ""
    info = {
        "autoPublish": False, "draft": True, "descendants": [], "firstCommentText": "", "hasNotReadNotes": False,
        "media": [video_url], "mediaAltText": [], "providers": [{"network": n} for n in nets],
        "publicationDate": {"dateTime": when.strftime("%Y-%m-%dT%H:%M:%S"), "timezone": tz},
        "shortener": False, "smartLinkData": {"ids": []}, "text": text,
    }
    if "tiktok" in nets:
        info["tiktokData"] = {"title": tt.get("title", "")[:TITLE_MAX["tiktok"]], "privacyOption": "PUBLIC_TO_EVERYONE",
                              "disableComment": False, "disableDuet": False, "disableStitch": False,
                              "commercialContentThirdParty": False, "commercialContentOwnBrand": False,
                              "autoAddMusic": False, "isAigc": False}
    if "youtube" in nets:
        info["youtubeData"] = {"title": yt.get("title", "")[:TITLE_MAX["youtube"]], "type": "short", "privacy": "public",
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
                 + (f", youtubeData.tags to exactly {json.dumps(copy['youtube_tags'])}" if "youtube_tags" in copy else "")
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
    ap.add_argument("--pending", action="store_true", help="print how many drafts are waiting to go, then stop")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    mc = cfg.get("metricool") or {}
    if a.pending:
        db = cfg["data"] / "studio.db"
        print(pending(sqlite3.connect(db), cfg) if db.exists() and mc.get("brand_id") else 0)
        return
    if not mc.get("brand_id"):
        print("PUBLISHED=0 (no metricool.brand_id in pipeline.json)")
        return
    with common.single_writer(cfg) as mine:
        if not mine:
            print("PUBLISHED=0 (another production run is writing; this one leaves it to that run)")
            return
        with common.ledger(cfg, "publish"):
            run(cfg, a)


def run(cfg: dict, a: argparse.Namespace) -> None:
    mc = cfg.get("metricool") or {}
    con = sqlite3.connect(cfg["data"] / "studio.db")
    con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
    q = ("select d.source_id, d.title, d.output, s.manifest from drafts d left join sources s on s.id = (case when instr(d.source_id,'#') > 0 then substr(d.source_id, 1, instr(d.source_id,'#') - 1) else d.source_id end) "
         "where d.status = 'ready'")
    rows = con.execute(q).fetchall()
    # release packages production no longer routes as packages (the review switched off or removed, the plan no longer
    # a live highlight's): one reconciliation blocker each, whatever the profile's switches say now, --only included
    held = {r[0] for r in rows if package_held(cfg, con, r[0])}
    for sid in sorted(held):
        hold_package(cfg, con, sid, "shared, sent to Metricool, retried or packaged")
    rows = [r for r in rows if r[0] not in held]
    if held:
        print(f"HELD_PACKAGES={len(held)}")
    if common.one_pass(cfg):  # live highlights already in Metricool from the old steps: one reconciliation blocker each
        legacy = {r[0] for r in rows if live_route(cfg, con, r[0]) == "legacy"}
        for sid in sorted(legacy):
            hold_legacy(cfg, con, sid, "shared, sent to Metricool, swapped or packaged")
        rows = [r for r in rows if r[0] not in legacy]
    handled = {sid for (sid,) in con.execute("select source_id from publish where status in ('draft', 'scheduled', 'failed', 'gone', 'published')")}
    unread = set()

    def meta_of(sid: str, m: str | None) -> dict:
        try:
            v = json.loads(m or "{}")
        except ValueError:
            v = None
        if not isinstance(v, dict):  # a record that can't be read is never sent, retried or packaged from here
            unread.add(sid)
            return {}
        return v

    def held_rec(sid: str) -> bool:  # held records are left out before any of their fields (timestamps) are read
        try:
            return sid in held or package_held(cfg, con, sid)
        except Exception:  # noqa: BLE001  (a hold that can't be told is a hold, never ordinary)
            return True

    def due(fn, sid: str, m: dict) -> bool:  # a field that can't be read (a malformed time) is never due: not sent
        try:
            return fn(m, cfg=cfg)
        except (ValueError, TypeError, AttributeError):
            unread.add(sid)
            return False
    failed = {sid: meta_of(sid, m) for sid, m in con.execute("select source_id, meta from publish where status = 'failed'")
              if not held_rec(sid)}
    handled -= {sid for sid, m in failed.items() if due(retry_due, sid, m)}
    if preview_delivery.active(cfg):
        for sid, raw in con.execute("select source_id, meta from publish where status = 'draft'").fetchall():
            m = meta_of(sid, raw)
            if not held_rec(sid) and preview_delivery.unsent_draft("draft", m) and due(copy_due, sid, m):
                handled.discard(sid)
    handled |= {sid for sid, m in con.execute(f"select source_id, meta from publish where status in {WAITING}")
                if held_rec(sid) or not due(copy_due, sid, meta_of(sid, m))}  # waiting for the reviewer's copy
    handled |= unread | held
    # Other failures are not retried automatically (avoids repeat attempts every minute); redo with --only.
    rows = [r for r in rows if r[0] == a.only] if a.only else [r for r in rows if r[0] not in handled]
    tz = tz_name(cfg)
    networks = mc.get("networks", ["tiktok"])
    done = packages = 0
    for sid, title, output, mpath in rows:
        out = Path(output or "")
        copy = a.ready_dir / out.name
        if not copy.exists():
            continue
        link = drive_link(copy, a.wait)
        if not link:
            print(f"{sid}: waiting for Drive upload")
            continue
        if package_held(cfg, con, sid):  # again, right before anything is made, shared or written for it
            hold_package(cfg, con, sid, "shared, sent to Metricool, retried or packaged")
            continue
        route = live_route(cfg, con, sid)
        if route == "package":  # a live highlight in one pass: its package, for sign-off; no draft, nothing shared
            what, t0 = "making the release package", time.time()
            try:
                made = package_post(cfg, con, sid, title or "", out, copy, link,
                                    datetime.now(timezone.utc).isoformat(timespec="seconds"))
                packages += made
                trouble_cleared(cfg, sid, what)
                if made:
                    common.clip_stage(sid, "package", "posted", t0)
            except Exception as e:  # noqa: BLE001  (this post only)
                print(f"{sid}: FAILED package {str(e)[-300:]}; will retry")
                trouble(cfg, sid, what, str(e)[-400:], card=card_for(con, sid), contact_class="technical")
                common.clip_stage(sid, "package", "retry: " + str(e)[-120:], t0)
            continue
        dmeta = json.loads((con.execute("select meta from drafts where source_id = ?", (sid,)).fetchone() or ["{}"])[0]
                           or "{}")
        vo = dmeta.get("mode") == "voiceover"
        if mpath:
            man = json.loads(Path(mpath).read_text())
        elif vo:  # a voiceover render: no source row; the take's own transcript
            try:
                man = {"transcript": json.loads(Path(dmeta.get("transcript") or "").read_text())}
            except (OSError, json.JSONDecodeError):
                man = {}
        else:
            continue
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            gated = preview_delivery.active(cfg)  # the private Ready original is then never shared
            gate_card = card_for(con, sid) or dmeta.get("card")

            began: list = []  # the SHA-256 this send's checks first saw

            def same_bytes(path: Path) -> None:  # the Ready copy against the local render, on every ask
                from logbook import same_file_bytes
                if not common.exact_export(cfg):
                    return
                if not out.is_file():
                    raise preview_delivery.ReleaseHeld(f"the local render {out.name} isn't here to compare")
                try:
                    got = same_file_bytes(out, path)
                except OSError as e:
                    raise RuntimeError(f"{DRIVE_UNREADABLE}: {path.name} ({e})") from None
                if not got:
                    raise preview_delivery.ReleaseHeld("the Ready copy doesn't have the local render's bytes")
                if not began:
                    began.append(got["sha256"])
                elif got["sha256"] != began[0]:
                    raise preview_delivery.ReleaseHeld("the file changed since this send's checks began")

            def cleared(path: Path = copy) -> None:  # the export evidence, read fresh at every boundary
                from logbook import evidence_problem
                why = evidence_problem(cfg, sid, path)
                if why and (bad := drive_copy_problem(path, out)) and bad.startswith(DRIVE_UNREADABLE):
                    raise RuntimeError(bad)  # an unreadable copy is retried, not reported as unchecked
                if why:
                    raise preview_delivery.ReleaseHeld(why)
                same_bytes(path)
            if gated:
                try:
                    why, scheduled, private = preview_delivery.release_gate(cfg, sid, gate_card, out)
                except Exception as e:  # noqa: BLE001  (a card that can't be read is not a failed send: next run)
                    print(f"{sid}: release checks couldn't be read ({str(e)[-200:]}); will retry")
                    continue
                if not why and drive_id_of(private) != drive_id_of(link):
                    why = "the synced Ready file isn't the verified private preview"
                if why:
                    hold_release(cfg, con, sid, title or "", gate_card, why, scheduled, now)
                    continue
                same_bytes(copy)
            else:
                cleared()
                share_anyone_with_link(cfg, copy)
            base, ctag = sid.split("#")[0], (f"-{sid.split('#')[1]}" if "#" in sid else "")
            plan_p = cfg["data"] / "drafts" / base / f"plan{ctag}.json"
            # Only approved copy goes to Metricool, verbatim; production never writes it here.

            def approved_now() -> tuple:  # (where the copy came from, card, copy, gaps, brief), all read fresh
                brief = load_brief(cfg, base)
                plan = json.loads(plan_p.read_text()) if plan_p.exists() else {}
                if (plan.get("brief") or {}).get("page_url"):  # this post's own card (several posts per take)
                    brief = dict(brief, page_url=plan["brief"]["page_url"], matched=True)
                if vo and dmeta.get("card"):  # a voiceover render belongs to the card its plan was approved on
                    brief = dict(brief, page_url=dmeta["card"], matched=True, name=brief.get("name") or title)
                card = (card_for(con, sid) or dmeta.get("card") or (brief.get("page_url") if brief.get("matched")
                                                                   else None) or "").split("?")[0] or None
                bcopy = (brief.get("approved_copy") or {}) if brief.get("matched") else {}
                if plan.get("approved") and all((plan.get("copy") or {}).get(n) for n in networks):
                    return "plan", card, {n: plan["copy"][n] for n in networks}, [], brief  # the pre-edit script's
                if bcopy and all(bcopy.get(n) for n in networks):
                    return "brief", card, {n: bcopy[n] for n in networks}, [], brief  # marked approved on the brief
                return ("card", card, *card_copy_of(cfg, card, networks), brief)  # the card's "Approved post copy"
            picked = approved_now()
            _, card, caps, gaps, brief = picked
            cp = gaps or copy_problems(cfg, caps)
            if cp:  # no approved copy, or it breaks the hashtag rules: the reviewer's call, not production's
                ask_for_copy(cfg, con, sid, title or "", card, networks, cp, now)
                continue
            # A placeholder date, never a chosen time: only the card's Publish time, after sign-off, schedules it.
            from release import placeholder
            when = placeholder(cfg)
            bad = drive_copy_problem(copy, out)
            if bad:
                raise RuntimeError(bad)
            from autoedit import qa_video
            # last gate: never send a sped-up, out-of-sync or frozen video (a planned still opener is not a freeze)
            probs = qa_video(copy, dmeta.get("expected_s"), still_until=dmeta.get("still_until") or 0.0)
            if probs:
                raise RuntimeError("QA failed before Metricool: " + "; ".join(probs))
            media, gate = link, cleared
            if gated:
                boundary = preview_delivery.release_boundary(cfg, sid, gate_card, out, private,
                                                             lambda: approved_now()[:4] == picked[:4])

                def gate() -> None:
                    boundary()
                    same_bytes(copy)
                media = preview_delivery.release_copy(cfg, sid, out, link, gate)
            entries = {}  # one unpublished entry per network, each with its own copy
            try:
                for n in networks:
                    info = build_info(cfg, {n: caps[n]}, media, when, tz)
                    gate()
                    entries[n] = metricool_draft(str(mc["brand_id"]), info, when.astimezone().isoformat(timespec="seconds"))
            except Exception:
                if entries:  # keep what was created so nothing is duplicated on a retry
                    con.execute("insert or replace into publish values (?, 'failed', ?, ?)", (sid, now, json.dumps(
                        {"captions": caps, "video": media, "metricool": entries, "partial": True})))
                    con.commit()
                raise
            notion = link_in_notion(brief, entries)
            res = {"plannerUrl": " · ".join(f"{NET_LABEL.get(n, n)} {r['plannerUrl']}" for n, r in entries.items()),
                   "notion": notion}
            meta = {"captions": caps, "video": media, "metricool": entries, "per_network": True, "networks": networks,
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
                 for_="creator", prod_status="In Metricool")
        except Exception as e:  # noqa: BLE001
            row = con.execute("select meta from publish where source_id = ?", (sid,)).fetchone()
            if isinstance(e, preview_delivery.ReleaseHeld) and not (json.loads((row or ["{}"])[0] or "{}")).get("metricool"):
                hold_release(cfg, con, sid, title or "", gate_card, str(e), True, now)
                continue
            prev = failed.get(sid) or {}
            fm = {"error": str(e)[-800:], "at": now, "tries": prev.get("tries", 1) + 1 if sid in failed else 1}
            row = con.execute("select meta from publish where source_id = ?", (sid,)).fetchone()
            if row and (json.loads(row[0] or "{}") or {}).get("metricool"):  # entries were created: keep them
                fm = {**json.loads(row[0]), **fm}
            con.execute("insert or replace into publish values (?, 'failed', ?, ?)", (sid, now, json.dumps(fm)))
            print(f"{sid}: FAILED {str(e)[-300:]}")
            if any(k in str(e) for k in RETRYABLE) and not fm.get("metricool"):
                last = fm["tries"] >= release_rules(cfg)["retry_tries"]
                if last:  # production gave up: blocked, with the reason on the card
                    blocked(cfg, sid, f"Not sent to Metricool after {fm['tries']} tries: " + (title or sid),
                            str(e)[-900:], card=card_for(con, sid), for_="reviewer",
                            unblock=f"tell {creator(cfg)}: production stopped retrying and the cause needs a look.")
                elif fm["tries"] == 1:  # logged once when it starts
                    emit(cfg, sid, "Held", (f"Not sent to Metricool after {fm['tries']} tries: " if last else
                                            "Not in Metricool yet, retrying: ") + (title or sid), str(e)[-900:]
                         + (f"\nProduction stopped retrying, so it's stuck. Please look into it and tell {creator(cfg)}." if last
                            else f"\nProduction tries again in {release_rules(cfg)['retry_gap_min']} minutes "
                                 f"(up to {release_rules(cfg)['retry_tries']} tries)."),
                         card=card_for(con, sid), status="Open" if last else "Done", for_="reviewer" if last else "creator",
                         prod_status="Held" if last else None)
            elif "QA failed" in str(e):
                blocked(cfg, sid, f"Not sent to Metricool: the render failed its playback checks: {title or sid}",
                        str(e)[-900:], card=card_for(con, sid), for_="reviewer",
                        unblock=f"tell {creator(cfg)}: the render or its checks need a fix.")
        con.commit()
    if common.one_pass(cfg):
        if common.post_mode(cfg):  # one instruction: nothing is asked of the creator
            batch_done(cfg, for_="reviewer", what="{n} release package(s) ready for posting instructions")
        else:
            batch_done(cfg, for_="creator", what="{n} release package(s) ready for your sign-off")
        print(f"PACKAGED={packages}")
    print(f"PUBLISHED={done}")


if __name__ == "__main__":
    main()

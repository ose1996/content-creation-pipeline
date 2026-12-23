"""Release: carry out a card's Schedule decision only when every check passes, one platform entry at a time.

Production schedules a post's Metricool entries only if, read by fixed code at that moment:
  - the card (Notion API, not a language model) says Publish decision = Schedule with the same Publish time production
    was given, its Script version is the rendered version and its Pre-edit review is Approved (a change request or a
    newer version blocks release)
  - the card's "Founder sign-off" section has the creator's line for THIS render, in the reviewer's fixed format
    `<creator> approved render v<N> · <file name> · Drive file ID <id>`, and no line contradicting it
  - the Drive file with that ID is the file in the ready folder, and its bytes (MD5 from Drive) are the render's
  - every selected platform entry in Metricool is there, for that one platform, still an unpublished draft (or, on a
    retry, already queued at exactly the approved time), with media byte-identical to the render (SHA-256) and the
    approved copy and title
  - the approved time is still ahead
Voiceover posts (engine/voiceover.py) have no script record: the voiceover's own render record stands in for it.
The take must still be on exactly the render in Metricool (version, file, SHA-256 of the local file), its by-ear
playback check must have passed, and the copy is the card's "Approved post copy" section, one block per platform:
  TikTok / Title: … / Caption: …      YouTube Shorts / Title: … / Description: … / Tags: a, b
All entries are checked before the first write. Each entry is then scheduled on its own and read back; the post counts
as scheduled only when every entry is verified queued at the approved time. Nothing here ever publishes immediately,
unschedules, moves a slot or touches a published post.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import secrets
import shutil
import sqlite3
import subprocess
import urllib.request
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import common
from zoneinfo import ZoneInfo

import notion_api
from publish import (DRIVE_ID_ATTR, LOOKUP_FAILED, PLANNER_LOOKBACK_DAYS, build_info, json_in, planner_day,
                     run_claude)

MC_READ = "mcp__metricool__getScheduledPosts"
MC_WRITE = "mcp__metricool__getScheduledPosts,mcp__metricool__updateScheduledPost"


# ---------- Metricool ----------
LIST_PROMPT = """Read-only. Call the Metricool tool getScheduledPosts once for brand {brand} from {start} to {end},
timezone {tz}. Reply with the tool's result copied exactly, character for character, and nothing else."""


def condense(raw: list) -> list:
    """Metricool posts → the fields production compares (parsed here, never summarized by a model)."""
    out = []
    for p in raw:
        st = {}
        for pr in p.get("providers") or []:
            s = str(pr.get("status") or "")
            if s == "AWAITING_CONFIRMATION" and str(pr.get("detailedStatus") or "").startswith("Published"):
                s = "PUBLISHED"
            st[pr.get("network")] = {"status": s, "url": pr.get("publicUrl")}
        tt, yt = p.get("tiktokData") or {}, p.get("youtubeData") or {}
        out.append({"uuid": str(p.get("uuid")), "id": p.get("id"), "date": (p.get("publicationDate") or {}).get("dateTime"),
                    "draft": bool(p.get("draft")), "autoPublish": p.get("autoPublish"), "networks": st,
                    "media": (p.get("media") or [None])[0], "media_all": p.get("media") or [],
                    "title": tt.get("title") or yt.get("title"),
                    "text": (p.get("text") or "")[:80], "full_text": p.get("text") or "",
                    "titles": {"tiktok": tt.get("title"), "youtube": yt.get("title")},
                    # as the planner holds them, None when it doesn't say (a release package compares these exactly)
                    "text_exact": p.get("text") if isinstance(p.get("text"), str) else None,
                    "tags": {"youtube": yt.get("tags") if isinstance(yt.get("tags"), list) else None},
                    # the two flags exactly as the planner gives them, None when it doesn't say true or false ("draft"
                    # above stays as it was for the older steps, which read a missing flag as false)
                    "flags": {k: p.get(k) if isinstance(p.get(k), bool) else None for k in ("draft", "autoPublish")}})
    return out


def read_planner(cfg: dict, days_ahead: int = 91) -> dict | None:
    """Every Metricool entry from PLANNER_LOOKBACK_DAYS back to days_ahead ahead, by uuid; None if unreadable."""
    mc = cfg["metricool"]
    common.tally("planner reads (model)")
    out = run_claude(LIST_PROMPT.format(brand=mc["brand_id"], tz=common.tz_name(cfg),
                                        start=planner_day(-PLANNER_LOOKBACK_DAYS), end=planner_day(days_ahead)),
                     tools=MC_READ, timeout=600)
    try:
        raw = json.loads(out[out.index("{"):out.rindex("}") + 1])["data"]
    except (ValueError, KeyError):
        common.tally("planner reads failed")
        return None
    return {p["uuid"]: p for p in condense(raw) if p.get("uuid")}


SCHEDULE_PROMPT = """In Metricool brand {brand} (timezone {tz}) call getScheduledPosts from {start} to {end} and find the
post whose uuid is "{uuid}". If getScheduledPosts is not available or returns an error, call no other tool and reply
LOOKUP_FAILED. If there is none, or it is already published, call no other tool and reply NOT_FOUND.
Otherwise call updateScheduledPost exactly once for it with its full original info unchanged (text, providers, media,
and the network data object of each network in providers, exactly as returned; leave out data objects of networks not
in providers, e.g. empty twitterData/instagramData), except: {change}. This change is pre-approved; don't ask.
Reply with only JSON: {{"uuid": "...", "id": "<new id>", "date": "<publicationDate.dateTime>", "draft": true|false}}"""


def placeholder(cfg: dict) -> datetime:
    """The date an unpublished draft carries until a real time is approved: never a chosen time."""
    return (datetime.now(ZoneInfo(tz_of(cfg))) + timedelta(days=common.release_rules(cfg)["placeholder_days"])).replace(
        hour=12, minute=0, second=0, microsecond=0, tzinfo=None)


def tz_of(cfg: dict) -> str:
    return common.tz_name(cfg)


def set_schedule(cfg: dict, uuid: str, when: datetime | None, only_if_draft: bool = False,
                 autopublish_off: bool = False) -> dict:
    """when (brand-local): schedule to publish then. None: an unpublished draft at the placeholder date (with
    autopublish_off, auto-publish is switched off too, e.g. when a scheduled post goes back to a draft)."""
    mc, tz = cfg["metricool"], tz_of(cfg)
    if when:
        change = (f'"draft": false, "autoPublish": true, publicationDate {{"dateTime": "{when:%Y-%m-%dT%H:%M:%S}", '
                  f'"timezone": "{tz}"}}')
    else:
        change = ('"draft": true, ' + ('"autoPublish": false, ' if autopublish_off else "")
                  + f'publicationDate {{"dateTime": "{placeholder(cfg):%Y-%m-%dT%H:%M:%S}", "timezone": "{tz}"}}')
    if only_if_draft:
        change += ". But if the post is not a draft (draft is not true), call no other tool and reply NOT_FOUND"
    common.tally("planner writes (model)")
    out = run_claude(SCHEDULE_PROMPT.format(brand=mc["brand_id"], tz=tz, uuid=uuid, change=change,
                                            start=planner_day(-PLANNER_LOOKBACK_DAYS), end=planner_day(91)),
                     tools=MC_WRITE, timeout=600)
    if LOOKUP_FAILED in out:
        print(f"metricool: could not read the planner for {uuid}; will retry")
        from logbook import trouble
        trouble(cfg, "metricool", "reading the Metricool planner", f"lookup of {uuid} failed")
        return {"status": "failed"}
    return {"status": "not_found"} if "NOT_FOUND" in out else dict(json_in(out), status="ok")


def media_sha256(url: str, cache: dict) -> str | None:
    if url not in cache:
        common.tally("media downloads")
        try:
            h = hashlib.sha256()
            with urllib.request.urlopen(url, timeout=300) as r:
                for chunk in iter(lambda: r.read(1 << 20), b""):
                    h.update(chunk)
            cache[url] = h.hexdigest()
        except Exception:  # noqa: BLE001
            common.tally("media downloads failed")
            cache[url] = None
    return cache[url]


# ---------- Drive ----------
def drive_check(cfg: dict, render: dict) -> str | None:
    """None if the Drive file with the render's ID is the ready-folder file and Drive reports the render's bytes."""
    common.tally("drive checks")
    why = _drive_check(cfg, render)
    if why:
        common.tally("drive checks failed")
    return why


def _drive_check(cfg: dict, render: dict) -> str | None:
    from common import ready_dir
    rdir = ready_dir(cfg)
    f = rdir / render["file"] if rdir and render.get("file") else None
    if not f or not f.exists():
        return f"the render {render.get('file')} is not in the Drive ready folder"
    r = subprocess.run(["xattr", "-p", DRIVE_ID_ATTR, str(f)], capture_output=True, text=True)
    if r.stdout.strip() != render.get("drive_id"):
        return f"the ready-folder file's Drive ID is {r.stdout.strip() or 'unknown'}, not {render.get('drive_id')}"
    remote, root = cfg["env"].get("RCLONE_REMOTE"), cfg["env"].get("DRIVE_ROOT")
    if not remote or not root:
        return "RCLONE_REMOTE / DRIVE_ROOT not set: can't ask Drive for the file's checksum"
    r = subprocess.run([shutil.which("rclone") or "/usr/local/bin/rclone", "md5sum", f"{remote}:{f.relative_to(root)}"],
                       capture_output=True, text=True, timeout=120)
    md5 = (r.stdout.split() or [""])[0]
    if r.returncode or not md5:
        return "couldn't read the file's checksum from Drive: " + (r.stderr or r.stdout)[-200:]
    if md5 != render.get("md5"):
        return f"Drive's copy has different bytes from the approved render (MD5 {md5[:12]}…, expected {render.get('md5', '')[:12]}…)"
    return None


# ---------- sign-off ----------
LINE = re.compile(r"^\s*(?P<who>.+?)\s+approved render v(?P<v>\d+)\s*·\s*(?P<file>[^·]+?)\s*·\s*Drive file ID\s+"
                  r"(?P<id>[A-Za-z0-9_-]{20,})\s*(?:·.*)?$")
SHARED = "on the shared Notion account"  # what a delegated line says of where it was given: never who typed it
FINAL_LINE = re.compile(r"^\s*(?P<who>.+?)\s+gives final sign-off for\s+(?P<for>.+?)\s+" + SHARED + r":\s+render v(?P<v>\d+)"
                        r"\s*·\s*(?P<file>[^·]+?)\s*·\s*Drive file ID\s+(?P<id>[A-Za-z0-9_-]{20,})\s*(?:·.*)?$")


def signoff_problem(cfg: dict, card_url: str, render: dict, lines: list[str] | None = None,
                    final: dict | None = None) -> str | None:
    """None if the card's Founder sign-off section holds the creator's exact line for this render and nothing that
    contradicts it. Older renders' lines are history and ignored; anything else about this render fails closed.
    lines: the section, when it's at hand already. final: a delegated package's sign-off policy (its "signoff"): then
    the exact line is the reviewer's final sign-off on the shared account (FINAL_LINE), and the creator's own exact lines
    for this render are history (they never count for such a package)."""
    who = cfg.get("speaker") or "the creator"
    lines = notion_api.section_lines(cfg, card_url, "Founder sign-off") if lines is None else lines
    if lines is None:
        return "the card has no \"Founder sign-off\" section"
    v, f, i = str(render.get("version")), render.get("file"), render.get("drive_id")
    exact, other = [], []
    for ln in (x.strip() for x in lines if x.strip()):
        m = LINE.match(ln) or (FINAL_LINE.match(ln) if final else None)
        about = (m and (m["v"] == v or m["file"] == f or m["id"] == i)) or (f and f in ln) or (i and i in ln)
        if not about:
            continue  # an earlier render, or not a sign-off line
        same = m and m["v"] == v and m["file"] == f and m["id"] == i
        if same and m.re is LINE and m["who"].strip() == who:
            if not final:  # with a delegated package, the creator's own line is history: never counted, never a conflict
                exact.append(ln)
        elif same and final and m.re is FINAL_LINE and (m["who"].strip(), m["for"].strip()) == (final.get("final"),
                                                                                                final.get("for")):
            exact.append(ln)
        else:
            other.append(ln)
    if other:
        return "the Founder sign-off section has a line about this render that doesn't match it exactly: " + other[0][:200]
    if not exact and final:
        return (f"no line \"{final.get('final')} gives final sign-off for {final.get('for')} {SHARED}: render v{v} · {f} · "
                f"Drive file ID {i}\" in the Founder sign-off section")
    if not exact:
        return (f"no line \"{who} approved render v{v} · {f} · Drive file ID {i}\" in the Founder sign-off section")
    return None


# ---------- voiceover posts ----------
COPY_HEAD = common.RELEASE_DEFAULTS["copy_heading"]  # the default; a profile's is copy_heading(cfg)


def copy_heading(cfg: dict | None) -> str:
    return common.release_rules(cfg)["copy_heading"]
NET_BY_NAME = {"tiktok": "tiktok", "youtube": "youtube", "youtube shorts": "youtube", "instagram": "instagram",
               "instagram reels": "instagram"}
FIELD = re.compile(r"^\s*[-•]?\s*(title|caption|text|description|tags)\s*:\s*(.*)$", re.I)


def card_copy(lines: list[str]) -> dict:
    """The card's "Approved post copy" lines → {net: {"title", "text" | "description", "tags"}}. A platform name on
    its own line starts its block; a line that isn't a field continues the caption or description above it."""
    out: dict = {}
    net, last = None, None
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        k = re.sub(r"[\s:]+$", "", s).lower()
        if k in NET_BY_NAME:
            net, last = NET_BY_NAME[k], None
            out.setdefault(net, {})
            continue
        m = FIELD.match(s)
        if net and m:
            f, v = m[1].lower(), m[2].strip()
            f = "text" if f == "caption" else f
            out[net][f] = [t.strip() for t in v.split(",") if t.strip()] if f == "tags" else v
            last = f if f in ("text", "description") else None
        elif net and last:
            out[net][last] += "\n" + s
    return out


FIELD_EXACT = re.compile(r"^[ \t]*[-•]?[ \t]*(title|caption|text|description|tags)[ \t]*:\s*(.*)$", re.I | re.S)


def card_copy_exact(lines: list[str]) -> dict:
    """card_copy for a release package (and a live highlight's plan copy): the same blocks and fields, but each value
    exactly as typed. Only the space between a field's name and its value is left out; spaces inside and at the end,
    line breaks within a block and blank lines between a caption's paragraphs are kept. Blank lines after a field's
    last paragraph only separate it from the next block. Tags are a list of words, as in card_copy."""
    out: dict = {}
    net, last, gap = None, None, []
    for ln in lines:
        s = ln.strip()
        if not s:
            gap.append(ln if last and out[net][last] else None)  # kept only if more of this caption follows
            continue
        k = re.sub(r"[\s:]+$", "", s).lower()
        if k in NET_BY_NAME:
            net, last, gap = NET_BY_NAME[k], None, []
            out.setdefault(net, {})
            continue
        m = FIELD_EXACT.match(ln)
        if net and m:
            f, v = m[1].lower(), m[2]
            f = "text" if f == "caption" else f
            out[net][f] = [t.strip() for t in v.split(",") if t.strip()] if f == "tags" else v
            last, gap = (f if f in ("text", "description") else None), []
        elif net and last:
            cur = out[net][last]
            out[net][last] = "\n".join([cur] + [g for g in gap if g is not None] + [ln]) if cur else ln
            gap = []
    return out


def copy_missing(copy: dict, nets: list[str], heading: str = COPY_HEAD) -> list[str]:
    miss = []
    for n in nets:
        c = copy.get(n) or {}
        need = ("title", "description") if n == "youtube" else (("title", "text") if n == "tiktok" else ("text",))
        gaps = [f for f in need if not c.get(f)]
        if gaps:
            miss.append(f"the card's \"{heading}\" has no {n} {' or '.join(gaps)}")
    return miss


def voiceover_draft(con: sqlite3.Connection, ref: str) -> dict | None:
    """The draft record of a voiceover post (its meta, output and title), or None for any other post."""
    try:
        r = con.execute("select output, meta, title from drafts where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        return None
    m = json.loads((r or [None])[1] or "{}") if r else {}
    return {**m, "output": r[0], "title": r[2]} if m.get("mode") == "voiceover" else None


def voiceover_problems(cfg: dict, ref: str, render: dict, vd: dict) -> list[str]:
    """The voiceover's own render record must be exactly the render in Metricool, and its playback check passed."""
    import voiceover
    from logbook import export_check, fingerprint, sha_problem
    v, f = render.get("version"), render.get("file")
    out = []
    cur = Path(vd.get("output") or "")
    if vd.get("version") != v or cur.name != f:
        out.append(f"the voiceover's current render is v{vd.get('version')} {cur.name or 'none'}, not the render in "
                   f"Metricool (v{v} {f})")
    t = voiceover.load(cfg)["takes"].get(ref)
    if not t:
        out.append("production has no voiceover record for this post")
    elif t.get("status") != "rendered" or t.get("version") != v or Path(t.get("output") or "").name != f:
        out.append(f"the voiceover record is {t.get('status')} v{t.get('version')} "
                   f"{Path(t.get('output') or '').name or 'no file'}, not the rendered v{v} {f}")
    if cur.is_file() and render.get("sha256") and fingerprint(cur)["sha256"] != render["sha256"]:
        out.append(f"the local file {cur.name} has changed since it went to Metricool (SHA-256 differs)")
    chk = export_check(cfg, ref, v)
    if chk is None:
        out.append(f"no playback check on record for render v{v}")
    elif chk.get("problems"):
        out.append("render v" + str(v) + " failed its playback check: " + "; ".join(chk["problems"])[:200])
    elif why := sha_problem(cfg, ref, v, render.get("sha256")):  # a pass of other bytes doesn't count
        out.append(why)
    return out


def local_change(cfg: dict, con: sqlite3.Connection, ref: str, render: dict) -> str | None:
    """Where exact exports are required (common.exact_export): why this Mac's copy of the render no longer matches what is being released. None
    when it matches, or isn't here (what goes out is the planner's copy, compared by SHA-256)."""
    from logbook import same_file_bytes
    if not common.exact_export(cfg):
        return None
    try:
        row = con.execute("select output from drafts where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        return None
    local = Path((row or [""])[0] or "")
    try:
        if local.name != render.get("file") or not local.is_file() \
                or same_file_bytes(local)["sha256"] == render.get("sha256"):
            return None
    except OSError as e:
        return f"{local.name} couldn't be read, so it can't be matched to the release ({e.strerror or e})"
    return f"the local file {local.name} has changed since its playback check"


# ---------- size label ----------
WEIGHT = re.compile(r"^\s*(\d{2,3}(?:\.\d)?)\s*(lbs?|kg)\s*·\s*([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\b", re.I)
SIZE_CONFLICT = "SIZE CONFLICT"


def size_problem(plan: dict, card: dict, who: str = "The creator") -> str | None:
    """A public post with a physique beat needs a size label with the creator's confirmed height and a shoot-day weight
    verified for the footage's capture date: from the card ("Shoot-day weight (confirmed)", e.g. "185 lb · Dec 9")
    or from a weight with its unit typed into the original clip's file name. The label in the render must show it."""
    op = plan.get("opener") or {}
    physique = bool(op.get("clips")) or any(b.get("shirtless") for b in plan.get("broll") or [])
    if not physique:
        return None
    if "weight_source" not in op:
        return "the physique beat was planned before size verification existed: re-render it to release"
    cap = op.get("captured")
    try:
        cap_d = datetime.fromisoformat(cap).date() if cap else None
    except ValueError:
        cap_d = None
    card_w = None
    if card.get("weight"):
        m = WEIGHT.match(card["weight"])
        if not m:
            return f"the card's Shoot-day weight \"{card['weight']}\" isn't in the form \"185 lb · Dec 9\""
        if not cap_d or (m.group(3).title(), int(m.group(4))) != (f"{cap_d:%b}", cap_d.day):
            return (f"the card's Shoot-day weight is for {m.group(3)} {m.group(4)}, but the physique footage was captured "
                    f"{cap_d:%b} {cap_d.day}" if cap_d else "the physique footage has no capture date")
        card_w = m.group(1)
    src = op.get("weight_source") or ""
    file_w = op.get("weight_lb") if src.startswith("file name") and "(no unit)" not in src and cap_d else None
    if card_w and file_w and float(card_w) != float(file_w):
        return (f"{SIZE_CONFLICT}: the card says {card_w} lb but the clip's {src} says {file_w} lb. {who} needs to say "
                "which is right; the physique beat can't be released until then")
    verified = card_w or file_w
    if not verified:
        return (f"no verified shoot-day weight for the physique beat: put {who}'s confirmed weight on the card "
                f"(\"Shoot-day weight (confirmed)\", e.g. \"185 lb · {cap_d:%b} {cap_d.day}\")" if cap_d else
                "no verified shoot-day weight and no capture date for the physique footage")
    if not op.get("weight_lb") or float(op["weight_lb"]) != float(verified):
        return (f"the render's size label shows {op.get('weight_lb') or 'no weight'}, but the verified shoot-day weight is "
                f"{verified} lb: it needs a re-render with the verified weight")
    if card.get("height") and norm(card["height"]) != norm(op.get("height")):
        return (f"the render's size label shows height {op.get('height') or 'none'}, but the card's confirmed height is "
                f"{card['height']}: it needs a re-render")
    if not card.get("height") and not op.get("height"):
        return "no confirmed height for the size label"
    return None


# ---------- the release ----------
def local_time(cfg: dict, s: str | None) -> datetime | None:
    """A Notion or Metricool time as naive brand-local time."""
    if not s:
        return None
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t.astimezone(ZoneInfo(tz_of(cfg))).replace(tzinfo=None) if t.tzinfo else t


def expected(cfg: dict, net: str, copy: dict) -> dict:
    """What the entry for one network must say: its approved text and title."""
    info = build_info(cfg, {net: copy}, "", datetime.now(), tz_of(cfg))
    return {"text": info.get("text") or "", "title": ((info.get("tiktokData") or info.get("youtubeData") or {}).get("title"))}


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def entry_problem(cfg: dict, net: str, e: dict, p: dict | None, render: dict, copy: dict, when: datetime,
                  cache: dict) -> tuple[str, str | None]:
    """('todo'|'done'|'bad', problem) for one platform entry as Metricool has it now."""
    if not p:
        return "bad", "not in the Metricool planner"
    nets = set(p.get("networks") or {})
    if net != "all" and nets != {net}:
        return "bad", f"the entry is for {', '.join(sorted(nets)) or 'no platform'}, expected only {net}"
    if any(str(s.get("status")).upper() == "PUBLISHED" for s in (p.get("networks") or {}).values()):
        return "bad", "already published"
    if len(p.get("media_all") or []) != 1 or media_sha256(p["media"], cache) != render.get("sha256"):
        return "bad", "its video is not byte-identical to the approved render"
    if net != "all":
        want = expected(cfg, net, copy.get(net) or {})
        if norm(p.get("full_text")) != norm(want["text"]):
            return "bad", "its text differs from the approved copy"
        if want["title"] is not None and norm((p.get("titles") or {}).get(net)) != norm(want["title"]):
            return "bad", "its title differs from the approved copy"
    if p.get("draft"):
        return "todo", None
    if local_time(cfg, p.get("date")) == when and p.get("autoPublish"):
        return "done", None  # queued at exactly the approved time already (a retry)
    return "bad", f"it is already scheduled for {p.get('date')}, not the approved time"


# ---------- editorial spacing ----------
def spacing_hours(cfg: dict | None) -> float:
    """A starting guideline between closely related posts on one platform, not a universal block (release.spacing_hours;
    0: no spacing check)."""
    return float(common.release_rules(cfg)["spacing_hours"] or 0)
SPACING_PREFIX = "SPACING"
TOPIC_PROMPT = """Two short videos from the same creator may go out close together on {net}. Compare their topics.
POST A (about to be scheduled): {a}
POST B (already scheduled or published nearby): {b}
They are "similar" if a viewer would see them as answering the same question with the same payoff. A different
title, different footage or a different exercise by itself does NOT make the angle distinct. They are "distinct" only
if each answers a genuinely different viewer question with a different payoff (they may share a broad pillar).
If you can't tell from what's given, say "ambiguous". Reply with only JSON:
{{"verdict": "distinct|similar|ambiguous", "why": "one short sentence naming each post's question"}}"""


def topic_of(con: sqlite3.Connection, uuid: str, post: dict | None = None, ref: str | None = None) -> str:
    """What a post is about: its approved plan when production made it, else what Metricool shows."""
    if not ref:
        for r, m in con.execute("select source_id, meta from publish").fetchall() \
                if con.execute("select name from sqlite_master where name='publish'").fetchone() else []:
            ents = (json.loads(m or "{}").get("metricool") or {})
            if any(str((e or {}).get("uuid")) == uuid for e in (ents.values() if isinstance(ents, dict) else [])
                   if isinstance(e, dict)) or str(ents.get("uuid")) == uuid:
                ref = r
                break
    row = con.execute("select plan from scripts where source_id = ?", (ref,)).fetchone() if ref else None
    if not row and ref and voiceover_draft(con, ref):  # a voiceover post: its card title and what Metricool shows
        post = post or {}
        return (f"title \"{voiceover_draft(con, ref).get('title') or ''}\"; "
                f"caption: {(post.get('full_text') or '')[:400]}")
    if row:
        pl = json.loads(row[0] or "{}")
        pay = pl.get("payoff_lands") or {}
        return (f"title \"{pl.get('title')}\"; takeaway: {pl.get('takeaway') or '-'}; promise: {pay.get('promise') or '-'}; "
                f"payoff: {pay.get('quote') or pay.get('visual') or '-'}")
    post = post or {}
    return f"title \"{post.get('title') or ''}\"; caption: {(post.get('full_text') or '')[:400]}"


def compare_topics(cfg: dict, net: str, a: str, b: str) -> dict:
    try:
        v = json_in(run_claude(TOPIC_PROMPT.format(net=net, a=a, b=b), timeout=300))
    except Exception as e:  # noqa: BLE001
        return {"verdict": "ambiguous", "why": f"couldn't compare ({str(e)[-120:]})"}
    return v if v.get("verdict") in ("distinct", "similar", "ambiguous") else {"verdict": "ambiguous", "why": str(v)[:200]}


def neighbours(cfg: dict, posts: dict, net: str, when: datetime, own: set) -> list[tuple[dict, float]]:
    """The post just before and just after `when` on this platform (scheduled or published, never drafts), each with
    its gap in hours, when that gap is under spacing_hours(cfg). A post in between always counts as separating them."""
    timeline = []
    for u, p in posts.items():
        t = local_time(cfg, p.get("date"))
        if u in own or p.get("draft") or not t or net not in (p.get("networks") or {}):
            continue
        timeline.append((t, p))
    before = max((x for x in timeline if x[0] < when), key=lambda x: x[0], default=None)
    after = min((x for x in timeline if x[0] >= when), key=lambda x: x[0], default=None)
    return [(p, abs((t - when).total_seconds()) / 3600) for t, p in (x for x in (before, after) if x)
            if abs((t - when).total_seconds()) < spacing_hours(cfg) * 3600]


def spacing_check(cfg: dict, con: sqlite3.Connection, ref: str, ents: dict, posts: dict, when: datetime,
                  meta: dict, compare=compare_topics) -> dict:
    """{"sig": what was compared, "matches": [...]}: neighbours within spacing_hours on the same platform whose topic is
    similar or unclear. Verdicts are cached per pair, so a waiting post doesn't ask the model every sync."""
    own = {str(e["uuid"]) for e in ents.values()}
    pairs = [(n, p, gap) for n in ents if n != "all" for p, gap in neighbours(cfg, posts, n, when, own)]
    sig = f"{when:%Y-%m-%dT%H:%M}|" + ",".join(sorted(f"{n}:{p['uuid']}" for n, p, _ in pairs))
    cache = meta.setdefault("spacing_verdicts", {})
    mine = topic_of(con, "", ref=ref)
    matches = []
    for n, p, gap in pairs:
        k = f"{n}:{p['uuid']}"
        if k not in cache:
            cache[k] = compare(cfg, n, mine, topic_of(con, str(p["uuid"]), p))
        v = cache[k]
        if v.get("verdict") != "distinct":
            matches.append({"net": n, "uuid": p["uuid"], "title": p.get("title") or (p.get("full_text") or "")[:60],
                            "date": p.get("date"), "gap_h": round(gap, 1), "verdict": v.get("verdict"),
                            "why": v.get("why")})
    return {"sig": sig, "matches": matches}


def release(cfg: dict, con: sqlite3.Connection, ref: str, card_url: str, d: dict, meta: dict,
            planner=read_planner, schedule=set_schedule, compare=compare_topics) -> dict:
    """Check everything, then schedule each entry and read it back. Returns
    {"state": "scheduled" | "blocked" | "partial" | "expired" | "spacing", "problems": [...], "nets": {net: status},
    "when": dt, "spacing": {...} when a closely related post is too near on a platform}, or "held" with nothing read
    or written when the post carries a release package that production no longer routes as one (logbook.package_held:
    a package is only ever released by release_package)."""
    from logbook import package_held, render_record, sha_problem
    if package_held(cfg, con, ref, meta):
        return {"state": "held", "problems": [], "nets": {}, "when": None}
    problems: list[str] = []
    render = dict(meta.get("render") or {})
    if not render.get("sha256") or not render.get("drive_id"):  # recorded before Dec 10: fill in from the files
        render = {**render_record(cfg, con, ref, meta.get("video")), **{k: v for k, v in render.items() if v}}
        meta["render"] = render
    when = local_time(cfg, d.get("date:Publish time:start"))
    res = {"state": "blocked", "problems": problems, "nets": {}, "when": when}
    vd = voiceover_draft(con, ref)
    vo_copy: dict = {}
    try:  # the card, read by code
        c = notion_api.card(cfg, card_url)
        if c["archived"]:
            problems.append("the card is archived")
        if c["decision"] != "Schedule":
            problems.append(f"the card's Publish decision is {c['decision'] or 'empty'}, not Schedule")
        if local_time(cfg, c["publish_time"]) != when or not when:
            problems.append(f"the card's Publish time ({c['publish_time'] or 'empty'}) doesn't match the one production read")
        if c["script_version"] != render.get("version"):
            problems.append(f"the card is on script {c['script_version_text'] or 'no version'}, but the render is "
                            f"v{render.get('version')}")
        elif c["review"] != "Approved":
            problems.append(f"Pre-edit review of v{render.get('version')} is {c['review'] or 'empty'}, not Approved")
        if not problems:
            sp = signoff_problem(cfg, card_url, render)
            if sp:
                problems.append(sp)
        if not vd:  # a voiceover's label was checked against the confirmed measurements when it rendered
            row0 = con.execute("select plan from scripts where source_id = ?", (ref,)).fetchone()
            zp = size_problem(json.loads((row0 or ["{}"])[0] or "{}"), c, common.creator(cfg))
            if zp:
                problems.append(zp)
        if vd:  # the per-platform copy approved on the card, read by code
            lines = notion_api.section_lines(cfg, card_url, copy_heading(cfg))
            if lines is None:
                problems.append(f"the card has no \"{copy_heading(cfg)}\" section")
            else:
                vo_copy = card_copy(lines)
                nets = meta.get("networks") or [n for n in (meta.get("metricool") or {}) if meta.get("per_network")]
                problems += copy_missing(vo_copy, nets, copy_heading(cfg))
                from publish import copy_problems
                problems += copy_problems(cfg, {n: vo_copy[n] for n in nets if n in vo_copy})
    except notion_api.NotionError as e:
        problems.append(f"couldn't read the card directly from Notion ({str(e)[:200]})")
    if vd:  # the voiceover's own render record stands in for a script record
        problems += voiceover_problems(cfg, ref, render, vd)
        copy = vo_copy
    else:
        row = con.execute("select version, status, plan from scripts where source_id = ?", (ref,)).fetchone()
        if not row or row[0] != render.get("version") or row[1] != "rendered":
            problems.append(f"production's script record is {('v' + str(row[0]) + ' ' + row[1]) if row else 'missing'}, "
                            f"not the rendered v{render.get('version')}")
        copy = (json.loads(row[2] or "{}").get("copy") if row else None) or {}
        nets = meta.get("networks") or [n for n in (meta.get("metricool") or {}) if meta.get("per_network")]
        if nets and not all(copy.get(n) for n in nets):  # no copy in the script: the reviewer's copy on the card
            try:
                lines = notion_api.section_lines(cfg, card_url, copy_heading(cfg))
            except notion_api.NotionError as e:
                lines = None
                problems.append(f"couldn't read the card's \"{copy_heading(cfg)}\" ({str(e)[:120]})")
            if lines is None:
                problems.append(f"no approved post copy: the script has none and the card has no \"{copy_heading(cfg)}\" section")
            else:
                copy = card_copy(lines)
                problems += copy_missing(copy, nets, copy_heading(cfg))
    if render.get("superseded"):
        problems.append(f"render v{render.get('version')} was superseded by a change request")
    if not render.get("sha256"):
        problems.append("the render file isn't on this Mac, so its fingerprint can't be checked")
    if not problems:
        dp = drive_check(cfg, render)
        if dp:
            problems.append(dp)
    lead = common.release_rules(cfg)["min_lead_min"]
    if when and when <= datetime.now(ZoneInfo(tz_of(cfg))).replace(tzinfo=None) + timedelta(minutes=lead):
        res["state"] = "expired"
        problems.append(f"the approved time {when:%a %b %d %I:%M %p} has passed or is under {lead:g} "
                        "minutes away")
    if problems:
        return res
    ents = {n: e for n, e in ((meta.get("metricool") or {}).items() if meta.get("per_network")
                              else [("all", meta.get("metricool") or {})]) if e.get("uuid")}
    if not ents:
        problems.append("production has no Metricool entries recorded for this post")
        return res
    posts = planner(cfg)
    if posts is None:
        problems.append("couldn't read the Metricool planner")
        return res
    cache: dict = {}
    plan = {n: entry_problem(cfg, n, e, posts.get(str(e["uuid"])), render, copy, when, cache) for n, e in ents.items()}
    bad = {n: why for n, (state, why) in plan.items() if state == "bad"}
    if bad:  # preflight: nothing is written unless every entry passes
        problems += [f"{n}: {why}" for n, why in bad.items()]
        return res

    def unproven() -> str | None:  # the evidence for exactly the released bytes, and the file here, read fresh
        return (sha_problem(cfg, ref, render.get("version"), render.get("sha256"))
                or local_change(cfg, con, ref, render))
    todo = [n for n, (state, _) in plan.items() if state == "todo"]
    if todo and (why := unproven()):  # entries already queued are only confirmed; nothing new goes out
        problems.append(why)
        return res
    # Editorial spacing between related posts; a profile can exempt voiceovers (voiceover.release.skip_spacing)
    skip = vd and ((cfg.get("voiceover") or {}).get("release") or {}).get("skip_spacing")
    sp = {"sig": "", "matches": []} if skip else spacing_check(cfg, con, ref, ents, posts, when, meta, compare)
    if sp["matches"] and meta.get("spacing_ok") != sp["sig"]:  # editorial call: the reviewer clears it or picks another time
        res.update(state="spacing", spacing=sp)
        problems += [f"{SPACING_PREFIX}: {m['net']}: \"{m['title']}\" is {m['gap_h']} h away ({m['date']}), "
                     f"topic {m['verdict']}: {m['why']}" for m in sp["matches"]]
        return res
    media = {n: posts[str(e["uuid"])]["media"] for n, e in ents.items()}
    for i, n in enumerate(todo):
        if why := unproven():  # again right before each write
            problems.append(f"{n}: right before scheduling it, {why}")
            if not i:
                return res
            break
        schedule(cfg, str(ents[n]["uuid"]), when, only_if_draft=True)
    after = planner(cfg) or {}
    for n, e in ents.items():  # read back: queued at the approved time, same video, same copy
        p = after.get(str(e["uuid"]))
        ok = (p and not p.get("draft") and p.get("autoPublish") and local_time(cfg, p.get("date")) == when
              and p.get("media") == media[n]
              and (n == "all" or norm(p.get("full_text")) == norm(expected(cfg, n, copy.get(n) or {})["text"])))
        res["nets"][n] = "queued" if ok else ("draft" if p and p.get("draft") else "not verified")
    res["state"] = "scheduled" if all(s == "queued" for s in res["nets"].values()) else "partial"
    if res["state"] == "partial":
        problems += [f"{n}: {s}" for n, s in res["nets"].items() if s != "queued"]
    return res


# ---------- release packages: live highlights with the production review (pipeline.json production_review) ----------
#
# One package per finished render: the exact file (Drive ID, SHA-256), each platform's copy as typed, and the time. Its
# digest covers all of that, and the creator's sign-off names the digest: anything that changes afterwards is another
# package and needs its own sign-off. Nothing is shared by link and nothing goes to the planner before that.
#
# The planner is used through a trusted adapter only, never through a model. `deterministic = True` alone is not enough:
# the adapter has to declare this exact versioned contract (class or instance attributes, read without calling anything):
#   contract = PLANNER_CONTRACT         deterministic = True         guarantees = PLANNER_GUARANTEES, exactly
# and four calls:
#   read(cfg) → {"contract": PLANNER_CONTRACT, "complete": True, "brand": <metricool.brand_id>, "timezone": <its tz>,
#       "entries": {uuid: entry}}: every entry of that one brand, never a page of them. Each entry is as condense() gives it
#       plus "version" (an opaque revision that changes whenever anything in the entry changes) and "media_sha256" (the
#       SHA-256 of the video bytes the planner itself holds). Anything else (a partial, truncated or other brand's read, an
#       entry without a version) is unreadable, never "nothing there".
#   create(cfg, op, info, media) → {"op": op, "uuid": ...}: one unpublished draft, auto-publish off, with build_info()'s
#       fields and, as its video, the exact bytes of media["path"] (media["sha256"], media["size"]) ingested privately:
#       info["media"] is empty and nothing is shared by link. The same op never makes a second entry.
#   lookup(cfg, op) → {"op": op, "authoritative": True, "uuids": [...]}: every entry that op ever made, from the planner's
#       own record of the operation (never a match by copy, file or time).
#   schedule(cfg, uuid, when, expected) → {"uuid": uuid, "result": "applied" | "stale"}: queues the entry at this
#       planner-local time in one atomic step only if it is still exactly expected["version"] (the snapshot production
#       verified, expected["entry"]) and an unpublished draft; otherwise "stale", and nothing is changed.
# An exception, a timeout or any other answer from create or schedule is an unknown outcome, never a failure: nothing is
# sent again for it (see release_package).
#
# None is installed: Metricool is only reachable through a model connection here, and that connection can't give these
# guarantees (no operation lookup, no conditional schedule, no private byte upload). Until an adapter can, a signed-off
# package stops with that reason and nothing is written.
#
# Ahead of choosing an adapter at all there is a separate write gate, off by default: the profile has to set
# production_review.package_writes to true AND pass common.readiness() (checked offline, again right before every write).
# While the gate is shut no adapter is chosen or called (no read, create or schedule), even when one is installed.
PLANNER = None
PLANNER_CONTRACT = "osefit.planner-adapter/2"
PLANNER_GUARANTEES = frozenset({
    "complete_reads",        # read() is the brand's whole planner or nothing, in the brand's own timezone
    "private_exact_bytes",   # create() ingests the file's own bytes without a public link; entries hash what is held
    "idempotent_create",     # the same op never makes a second entry
    "operation_lookup",      # lookup() says authoritatively which entries an op made
    "conditional_schedule",  # schedule() applies atomically only to the exact verified unpublished snapshot
    "no_model_transport",    # no language model between production and the planner
    "no_public_sharing",     # nothing is shared by link or made public before it is published
})
PLANNER_CALLS = ("read", "create", "lookup", "schedule")
NO_PLANNER = ("production has no code-only access to the Metricool planner, so it can't verify or schedule this package; a "
              "model-run connection isn't used for it")
PLANNER_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,99}")  # an entry's uuid as production records and reports it
HUMAN = "held for a person to check"


def contract_problem(adapter) -> str | None:
    """Why this adapter can't be trusted with a release package, or None. Only its declarations are looked at (statically:
    no property, __getattr__ or call runs); the reason names the contract's own terms, never a value from the adapter."""
    if adapter is None:
        return "no planner adapter is installed"
    try:
        def declared(name):
            return inspect.getattr_static(adapter, name)
        try:
            contract = declared("contract")
        except AttributeError:
            contract = None
        if type(contract) is not str or contract != PLANNER_CONTRACT:
            return f"the adapter doesn't declare the planner contract {PLANNER_CONTRACT}"
        try:
            det = declared("deterministic")
        except AttributeError:
            det = None
        if det is not True:
            return "the adapter doesn't declare itself deterministic"
        try:
            g = declared("guarantees")
        except AttributeError:
            return "the adapter declares no guarantees"
        if type(g) not in (frozenset, set, tuple, list) or any(type(x) is not str for x in g):
            return "the adapter's guarantees aren't a set of names"
        missing = sorted(PLANNER_GUARANTEES - set(g))
        if missing:
            return "the adapter doesn't guarantee " + ", ".join(missing)
        if set(g) - PLANNER_GUARANTEES:
            return f"the adapter declares guarantees {PLANNER_CONTRACT} doesn't define"
        for name in PLANNER_CALLS:
            try:
                if not callable(declared(name)):
                    return f"the adapter's {name} isn't callable"
            except AttributeError:
                return f"the adapter has no {name}"
    except Exception:  # noqa: BLE001  (a declaration that can't even be looked at is not a contract)
        return "the adapter's contract couldn't be read"
    return None


def planner_snapshot(cfg: dict, got) -> dict | None:
    """The entries of a complete read under the contract, {uuid: entry}; None when the read isn't one (another contract,
    a partial or truncated read, another brand or timezone, an entry without its uuid, version or a malformed one)."""
    try:
        if not isinstance(got, dict) or got.get("contract") != PLANNER_CONTRACT or got.get("complete") is not True:
            return None
        brand = ((cfg.get("metricool") or {}).get("brand_id"))
        if brand in (None, "") or str(got.get("brand")) != str(brand) or got.get("timezone") != tz_of(cfg):
            return None
        ents = got.get("entries")
        if not isinstance(ents, dict):
            return None
        for k, e in ents.items():
            if not (isinstance(k, str) and PLANNER_ID.fullmatch(k) and isinstance(e, dict) and e.get("uuid") == k
                    and isinstance(e.get("version"), str) and e["version"]) or not scheduling_ok(e):
                return None
        return ents
    except Exception:  # noqa: BLE001
        return None


PLANNER_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?")
PLANNER_NET = re.compile(r"[a-z][a-z0-9_]{0,31}")  # a platform as production names it: lower case, nothing around it


def _time_ok(s) -> bool:
    """A real date AND time of day, written out in full (a date alone, or a date with its time missing, is not one)."""
    try:
        return (isinstance(s, str) and bool(PLANNER_TIME.fullmatch(s))
                and bool(datetime.fromisoformat(s.replace("Z", "+00:00"))))
    except ValueError:
        return False


def scheduling_ok(e: dict) -> bool:
    """Whether an entry says plainly where and when it goes out, as condense() gives it: its platforms (a mapping, at
    least one, each named canonically: lower case with no spaces, so "TikTok" or "tiktok " never hides an entry from
    spacing on "tiktok"), whether it is a draft (true or false, never text or a number), its two flags each true, false
    or not given (never contradicting the draft field), and its time (a full date and time of day, never a date alone;
    required unless it is a draft).
    Spacing reads every entry by these fields, so one that can't be read this way makes the whole read unreadable: a
    neighbour is never left out of spacing because its fields were missing or malformed."""
    nets = e.get("networks")
    if not isinstance(nets, dict) or not nets or not all(isinstance(n, str) and PLANNER_NET.fullmatch(n)
                                                          and isinstance(v, dict) for n, v in nets.items()):
        return False
    draft, fl = e.get("draft"), e.get("flags")
    if type(draft) is not bool or not isinstance(fl, dict):
        return False
    if any(fl.get(k) is not None and type(fl.get(k)) is not bool for k in ("draft", "autoPublish")):
        return False
    if type(fl.get("draft")) is bool and fl["draft"] != draft:
        return False
    if e.get("autoPublish") is not None and type(e.get("autoPublish")) is not bool:
        return False
    return _time_ok(e.get("date")) if (e.get("date") is not None or not draft) else True


def neighbour_problem(posts: dict, own: set, nets: list[str]) -> str | None:
    """Why spacing can't be judged on this read, or None: an entry other than the package's own whose platforms aren't
    named canonically (it can't be placed on one), or one on the package's platforms that doesn't say whether it is a
    draft (its flag unknown) or, when it isn't one, its full date and time. Only its UUID is named."""
    for u, p in sorted(posts.items()):
        if u in own:
            continue
        pn = p.get("networks")
        if not isinstance(pn, dict) or not all(isinstance(x, str) and PLANNER_NET.fullmatch(x) for x in pn):
            return (f"the planner doesn't name entry {u}'s platforms plainly, so the spacing around this time can't be "
                    "checked")
        if not set(pn) & set(nets):
            continue
        if type((p.get("flags") or {}).get("draft")) is not bool:
            return (f"the planner doesn't say whether entry {u} on the same platform is a draft, so the spacing around this "
                    "time can't be checked")
        if not p.get("draft") and not _time_ok(p.get("date")):
            return (f"the planner doesn't give entry {u} on the same platform a full date and time, so the spacing around "
                    "this time can't be checked")
    return None


WRITES_OFF = ("release package writes are off for this profile (production_review.package_writes isn't true), so nothing "
              "goes to the planner")
NOT_READY = "this profile isn't ready to release packages: "
UNCHECKED = ("none of this package's checks were made (not the card's decision, approval, sign-off or release "
             "authorization), because whose words count can't be read from the profile: ")


def package_write_problems(cfg: dict) -> list[str]:
    """The package write gate: [] only when the profile turned package writes on and passes readiness now. Never raises
    and never opens on an error: a profile it can't read is shut, by field name (common.readiness)."""
    try:
        if common.modes_conflict(cfg):
            return [common.MODES_CONFLICT]
        if not common.package_writes_on(cfg):
            return [WRITES_OFF]
        why = common.readiness(cfg)
    except Exception:  # noqa: BLE001  (readiness itself never raises; this is the last guard)
        why = ["readiness couldn't be checked"]
    return [NOT_READY + "; ".join(why)] if why else []


def slot_problem(cfg: dict, raw: str | None) -> str | None:
    """Why a card's Publish time isn't one exact moment in the planner's timezone, or None."""
    if not raw:
        return "the card has no Publish time"
    if "T" not in raw:
        return f"the card's Publish time ({raw}) has no time of day"
    tz, wall = ZoneInfo(tz_of(cfg)), local_time(cfg, raw)
    if wall.replace(tzinfo=tz).astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != wall:
        return f"{wall:%a %b %d %I:%M %p} doesn't exist in {tz_of(cfg)}: the clocks go forward over it. Pick another time"
    if wall.replace(tzinfo=tz, fold=0).utcoffset() != wall.replace(tzinfo=tz, fold=1).utcoffset():
        return (f"{wall:%a %b %d %I:%M %p} happens twice in {tz_of(cfg)} (the clocks go back) and the planner can't tell which "
                "one is meant. Pick another time")
    return None


def make_package(cfg: dict, ref: str, render: dict, nets: list[str], copy: dict, slot: str) -> dict:
    """render: {"version", "file", "drive_id", "sha256", "md5", "link"}; slot: planner-local, to the minute."""
    pol = common.signoff_policy(cfg)  # only a delegated profile's packages carry one: the default package is unchanged
    mode = common.release_mode(cfg)  # only an automatic-release profile's packages carry one (OF-007)
    post = common.post_mode(cfg)  # only a single-instruction profile's new packages carry one
    pk = {"ref": ref, **{k: render.get(k) for k in ("version", "file", "drive_id", "sha256", "md5", "link")},
          "networks": sorted(nets), "copy": {n: copy[n] for n in sorted(nets)}, "slot": slot, "timezone": tz_of(cfg),
          **({"signoff": pol} if pol else {}), **({"release": mode} if mode else {}),
          **({"post": post} if post else {})}
    return {**pk, "digest": common.digest(pk)}


def package_line(cfg: dict, pk: dict) -> str:
    """The exact line that signs off this package: the creator's own, or for a delegated package (its "signoff") the
    reviewer's final sign-off on the shared account, which says where it was given and claims no one's authorship."""
    pol = pk.get("signoff")
    if pol:
        return (f"{pol['final']} gives final sign-off for {pol['for']} {SHARED}: render v{pk['version']} · {pk['file']} · "
                f"Drive file ID {pk['drive_id']} · package {pk['digest'][:12]}")
    return (f"{cfg.get('speaker') or 'the creator'} approved render v{pk['version']} · {pk['file']} · Drive file ID "
            f"{pk['drive_id']} · package {pk['digest'][:12]}")


def post_line(cfg: dict, pk: dict) -> str:
    """The one exact instruction that posts a single-instruction package: the whole package ID, so it fits no other."""
    return f"{pk['signoff']['final']} post {pk['digest']}"


def posting_heading(pk: dict) -> str:
    """The card section a single-instruction package is posted from, named for who gives the instruction."""
    return f"{pk['signoff']['final']} posting"


def heading_places(top: list[dict], name: str) -> list[int]:
    """Where the page's own blocks hold a heading of this name, at any level (case, spacing and a colon ignored)."""
    return [i for i, b in enumerate(top) if b.get("type") in notion_api.HEADINGS
            and norm(notion_api.block_text(b)).lower().rstrip(":") == name.lower()]


def package_blocks(cfg: dict, pk: dict, checks: str, replaces: str | None) -> list[dict]:
    """The package as it stands on the card. The copy and the sign-off line are quotes under a top-level heading, so
    nothing production writes here is ever read as approved copy or as a sign-off."""
    from publish import NET_LABEL
    when, pol = datetime.fromisoformat(pk["slot"]).replace(tzinfo=ZoneInfo(pk["timezone"])), pk.get("signoff")
    one = pk.get("post") == common.ONE_INSTRUCTION

    def b(t, text):
        return {"object": "block", "type": t, t: {"rich_text": notion_api.rt(text)}}
    out = [b("heading_1", f"Release package v{pk['version']} · {pk['digest'][:12]}"),
           b("paragraph", f"For {pol['final'] if pol else common.creator(cfg)}: this is exactly what would go out. If the "
                          "video, any copy or the time changes, a new package is made and needs a new "
                          + ("posting instruction." if one else "sign-off.")
                          + (f" Replaces package {replaces}." if replaces else "")),
           b("bulleted_list_item", f"Private preview (not shared by link): {pk['link']}"),
           b("bulleted_list_item", f"File: {pk['file']} · Drive file ID {pk['drive_id']} · SHA-256 {pk['sha256']}"),
           b("bulleted_list_item", f"Render v{pk['version']} · {checks}"),
           b("bulleted_list_item", f"Goes out: {when:%a %b %d %Y, %I:%M %p %Z} ({pk['timezone']}) on "
                                   + ", ".join(NET_LABEL.get(n, n) for n in pk["networks"]))]
    if pk.get("release") == common.AUTOMATIC:
        out.append(b("bulleted_list_item", ONE_WORDING if one else AUTO_WORDING))
    for n in pk["networks"]:
        c = pk["copy"][n]
        out.append(b("heading_2", f"Copy for {NET_LABEL.get(n, n)}, as approved"))
        out += [b("quote", f"{k.capitalize()}: {', '.join(v) if isinstance(v, list) else v}")
                for k in ("title", "text", "description", "tags") if (v := c.get(k))]
    if one:
        how = (f"To post this exact package, {pol['final']} gives this one instruction: type the line below as one "
               f"ordinary paragraph, alone under the heading \"{posting_heading(pk)}\" on this card, replacing any earlier "
               f"instruction there, from the Notion account shared with {pol['for']} (Notion shows only that shared "
               "account, never who typed it). Type it at least a minute "
               "after this package appears. No other approval or release line is needed. Publish decision Schedule picks "
               "the slot and platforms above; Hold, Bank or a change request still stops it.")
        return out + [b("heading_2", "To post"), b("paragraph", how), b("quote", post_line(cfg, pk))]
    how = (f"{pol['final']} types both lines under the heading \"Founder sign-off\" on this card, from the Notion account "
           f"shared with {pol['for']} (Notion shows only that shared account, never who typed them): the first is the final "
           "sign-off of this exact package, the second authorizes its release." if pol else
           f"{common.creator(cfg)} types both lines under the heading \"Founder sign-off\" on this card, from their own "
           "Notion account: the first signs off this exact package, the second authorizes its release.")
    return out + [b("heading_2", "To sign off and release"),
                  b("paragraph", how + " Then the Publish decision Schedule releases it:"),
                  b("quote", package_line(cfg, pk)), b("quote", release_line(cfg, pk))]


AUTO_WORDING = ("Automatic release: once this package is signed off, its release authorized and the Publish decision is "
                "Schedule, production itself copies this exact file to a new Google Drive folder, shares only that copy "
                "as anyone with the link can view, and schedules one Metricool entry per platform to publish at the time "
                "above. Nobody schedules it by hand. Production tries once, never retries, moves or deletes anything, and "
                "leaves anything unclear for a person to reconcile.")


ONE_WORDING = ("Automatic release: once the one posting instruction below is given for this package and the Publish "
               "decision is Schedule, production itself copies this exact file to a new Google Drive folder, shares only "
               "that copy as anyone with the link can view, and schedules one Metricool entry per platform to publish at "
               "the time above. Nobody schedules it by hand. Production sends each entry once, moves or deletes nothing, "
               "and leaves anything unclear for a person to reconcile.")


def release_line(cfg: dict, pk: dict) -> str:
    pol, what = pk.get("signoff"), "automatic release" if pk.get("release") == common.AUTOMATIC else "release"
    if pol:
        return f"{pol['final']} authorizes {what} of package {pk['digest'][:12]} for {pol['for']} {SHARED}"
    return f"{cfg.get('speaker') or 'the creator'} authorizes {what} of package {pk['digest'][:12]}"


def _when(t: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")) if t else None
    except ValueError:
        return None


def _raw(b: dict) -> str:
    """A block's text exactly as it stands: spaces and line breaks kept (block_text folds them)."""
    return "".join(x.get("plain_text") if isinstance(x.get("plain_text"), str) else (x.get("text") or {}).get("content", "")
                   for x in (b.get(b.get("type")) or {}).get("rich_text") or [])


def _link_problem(b: dict, preview: str | None) -> str | None:
    """Production writes the package as plain text, without links. The only link allowed is the private preview's own
    address linked to itself (Notion may do that); a mention, or a link that goes anywhere else, isn't what was signed."""
    for x in (b.get(b.get("type")) or {}).get("rich_text") or []:
        if x.get("type") not in (None, "text"):
            return f"it holds a {x.get('type')} that production didn't write"
        targets = {t for t in (x.get("href"), ((x.get("text") or {}).get("link") or {}).get("url")) if t}
        shown = x.get("plain_text") if isinstance(x.get("plain_text"), str) else (x.get("text") or {}).get("content")
        if targets and not (preview and targets == {preview} and shown == preview):
            return "it links to " + ", ".join(sorted(targets))[:200]
    return None


def package_display_problem(cfg: dict, top: list[dict], pk: dict, view: dict | None) -> tuple[str | None, dict | None]:
    """(why not, its heading): the package must stand on the card exactly as production put it there (package_blocks(),
    from the package and how it was shown), so what the creator signs is what goes out: its preview and where every link
    goes, the file's identity, each platform's copy and the time. Its heading appears once; every block of it follows in
    order, with the same type and text, no link elsewhere and nothing nested inside. Up to the next top-level heading only
    other sections may follow (each under a heading of its own); none of them repeats a part of the package. Sections
    elsewhere on the card, older packages included, are left alone."""
    if not isinstance(view, dict) or "checks" not in view:
        return "how this package was shown on the card isn't on record, so the card can't be compared with it", None
    want = package_blocks(cfg, pk, view["checks"], view.get("replaces"))
    head = notion_api.sent_text(want[0])
    at = [i for i, b in enumerate(top) if str(b.get("type", "")).startswith("heading") and notion_api.block_text(b) == head]
    if not at:
        return "this package isn't on the card (its heading is missing), so a sign-off can't be matched to it", None
    if len(at) > 1:
        return f"the package heading \"{head}\" is on the card {len(at)} times: it must be there once", None
    i = at[0]
    sent = [(w["type"], "".join(x["text"]["content"] for x in w[w["type"]]["rich_text"])) for w in want]
    for k, (t, text) in enumerate(sent):
        b = top[i + k] if i + k < len(top) else None
        what = f"part {k + 1} of the package (\"{text[:60]}\")"
        if b is None:
            return f"{what} has been removed from the card", None
        if (b.get("type"), _raw(b)) != (t, text):
            got = _raw(b)
            return (f"{what} has been changed or removed on the card (it now reads \"{got[:60]}\")"
                    if b.get("type") == t or not got else f"{what} has been changed or removed on the card"), None
        if b.get("has_children"):
            return f"{what} has something added inside it on the card", None
        lp = _link_problem(b, pk.get("link"))
        if lp:
            return f"{what} has been changed on the card: {lp}", None
    rest = []
    for b in top[i + len(sent):]:
        if b.get("type") == "heading_1":
            break
        rest.append(b)
    if rest and not str(rest[0].get("type", "")).startswith("heading"):
        return "something was added at the end of the package on the card: \"" + (_raw(rest[0]) or rest[0].get("type", ""))[:60] + "\"", None
    heads = {text for t, text in sent if t.startswith("heading")}
    for b in rest:  # a repeated part, or one of its headings at any level, would show two versions of the package
        t, text = str(b.get("type", "")), _raw(b)
        if (t, text) in set(sent) or (t.startswith("heading") and text in heads):
            return f"part of the package (\"{text[:60]}\") is on the card twice, right after it", None
    return None, top[i]


def post_instruction(cfg: dict, pk: dict, top: list[dict], heading: dict, uid: str, seen: dict | None) -> str | None:
    """None if the one posting instruction for this very package is all there is in the posting section: one plain
    paragraph, nothing nested, written and last edited by the shared account, in a later UTC minute than the package's
    heading. The section is one ordinary top-level Heading 1 (posting_heading) and ends at the next Heading 1 or at a
    heading production wrote; anything else in it but blank lines (a hold, a cancellation, an older instruction)
    refuses it. Comments are never read. Raises NotionError when production's own account can't be read, since its
    words could then pass for an instruction."""
    bot = notion_api.bot_id(cfg)
    if not bot:
        raise notion_api.NotionError("production's own Notion account couldn't be read")
    if common.notion_uuid(bot) == common.notion_uuid(uid) or bot == uid:
        return ("the configured account is production's own integration account, so its writing can't be told from an "
                "instruction: set production_review.identities to the shared account")
    cmd, name = post_line(cfg, pk), posting_heading(pk)
    fix = f"Type exactly this, alone, as an ordinary paragraph under \"{name}\": {cmd}"
    add = f"Add one ordinary Heading 1 reading exactly \"{name}\". {fix}"
    heads = heading_places(top, name)
    if not heads:
        return f"no posting instruction for this package yet (the card has no \"{name}\" heading). {add}"
    if len(heads) > 1:
        return f"the card needs exactly one \"{name}\" heading (it has {len(heads)}): delete the others. {fix}"
    head = top[heads[0]]
    if (head.get("type") != "heading_1" or notion_api.block_text(head) != name or head.get("has_children")
            or head["heading_1"].get("is_toggleable")):
        return f"the \"{name}\" heading isn't an ordinary Heading 1 with exactly that name: replace it. {add}"
    body = []
    for b in top[heads[0] + 1:]:
        if b.get("type") == "heading_1" or (b.get("type") in notion_api.HEADINGS and notion_api.ours(b, bot)):
            break
        if b.get("type") != "paragraph" or b.get("has_children") or _raw(b).strip():
            body.append(b)
    if not body:
        return f"no posting instruction for this package yet. {fix}"
    if len(body) > 1:
        return (f"{len(body)} blocks stand under \"{name}\", which must hold only the one instruction: delete any earlier "
                "instruction, hold or cancellation there (to stop posting, use the Publish decision Hold) and move other "
                f"sections above the heading. {fix}")
    b = body[0]
    rich = (b.get(b.get("type")) or {}).get("rich_text") or []
    styled = any(x.get("type") not in (None, "text") or x.get("href") or (x.get("text") or {}).get("link")
                 or any((x.get("annotations") or {}).get(k) for k in ("strikethrough", "code")) for x in rich)
    if b.get("type") != "paragraph" or b.get("has_children") or styled or _raw(b).strip() != cmd:
        return (f"what stands under \"{name}\" isn't exactly this package's instruction as one plain paragraph (no "
                f"to-do, list, quote, code, strikethrough, link, toggle or extra words): replace it. {fix}")
    if not notion_api.by_person(b, uid):
        return ("the posting instruction wasn't written and last edited by the shared Notion account (another or an "
                f"unknown author): delete it. {fix}")

    def minute(t):
        d = _when(t)
        return d.astimezone(timezone.utc).replace(second=0, microsecond=0) if d and d.tzinfo else None
    made, posted = minute(b.get("created_time")), minute(heading.get("created_time"))
    if made is None or posted is None:
        return f"Notion doesn't say when the instruction or this package was written. Delete the line. {fix}"
    if made < posted:
        return f"the posting instruction was written before this package was put on the card: delete it. {fix}"
    if made == posted:
        return ("waiting: the instruction and this package carry the same minute, so Notion can't show which came first. "
                f"Delete the line. {fix}")
    if seen is not None:
        seen["posting instruction"] = [str(b.get("id"))]
    return None


def package_signoff(cfg: dict, card_url: str, pk: dict, view: dict | None = None, seen: dict | None = None) -> str | None:
    """None if the package stands on the card exactly as it was put there (package_display_problem), and the creator's
    exact sign-off line for this very package and the line authorizing its release both stand in the sign-off section,
    each written (and last edited) by the creator's own Notion account (production_review.identities.creator) after
    this package was put on the card. A changed package, another author, an unknown one, an older line or no
    configured account: not signed off. view: how the package was shown (the publish record's package_view).
    seen: a dict the caller passes in, given the Notion block ids of the two accepted lines (the approval's identity).
    A delegated package (its "signoff", OF-006 rev 2): the two lines are the reviewer's final sign-off and release on
    the shared account (identities.creator and .reviewer the same id), and any other line naming this package fails."""
    who, uid, pol = common.creator(cfg), common.identity(cfg, "creator"), pk.get("signoff")
    top = notion_api.children(cfg, notion_api.page_id(card_url))
    if pk.get("post"):  # one instruction instead of the two lines
        if not pol or not uid or uid != common.identity(cfg, "reviewer"):
            return ("production_review.identities.creator and .reviewer aren't one shared Notion account, so no posting "
                    "instruction can be verified")
        shown, heading = package_display_problem(cfg, top, pk, view)
        if shown:
            return (shown + ". No instruction counts while the card shows anything other than the package production posted: "
                    f"delete what was added and type the instruction only under \"{posting_heading(pk)}\"")
        return post_instruction(cfg, pk, top, heading, uid, seen)
    blocks = notion_api.section_blocks(cfg, card_url, "Founder sign-off", top)
    if blocks is None:
        return "the card has no \"Founder sign-off\" section"
    texts, acct = [notion_api.block_text(b) for b in blocks], f"{who}'s own Notion account"
    if pol:
        acct = f"the Notion account {pol['final']} shares with {pol['for']}"
        d12, wanted = pk["digest"][:12], (package_line(cfg, pk), release_line(cfg, pk))
        odd = [t for t in texts if d12 in t and norm(t) not in wanted]
        if odd:
            return (f"a line in the Founder sign-off section names package {d12} but isn't exactly its final sign-off or "
                    "release line: " + odd[0][:200])
    bad = signoff_problem(cfg, card_url, pk, texts, pol)
    if bad:
        return bad
    if pol:
        if not uid or uid != common.identity(cfg, "reviewer"):
            return ("production_review.identities.creator and .reviewer aren't one shared Notion account, so no final "
                    "sign-off can be verified as given on it")
    if not uid:
        return (f"no Notion account is set for {who} (production_review.identities.creator), so no sign-off can be "
                f"verified as {who}'s")
    shown, heading = package_display_problem(cfg, top, pk, view)
    if shown:
        return shown + ". No sign-off counts while the card shows anything other than the package production posted"
    posted = [_when(heading.get("created_time"))]
    if posted[-1] is None:
        return "the card doesn't say when this package was put on it, so a sign-off can't be matched to it"
    for want, what in ((package_line(cfg, pk), "sign-off"), (release_line(cfg, pk), "release authorization")):
        lines = [b for b in blocks if norm(notion_api.block_text(b)) == want]
        if not lines:
            return f"no {what} for this package. The line is: {want}"
        if any(not notion_api.by_person(b, uid) for b in lines):
            return (f"the {what} line for this package wasn't written by {acct} (another or an "
                    "unknown author wrote or edited it)")
        if all((_when(b.get("created_time")) or posted[-1].replace(year=1)) < posted[-1] for b in lines):
            return f"the {what} line was written before this package was put on the card: it has to be typed again"
        if seen is not None:
            seen[what] = sorted(str(b.get("id")) for b in lines)
    return None


REPLACED = "production's record of this post no longer holds this package"
POLICY_CHANGED = ("this package was made under another sign-off policy than the profile's now (production_review."
                  "delegated_final_signoff, the people or the shared account changed), so no sign-off of it counts: a new "
                  "package is made for a new sign-off")
MODE_CHANGED = ("this package was made for another way of release than the profile's now (production_review."
                "automatic_release changed), so no sign-off of it counts: a new package is made for a new sign-off")


SINGLE_OFF = ("this package was made for one posting instruction, and production_review.single_post_instruction is no "
              "longer on and valid, so nothing posts it: turn the option back on, or change the card so a new package is "
              "made")
READ_FAILED = "couldn't read the card"  # how every failed card read begins
READ_WAIT = READ_FAILED + " directly from Notion, so nothing is sent; production tries again by itself"


def stored_record(con: sqlite3.Connection, ref: str) -> tuple[str | None, dict | None]:
    """(its text, its contents) of the post's publish record as it stands on disk now; (None, None) when there is none or
    it can't be read. Read on this connection without starting anything, so it sees what other connections committed."""
    try:
        row = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
        m = json.loads(row[0]) if row and isinstance(row[0], str) else None
    except (sqlite3.Error, ValueError):
        return None, None
    return (row[0], m) if isinstance(m, dict) else (None, None)


def stored_problem(con: sqlite3.Connection, ref: str, pk: dict, m: dict | None = None) -> str | None:
    """Why the stored record no longer authorizes this package, or None: it is gone or unreadable, names another package
    (this one was replaced) or none, or its render was superseded. m: the record already read, else read now."""
    m = stored_record(con, ref)[1] if m is None else m
    if not isinstance(m, dict):
        return f"{REPLACED} (it is missing or can't be read)"
    if not isinstance(m.get("package"), dict) or m["package"].get("digest") != pk.get("digest"):
        return f"{REPLACED}: another package or none replaced it"
    render = m.get("render")
    if render is not None and not isinstance(render, dict):
        return f"{REPLACED} (its render record can't be read)"
    if (render or {}).get("superseded"):
        return f"render v{pk.get('version')} was superseded by a change request"
    return None


def package_problems(cfg: dict, con: sqlite3.Connection, ref: str, card_url: str, meta: dict,
                     seen: dict | None = None) -> list[str]:
    """Everything that says this package may go out, read again now: the decision, the version and its approval, the
    time, the copy and the sign-off. Run before the first write and again right before every one. Identities that can't
    be read stop it first, before the card or anything else is read, and it says those checks weren't made."""
    from publish import package_copy
    from script import approval_problem, plan_code
    bad_ids = common.identity_problems(cfg) + common.delegation_problems(cfg) + common.single_problems(cfg)
    if bad_ids:
        return [UNCHECKED + "; ".join(bad_ids)]
    pk, out = meta["package"], []
    if pk.get("signoff") != common.signoff_policy(cfg):  # made for another sign-off policy: none of its lines count now
        return [POLICY_CHANGED]
    if pk.get("release") != common.release_mode(cfg):  # made for another way of release: its sign-off doesn't carry over
        return [MODE_CHANGED]
    if pk.get("post") and pk["post"] != common.post_mode(cfg):  # an older two-line package keeps its own rule
        return [SINGLE_OFF]
    gone = stored_problem(con, ref, pk)  # the record as it stands on disk now, never the copy this run started from
    if gone:
        return [gone]
    row = con.execute("select version, status, plan, markdown from scripts where source_id = ?", (ref,)).fetchone()
    if not row or row[0] != pk["version"] or row[1] != "rendered":
        return [f"production's script record is {('v' + str(row[0]) + ' ' + row[1]) if row else 'missing'}, not the rendered "
                f"v{pk['version']}"]
    if (meta.get("render") or {}).get("superseded"):
        out.append(f"render v{pk['version']} was superseded by a change request")
    try:
        c, plan = notion_api.card(cfg, card_url), json.loads(row[2] or "{}")
        if c["archived"]:
            out.append("the card is archived")
        if c["decision"] != "Schedule":
            out.append(f"the card's Publish decision is {c['decision'] or 'empty'}, not Schedule")
        if c["script_version"] != pk["version"]:
            out.append(f"the card is on script {c['script_version_text'] or 'no version'}, but the package is v{pk['version']}")
        elif c["review"] == "Changes requested":
            out.append(f"Pre-edit review of v{pk['version']} is Changes requested, not Approved")
        else:  # the reviewer's own approval line for this version, not the property (Notion can't say who set it)
            ap = approval_problem(cfg, card_url, pk["version"], plan_code(ref, pk["version"], plan, row[3]))
            out += [f"v{pk['version']} isn't approved for rendering: {ap}"] if ap else []
        sp = slot_problem(cfg, c["publish_time"])
        slot = None if sp else f"{local_time(cfg, c['publish_time']):%Y-%m-%dT%H:%M}"
        if sp:
            out.append(sp)
        elif slot != pk["slot"]:
            out.append(f"the card's Publish time is {slot.replace('T', ' ')}, but the package says {pk['slot'].replace('T', ' ')}")
        if sorted(plan.get("networks") or []) != pk["networks"]:
            out.append("the plan's platforms aren't the package's")
        copy, gaps = package_copy(cfg, plan, card_url, pk["networks"])
        if gaps:
            out += gaps
        elif {n: copy[n] for n in pk["networks"]} != pk["copy"]:
            out.append("the approved copy changed after this package was made: "
                       + ", ".join(n for n in pk["networks"] if copy[n] != pk["copy"][n]))
        zp = size_problem(plan, c, common.creator(cfg))
        out += [zp] if zp else []
        so = package_signoff(cfg, card_url, pk, meta.get("package_view"), seen)
        out += [so] if so else []
    except notion_api.NotionError as e:
        out.append(f"couldn't read the card directly from Notion ({str(e)[:200]})")
    if common.api_only(cfg) and any(x.startswith(READ_FAILED) for x in out):
        # the same words for one outage, so it is reported once; Notion's answer (it varies) goes to the watcher's log
        print(f"{ref}: " + "; ".join(x for x in out if x.startswith(READ_FAILED))[:300])
        out = [READ_WAIT] + [x for x in out if not x.startswith(READ_FAILED)]
    lead, when = common.release_rules(cfg)["min_lead_min"], datetime.fromisoformat(pk["slot"])
    if when <= datetime.now(ZoneInfo(tz_of(cfg))).replace(tzinfo=None) + timedelta(minutes=lead):
        out.append(f"{EXPIRED} {when:%a %b %d %I:%M %p} has passed or is under {lead:g} minutes away")
    return out


EXPIRED = "the approved time"
UNPUBLISHED = ("PENDING",)  # provider states that say, in so many words, "not published yet"; any other state is unknown


def package_entry(cfg: dict, net: str, p: dict | None, pk: dict, when: datetime, cache: dict) -> tuple[str, str | None]:
    """('todo'|'done'|'bad', problem) for one platform entry of a release package as the planner holds it now. Only
    affirmative evidence passes: the provider must say the post is unpublished, the bytes the planner holds must hash to
    the package's (its own media_sha256, under the adapter contract: nothing is fetched from a link here), and the text,
    title and tags must be exactly the approved ones, whitespace included. Anything missing or unknown is a problem,
    never a pass. cache: unused, kept for callers."""
    if not p:
        return "bad", "not in the Metricool planner"
    provs = p.get("networks") if isinstance(p.get("networks"), dict) else {}
    if set(provs) != {net}:
        return "bad", f"the entry is for {', '.join(sorted(provs)) or 'no platform'}, expected only {net}"
    status = str((provs.get(net) or {}).get("status") or "").upper()
    if status == "PUBLISHED":
        return "bad", "already published"
    if status not in UNPUBLISHED:
        return "bad", f"the planner doesn't say it is unpublished (provider status {status or 'missing'})"
    if len(p.get("media_all") or []) != 1 or not p.get("media"):
        return "bad", "it doesn't carry exactly one video"
    got = p.get("media_sha256")
    if not isinstance(got, str) or not re.fullmatch(r"[0-9a-f]{64}", got):
        return "bad", "the planner doesn't say which bytes its video is, so it can't be compared with the package"
    if got != pk.get("sha256"):
        return "bad", "its video is not byte-identical to the approved render"
    want = pk["copy"].get(net) or {}
    text = want.get("description") if net == "youtube" else want.get("text")
    if p.get("text_exact") is None:
        return "bad", "the planner doesn't show its text, so it can't be compared with the approved copy"
    if p["text_exact"] != (text or ""):
        return "bad", "its text isn't exactly the approved copy"
    title = (p.get("titles") or {}).get(net)
    if net in ("tiktok", "youtube") and title != (want.get("title") or ""):
        return "bad", "its title isn't exactly the approved copy" if title is not None else "the planner doesn't show its title"
    tags = (p.get("tags") or {}).get("youtube")
    if net == "youtube" and tags != list(want.get("tags") or []):
        return "bad", "its tags aren't exactly the approved ones" if tags is not None else "the planner doesn't show its tags"
    fl = p.get("flags") if isinstance(p.get("flags"), dict) else {}
    draft, auto = fl.get("draft"), fl.get("autoPublish")
    if not isinstance(draft, bool) or not isinstance(auto, bool):
        return "bad", (f"the planner doesn't say whether it is a draft and whether it auto-publishes (draft "
                       f"{'unknown' if not isinstance(draft, bool) else draft}, auto-publish "
                       f"{'unknown' if not isinstance(auto, bool) else auto})")
    if draft is True and auto is False:
        return "todo", None
    if draft is False and auto is True and local_time(cfg, p.get("date")) == when:
        return "done", None  # queued at exactly the approved time already (a retry)
    return "bad", (f"it is neither an unpublished draft with auto-publish off nor queued at the approved time (draft "
                   f"{draft}, auto-publish {auto}, {p.get('date')})")


def package_spacing(cfg: dict, con: sqlite3.Connection, ref: str, pk: dict, own: set, posts: dict, when: datetime,
                    meta: dict, compare=compare_topics, judge: bool = True) -> dict:
    """spacing_check for a release package. `sig` binds the question to this package and to each neighbour exactly as
    it stands (its time, title, text and video) and as it is compared (its topic: production's own approved plan when
    production made it), so an answer or a verdict about other posts, another time, another package or a neighbour
    that has changed since is never reused. A verdict is kept per package and pair, as the two topics read now.
    judge=False: only `sig` (matches None), to see whether the posts around the time changed; no topic is compared."""
    pairs = [(n, p, gap) for n in pk["networks"] for p, gap in neighbours(cfg, posts, n, when, own)]
    topics = [topic_of(con, str(p["uuid"]), p) for _, p, _ in pairs]
    mine = topic_of(con, "", ref=ref)
    seen = [[n, str(p["uuid"]), p.get("date"), p.get("title"), p.get("full_text"), p.get("media"), common.digest(t, 24)]
            for (n, p, _), t in zip(pairs, topics)]
    sig = common.digest({"package": pk["digest"], "slot": pk["slot"], "mine": common.digest(mine, 24),
                         "neighbours": sorted(seen)}, 24)
    if not judge:
        return {"sig": sig, "matches": None}
    cache = meta.setdefault("spacing_verdicts", {})
    matches = []
    for (n, p, gap), s, theirs in zip(pairs, seen, topics):
        k = common.digest([pk["digest"], s, mine, theirs], 24)  # this package and this neighbour, as they are now
        if k not in cache:
            cache[k] = compare(cfg, n, mine, theirs)
        v = cache[k]
        if v.get("verdict") != "distinct":
            matches.append({"net": n, "uuid": p["uuid"], "title": p.get("title") or (p.get("full_text") or "")[:60],
                            "date": p.get("date"), "gap_h": round(gap, 1), "verdict": v.get("verdict"), "why": v.get("why")})
    return {"sig": sig, "matches": matches}


SPACING_MARK = re.compile(r"\[spacing ([0-9a-f]{24})\]")
INTENTS = """create table if not exists release_ops (
    op text primary key, ref text not null, package text not null, net text not null, kind text not null,
    state text not null, owner text not null, uuid text, version text, at text not null, updated text not null)"""
# claimed: durable before the request goes out; applied: the planner said it scheduled it, not yet read back; uncertain:
# no clear answer. In any of these the request may have taken effect, so it is never sent again: only an authoritative
# lookup (a create) or a fresh read showing it queued (a schedule) settles it, or a person does. refused: the planner
# said the snapshot had changed and changed nothing; the key is spent all the same (one schedule per package and
# platform), so it is held for a person until a fresh read shows the entry queued exactly as approved. done: settled.
OPEN_OPS = ("claimed", "applied", "uncertain")
LOOKUP_WHY = {"none": "the planner's own record of that operation says it made no entry (it may still be under way)",
              "ambiguous": "the planner's own record of that operation names more than one entry",
              "unreadable": "the planner's own record of that operation couldn't be read"}


def release_package(cfg: dict, con: sqlite3.Connection, ref: str, card_url: str, meta: dict, adapter=None,
                    compare=compare_topics, record: list | None = None, decision: str | None = None) -> dict:
    """Release one signed-off package through a trusted planner adapter. Same result as release(), plus the states
    "disabled" (the write gate is shut: package_write_problems(); checked before an adapter is even chosen, so none is
    called) and "dependency" (no adapter, or one that doesn't declare the full contract: contract_problem(); checked
    before any of its calls). Everything is checked before the first write. Right before EACH create and EACH schedule,
    after any slow planner read, the write gate, the contract, the card's authority (decision, version, approval, time,
    copy, sign-off and release authorization), the local file's bytes and the Drive file are all checked again; after
    each write the entry is read back and all of that is checked once more, after the last write too. Every planner read
    right before a write must still hold each of the package's entries already verified, by UUID and in the state
    verified (draft or queued); one missing or changed, or an empty read, is a stop.

    Each create and schedule is an operation with a key (create: the package and platform; schedule: the package and
    platform, whatever entry or version it was verified on, so of two runs only one ever schedules a platform), claimed
    durably in studio.db (release_ops) before the request goes out, in one transaction with a fresh read of the stored
    publish record: a package replaced, gone or superseded there claims nothing. A key already claimed (by another run,
    or an earlier one that broke off) is never sent again: an unanswered create is settled only by the planner's
    authoritative lookup of its key, and an unanswered schedule only by a fresh read showing the entry queued at the
    approved time; otherwise that platform is held for a person, and nothing more is written for it. The schedule
    carries the snapshot it was verified on, so a planner that changed in between refuses it rather than overwriting
    anything; that refusal stays on record and holds the platform for a person until a fresh read shows it queued
    exactly as approved (production never sends that schedule again). Every outstanding operation of this package, any
    run's, is reported even when the planner can't be read.

    The publish record is only ever written over the exact text this run last read or wrote (another run's or a new
    package's record is never overwritten), and `meta` is brought in line with the stored record before this returns
    whenever someone else changed it, so a caller that saves `meta` afterwards doesn't write an older record back.
    record: a list the caller passes in, set to [the exact stored text this result was checked on] (the record as this
    run last read or wrote it; None when there was none). The caller saves `meta` and any status that follows from this
    result only over that text, in one statement (sync.save_package): if anyone wrote the record after the checks,
    the interval after this returns included, their record stands and nothing is marked done. It never goes into
    the result or the report.

    The first thing that doesn't hold stops the rest, and what was already done is reported as it is (partial, even if
    every entry reads back queued): nothing is taken back, moved or cleaned up. Once an adapter has passed the contract,
    res["report"] (also meta["package_report"]) is a redacted per-platform account: what was confirmed, which outcomes
    are unknown, and the next safe step ("none", "retry_when_checks_pass" or "human_check"); it never carries an
    exception's text, a value from the profile or anything the adapter said but a UUID.

    Supervised mode (production_review.supervised_mcp, OF-004 rev 3; never with package_writes: both on is "disabled"
    before anything is read): once every check above passes, the state is "supervised" and nothing is written to the
    planner by anyone but a person. See supervised_package. decision: the card's decision key ("Schedule|<time>"), part
    of that handoff's identity."""
    text, stored = stored_record(con, ref)
    if record is not None:
        record[:] = [text]
    mine = (meta.get("package") or {}).get("digest") if isinstance(meta.get("package"), dict) else None
    theirs = (stored or {}).get("package")
    if stored is not None and isinstance(theirs, dict) and theirs.get("digest") != mine:
        meta.clear()  # this run's copy names another package than the record does now: the record stands, untouched
        meta.update(stored)
        return {"state": "blocked", "problems": [f"{REPLACED}: another package replaced it, so nothing is written"],
                "nets": {}, "when": None}
    if stored is not None and stored != meta:
        # same package, but the record on disk differs from this copy in any field (another run recorded more, or a
        # reviewer's clearance such as spacing_ok was revoked since): carry on from the complete record, never from the
        # caller's copy, so nothing this run writes puts an older field back
        meta.clear()
        meta.update(stored)
    base = [text]
    res = _release_package(cfg, con, ref, card_url, meta, adapter, compare, base, decision)
    if record is not None:
        record[:] = [base[0]]  # what was checked: a record changed since (below or later) no longer matches it
    now_text, now = stored_record(con, ref)
    if now is not None and now_text != base[0]:  # someone else wrote the record after this run's last read or write
        meta.clear()
        meta.update(now)
        pk_now = now.get("package")
        if res.get("report") and isinstance(pk_now, dict) and pk_now.get("digest") == mine:
            meta["package_report"] = res["report"]  # this package's own account, on its own record
    return res


RECORD_CHANGED = ("production's record of this post changed while it was being released (another run or a new package "
                  "wrote it), so this run writes nothing more and leaves the record as it stands")


def package_asset_problems(cfg: dict, con: sqlite3.Connection, ref: str, pk: dict) -> list[str]:
    """[] when the finished file on this Mac is exactly the package's (name and SHA-256), its playback check passed for
    those bytes, and the Drive file with its ID holds them (drive_check); otherwise why not."""
    from logbook import same_file_bytes, sha_problem
    out = Path((con.execute("select output from drafts where source_id = ?", (ref,)).fetchone() or [""])[0] or "")
    common.tally("media hashes")
    try:
        here = out.name == pk["file"] and out.is_file() and same_file_bytes(out)["sha256"] == pk["sha256"]
    except OSError:  # unreadable, or changed while it was read
        here = False
    if not here:
        return [f"the finished file on this Mac isn't the package's {pk['file']} (SHA-256 {pk['sha256'][:12]}…)"]
    if why := sha_problem(cfg, ref, pk.get("version"), pk["sha256"]):
        return [why]
    dp = drive_check(cfg, pk)
    return [dp] if dp else []


def _release_package(cfg: dict, con: sqlite3.Connection, ref: str, card_url: str, meta: dict, adapter, compare,
                     base: list, decision: str | None = None) -> dict:
    """release_package's work. base: [the publish record's text as this run last read or wrote it]."""
    pk = meta.get("package")
    res: dict = {"state": "blocked", "problems": [], "nets": {}, "when": datetime.fromisoformat(pk["slot"]) if pk else None}
    problems = res["problems"]
    if not pk or common.digest({k: v for k, v in pk.items() if k != "digest"}) != pk.get("digest"):
        problems.append("production has no intact package for this post")
        return res
    if common.modes_conflict(cfg):  # both modes on: neither is used, before anything is read or any adapter chosen
        problems.append(common.MODES_CONFLICT)
        res["state"] = "disabled"
        return res
    from publish import title_problems
    problems += title_problems(pk["copy"])  # never cut short: a title too long for its platform is the reviewer's
    if problems:
        return res
    seen: dict = {}
    problems += package_problems(cfg, con, ref, card_url, meta, seen)
    if problems:
        res["state"] = "expired" if problems[-1].startswith(EXPIRED) and len(problems) == 1 else "blocked"
        return res
    if common.automatic_on(cfg):  # OF-007: production uploads a separate copy and schedules it itself, once
        import metricool_auto
        return metricool_auto.run(cfg, con, ref, card_url, meta, res, seen, base)
    if common.supervised_on(cfg):  # a person schedules it; production only checks and hands it over
        return supervised_package(cfg, con, ref, card_url, meta, res, decision, seen, base)
    shut = package_write_problems(cfg)  # the write gate, before any adapter is chosen
    if shut:
        problems += shut
        res["state"] = "disabled"
        return res
    adapter = PLANNER if adapter is None else adapter
    why_not = contract_problem(adapter)  # declarations only: nothing of the adapter is called before this passes
    if why_not:
        problems.append(f"{NO_PLANNER} ({why_not})")
        res["state"] = "dependency"
        return res
    out = Path((con.execute("select output from drafts where source_id = ?", (ref,)).fetchone() or [""])[0] or "")

    def asset() -> list[str]:
        return package_asset_problems(cfg, con, ref, pk)

    def gate() -> list[str]:  # right before a write: the write gate, the contract, authority, then the bytes here and on Drive
        why = contract_problem(adapter)
        return (package_write_problems(cfg) or ([f"{NO_PLANNER} ({why})"] if why else [])
                or package_problems(cfg, con, ref, card_url, meta) or asset())

    def drifted(n: str, did: str) -> list[str]:  # right after a write, the last one too: does it all still hold?
        why = gate()
        return [f"{n}: after {did}, this no longer holds, so nothing more is written: " + "; ".join(why)] if why else []
    problems += asset()
    if problems:
        return res
    nets, when, ents = pk["networks"], res["when"], meta.setdefault("metricool", {})
    meta.update(per_network=True, networks=nets)
    run = secrets.token_hex(8)  # this run's claim on the operations it starts
    track = {n: {"confirmed": [], "unknown": [], "op": None} for n in nets}

    def uid(n):
        return str((ents.get(n) or {}).get("uuid") or "")

    def entries_now() -> dict | None:
        """A complete read under the contract, or None (unreadable is never read as "nothing there")."""
        common.tally("planner reads")
        try:
            got = planner_snapshot(cfg, adapter.read(cfg))
        except Exception:  # noqa: BLE001  (what it raised is never repeated)
            got = None
        if got is None:
            common.tally("planner reads failed")
            print(f"{ref}: the planner couldn't be read completely under {PLANNER_CONTRACT}")
        return got

    def ask(call):
        """A create or schedule request: its answer, or None when there was none (the outcome is then unknown)."""
        try:
            return call()
        except Exception:  # noqa: BLE001  (a timeout or error after sending is not a "no": never retried blindly)
            common.tally("planner writes unanswered")
            return None

    def lookup(op: str) -> tuple[str, str | None]:
        """('one', uuid) | ('none'|'ambiguous'|'unreadable', None): the planner's authoritative record of an operation."""
        common.tally("planner lookups")
        try:
            got = adapter.lookup(cfg, op)
        except Exception:  # noqa: BLE001
            got = None
        us = got.get("uuids") if isinstance(got, dict) and got.get("op") == op and got.get("authoritative") is True else None
        if not isinstance(us, list) or not all(isinstance(u, str) and PLANNER_ID.fullmatch(u) for u in us):
            common.tally("planner lookups failed")
            return "unreadable", None
        return ("none", None) if not us else ("one", us[0]) if len(set(us)) == 1 else ("ambiguous", None)

    def keep() -> list[str]:
        """The publish record written only over the exact text this run last read or wrote, in one statement: [] when
        written; otherwise (another run or a new package wrote it first) nothing is written and this run stops."""
        text = json.dumps(meta)
        try:
            con.commit()
            n_written = con.execute("update publish set meta = ? where source_id = ? and meta = ?",
                                    (text, ref, base[0])).rowcount
            con.commit()
        except sqlite3.Error:
            con.rollback()
            n_written = 0
        if n_written == 1:
            base[0] = text
            return []
        common.tally("publish record conflicts")
        return [RECORD_CHANGED]

    def stamp() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    fields = ("op", "state", "owner", "uuid", "version")

    def intent(op: str) -> dict | None:
        r = con.execute("select op, state, owner, uuid, version from release_ops where op = ?", (op,)).fetchone()
        return dict(zip(fields, r)) if r else None

    def intents(n: str, kind: str) -> list[dict]:
        return [dict(zip(fields, r)) for r in con.execute(
            "select op, state, owner, uuid, version from release_ops where package = ? and net = ? and kind = ? "
            "order by at, rowid", (pk["digest"], n, kind)).fetchall()]

    def claim(op: str, n: str, kind: str, state: str = "claimed", uuid: str | None = None,
              version: str | None = None) -> str | None:
        """The operation, on disk before its request goes out: one row per key, so of two runs (on two connections) only
        one ever claims it, and only while the stored publish record is still exactly the text this run last read or
        wrote (base: the record its authority, entries and display evidence were checked on) and holds this package
        unsuperseded, read inside the same write transaction, so no other connection can change it in between. The same
        package digest with another entry UUID or without its display evidence is a changed record too. None when
        claimed; otherwise why this run doesn't send it."""
        try:
            con.commit()
            con.execute("begin immediate")
            now_text, now = stored_record(con, ref)
            gone = stored_problem(con, ref, pk, now)
            if gone or now_text != base[0]:
                con.rollback()
                common.tally("publish record conflicts")
                return gone or RECORD_CHANGED
            con.execute("insert into release_ops (op, ref, package, net, kind, state, owner, uuid, version, at, updated) "
                        "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (op, ref, pk["digest"], n, kind, state, run, uuid, version, stamp(), stamp()))
            con.commit()
            return None
        except sqlite3.IntegrityError:
            con.rollback()
            return "another release run already started this operation"
        except sqlite3.Error:
            con.rollback()
            return "production's record of planner operations couldn't be written"

    def settle(row: dict, to: str, uuid: str | None = None) -> bool:
        """Move an operation on only from the state and owner just seen (conditional: two runs never both move it). If
        another run moved it first, that is fine only when it says the same."""
        try:
            n_moved = con.execute("update release_ops set state = ?, uuid = coalesce(?, uuid), updated = ? where op = ? "
                                  "and state = ? and owner = ?",
                                  (to, uuid, stamp(), row["op"], row["state"], row["owner"])).rowcount
            con.commit()
            if n_moved == 1:
                row.update(state=to, uuid=uuid or row.get("uuid"))
                return True
            now = intent(row["op"])
        except sqlite3.Error:
            con.rollback()
            return False
        return bool(now and now["state"] == to and (uuid is None or now["uuid"] == uuid))

    def hold(n: str, code: str, what: str) -> list[str]:
        track[n]["unknown"].append(code)
        return [f"{n}: {HUMAN}: {what}. Production sends nothing more for {n} (no second create or schedule); a person "
                "checks its entry in the Metricool planner and finishes it by hand if it is still needed"]

    def resolve_create(n: str) -> list[str]:
        """An earlier create for this package and platform: its entry from production's record, or from the planner's
        authoritative lookup when its outcome was never confirmed. Never from a match by copy, file or time."""
        op = common.digest([pk["digest"], n], 24)
        row, mine = intent(op), uid(n)
        earlier = (ents.get(n) or {}).get("op") == op and not mine  # sent before operations were recorded here
        if row is None and not earlier:
            return []  # never sent under this package (an entry recorded without one is verified by reading it)
        track[n]["op"] = op
        if row and row["state"] == "done":
            if mine and mine != row["uuid"]:
                return hold(n, "entry_conflict", f"production's record names entry {mine}, but the operation that created "
                                                 f"its draft made {row['uuid']}")
            if not mine:
                ents[n] = {"op": op, "uuid": row["uuid"]}
                return keep()
            return []
        kind, u = lookup(op)
        if kind != "one":
            return hold(n, "create_outcome", "an earlier request to create its draft has no confirmed outcome, and "
                                             + LOOKUP_WHY[kind])
        if mine and mine != u:
            return hold(n, "entry_conflict", f"production's record names entry {mine}, but the planner says the operation "
                                             f"that created its draft made {u}")
        if not (claim(op, n, "create", "done", u) is None if row is None else settle(row, "done", u)):
            return hold(n, "intent_conflict", "production's record of the operation that created its draft changed while "
                                              "it was being settled")
        ents[n] = {"op": op, "uuid": u}
        track[n]["confirmed"].append("draft_found_by_operation")
        return keep()

    def resolve_schedule(n: str, posts: dict) -> list[str]:
        """An earlier schedule for this package and platform (any run's, on any entry or version): settled only by a fresh
        read showing it queued exactly as approved. One the planner refused stays held until then: production never
        sends it again."""
        rows = intents(n, "schedule")
        open_ = [r for r in rows if r["state"] in OPEN_OPS]
        refused = [r for r in rows if r["state"] == "refused"]
        done = [r for r in rows if r["state"] == "done"]
        if not open_ and not refused and not done:
            return []
        track[n]["op"] = (open_ or refused or done)[-1]["op"]
        state, why = look(n, posts, {})
        if state == "done" and all(r["uuid"] == uid(n) for r in open_ + refused + done):
            if not all(settle(r, "done") for r in open_ + refused):
                return hold(n, "intent_conflict", "production's record of the operation that scheduled it changed while "
                                                  "it was being settled")
            if open_ or refused:
                track[n]["confirmed"].append("queued_verified")
            return []
        if refused and not open_:
            return hold(n, "schedule_refused", "the planner refused an earlier request to schedule it because its entry "
                                               "had changed after production verified it (nothing was overwritten), and a "
                                               "fresh read doesn't show it queued at the approved time"
                                               + (f" ({why})" if why else ""))
        if open_:
            return hold(n, "schedule_outcome", "an earlier request to schedule it has no confirmed outcome, and a fresh "
                                               "read of the planner doesn't show it queued at the approved time"
                                               + (f" ({why})" if why else ""))
        return hold(n, "schedule_reverted", "production queued it earlier, and the planner no longer shows that entry "
                                            "queued at the approved time; production doesn't queue it a second time")

    def look(n, posts, cache) -> tuple[str, str | None]:
        return package_entry(cfg, n, posts.get(uid(n)), pk, when, cache) if uid(n) else ("new", None)

    def near(posts, judge=True) -> dict:
        return package_spacing(cfg, con, ref, pk, {uid(n) for n in nets if uid(n)}, posts, when, meta, compare, judge)

    sp: dict = {}

    def around(n: str, posts: dict, what: str) -> list[str]:
        """[] while the posts around this time are still the ones spacing was judged (or cleared) on, every neighbour
        saying plainly whether it is a draft; otherwise why `what` doesn't happen."""
        odd = neighbour_problem(posts, {uid(m) for m in nets if uid(m)}, nets)
        if odd:
            return [f"{n}: {odd}, so {what}"]
        if near(posts, judge=False)["sig"] != sp["sig"]:
            return [f"{n}: the posts around this time changed while production was releasing it, so {what}"]
        return []

    def pending_schedule(n: str) -> list[str]:
        """When the planner can't be read: an earlier schedule of this platform (any run's) whose outcome was never
        confirmed or that the planner refused is still outstanding, and stays held; it is never "not attempted"."""
        rows = intents(n, "schedule")
        if any(r["state"] in OPEN_OPS for r in rows):
            track[n]["op"] = [r for r in rows if r["state"] in OPEN_OPS][-1]["op"]
            return hold(n, "schedule_outcome", "an earlier request to schedule it has no confirmed outcome, and the "
                                               "planner couldn't be read to check whether it is queued")
        if any(r["state"] == "refused" for r in rows):
            track[n]["op"] = [r for r in rows if r["state"] == "refused"][-1]["op"]
            return hold(n, "schedule_refused", "the planner refused an earlier request to schedule it because its entry "
                                               "had changed after production verified it, and the planner couldn't be "
                                               "read to check it now")
        return []

    def unclaim(op: str) -> None:
        """This run's own claim, released only while it is still just claimed and its request was never sent."""
        try:
            con.execute("delete from release_ops where op = ? and owner = ? and state = 'claimed'", (op, run))
            con.commit()
        except sqlite3.Error:
            con.rollback()  # left claimed: the next run finds no entry by the operation and holds it for a person

    verified: dict = {}  # platform -> the state its entry was verified in

    def held(n: str, posts: dict, before: str) -> list[str]:
        """Every entry of this package already verified (its UUID and the state it was verified in) still in this
        snapshot and still exactly that. Spacing leaves the package's own entries out, so without this a snapshot that
        lost or changed them (an empty {} included) would look like an unchanged planner."""
        cache: dict = {}
        for m, want in verified.items():
            state, why = package_entry(cfg, m, posts.get(uid(m)), pk, when, cache)
            if state != want:
                return [f"{n}: in the planner read right before {before}, {m}'s entry {uid(m)}, verified as "
                        f"{'queued at the approved time' if want == 'done' else 'an unpublished draft'}, "
                        + (f"no longer holds ({why})" if state == "bad" else "has changed") + ", so nothing more is written"]
        return []

    def go() -> None:
        try:
            con.commit()
            con.execute(INTENTS)
            con.commit()
            holds = [w for n in nets for w in resolve_create(n)]  # lookups first: the read below then shows what they found
        except sqlite3.Error:
            problems.append("production's record of planner operations couldn't be read, so nothing is written")
            return
        posts = entries_now()
        if posts is None:
            try:
                holds += [w for n in nets for w in pending_schedule(n)]
            except sqlite3.Error:
                holds.append("production's record of planner operations couldn't be read, so nothing is written")
            problems.extend(holds + ["couldn't read the Metricool planner"])
            return
        try:
            holds += [w for n in nets for w in resolve_schedule(n, posts)]
        except sqlite3.Error:
            holds.append("production's record of planner operations couldn't be read, so nothing is written")
        if holds:  # an outcome nobody can confirm: nothing is written for this package until a person has looked
            problems.extend(holds)
            return
        now_ = {n: look(n, posts, {}) for n in nets}
        problems.extend(f"{n}: {why}" for n, (state, why) in now_.items() if state == "bad")
        if problems:  # nothing is written unless every entry passes
            return
        verified.update({n: s for n, (s, _) in now_.items() if s in ("todo", "done")})
        odd = neighbour_problem(posts, {uid(n) for n in nets if uid(n)}, nets)
        if odd:  # a neighbour spacing can't place is never left out of it
            problems.append(f"{odd}, so nothing is written")
            return
        sp.update(near(posts))
        if sp["matches"] and meta.get("spacing_ok") != sp["sig"]:
            res.update(state="spacing", spacing=dict(sp))
            problems.extend(f"{SPACING_PREFIX}: {m['net']}: \"{m['title']}\" is {m['gap_h']} h away ({m['date']}), "
                            f"topic {m['verdict']}: {m['why']}" for m in sp["matches"])
            return
        wrote, stop = False, []
        for n in nets:
            if now_[n][0] == "done":
                continue
            try:
                fresh = None
                if not uid(n):
                    # right before each create, the second platform's too: the planner read again, the posts around the
                    # time still the ones spacing was judged on, then (after that read) the card and the file again
                    ahead = entries_now()
                    if ahead is None:
                        stop = [f"{n}: couldn't read the Metricool planner right before creating its draft"]
                        break
                    stop = held(n, ahead, "creating its draft")  # first: spacing can't see the package's own entries
                    if stop:
                        break
                    stop = around(n, ahead, "its draft isn't created")
                    if stop:
                        break
                    stop = gate()
                    if stop:
                        break
                    info = build_info(cfg, {n: pk["copy"][n]}, "", placeholder(cfg), tz_of(cfg), exact=True)
                    info["media"] = []  # no link: the bytes themselves go with the request, privately
                    media = {"path": str(out), "sha256": pk["sha256"], "size": out.stat().st_size}
                    op = common.digest([pk["digest"], n], 24)
                    track[n]["op"] = op
                    why = claim(op, n, "create")  # on disk before the request
                    if why:
                        stop = [f"{n}: {why}, so its draft isn't created"]
                        break
                    row = {"op": op, "state": "claimed", "owner": run}
                    before = ents.get(n)
                    ents[n] = {"op": op}
                    stop = keep()  # over the record this run read, or not at all; then nothing is sent
                    if stop:
                        if before is None:
                            ents.pop(n)
                        else:
                            ents[n] = before
                        unclaim(op)
                        break
                    wrote = True
                    common.tally("planner creates")
                    got = ask(lambda: adapter.create(cfg, op, info, media))
                    u = got.get("uuid") if isinstance(got, dict) and got.get("op") == op else None
                    if isinstance(u, str) and PLANNER_ID.fullmatch(u):
                        if not settle(row, "done", u):
                            stop = hold(n, "intent_conflict", "production's record of the request that created its draft "
                                                              "changed while it was under way")
                            break
                        track[n]["confirmed"].append("draft_created")
                    else:  # no clear answer: only the planner's own record of this operation can say what it made
                        settle(row, "uncertain")
                        kind, u = lookup(op)
                        if kind != "one":
                            stop = hold(n, "create_outcome", "the request to create its draft got no clear answer, and "
                                                             + LOOKUP_WHY[kind])
                            break
                        if not settle(row, "done", u):
                            stop = hold(n, "intent_conflict", "production's record of the request that created its draft "
                                                              "changed while it was under way")
                            break
                        track[n]["confirmed"].append("draft_found_by_operation")
                    ents[n] = {"op": op, "uuid": u}
                    stop = keep()  # if another run or a new package wrote the record first, its record stands; the
                    if stop:       # operation's own row keeps what was made, for the next run (or a person) to settle
                        break
                    fresh = entries_now()  # read back: the unpublished draft with exactly the package's video and copy
                    if fresh is None:
                        stop = [f"{n}: the new entry couldn't be read back"]
                        break
                    state, why = look(n, fresh, {})
                    if state != "todo":
                        stop = [f"{n}: the new entry doesn't read back as an unpublished draft with the approved video and "
                                "copy" + (f" ({why})" if why else "")]
                        break
                    verified[n] = "todo"
                    track[n]["confirmed"].append("draft_verified")
                    stop = drifted(n, "creating its draft")
                    if stop:
                        break
                fresh = fresh or entries_now()
                if fresh is None:
                    stop = ["couldn't read the Metricool planner right before scheduling"]
                    break
                state, why = look(n, fresh, {})
                if state == "bad":
                    stop = [f"{n}: {why}"]
                    break
                stop = held(n, fresh, "scheduling it")  # this entry's own verified draft included: queued by someone else
                if stop:                                # in between is a change too
                    break
                stop = around(n, fresh, "it isn't scheduled")
                if stop:
                    break
                if state == "todo":
                    stop = gate()  # after the planner and media reads above, right before the write
                    if stop:
                        break
                    p = deepcopy(fresh[uid(n)])  # the exact snapshot verified: the planner applies it only to this
                    # one key per package and platform, whatever entry or version was verified: of two runs that
                    # verified different snapshots, only one ever sends a schedule
                    op = common.digest([pk["digest"], n, "schedule"], 24)
                    track[n]["op"] = op
                    why = claim(op, n, "schedule", uuid=uid(n), version=p["version"])  # on disk before the request
                    if why:
                        stop = [f"{n}: {why}, so it isn't scheduled"]
                        break
                    row = {"op": op, "state": "claimed", "owner": run}
                    wrote = True
                    common.tally("planner schedules")
                    got = ask(lambda: adapter.schedule(cfg, uid(n), when, {"version": p["version"], "entry": p}))
                    said = got.get("result") if isinstance(got, dict) and got.get("uuid") == uid(n) else None
                    if said == "stale":  # refused, nothing changed: the entry isn't the one verified any more
                        settle(row, "refused")  # kept on record: the next run holds it too, and never sends it again
                        track[n]["confirmed"].append("schedule_refused_stale")
                        stop = hold(n, "schedule_refused", "its entry changed after production verified it, so the "
                                                           "planner refused to schedule it and nothing was overwritten")
                        break
                    settle(row, "applied" if said == "applied" else "uncertain")
                    if said == "applied":
                        track[n]["confirmed"].append("schedule_applied")
                    back = entries_now()  # a fresh read, the only thing that settles it
                    state, why = look(n, back, {}) if back is not None else ("bad", "couldn't be read back")
                    if state != "done":
                        stop = hold(n, "schedule_outcome", ("the planner said it scheduled it, but" if said == "applied"
                                                            else "the request to schedule it got no clear answer, and")
                                    + " a fresh read doesn't show it queued at the approved time" + (f" ({why})" if why else ""))
                        break
                    if not settle(row, "done"):
                        stop = hold(n, "intent_conflict", "production's record of the request that scheduled it changed "
                                                          "while it was under way")
                        break
                    verified[n] = "done"
                    track[n]["confirmed"].append("queued_verified")
                    stop = drifted(n, "queueing it")
                    if stop:
                        break
                if state != "done":
                    stop = [f"{n}: it doesn't read back as queued at the approved time" + (f" ({why})" if why else "")]
                    break
            except Exception as e:  # noqa: BLE001  (production's own error: its name only, never its text)
                common.tally("planner writes failed")
                stop = [f"{n}: production stopped on an unexpected error ({type(e).__name__}); what was sent is reported "
                        "as it is"]
                break
        after = entries_now() or {}
        for n in nets:  # read back: queued at the approved time, same video, same copy
            p = after.get(uid(n))
            state, _ = look(n, after, {}) if p else ("", None)
            res["nets"][n] = ("queued" if state == "done" else "unknown" if track[n]["unknown"] else "draft"
                              if p and p.get("draft") else "not created" if not uid(n) else "not verified")
        if not stop and all(s == "queued" for s in res["nets"].values()):
            res["state"] = "scheduled"
            return
        # whatever stopped it stands, even when every entry reads back queued: what is out is reported, never taken back
        problems.extend(stop + [f"{n}: {s}" for n, s in res["nets"].items() if s != "queued"])
        res["state"] = "partial" if wrote or "queued" in res["nets"].values() else "blocked"

    go()
    try:  # every operation of this package still outstanding, whichever run started it (one this run couldn't settle
        # after an error of production's own, one an earlier run left unanswered or refused): held, never "retry"
        for n, kind, state in con.execute(
                "select net, kind, state from release_ops where package = ? and state in (?, ?, ?, ?)",
                (pk["digest"], *OPEN_OPS, "refused")).fetchall():
            code = "schedule_refused" if state == "refused" else f"{kind}_outcome"
            if n in track and code not in track[n]["unknown"]:
                track[n]["unknown"].append(code)
        if (stored_problem(con, ref, pk) or "").startswith(REPLACED):  # what this package already sent is orphaned
            for (n,) in con.execute("select distinct net from release_ops where package = ?", (pk["digest"],)).fetchall():
                if n in track and "package_replaced" not in track[n]["unknown"]:
                    track[n]["unknown"].append("package_replaced")
    except sqlite3.Error:
        pass
    report = {"contract": PLANNER_CONTRACT, "package": pk["digest"][:12], "state": res["state"], "networks": {}}
    for n in nets:
        t = track[n]
        st = res["nets"].get(n) or ("unknown" if t["unknown"] else "not attempted")
        report["networks"][n] = {
            "state": st, "confirmed": list(t["confirmed"]), "unknown": list(t["unknown"]),
            "operation": t["op"][:12] if t["op"] else None,
            "next_step": "human_check" if t["unknown"] else "none" if st == "queued" else "retry_when_checks_pass"}
    res["report"] = meta["package_report"] = report
    return res


# ---------- supervised mode: one advisory planner check, then a person schedules it (OF-004 rev 3) ----------
#
# production_review.supervised_mcp, never with package_writes. A signed-off package whose every check passes (the
# card's authority, sign-off and release authorization, copy and time, read again by code) also needs: the profile
# ready (common.readiness), its time in Eastern Time, the stored record exactly this run's and its render the
# package's, no planner entry or operation of production's on record for the post, and the exact bytes here and on
# Drive. Then at most one fresh read-only planner check (supervised.planner_check: getScheduledPosts only, advisory,
# never proof of anything), claimed on the record before it is made, and, if all of the above still holds after it,
# one grouped, advisory handoff for a person, who verifies it all again and only then uploads the private file and
# schedules it in Metricool by hand. Production writes nothing to the planner, shares nothing and never records the
# post as scheduled. The handoff is identified by the decision, the package and the approval (the creator's account
# and the two accepted sign-off blocks): an unchanged sync makes no second planner check or report, a run stopped
# anywhere never makes a second check, and a handoff that stops holding is withdrawn (engine/sync.py).
#
# meta["supervised"]["state"]: "checking" (claimed, read under way or interrupted), "spent" (read, but it no longer
# held), "pending" (handed over, not yet known to be in the log), "delivered", "withdrawing", "withdrawn".

SUPERVISED_PRIOR = ("production already has planner entries or operations on record for this post (some may be "
                    "unconfirmed), so it hands nothing over: a person checks the post's entries in Metricool first")


def supervised_problems(cfg: dict, con: sqlite3.Connection, ref: str, pk: dict, meta: dict) -> list[str]:
    """What else a supervised handoff needs beyond package_problems: [] or why not, by name, never a value."""
    why = common.readiness(cfg)
    if why:
        return [NOT_READY + "; ".join(why)]
    if pk.get("timezone") != common.READINESS_TIMEZONE or tz_of(cfg) != common.READINESS_TIMEZONE:
        return [f"the package's time isn't in Eastern Time ({common.READINESS_TIMEZONE})"]
    _, stored = stored_record(con, ref)
    gone = stored_problem(con, ref, pk, stored)
    if gone:
        return [gone]
    if stored != meta:
        return [RECORD_CHANGED]
    render = meta.get("render")
    if not isinstance(render, dict) or any(render.get(k) != pk.get(k) for k in ("version", "file", "drive_id", "sha256",
                                                                                  "md5", "link")):
        return ["production's render record isn't exactly the package's render"]
    if meta.get("metricool") or meta.get("package_report"):
        return [SUPERVISED_PRIOR]
    try:
        n = con.execute("select count(*) from release_ops where ref = ? or package = ?", (ref, pk["digest"])).fetchone()[0]
    except sqlite3.OperationalError as e:
        n = 0 if "no such table" in str(e) else None
    except sqlite3.Error:
        n = None
    if n is None:
        return ["production's record of planner operations couldn't be read, so nothing is handed over"]
    return [SUPERVISED_PRIOR] if n else []


DELIVERED = ("pending", "delivered")  # a handoff that is (or may already be) in the log: withdrawn if it stops holding
OWED = (*DELIVERED, "withdrawing")  # a handoff that may be in the log and isn't withdrawn yet


def predecessors(prior: dict) -> list[dict]:
    """The handoffs a new claim or handoff must carry (as "prev") until each is withdrawn (sync.supervised_withdraw) or
    the new handoff, naming them, is delivered (sync.supervised_handoff): those prior already carried, then prior itself
    if it may be in the log and isn't withdrawn. Only what a withdrawal needs: code, state, package, why."""
    out = [dict(p) for p in prior.get("prev") or [] if isinstance(p, dict) and p.get("code") and p.get("state") in OWED]
    if prior.get("code") and prior.get("state") in OWED:
        out.append({k: prior[k] for k in ("code", "state", "package", "why") if prior.get(k) is not None})
    return out


def _keep(con: sqlite3.Connection, ref: str, meta: dict, base: list) -> bool:
    """meta written only over the exact text in base[0] (this run's last read or write), in one statement: True when
    written (base[0] is then the new text); otherwise another writer got there first and nothing is written."""
    text = json.dumps(meta)
    try:
        con.commit()
        n = con.execute("update publish set meta = ? where source_id = ? and meta = ?", (text, ref, base[0])).rowcount
        con.commit()
    except sqlite3.Error:
        con.rollback()
        n = 0
    if n == 1:
        base[0] = text
        return True
    common.tally("publish record conflicts")
    return False


def supervised_package(cfg: dict, con: sqlite3.Connection, ref: str, card_url: str, meta: dict, res: dict,
                       decision: str | None, seen: dict, base: list, check=None) -> dict:
    """The supervised path, once package_problems passed (seen: the sign-off blocks it accepted; base: [the record's
    text as this run last read or wrote it]). res["state"]: "supervised" with res["supervised"] = {"new", "sig",
    "result"}, "disabled" (not ready) or "blocked".

    The handoff's identity (sig) is the decision, the package and the approval. At most one planner check is ever made
    for one sig, across runs and connections: before the call, a claim (meta["supervised"] state "checking") is written
    over the exact record checked (_keep), and a claim that can't be written makes no call. A claim found later for the
    same sig (an interrupted run: "checking"; a check whose result didn't hold: "spent"; a withdrawn handoff) is never
    followed by a second call: the planner is "unavailable" for that handoff. A new handoff is written as "pending",
    with its own code, over that same record before this returns (new: True); the caller delivers it to the log once
    and marks it "delivered" (sync.supervised_handoff). A pending or delivered handoff with the same sig: new False,
    nothing read or written. Earlier handoffs that may be in the log (predecessors) ride on every claim and new handoff
    as "prev" until withdrawn or replaced in the log, so an interrupted or failed replacement never loses one. The new
    handoff's write drops decision_applied: the decision applied before it is acted on again if given again.
    check: supervised.planner_check, replaceable in tests."""
    import supervised
    pk, problems = meta["package"], res["problems"]
    problems += supervised_problems(cfg, con, ref, pk, meta)
    if problems:
        res["state"] = "disabled" if problems[0].startswith(NOT_READY) else "blocked"
        return res
    problems += package_asset_problems(cfg, con, ref, pk)
    if problems:
        return res
    sig = common.digest({"decision": decision or "", "package": pk["digest"], "creator": common.identity(cfg, "creator"),
                         "approval": seen}, 24)
    prior = meta.get("supervised") if isinstance(meta.get("supervised"), dict) else {}
    if prior.get("sig") == sig and prior.get("state") in DELIVERED:  # handed over already: no second check or report
        res.update(state="supervised", supervised={"new": False, "sig": sig, "result": prior.get("result")})
        return res
    prev = predecessors(prior)  # kept on every claim and handoff until withdrawn or replaced in the log
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if prior.get("sig") == sig:  # claimed once already for exactly this handoff: never a second call
        common.tally("supervised planner checks not repeated")
        result = supervised.unavailable("interrupted" if prior.get("state") == "checking" else "already_checked")
        checked_at = None
    else:
        before = meta.get("supervised", None)
        claim = {"sig": sig, "state": "checking", "claim": secrets.token_hex(6), "at": stamp, **({"prev": prev} if prev else {})}
        meta["supervised"] = claim
        if not _keep(con, ref, meta, base):  # another run or writer got there first: no call, nothing handed over
            if before is None:
                meta.pop("supervised")
            else:
                meta["supervised"] = before
            problems.append(RECORD_CHANGED)
            return res
        result = (check or supervised.planner_check)(cfg, pk)
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        again: dict = {}  # everything again after the (slow) planner read: a change meanwhile stops the handoff
        drift = (package_problems(cfg, con, ref, card_url, meta, again) or supervised_problems(cfg, con, ref, pk, meta)
                 or package_asset_problems(cfg, con, ref, pk))
        if not drift and again != seen:
            drift = ["the sign-off on the card changed while the planner was being checked"]
        if drift:
            if meta.get("supervised") == claim:  # this claim is spent: its sig is never checked again
                meta["supervised"] = dict(claim, state="spent")
                _keep(con, ref, meta, base)
            problems += [f"after the planner check, this no longer holds, so nothing is handed over: {d}" for d in drift]
            return res
    code = "H-" + common.digest({"sig": sig, "at": stamp, "n": secrets.token_hex(4)}, 8)
    meta["supervised"] = {"sig": sig, "state": "pending", "code": code, "package": pk["digest"][:12],
                          "decision": decision or "", "result": result, "checked_at": checked_at, "at": stamp,
                          **({"prev": prev, "replaces": ", ".join(p["code"] for p in prev)} if prev else {})}
    # a handoff is a new state of the post: an earlier decision applied (say Hold at this same time) no longer stands
    # for it, so that decision, given again, is acted on again and withdraws this handoff
    applied = meta.pop("decision_applied", None)
    if not _keep(con, ref, meta, base):
        if applied is not None:
            meta["decision_applied"] = applied
        problems.append(RECORD_CHANGED)
        return res
    res.update(state="supervised", supervised={"new": True, "sig": sig, "result": result})
    return res

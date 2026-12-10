#!/usr/bin/env python3
"""Pre-edit approval: nothing is rendered until the reviewer (e.g. the Dot agent) approves a written edit script.

  new     for each newly ingested video: plan the edit (autoedit.plan_draft) and propose post copy (publish.py),
          write it as a versioned "Pre-edit script" on the matching content-calendar card in Notion (or a new
          card when none matches), set the card's "Pre-edit review" to Pending and stop
  check   for each script waiting on the reviewer, read its card:
            Approved + same version  → apply any corrections the reviewer made in the script, render exactly
                                       that, deliver it, and send it to Metricool as a draft (or swap the video
                                       into the existing Metricool draft)
            Changes requested        → write the next version addressing the reviewer's notes; Pending again
            Pending / other version  → wait
  version <sid> --reason TEXT   write a new script version for an already rendered draft (revise.py uses this
          when the Notion brief changes)

Approval here is for the edit only. Publishing still needs the founder's approval in Metricool.
Config (pipelines/<name>/pipeline.json): "notion": {"calendar": "collection://..."} and the "metricool" block.
Usage: python3 engine/script.py <pipeline> new|check [--ready-dir DIR] [--only src_xxx]
       python3 engine/script.py <pipeline> version <src_xxx> --reason "..."
       python3 engine/script.py <pipeline> show <src_xxx>        (prints the script markdown, posts nothing)
Prints SCRIPTS_POSTED=<n>, RENDERED=<n>, REVISED=<n>, HELD=<n> lines for the watcher.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from logbook import emit, queue_update  # noqa: E402
from autoedit import FFMPEG, brief_sig, db, plan_draft, render_plan, scene_times, visual_timeline  # noqa: E402
from cuts import exercise_key, library, local_date, plan_cuts  # noqa: E402
from common import pipeline  # noqa: E402
from publish import copy_problems, json_in, load_brief, propose_captions, run_claude  # noqa: E402

NOTION_READ = "mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-get-comments"
NOTION_WRITE = ("mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-update-page,"
                "mcp__claude_ai_Notion__notion-create-pages")
NET_NAMES = {"tiktok": "TikTok", "youtube": "YouTube Shorts", "instagram": "Instagram Reels"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def table(con: sqlite3.Connection) -> None:
    con.execute("""create table if not exists scripts (source_id text primary key, version int, status text,
        page_url text, plan text, markdown text, updated_at text, note text)""")


def mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def heading(plan: dict) -> str:
    return f"Pre-edit script v{plan['version']} · {plan['sid']}"


PEOPLE_PROMPT = """Look at the image {sheet}: frames (every 0.25 s) from a shirtless physique clip of ONE man standing at a
bathroom mirror. Is any OTHER person visible anywhere in any frame, including reflected in mirrors? Reflections of the
main man himself (his back or front in the mirror) do NOT count. Reply with only JSON:
{{"other_person": true|false, "where": "which frames / where, or empty"}}"""


def preflight(cfg: dict, plan: dict, man: dict) -> list[str]:
    """Checks the reviewer would otherwise ask for, done before the script is posted (the reviewer checks once)."""
    out = []
    op = plan.get("opener") or {}
    ranges = [(c["clip"], c["in"], c["out"]) for c in op.get("clips") or []]
    ranges += [(r["clip"], r["seg_in"], r["seg_out"]) for r in plan.get("broll") or [] if r.get("shirtless")]
    for clip, a, b in ranges:
        src = cfg["data"].parent / "broll-cache" / clip.split("#")[0]
        sheet = cfg["data"] / "drafts" / plan["sid"] / f"people_{clip.split('#')[0].replace(' ', '_')}_{a}.jpg"
        n = max(1, int((b - a) * 4))
        still = src.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic"}
        inp = ["-loop", "1", "-t", "0.25", "-i", str(src)] if still else ["-ss", str(a), "-t", str(b - a), "-i", str(src)]
        n = 1 if still else n
        subprocess.run([str(FFMPEG), "-v", "error", "-y", *inp, "-vf",
                        f"fps=4,scale=260:-2,tile={min(n, 8)}x{(n + 7) // 8}:padding=2:color=white", "-frames:v", "1",
                        str(sheet)], check=True)
        res = json_in(run_claude(PEOPLE_PROMPT.format(sheet=sheet), tools="Read"))
        if res.get("other_person"):
            raise RuntimeError(f"another person in shirtless range {clip} {a}-{b}: {res.get('where')}")
        out.append(f"No other person in shirtless range {clip.split('#')[0]} {mmss(a)}–{mmss(b)} "
                   f"(checked every 0.25 s, mirrors included; reflections of {speaker(cfg)} himself don't count).")
    if op.get("label"):
        out.append(f"Label \"{' / '.join(op['label'])}\": weight read from the shirtless file name"
                   + (" (MISSING: no weight in the file name, so no weight is shown)" if op.get("weight_missing") else "") + ".")
        out.append("Layout: the label sits below the full title block (any number of lines); title, label and captions use "
                   "the template's TikTok and YouTube Shorts safe zones.")
    tl = visual_timeline(cfg, plan, man)
    out.append(f"Timeline and duration agree: {round(tl[-1]['to'], 1)} s; no gaps or overlaps.")
    mc = float(cfg.get("min_clip_s") or 4.0)
    short = [x for x in tl if x["to"] - x["from"] < mc - 0.05]
    if short:
        raise RuntimeError(f"shots under {mc:g} s: " + ", ".join(f"{x['from']:.1f}-{x['to']:.1f}" for x in short))
    out.append(f"Every shot is on screen at least {mc:g} s.")
    if (plan.get("talking_head") or {}).get("voice_only"):
        out.append("Voice-only source: its picture never appears; every second is the opener or workout footage.")
    probs = copy_problems(cfg, plan.get("copy") or {})
    if probs:
        raise RuntimeError("; ".join(probs))
    tags = re.findall(r"#\w+", ((plan.get("copy") or {}).get("tiktok") or {}).get("text", ""))
    out.append(f"TikTok hashtags: {len(tags)} ({' '.join(tags) or 'none'}), from the controlled set; YouTube: no hashtags.")
    noise, beat = plan.get("noise_db"), float(plan.get("on_camera_beat_s") or 0)
    if noise is not None and noise > (cfg.get("audio") or {}).get("noisy_db", -26) \
            and not (plan.get("talking_head") or {}).get("voice_only"):
        first_broll = next((x["from"] for x in tl if isinstance(x["what"], (list, tuple)) and not x["label"]), None)
        op_end = round(sum(c["out"] - c["in"] for c in op.get("clips") or []), 2)
        if first_broll is not None and first_broll - op_end < beat - 0.05:
            raise RuntimeError("noisy take: no on-camera beat before the workout B-roll")
        out.append(f"Noisy take (background {noise} dBFS between words): {speaker(cfg)} is on camera speaking in sync for "
                   f"{beat:g} s right after the opener, before any workout footage, so viewers see where the noise comes from.")
    return out


def to_markdown(cfg: dict, plan: dict, man: dict | None = None) -> str:
    src, b = plan["source"], plan.get("brief") or {}
    nets = plan.get("networks") or []
    dropped = set(plan.get("drop") or [])
    kept = [sc for sc in plan["scenes"] if sc["n"] not in dropped]
    times = scene_times(plan, man) if man else {}
    lib = {c["file"]: c for c in library(cfg)}
    th = plan.get("talking_head") or {}
    op = plan.get("opener") or {}
    op_len = round(sum(c["out"] - c["in"] for c in op.get("clips") or []), 1)
    broll_of = {n: r for r in plan.get("broll") or [] for n in r["scenes"]}
    tl = visual_timeline(cfg, plan, man) if man else []
    total = round(tl[-1]["to"] if tl else max((e for _, e in times.values()), default=plan["duration_s"]), 1)

    def shot_desc(w) -> str:
        if isinstance(w, (list, tuple)):
            c = lib.get(w[0]) or {}
            what = (f"SHIRTLESS {c.get('view') or ''} view".replace("  ", " ") if c.get("shirtless")
                    else (c.get("exercise") or "B-roll"))
            return f"{what} · {w[0].split('#')[0]} source {mmss(w[1])}–{mmss(w[2])}"
        return "talking head picture (NOT USED: voice only)" if th.get("voice_only") else f"{speaker(cfg)} on camera (talking head)"
    first = kept[0]["spoken"] if kept else ""

    def clip_desc(name: str) -> str:
        c = lib.get(name) or {}
        return (f"{name} ({c.get('exercise') or 'clip'}; {'SHIRTLESS' if c.get('shirtless') else 'not shirtless'}; "
                f"wearing {c.get('outfit') or 'unknown'}; filmed {(c.get('captured') or '')[:16].replace('T', ' ')})")

    L = [f"## {heading(plan)}" + (f" · post {plan['cut']}: {plan.get('cut_name')}" if plan.get("cut") else ""), "",
         f"<b>For Dot:</b> production renders nothing until this exact version is approved. Correct anything below "
         f"directly (title, subtitle, data card, spoken excerpts to drop, caption spelling, post copy), then set "
         f"<b>Pre-edit review</b> to <b>Approved</b>, or to <b>Changes requested</b> with the reason under "
         f"\"Dot's notes\". Approving the edit clears rendering only: release needs {speaker(cfg)}'s sign-off on the "
         f"finished render under the card's Founder sign-off heading.", "",
         "<b>Renderer limits</b> (not editorial rules): production can keep, drop or restore whole scenes, remove exact "
         "words inside a scene, set a scene's exact source start or end time, change on-screen text and caption spelling, and pick B-roll; it can't add words, reorder "
         "sentences, crop, reframe, or change speed. A request beyond that is reported as blocked instead of "
         "being posted as a new version.", "",
         "### Overview",
         f"- <b>Concept:</b> {b.get('name') or plan['title']}"
         + ("" if b else " (no planned card matched; production created this card)"),
         f"- <b>Networks:</b> {', '.join(NET_NAMES.get(n, n) for n in nets)} (one edit for all)",
         f"- <b>Opening:</b> " + (f"{op_len} s opener clip(s) with {speaker(cfg)}'s voice over them, then " if op else "")
         + f"title \"{plan['title']}\"" + (f" / subtitle \"{plan['subtitle']}\"" if plan.get('subtitle') else "")
         + f", first words \"{first[:140]}\"",
         *([f"- <b>Context for a new viewer:</b> {plan['context_note']}"] if plan.get("context_note") else []),
         *([f"- <b>Payoff lands:</b> {payoff_check(plan)[1]}"] if plan.get("payoff_lands") else []),
         f"- <b>Takeaway:</b> {plan.get('takeaway') or '—'}",
         f"- <b>Expected duration:</b> about {total} s (talking head {src['duration_s']} s; "
         + (f"{len(kept)} of {len(plan['scenes'])} spoken scenes kept; " if dropped else "")
         + "natural pauses kept; only silences over ~1.7 s shortened)",
         f"- <b>Talking head:</b> {src['filename']}, recorded {local_date(src.get('created')) or 'date unknown'}"
         + (f", {speaker(cfg)} wearing {th['outfit']}" if th.get("outfit") else ""),
         f"- <b>Other footage:</b> " + ("; ".join(clip_desc(n) for n in dict.fromkeys(
             [c["clip"] for c in op.get("clips") or []] + [r["clip"] for r in plan.get("broll") or []])) or "none"),
         "- <b>Check before approving:</b>" + ("" if plan.get("flags") else " nothing flagged"),
         *[f"    - {f}" for f in plan.get("flags") or []], ""]
    if plan.get("checks"):
        L += ["<b>Production checks (done before review):</b>", *[f"- {c}" for c in plan["checks"]], ""]
    if plan.get("quality"):
        L += [f"<b>Why production thinks this cut works:</b> {plan['quality']}", ""]
    if man:
        L += ["### Visual timeline (exact, no overlaps)",
              "What is on screen at each moment of the finished video. The voice runs continuously underneath; the "
              "scenes below say which words are heard when.", ""]
        for x in tl:
            L.append(f"- {mmss(x['from'])}–{mmss(x['to'])} · {shot_desc(x['what'])}"
                     + (" · label on screen, captions low" if x.get("label") else ""))
        L.append("")
    L += ["### Scenes",
          "Word-by-word captions of exactly what is said; title stays on screen. Jump cuts where pauses or left-out "
          "lines are removed; nothing is reordered.", ""]
    if op:
        L += [f"<b>Opener · output 0:00–{mmss(op_len)}</b>",
              *[f"- Viewers see: {clip_desc(c['clip'])}, source {mmss(c['in'])}–{mmss(c['out'])}" for c in op.get("clips")],
              "- Heard: the voice starts at 0:00 with the first scene below; the opener is picture only, captions placed low",
              f"- On screen: title" + (" + subtitle" if plan.get("subtitle") else "")
              + (f"; label \"{' / '.join(op.get('label') or [])}\" until the opener ends" if op.get("label") else ""), ""]
    for sc in plan["scenes"]:
        if sc["n"] in dropped:
            L += [f"<b>Scene {sc['n']} · left out</b> · \"{sc['spoken'][:90]}{'…' if len(sc['spoken']) > 90 else ''}\"", ""]
            continue
        a, e = times.get(sc["n"], (sc["out_start"], sc["out_end"]))
        r = broll_of.get(sc["n"])
        see = ((f"Shirtless footage {clip_desc(r['clip'])} while he talks about his physique; label "
                f"\"{' / '.join(op.get('label') or [])}\" shown, captions low" if r.get("shirtless") else
                f"B-roll {clip_desc(r['clip'])}, reps only: the whole set or its end through the final rep (set "
                f"{mmss(r['seg_in'])}–{mmss(r['seg_out'])}); {speaker(cfg)}'s voice continues")
               + (f". Why: {r['why']}" if r.get("why") else "")) if r \
            else (f"{speaker(cfg)} on camera" + (" (after the opener)" if op and sc is kept[0] else ""))
        if tl:
            parts = [x for x in tl if x["from"] < e - 0.05 and x["to"] > a + 0.05]
            see = "; ".join(f"{mmss(max(x['from'], a))}–{mmss(min(x['to'], e))} {shot_desc(x['what'])}" for x in parts)
            if r and r.get("why"):
                see += f". Why this footage: {r['why']}"
        L += [f"<b>Scene {sc['n']} · output {mmss(a)}–{mmss(e)} · talking head {mmss(sc['src_in'])}–{mmss(sc['src_out'])}</b>",
              f"- Viewers see: {see}",
              f"- Spoken: \"{sc['spoken']}\"",
              *[f"- Cut inside this scene: \"{c['text']}\" (words {c['words'][0]}–{c['words'][1]}"
                + (f", source {mmss(man['transcript']['words'][c['words'][0]]['start'])}–"
                   f"{mmss(man['transcript']['words'][c['words'][1]]['end'])}" if man else "") + "); not heard or captioned"
                for c in plan.get("cuts") or [] if c["scene"] == sc["n"]],
              *[f"- Exact source " + " and ".join(x for x in [
                  f"start {mmss(t['start_at'])} ({t['start_at']:.2f} s)" if t.get("start_at") is not None else "",
                  f"end {mmss(t['end_at'])} ({t['end_at']:.2f} s)" if t.get("end_at") is not None else ""] if x)
                + ", as measured by the reviewer" for t in plan.get("scene_times") or [] if t["scene"] == sc["n"]],
              "- On screen: captions of the spoken line"
              + ("; title" + (" + subtitle" if plan.get("subtitle") else "") + " appear" if sc is kept[0] and not op else "")
              + (f"; data card: {' / '.join(plan['data_card']['lines'])}" if plan.get("data_card")
                 and sc["words"][0] <= (plan["data_card"].get("from_word") or -1) <= sc["words"][1] else ""), ""]
    if plan.get("audience") or plan.get("follow_reason") or kept:
        L += ["### Growth check",
              f"- <b>Audience:</b> {plan.get('audience') or '(not stated)'}",
              f"- <b>First frame + first line:</b> {shot_desc(tl[0]['what']) if tl else 'talking head'} + \"{first}\"",
              f"- <b>Payoff:</b> {plan.get('takeaway') or ''}",
              f"- <b>Reason to follow:</b> {plan.get('follow_reason') or 'none (not forced)'}", ""]
    if plan.get("hold") and plan.get("recording_prompt"):
        L += [f"<b>Held by production; recording prompt for the next brief:</b> {plan['recording_prompt']}", ""]
    L += ["### On-screen text",
          f"- Title: \"{plan['title']}\"",
          f"- Subtitle: " + (f"\"{plan['subtitle']}\"" if plan.get("subtitle") else "none"),
          f"- Label: " + (" / ".join(op.get("label") or []) or "none"),
          f"- Data card: " + (" / ".join(plan["data_card"]["lines"]) if plan.get("data_card") else "none"),
          f"- Caption spelling fixes: " + (", ".join(f"\"{f['w']}\"" for f in plan.get("fixes") or []) or "none"), "",
          "### Post copy (separate from on-screen text)"]
    for n in nets:
        c = (plan.get("copy") or {}).get(n) or {}
        L.append(f"<b>{NET_NAMES.get(n, n)}</b>")
        if n == "youtube":
            L += [f"- Title: {c.get('title', '')}", f"- Description: {c.get('description', '')}",
                  f"- Tags: {', '.join(c.get('tags') or [])}"]
        else:
            if c.get("title"):
                L.append(f"- Title: {c.get('title')}")
            L.append(f"- Caption: {c.get('text', '')}")
    L += ["", "### Dot's notes", "- (write changes requested here)", ""]
    return "\n".join(L)


# ---------- Notion ----------

POST_PROMPT = """Write a pre-edit script to the Notion page {page}. Do not ask for confirmation; this is pre-approved.
1. Use notion-update-page with command insert_content and position {{"type": "end"}} to append the markdown
   between the markers below EXACTLY as given (do not reword, shorten or reformat it).
2. Use notion-update-page with command update_properties to set "Pre-edit review" to "Pending" and
   "Script version" to "{version}". If its Status is "Idea" or "Ready to film", also set Status to "In review".
Change nothing else on the page. Reply with only DONE or the error.
<<<MARKDOWN
{md}
MARKDOWN>>>"""

CREATE_PROMPT = """In the Notion data source {calendar}, create one page with notion-create-pages
(parent: the data source). Properties: Name = {name}, Status = "In review", Platform = {platforms},
"Pre-edit review" = "Pending", "Script version" = "{version}". Page content: the markdown between the markers,
EXACTLY as given (do not reword, shorten or reformat it). Do not ask for confirmation; this is pre-approved.
Reply with only the new page's URL.
<<<MARKDOWN
{md}
MARKDOWN>>>"""

READ_PROMPT = """Read the Notion page {page} (fetch it, and read its comments with notion-get-comments). Read-only.
Return ONLY one JSON object:
{{"review": "<value of the property Pre-edit review, or null>",
  "version": "<value of the property Script version, or null>",
  "section": "<the full text of the section headed '{heading}' up to the next 'Pre-edit script' heading or
              the end of the page, verbatim>",
  "notes": "<everything written under that section's 'Dot's notes' heading plus any page comments made after
            {since}, verbatim; empty string if none>"}}"""

RECONCILE_PROMPT = """A reviewer approved this pre-edit script for a short video, possibly after correcting it.
ORIGINAL PLAN (JSON, what production wrote):
{plan}
THE APPROVED SCRIPT AS IT NOW READS IN NOTION:
{section}
REVIEWER NOTES:
{notes}

Work out what the reviewer changed. Only these changes can be rendered from this single take: the title,
subtitle, data card lines (or removing it), dropping whole scenes (by scene number), spelling fixes to caption
words, and the post copy per network. Ignore pure formatting differences (bold, escaping, spacing).
Already how production renders, so NOT unsupported: keeping natural pauses (only silences over ~1.7 s are shortened),
joining only whole thoughts, no added music, no B-roll/opener/inserts on a room take. Also NOT unsupported (nothing to
render): edits to review-only text such as the growth check, audience or reason to follow, and instructions about
publishing (e.g. leave the platform drafts unpublished: production never publishes on its own).
Return ONLY one JSON object:
{{"changed": true|false,
  "title": "...", "subtitle": "..." or null, "data_card_lines": [..] or null,
  "drop": [scene numbers to leave out],
  "caption_fixes": [{{"scene": n, "from": "word as written in the plan", "to": "corrected word"}}],
  "copy": {{network: {{...same keys as the plan's copy...}}}},
  "unsupported": ["any requested change that needs something else, e.g. reordering, new footage, B-roll"]}}
Give the final values (unchanged ones copied from the plan)."""

REVISE_PROMPT = """You revise a pre-edit script for a short video after the reviewer asked for changes.
CURRENT PLAN (JSON): {plan}
EARLIER VERSIONS OF THIS POST (which scenes each one kept; when the reviewer refers to an earlier version, e.g.
"preserve v6's intro and body", take its scenes from here, not from memory):
{history}
WHY A NEW VERSION IS NEEDED: {reason}
Allowed changes from this single take: title, subtitle, data card lines (or none), which whole scenes to leave
out (drop is the COMPLETE list: a scene not in it is kept, so leaving a dropped scene out of it restores it), removing
exact words or a short stretch inside a kept scene (a filler word, a false start, stray words at a join), spelling
fixes to caption words, post copy per network. Never invent words the speaker did not say, and never reorder.
Return ONLY one JSON object with the same keys as RECONCILE: changed, title, subtitle, data_card_lines, drop,
caption_fixes [{{"scene": n, "from": "...", "to": "..."}}], copy,
cut_words [{{"scene": n, "text": "the exact words to remove, verbatim from that scene's spoken text"}}],
scene_times [{{"scene": n, "start_at": seconds or null, "end_at": seconds or null}}] (an exact source-time in- or out-point
for a kept scene when the reviewer gives one, e.g. a measured handover between two words; at most half a second from
where the transcript puts that scene's first or last kept word),
unsupported (only changes to the cut itself, meaning what is heard, seen or written, that the allowed changes above
can't make, e.g. reordering or words he never said; empty if all were made. Never list what production does
automatically after approval: rendering, the file name, uploading to the ready folder, playback checks at normal
speed, checking joins for clipped words or stray audio. Never list things you can't hear at script stage),
notes_for_reviewer (anything the reviewer should check on this version, e.g. a caption that may be misheard),
and payoff_lands: where the payoff promised by the (new) title/hook lands in the scenes you keep:
{{"promise": "what the title/hook promises", "kind": "spoken|visual|none", "scene": n, "quote": "the speaker's exact
words that deliver it", "clip": "B-roll file name if visual", "visual": "what is seen", "why": "if none: what's missing"}}.
Never pick a line that only restates the plan or gives context; if no kept line or footage delivers it, kind = none."""


def post_script(cfg: dict, plan: dict, md: str) -> str:
    page = (plan.get("brief") or {}).get("page_url")
    ver = f"v{plan['version']} · {plan['sid']}"
    if page:
        out = run_claude(POST_PROMPT.format(page=page, version=ver, md=md), tools=NOTION_WRITE, timeout=900)
        if "DONE" not in out:
            raise RuntimeError("Notion did not take the script: " + out.strip()[-300:])
        return page
    plats = json.dumps([NET_NAMES.get(n, n) for n in plan.get("networks") or []])
    out = run_claude(CREATE_PROMPT.format(calendar=cfg["notion"]["calendar"], name=json.dumps(plan["title"]),
                                          platforms=plats, version=ver, md=md), tools=NOTION_WRITE, timeout=900)
    m = re.search(r"https://[^\s\"')]*notion\.(?:so|com)[^\s\"')]*", out)
    if not m:
        raise RuntimeError("Notion card not created: " + out.strip()[-300:])
    return m.group(0)


def _w(t: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(t or "").lower().replace("’", "'").replace("'", ""))


def payoff_check(plan: dict) -> tuple[bool, str]:
    """Where the payoff promised by the title/hook lands, checked against the plan by code: a spoken line must be the
    speaker's exact words in a kept scene; a visual must be footage that is actually in the post.
    (True, the "Payoff lands" text) or (False, why it doesn't land)."""
    pay = plan.get("payoff_lands") or {}
    promise = pay.get("promise") or "(not stated)"
    kept = [sc for sc in plan.get("scenes") or [] if sc["n"] not in (plan.get("drop") or [])]
    kind = pay.get("kind")
    if kind == "spoken":
        sc = next((x for x in kept if x["n"] == pay.get("scene")), None)
        q, sp = _w(pay.get("quote")), _w(sc["spoken"]) if sc else []
        if not sc:
            return False, f"the payoff scene {pay.get('scene')} isn't in this cut (promise: {promise})"
        if not q or not any(sp[i:i + len(q)] == q for i in range(len(sp) - len(q) + 1)):
            return False, f"the payoff quote isn't the speaker's exact words in scene {sc['n']} (promise: {promise})"
        return True, (f"Scene {sc['n']}, source {mmss(sc['src_in'])}–{mmss(sc['src_out'])}: \"{pay['quote']}\" "
                      f"(delivers: {promise})")
    if kind == "visual":
        runs = [b for b in plan.get("broll") or [] if b.get("clip") == pay.get("clip")]
        op = plan.get("opener") or {}
        if runs:
            by_n = {x["n"]: x for x in kept}
            ns = [n for b in runs for n in b["scenes"] if n in by_n]
            if ns:
                return True, (f"Visual: {pay.get('visual') or pay.get('clip')} ({pay.get('clip')}, over scenes "
                              f"{ns[0]}–{ns[-1]}, source {mmss(by_n[ns[0]]['src_in'])}–{mmss(by_n[ns[-1]]['src_out'])}) "
                              f"(delivers: {promise})")
        if op and pay.get("clip") and pay.get("clip") in json.dumps(op):
            return True, f"Visual: {pay.get('visual') or pay.get('clip')} (the opener, {pay['clip']}) (delivers: {promise})"
        return False, f"the payoff footage {pay.get('clip') or '(none named)'} isn't in this cut (promise: {promise})"
    return False, (pay.get("why") or "the take never delivers what the title promises") + f" (promise: {promise})"


PAYOFF_VERIFY_PROMPT = """You are a strict editor checking ONE claim before a short video counts as a finished clip.
On-screen title: "{title}"
Hook (first words): "{hook}"
The planner claims this payoff lands: {claim}
The words the viewer hears, in order:
{spoken}

Does the claimed line or visual, as the viewer gets it, actually deliver what the title and hook promise?
- A "why" title needs the speaker's actual reason. For "why X first / before Y" the reason must be for the ORDER.
- These do NOT deliver a reason: the goal or context ("I'm leaning out"), the plan or routine ("I do cardio, then
  lift"), reassurance that X won't hurt Y ("it won't leave me exhausted", "it's only 20 minutes"), or advice without
  the reason ("if you're leaning out, start with cardio").
- Don't infer a reason the speaker didn't say, however obvious it seems.
Reply with only JSON: {{"lands": true|false, "why": "one sentence"}}"""


def payoff_verified(cfg: dict, plan: dict) -> tuple[bool, str]:
    """payoff_check by code, then an independent strict read of whether that line answers the title. Fails closed."""
    ok, line = payoff_check(plan)
    if not ok:
        return ok, line
    kept = [sc for sc in plan.get("scenes") or [] if sc["n"] not in (plan.get("drop") or [])]
    try:
        v = json_in(run_claude(PAYOFF_VERIFY_PROMPT.format(
            title=plan.get("title"), hook=kept[0]["spoken"] if kept else "", claim=line,
            spoken="\n".join(f"{sc['n']}: {sc['spoken']}" for sc in kept)), timeout=300))
    except Exception as e:  # noqa: BLE001
        return False, f"production couldn't verify the payoff ({str(e)[-120:]}); it isn't counted as landing"
    if v.get("lands") is True:
        return True, line
    return False, f"the claimed payoff ({line}) doesn't deliver the title: {v.get('why') or 'no reason given'}"


def overlapping(scenes: list) -> set:
    """Scenes whose words were already spoken by an earlier scene (a planning slip): always dropped, never heard twice."""
    out, last = set(), -1
    for sc in sorted(scenes, key=lambda x: (x["words"][0], x["n"])):
        if sc["words"][0] <= last:
            out.add(sc["n"])
        last = max(last, sc["words"][1])
    return out


def version_history(cfg: dict, key: str) -> str:
    """Scenes kept (and words cut) by each earlier version of a post, read from the scripts production posted."""
    sid, tag = (key.split("#")[0], f"-{key.split('#')[1]}") if "#" in key else (key, "")
    d, out = cfg["data"] / "drafts" / sid, []
    files = sorted(d.glob(f"script{tag}-v*.md"), key=lambda f: int(re.search(r"-v(\d+)\.md$", f.name)[1])) \
        if d.is_dir() else []
    for f in files:
        md = f.read_text()
        kept = re.findall(r"<b>Scene (\d+) · output", md)
        cut = re.findall(r'Cut inside this scene: "([^"]*)"', md)
        v = re.search(r"-v(\d+)\.md$", f.name)[1]
        out.append(f"v{v}: kept scenes {', '.join(kept) or 'none'}" + (f"; words cut: {', '.join(cut)}" if cut else ""))
    return "\n".join(out) or "(none saved)"


def find_words(words: list, sc: dict, text: str | None) -> tuple[int, int] | None:
    """Word index span of `text` inside scene `sc` (first exact match by normalized words), or None."""
    want = _w(text)
    if not want:
        return None
    lo, hi = sc["words"]
    toks = [(i, (_w(words[i]["w"]) or [""])[0]) for i in range(lo, hi + 1)]
    for k in range(len(toks) - len(want) + 1):
        if [t for _, t in toks[k:k + len(want)]] == want:
            return toks[k][0], toks[k + len(want) - 1][0]
    return None


EXACT_SLACK = 0.5  # how far an exact in/out point may sit from the transcript's word timing


def exact_time_ok(t: dict, by_n: dict, words: list, cut_out: set, dropped: set) -> tuple[dict | None, str]:
    """An exact source in/out point for a kept scene, checked against that scene's own first/last kept word: inside
    that word or within EXACT_SLACK of its outer edge, so it can't reach into other speech or remove the word."""
    sc = by_n.get(t.get("scene"))
    if not sc or sc["n"] in dropped:
        return None, f"exact time for scene {t.get('scene')}: that scene isn't in this version"
    mine = [i for i in range(sc["words"][0], sc["words"][1] + 1) if i not in cut_out]
    if not mine:
        return None, f"exact time for scene {sc['n']}: no words left in it"
    out = {"scene": sc["n"]}
    try:
        if t.get("end_at") is not None:
            e, last = float(t["end_at"]), words[mine[-1]]
            if not (last["start"] + 0.05 <= e <= last["end"] + EXACT_SLACK):
                return None, (f"end scene {sc['n']} at {e:.2f} s: its last word \"{last['w']}\" runs "
                              f"{last['start']:.2f}–{last['end']:.2f} s, so that point would cut it off or reach past it")
            out["end_at"] = round(e, 3)
        if t.get("start_at") is not None:
            a, first = float(t["start_at"]), words[mine[0]]
            if not (first["start"] - EXACT_SLACK <= a <= first["end"] - 0.05):
                return None, (f"start scene {sc['n']} at {a:.2f} s: its first word \"{first['w']}\" runs "
                              f"{first['start']:.2f}–{first['end']:.2f} s, so that point would cut it off or reach before it")
            out["start_at"] = round(a, 3)
    except (TypeError, ValueError):
        return None, f"exact time for scene {sc['n']}: not a number"
    return (out, "") if len(out) > 1 else (None, f"exact time for scene {sc['n']}: no time given")


def cut_indices(plan: dict) -> set[int]:
    """Word indices removed inside kept scenes (plan["cuts"])."""
    return {i for c in plan.get("cuts") or [] for i in range(c["words"][0], c["words"][1] + 1)}


def apply_changes(plan: dict, ch: dict, words: list) -> dict:
    p = dict(plan)
    p["title"] = ch.get("title") or plan["title"]
    p["subtitle"] = ch.get("subtitle") or None
    lines = ch.get("data_card_lines")
    p["data_card"] = ({**(plan.get("data_card") or {}), "lines": lines[:3]} if lines else None)
    valid = {sc["n"] for sc in plan["scenes"]}
    p["drop"] = sorted({int(n) for n in ch.get("drop") or [] if int(n) in valid} | overlapping(plan["scenes"]))
    fixes = {f["i"]: f for f in plan.get("fixes") or []}
    by_n = {sc["n"]: sc for sc in plan["scenes"]}
    for f in ch.get("caption_fixes") or []:
        sc = by_n.get(f.get("scene"))
        if not sc or not f.get("to"):
            continue
        for i in range(sc["words"][0], sc["words"][1] + 1):
            cur = fixes.get(i, {}).get("w") or words[i]["w"]
            if cur.strip(".,?!").lower() == str(f.get("from", "")).strip(".,?!").lower():
                fixes[i] = {"i": i, "w": f["to"]}
                break
    p["fixes"] = sorted(fixes.values(), key=lambda f: f["i"])
    if ch.get("copy"):
        p["copy"] = {n: ch["copy"].get(n) or (plan.get("copy") or {}).get(n) for n in plan.get("networks") or []}
    p["unsupported"] = list(ch.get("unsupported") or [])
    if "cut_words" in ch:  # the revision states the complete set of word cuts
        cuts = []
        for c in ch.get("cut_words") or []:
            sc = by_n.get(c.get("scene"))
            span = find_words(words, sc, c.get("text")) if sc else None
            if span:
                cuts.append({"scene": sc["n"], "words": list(span), "text": " ".join(words[i]["w"] for i in
                                                                               range(span[0], span[1] + 1)).strip()})
            else:
                p["unsupported"].append(f"remove \"{c.get('text')}\" from scene {c.get('scene')}: those exact words "
                                        "aren't in that scene")
        p["cuts"] = cuts
    if "scene_times" in ch:  # the revision states the complete set of exact in/out points
        p["scene_times"] = []
        cut_out = {i for c in p.get("cuts") or [] for i in range(c["words"][0], c["words"][1] + 1)}
        for t in ch.get("scene_times") or []:
            if not isinstance(t, dict) or (t.get("start_at") is None and t.get("end_at") is None):
                continue  # "leave this scene as it is": nothing to set, nothing blocked
            ok, why = exact_time_ok(t, by_n, words, cut_out, set(p["drop"]))
            if ok:
                p["scene_times"].append(ok)
            else:
                p["unsupported"].append(why)
    if ch.get("payoff_lands"):
        p["payoff_lands"] = ch["payoff_lands"]
    return p


# ---------- stages ----------

def speaker(cfg: dict) -> str:
    """The person on camera, as scripts name them (pipeline.json "speaker")."""
    return cfg.get("speaker") or "the speaker"


def brief_record(cfg: dict, con: sqlite3.Connection, key: str, page: str | None = None) -> dict:
    """The signature of the brief on the post's OWN card, and which card it was taken from. Empty when that brief
    hasn't been read yet: revise then records it on its first look instead of treating it as a change."""
    from brief import post_brief
    b = post_brief(cfg, con, key, card=page, cached_only=True)
    import notion_api
    fp = notion_api.brief_fingerprint(cfg, page or (b or {}).get("page_url"))
    return {**({"sig": brief_sig(b), "sig_page": b.get("page_url")} if b else {}), **({"rb_sig": fp} if fp else {})}


def base_sid(key: str) -> str:
    """A post key is the source id, plus "#c<n>" when one take makes several posts."""
    return key.split("#")[0]


def last_exercise(con: sqlite3.Connection) -> str | None:
    """Exercise of the most recently scripted post (no two posts in a row may use the same workout)."""
    for (plan_s,) in con.execute("select plan from scripts where status != 'superseded' order by updated_at desc limit 5"):
        br = [b for b in (json.loads(plan_s).get("broll") or []) if not b.get("shirtless")]
        if br:
            return br[0].get("exercise")
    return None


def unscripted(con: sqlite3.Connection, only: str | None = None) -> list:
    """Transcribed videos with no script yet (no drafts row: not posted, skipped, held or failed). This, not "transcribed
    in this run", is what the script step works from, so a run cut off between transcribing and scripting catches up."""
    return con.execute("select id, manifest from sources where id not in (select (case when instr(source_id,'#') > 0 then "
                       "substr(source_id, 1, instr(source_id,'#') - 1) else source_id end) from drafts)"
                       + (" and id = ?" if only else ""), (only,) if only else ()).fetchall()


def new_scripts(cfg: dict, con: sqlite3.Connection, only: str | None) -> None:
    rows = unscripted(con, only)
    posted = 0
    for sid, mpath in rows:
        man = json.loads(Path(mpath).read_text())
        print(f"script {sid} {man['filename']}", flush=True)
        try:
            res = plan_cuts(cfg, sid, man, last_exercise=last_exercise(con))
            if not res["posts"]:
                con.execute("insert or replace into drafts values (?, 'skipped', null, null, ?, ?)",
                            (sid, now(), json.dumps({"reason": res.get("not_used") or "no post reached the standard",
                                                     "rejected": res.get("rejected")})))
                con.commit()
                print(f"  no posts: {res.get('not_used')}")
                continue
            held = [p for p in res["posts"] if p.get("hold")]
            for p in held:  # no payoff yet: source material with a recording prompt, not a script for the reviewer
                source_material(cfg, con, f"{sid}#c{p['cut']}", p, p.get("payoff_why") or "the take never delivers "
                                "what the title promises")
            if held:
                con.execute("insert or replace into drafts values (?, 'held', null, null, ?, ?)",
                            (f"{sid}#held", now(), json.dumps({"recording_prompts": [
                                {"title": p["title"], "prompt": p.get("recording_prompt")} for p in held]})))
            for plan in [p for p in res["posts"] if not p.get("hold")]:  # each post: own card, versions, draft
                key = f"{sid}#c{plan['cut']}"
                posted += bool(post_new_version(cfg, con, key, man, plan, 1, "first version"))
                con.commit()
        except Exception as e:  # noqa: BLE001
            con.execute("insert or replace into drafts values (?, 'failed', null, null, ?, ?)",
                        (sid, now(), json.dumps({"reason": "script: " + str(e)[-400:]})))
            print(f"  FAILED {str(e)[-300:]}")
        con.commit()
    print(f"SCRIPTS_POSTED={posted}")


def post_new_version(cfg: dict, con: sqlite3.Connection, key: str, man: dict, plan: dict, version: int,
                     note: str) -> None:
    sid = base_sid(key)
    mc = cfg.get("metricool") or {}
    asked = version
    version = max(version, used_version(cfg, (plan.get("brief") or {}).get("page_url")) + 1)
    if version != asked:  # a number already used on the card (e.g. a withdrawn version): this note names the real one
        plan["flags"] = [re.sub(rf"^v{asked} addresses:", f"v{version} addresses:", str(f)) for f in plan.get("flags") or []]
    plan["version"] = version
    if "payoff_lands" in plan:  # standing rule: a script is only a finished clip if its promised payoff lands
        ok, why = payoff_verified(cfg, plan) if not plan.get("payoff_ok") else (True, "")
        if not ok:
            source_material(cfg, con, key, plan, why)
            return False
    plan["networks"] = plan.get("networks") or mc.get("networks", ["tiktok"])
    if not plan.get("copy"):
        plan["copy"] = propose_captions(cfg, man, plan["title"], plan["networks"], load_brief(cfg, sid))
    plan.pop("payoff_ok", None)  # verified for this posting only; a later version is checked again
    plan["checks"] = preflight(cfg, plan, man)  # the reviewer checks once: verify everything first
    md = to_markdown(cfg, plan, man)
    page = post_script(cfg, plan, md)
    plan["brief"] = dict(plan.get("brief") or {}, page_url=page)  # later versions go on the same card
    if not plan["brief"].get("sig"):  # record the brief of the post's own card, or revise sees it as "changed"
        plan["brief"].update(brief_record(cfg, con, key, page))
    con.execute("insert or replace into scripts values (?,?,?,?,?,?,?,?)",
                (key, version, "pending", page, json.dumps(plan), md, now(), note))
    if not con.execute("select 1 from drafts where source_id = ?", (key,)).fetchone():
        con.execute("insert into drafts values (?, 'script', ?, null, ?, null)", (key, plan["title"], now()))
    (cfg["data"] / "drafts" / sid).mkdir(parents=True, exist_ok=True)
    tag = f"-c{plan['cut']}" if plan.get("cut") else ""
    (cfg["data"] / "drafts" / sid / f"script{tag}-v{version}.md").write_text(md)
    print(f"  posted script v{version} → {page}")
    emit(cfg, key, "Note", f"Script v{version} posted for review: {plan['title']}",
         (f"Why a new version: {note}" if note else "New post from a recording.") + " Review it on the card.",
         card=page.split("?")[0], for_="Dot", prod_status="Script posted")
    return True


def source_material(cfg: dict, con: sqlite3.Connection, key: str, plan: dict, why: str) -> None:
    """No finished clip: the take is kept as source material, with a recording prompt for the missing payoff."""
    prompt = plan.get("recording_prompt") or f"Record the line that delivers: {(plan.get('payoff_lands') or {}).get('promise') or plan.get('title')}"
    page = (plan.get("brief") or {}).get("page_url")
    if con.execute("select 1 from scripts where source_id = ?", (key,)).fetchone():
        con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                    (f"source material: {why}"[:500], now(), key))
    print(f"{key}: no script posted, the payoff doesn't land: {why}")
    emit(cfg, key, "Held", f"Source material, not a finished clip: {plan.get('title')}",
         f"No script was posted. {why[0].upper() + why[1:]}. Production keeps the take as source material. "
         f"To finish it, record: {prompt}", card=page.split("?")[0] if page else None, status="Open", for_="Dot",
         prod_status="Banked")


# Rendered posts not scheduled, published or gone: the reviewer may still ask for changes after watching the render.
RENDERED_ANY_SQL = ("s.status = 'rendered' and not exists (select 1 from publish p where p.source_id = s.source_id "
                    "and p.status in ('scheduled', 'published', 'gone'))")
# Within this window, rendered posts are also read by Claude if the direct card read fails; older ones only directly.
RENDERED_OPEN_SQL = RENDERED_ANY_SQL + " and s.updated_at >= datetime('now', '-14 days')"


VERSION_NOTES = ("Not possible from this take:", "New version because:")


def used_version(cfg: dict, page: str | None) -> int:
    """The highest "Pre-edit script vN" already on the card (withdrawn ones included), read directly; 0 if unknown.
    A new version always takes the next unused number."""
    import notion_api
    if not page:
        return 0
    try:
        heads = [notion_api.plain((b.get(b["type"]) or {}).get("rich_text")) for b in notion_api.children(cfg, notion_api.page_id(page))
                 if b.get("type", "").startswith("heading_")]
    except notion_api.NotionError:
        return 0
    return max([int(m.group(1)) for h in heads if (m := re.match(r"\s*Pre-edit script v(\d+)\b", h))] or [0])


def base_flags(flags: list | None) -> list:
    """A version's own review flags without the notes written for earlier versions ("Not possible from this take",
    "vN addresses", "New version because"): those stay on the versions they were written for. Items still open
    come back from this revision's own result."""
    return [f for f in flags or [] if not (str(f).startswith(VERSION_NOTES) or re.match(r"v\d+ addresses:", str(f)))]


def change_requested(cfg: dict, page: str, version: int, fallback: bool) -> bool:
    """For a rendered post: does its card say Changes requested on the current version? Read directly (cheap, no
    model). If the direct read fails, `fallback` says whether to let Claude read the card instead."""
    import notion_api
    try:
        c = notion_api.card(cfg, page)
    except notion_api.NotionError:
        return fallback
    return c["review"] == "Changes requested" and c["script_version"] == version


def supersede(cfg: dict, con: sqlite3.Connection, sid: str, version: int) -> None:
    """A change request on a rendered version: that render can no longer be released, whatever sign-off it had. Its
    drafts stay unpublished with the old video until the new version is approved and rendered."""
    row = con.execute("select meta from publish where source_id = ?", (sid,)).fetchone()
    if row:
        meta = json.loads(row[0] or "{}")
        meta.setdefault("render", {})["superseded"] = now()
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(meta), sid))
    r = (json.loads(row[0] or "{}").get("render") if row else None) or {}
    card = con.execute("select page_url from scripts where source_id = ?", (sid,)).fetchone()
    if card and card[0]:
        queue_update(cfg, card[0].split("?")[0], {"Footage or edit": f"Render v{version} · {r.get('file') or ''} · "
                     "SUPERSEDED: changes requested, not for release. The next version is being prepared."})
    print(f"{sid}: render v{version} superseded by the change request")


def retry_swaps(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None, only: str | None = None) -> None:
    """Metricool swaps that failed or didn't verify are retried here, until done or their render is replaced."""
    if not ready_dir or not con.execute("select name from sqlite_master where name='publish'").fetchone():
        return
    from revise import swap_into_metricool
    for psid, pmeta in con.execute("select source_id, meta from publish where status = 'draft' and "
                                   "json_extract(meta, '$.swap_pending.output') is not null").fetchall():
        if only and psid != only:
            continue
        pm = json.loads(pmeta)
        pend = pm["swap_pending"]
        cur = con.execute("select d.output, s.status from drafts d left join scripts s on s.source_id = d.source_id "
                          "where d.source_id = ?", (psid,)).fetchone()
        if not cur or cur[0] != pend.get("output") or cur[1] != "rendered":  # a newer version or a change request
            pm["swap_pending"] = None  # replaced by a newer version: its own render is swapped in when it's made
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(pm), psid))
            con.commit()
            print(f"{psid}: dropped the pending Metricool swap of {Path(pend.get('output') or '').name}: "
                  "that render was replaced")
            continue
        print(f"{psid}: retrying the Metricool swap (try {pend.get('tries', 0) + 1})")
        swap_into_metricool(cfg, con, psid, {"output": pend["output"], "title": pend.get("title")}, ready_dir)


BANK_MARK = "[rules 5]"  # banked or blocked under the current rules; held rows decided before them are read again once
BANK_PROMPT = """A reviewer set "Changes requested" on version v{version} of a short-video script. Their notes (current
instructions and history together) are below. Decide what they ask production to do NOW with this cut:
- "bank": the CURRENT instruction is to stop editing it: bank it as source material, drop or skip this cut, don't
  make another version.
- "revise": anything else, including a request for a new or recut version, a word about Bank as a publish or release
  hold ("Bank remains a release hold only"), history or earlier reviews that are superseded, or notes that are unclear.
Notes marked as history, prior or superseded don't decide it; the newest current request does.
NOTES:
{notes}
Reply with only JSON: {{"decision": "bank" | "revise", "why": "one sentence quoting the instruction you followed"}}"""


def bank_requested(notes: str, version: int, ask=None) -> bool | None:
    """True only for an explicit current instruction to bank or drop the cut; None if the read failed (retry)."""
    ask = ask or (lambda prompt: json_in(run_claude(prompt, timeout=300)))
    try:
        d = ask(BANK_PROMPT.format(version=version, notes=notes[-6000:]))
    except Exception:  # noqa: BLE001
        return None
    return str(d.get("decision", "")).strip().lower() == "bank"


def check_scripts(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None, only: str | None) -> None:
    # Waiting scripts, plus rendered posts not yet scheduled or published: the reviewer may still ask for changes
    # after watching the render (RENDERED_OPEN_SQL, shared with watch.sh's "is a check due" test).
    rows = con.execute("select s.source_id, s.version, s.page_url, s.plan, s.updated_at, src.manifest, s.status from scripts s "
                       "join sources src on src.id = (case when instr(s.source_id,'#') > 0 then substr(s.source_id, 1, instr(s.source_id,'#') - 1) else s.source_id end) "
                       f"where (s.status = 'pending' or ({RENDERED_ANY_SQL}) or (s.status = 'held' and "
                       f"(s.note like 'banked by the reviewer%' or s.note like 'blocked%') and s.note not like '%{BANK_MARK}%'))"
                       + (" and s.source_id = ?" if only else ""), (only,) if only else ()).fetchall()
    rendered = revised = held = 0
    recent = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds")
    retry_swaps(cfg, con, ready_dir, only)
    for sid, version, page, plan_s, since, mpath, status in rows:
        if status == "rendered" and not change_requested(cfg, page, version, fallback=since >= recent):
            continue  # a rendered post: only a change request on its current version matters
        plan, man = json.loads(plan_s), json.loads(Path(mpath).read_text())
        try:
            r = json_in(run_claude(READ_PROMPT.format(page=page, heading=heading(plan), since=since),
                                   tools=NOTION_READ, timeout=600))
        except Exception as e:  # noqa: BLE001
            print(f"{sid}: could not read Notion ({str(e)[-200:]}); will retry")
            continue
        base, ctag = (sid.split("#")[0], f"-{sid.split('#')[1]}") if "#" in sid else (sid, "")
        reply_f = cfg["data"] / "drafts" / base / f"reply{ctag}.txt"
        if reply_f.exists():  # answers to production's questions in the Production log
            r["notes"] = (r.get("notes") or "") + "\nREVIEWER'S ANSWER IN THE PRODUCTION LOG (takes precedence):\n" + reply_f.read_text()
        review, ver = (r.get("review") or "").strip(), (r.get("version") or "")
        same = ver.strip().startswith(f"v{version} ") or ver.strip() == f"v{version}"
        words = (man.get("transcript") or {}).get("words") or []
        if status in ("rendered", "held") and not (review == "Changes requested" and same):
            continue  # rendered, or held under older rules: only a change request on this version matters
        if review == "Approved" and same:
            ch = json_in(run_claude(RECONCILE_PROMPT.format(plan=json.dumps(plan, ensure_ascii=False),
                                                            section=r.get("section") or "", notes=r.get("notes") or "")))
            # Only what this approval asks for can hold it. What an earlier revision couldn't do was already shown to
            # the reviewer as "Not possible from this take" on the version they approved.
            final = apply_changes(plan, ch, words) if ch.get("changed") else {**plan, "unsupported": []}
            if final.get("unsupported"):
                con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                            ("approved with changes production can't make: " + "; ".join(final["unsupported"]), now(), sid))
                held += 1
                print(f"{sid}: HELD approved v{version} asks for {final['unsupported']}")
                emit(cfg, sid, "Held", f"Held after approval: {final.get('title') or plan.get('title')} v{version}",
                     "Production can't render this yet because the approval asks for:\n- " + "\n- ".join(final["unsupported"])
                     + "\nReply here: say which of these can be ignored, or what to do instead. The script is checked "
                     "again with your answer.", card=page.split("?")[0], status="Open", for_="Dot", prod_status="Held")
                con.commit()
                continue
            final["approved"] = True
            # this version answers the card's brief as it is at approval (approval notes often edit the brief itself)
            from brief import post_brief
            fresh = post_brief(cfg, con, sid, (man.get("transcript") or {}).get("text", ""), refresh=True)
            if fresh:
                final["brief"] = {**(final.get("brief") or {}), "sig": brief_sig(fresh), "sig_page": fresh.get("page_url")}
            import notion_api
            fp = notion_api.brief_fingerprint(cfg, page)
            if fp:
                final["brief"]["rb_sig"] = fp
            print(f"{sid}: v{version} approved" + (" with corrections" if ch.get("changed") else "") + " — rendering", flush=True)
            try:
                res = render_plan(cfg, base_sid(sid), man, final, False, ready_dir)
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED render {str(e)[-300:]}")
                if "QA failed" in str(e):  # a broken video: hold it rather than re-render every check
                    con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                                (str(e)[-500:], now(), sid))
                    con.commit()
                    emit(cfg, sid, "Held", f"Render failed playback checks: {plan.get('title')} v{version}",
                         str(e)[-900:] + "\nNothing was sent to Drive or Metricool. Production needs a fix before "
                         "re-rendering.", card=page.split("?")[0], status="Open", for_="Ose", prod_status="Held")
                continue
            con.execute("update drafts set status = 'ready', title = ?, output = ?, meta = ? where source_id = ?",
                        (res["title"], res["output"], json.dumps(res), sid))
            con.execute("update scripts set status = 'rendered', plan = ?, updated_at = ? where source_id = ?",
                        (json.dumps(final), now(), sid))
            con.commit()
            rendered += 1
            print(f"{sid}: rendered {Path(res['output']).name}")
            emit(cfg, sid, "Rendered", f"Rendered: {res['title']} (v{version})",
                 f"{Path(res['output']).name} is in the Drive ready folder"
                 + (" (approved with corrections: " + json.dumps({k: ch.get(k) for k in ("title", "subtitle", "drop") if ch.get(k)},
                                                                ensure_ascii=False)[:300] + ")" if ch.get("changed") else "")
                 + ". Metricool drafts follow.", card=page.split("?")[0], prod_status="Rendered")
            pub = con.execute("select status from publish where source_id = ?", (sid,)).fetchone() \
                if con.execute("select name from sqlite_master where name='publish'").fetchone() else None
            if pub and pub[0] == "draft" and ready_dir:  # already in Metricool: swap the video in place
                from revise import swap_into_metricool
                swap_into_metricool(cfg, con, sid, res, ready_dir)
        elif review == "Changes requested" and same and (bank := bank_requested(r.get("notes") or "", version)) is None:
            print(f"{sid}: couldn't tell whether the reviewer asked to bank v{version}; will retry")
            continue
        elif review == "Changes requested" and same and bank:
            con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                        (f"banked by the reviewer {BANK_MARK}: " + (r.get("notes") or "")[:400], now(), sid))
            held += 1
            print(f"{sid}: v{version} banked by the reviewer; no new version")
            emit(cfg, sid, "Banked", f"Banked: {plan.get('title')} v{version}", "Reviewer notes asked to bank it; "
                 "nothing renders. Set Publish decision or reply here to revive it.", card=page.split("?")[0],
                 prod_status="Banked")
        elif review == "Changes requested" and same:
            if status == "rendered":
                supersede(cfg, con, sid, version)
            reason = (r.get("notes") or "").strip() or "the reviewer asked for changes without notes"
            ch = json_in(run_claude(REVISE_PROMPT.format(plan=json.dumps(plan, ensure_ascii=False), reason=reason,
                                                         history=version_history(cfg, sid))))
            nxt = apply_changes(plan, ch, words)
            if nxt.get("unsupported"):  # don't post a version that ignores part of the request: say what's blocked
                con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                            (f"blocked {BANK_MARK}: " + "; ".join(nxt["unsupported"])[:470], now(), sid))
                con.commit()
                held += 1
                print(f"{sid}: v{version} change request blocked: {nxt['unsupported']}")
                emit(cfg, sid, "Held", f"Can't make the requested change: {plan.get('title')} v{version}",
                     "Production didn't post a new version, because it can't do all of this request from this take:\n- "
                     + "\n- ".join(nxt["unsupported"]) + "\nProduction can drop or restore whole scenes, remove exact "
                     "words inside a scene, set a scene's exact source start or end time, fix caption spelling and change on-screen text and copy. Reply here with what "
                     "to do instead (or that the rest can go ahead without it); the request is read again with your answer.",
                     card=page.split("?")[0], status="Open", for_="Dot", prod_status="Held")
                continue
            nxt["flags"] = base_flags(plan.get("flags")) + [f"v{version + 1} addresses: {reason[:300]}"] + \
                [f"Check: {x}" for x in ch.get("notes_for_reviewer") or [] if str(x).strip()][:5]
            nxt["unsupported"] = []
            try:
                if post_new_version(cfg, con, sid, man, nxt, version + 1, reason[:500]):
                    revised += 1
                else:
                    held += 1
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED posting the next version: {str(e)[-300:]}")
                emit(cfg, sid, "Held", f"Couldn't post the next version: {plan.get('title')}",
                     f"Dot asked for changes on v{version}; production made the revision but couldn't post it: "
                     f"{str(e)[-500:]}. It tries again on the next check.", card=page.split("?")[0], status="Open", for_="Dot")
        con.commit()
    print(f"RENDERED={rendered}\nREVISED={revised}\nHELD={held}")


def new_version_for(cfg: dict, con: sqlite3.Connection, sid: str, reason: str) -> None:
    """A rendered draft whose brief changed: write the next script version (re-planned from the new brief)."""
    row = con.execute("select manifest from sources where id = ?", (base_sid(sid),)).fetchone()
    man = json.loads(Path(row[0]).read_text())
    prev = con.execute("select version, plan from scripts where source_id = ?", (sid,)).fetchone()
    if "#" in sid:  # one of several posts from a take: keep its cut, just restate it for review
        plan = json.loads(prev[1])
        plan.pop("approved", None)
    else:
        plan = plan_draft(cfg, sid, man)  # the brief was just refreshed by the caller
    plan["flags"] = [f"New version because: {reason}"] + base_flags(plan.get("flags"))
    # this version answers the brief as it is now: record that, so the same change isn't answered again after render
    plan["brief"] = dict(plan.get("brief") or {}, **brief_record(cfg, con, sid))
    post_new_version(cfg, con, sid, man, plan, (prev[0] if prev else 0) + 1, reason)
    con.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["new", "check", "version", "show", "pending"])
    ap.add_argument("sid", nargs="?")
    ap.add_argument("--only")
    ap.add_argument("--ready-dir", type=Path)
    ap.add_argument("--reason", default="manual request")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if not (cfg.get("notion") or {}).get("calendar"):
        sys.exit("no notion.calendar in pipeline.json: the pre-edit approval step needs it")
    con = db(cfg)
    table(con)
    if a.cmd == "pending":  # how many transcribed videos still need a script (watch.sh)
        print(len(unscripted(con, a.only)))
    elif a.cmd == "new":
        new_scripts(cfg, con, a.only)
    elif a.cmd == "check":
        check_scripts(cfg, con, a.ready_dir, a.only)
    elif a.cmd == "version":
        new_version_for(cfg, con, a.sid, a.reason)
    elif a.cmd == "show":
        man = json.loads(Path(con.execute("select manifest from sources where id = ?", (a.sid,)).fetchone()[0]).read_text())
        plan = plan_draft(cfg, a.sid, man)
        plan["version"], plan["networks"] = 0, (cfg.get("metricool") or {}).get("networks", ["tiktok"])
        plan["copy"] = propose_captions(cfg, man, plan["title"], plan["networks"], load_brief(cfg, a.sid))
        print(to_markdown(cfg, plan, man))
        (cfg["data"] / "drafts" / a.sid / "plan-preview.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()

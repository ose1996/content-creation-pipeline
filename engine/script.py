#!/usr/bin/env python3
"""Pre-edit approval: nothing is rendered until the reviewer (pipeline.json "people") approves a written edit script.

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
Prints SCRIPTS_POSTED=<n>, RENDERED=<n>, REVISED=<n>, HELD=<n>, BANKED=<n> lines for the watcher.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import model_policy  # noqa: E402
from logbook import blocked, emit, queue_update, trouble, trouble_cleared  # noqa: E402
import preview_delivery  # noqa: E402
import render_incidents  # noqa: E402
from autoedit import FFMPEG, brief_sig, db, plan_draft, render_plan, scene_times, visual_timeline  # noqa: E402
from cuts import exercise_key, library, local_date, plan_cuts  # noqa: E402
from common import pipeline  # noqa: E402
from publish import copy_problems, json_in, run_claude  # noqa: E402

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


import common  # noqa: E402
import locker_room  # noqa: E402


def opener_ranges(cfg: dict, clip: str) -> list:
    """Where a talking-head opener from `clip` may come from: a front pose only from its mouth-closed stretches (as
    saved by clean_front), a back pose anywhere in the pose. [] for a photo or a still (nothing to move to)."""
    name = clip.split("#")[0]
    if Path(name).suffix.lower() in common.STILL_EXT:
        return []
    from cuts import library
    seg = next((g for x in library(cfg) if x["file"] == clip for g in (x.get("segments") or [])[:1]), None)
    if not seg:
        return []
    if "#back" in clip:
        return [(seg["in"], seg["out"])]
    store = cfg["data"] / "opener-checks.json"
    seen = json.loads(store.read_text()) if store.exists() else {}
    return [tuple(r) for r in sorted(seen.get(f"{clip}@{seg['in']}-{seg['out']}") or [], key=lambda r: r[0] - r[1])]


def preflight(cfg: dict, plan: dict, man: dict, key: str | None = None) -> list[str]:
    """Checks the reviewer would otherwise ask for, done before the script is posted (the reviewer checks once)."""
    out = []
    op = plan.get("opener") or {}
    ranges = [(c["clip"], c["in"], c["out"]) for c in op.get("clips") or []]
    ranges += [(r["clip"], r["seg_in"], r["seg_out"]) for r in plan.get("broll") or [] if r.get("shirtless")]
    for clip, a, b in ranges:
        clear, where = common.people_clear(cfg, clip, a, b)  # cached per range: never asked twice
        oc = next((c for c in op.get("clips") or [] if c["clip"] == clip and c["in"] == a), None)
        if clear is False and oc:  # someone else in the opener's stretch: the next best stretch first (creator, Dec 12)
            why_not = []
            x = common.clear_start(cfg, clip, opener_ranges(cfg, clip), round(b - a, 2),
                                   common.used_openers(cfg, but=key), why_not)
            if x is not None:
                oc.update({"in": round(x, 2), "out": round(x + b - a, 2)})
                out.append(f"Opener moved: another person in {clip.split('#')[0]} {mmss(a)}–{mmss(b)} ({where}); "
                           f"using {mmss(x)}–{mmss(x + b - a)} instead, eligible under the locker-room rule.")
                a, b, clear = oc["in"], oc["out"], True
        if clear is None:
            raise RuntimeError(f"shirtless range {clip} {a}-{b} couldn't be checked for other people: {where}")
        res = {"other_person": not clear, "where": where}
        if res.get("other_person"):
            if any(c["clip"] == clip for c in op.get("clips") or []):
                plan["opener"], op = None, {}
                plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Opener:")] + [
                    f"Opener: not used, standalone plan. Why: another person is visible in {clip} "
                    f"{mmss(a)}–{mmss(b)} ({res.get('where')})"]
                out.append(f"Opener dropped: another person in {clip.split('#')[0]} {mmss(a)}–{mmss(b)}.")
                continue
            raise RuntimeError(f"another person in shirtless range {clip} {a}-{b}: {res.get('where')}")
        if locker_room.enabled(cfg):
            out.append(f"Locker-room rule checked on {clip.split('#')[0]} {mmss(a)}–{mmss(b)} "
                       "(sampled frames, mirrors included).")
    if op.get("label"):
        out.append(f"Label \"{' / '.join(op['label'])}\": weight from {op.get('weight_source') or 'the shirtless file name'}"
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
    if plan.get("copy"):  # copy the reviewer wrote into the script: checked against the hashtag rules
        tags = re.findall(r"#\w+", ((plan.get("copy") or {}).get("tiktok") or {}).get("text", ""))
        out.append(f"TikTok hashtags: {len(tags)} ({' '.join(tags) or 'none'}), checked against the hashtag rules.")
    else:
        out.append(f"Post copy: {common.reviewer(cfg)} writes it (card section \"{common.release_rules(cfg)['copy_heading']}\"); "
                   "production doesn't. Checked against "
                   "the hashtag rules before anything goes to Metricool.")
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


def ending_lines(plan: dict, man: dict | None, who: str = "He", cfg: dict | None = None) -> list[str]:
    """The exact source range and the complete last words, so the ending can be checked on the card."""
    words = ((man or {}).get("transcript") or {}).get("words") or []
    dropped, cut_out = set(plan.get("drop") or []), cut_indices(plan)
    idx = [i for sc in plan.get("scenes") or [] if sc["n"] not in dropped
           for i in range(sc["words"][0], sc["words"][1] + 1) if i not in cut_out and i < len(words)]
    if not idx:
        return []
    exact = {t["scene"]: t for t in plan.get("scene_times") or []}
    last_sc = [sc for sc in plan["scenes"] if sc["n"] not in dropped][-1]
    end = (exact.get(last_sc["n"]) or {}).get("end_at") or words[idx[-1]]["end"]
    tail = " ".join(words[i]["w"] for i in idx[-14:])
    from autoedit import full_start, full_take_words, is_full
    start = full_start(plan)
    if is_full(plan):  # the whole source plays: it ends where the recording ends, captions show repeats once
        idx = [i for i in idx if words[i]["end"] > start + 0.02] or idx  # a minimal edit: from its trimmed start
        end = float((man or {}).get("duration_s") or end)
        tail = " ".join(w["w"] for w in full_take_words([dict(w, i=i) for i, w in enumerate(words)])[-14:])
    first_sc = next(sc for sc in plan["scenes"] if sc["n"] not in dropped)
    line = []
    for i in idx:  # the exact opening line: the first kept sentence
        line.append(words[i]["w"])
        if re.search(r"[.?!]$", words[i]["w"].strip()) or len(line) >= 30:
            break
    op = plan.get("opener") or {}
    run = next((r for r in plan.get("broll") or [] if first_sc["n"] in r["scenes"] or
                (len(plan["scenes"]) > 1 and r["scenes"][0] == first_sc["n"] + 1)), None)
    talk = re.sub(r"^drive_[\d-]+_\d+_", "", (man or {}).get("filename") or "the talking head")
    if op.get("clips"):
        c = op["clips"][0]
        first_vis = (f"shirtless {c['clip']} {mmss(c['in'])}–{mmss(c['out'])}"
                     + "".join(f", then {x['clip']} {mmss(x['in'])}–{mmss(x['out'])}" for x in op["clips"][1:])
                     + f"; title on the first frame; label \"{' / '.join(op.get('label') or [])}\" clear of captions "
                     "and platform icons")
        nxt = common.speak(cfg, "his face, speaking") if not run else f"B-roll {run['clip']} (set {mmss(run['seg_in'])}–{mmss(run['seg_out'])})"
    else:
        why = (plan.get("opener_why") if plan.get("opener_wanted") is False else None) or next(
            (str(f).split("Why: ", 1)[-1] for f in plan.get("flags") or [] if str(f).startswith("Opener: not used")), None)
        first_vis = f"{who} on camera, {talk} from {mmss(words[idx[0]]['start'])}; title on the first frame" \
            + (f" (no physique opener: {why})" if why and not plan.get("opener_held") else "")
        if plan.get("opener_held"):
            prop = (plan.get("opener_proposed") or {}).get("clips") or []
            shot = " then ".join((f"front still {c['still_of']} ({c['out'] - c['in']:.1f} s; " + common.speak(cfg, "his mouth moves in the video, ")
                                  + "so a clean frame is held)" if c.get("still_of") else
                                  f"{c['clip'].split('#')[0]} {'back' if '#back' in c['clip'] else 'front'} pose "
                                  f"{mmss(c['in'])}–{mmss(c['out'])}") for c in prop)
            first_vis = (f"physique opener HELD (not approved for a face-first render). Proposed, front pose first: "
                         f"{shot or 'no usable front shot'}, dated {local_day(str((plan.get('opener_proposed') or {}).get('captured')))}, "
                         "title on the first frame and " + common.speak(cfg, "his opening line") + " over it, label at the top clear of captions and "
                         f"icons; back pose not included" + (" (both shots need 4 s each; the first line is shorter)"
                                                                if len(prop) == 1 else "")
                         + f". Missing: {plan['opener_held']}. On hold until that's fixed: no face-first fallback, no "
                         "back shot")
        nxt = f"B-roll {run['clip']} (set {mmss(run['seg_in'])}–{mmss(run['seg_out'])})" if run else common.speak(cfg, "he stays on camera")
        if plan.get("opener_held"):
            nxt = (f"after the opener, {who} speaking ({talk} from {mmss(words[idx[0]]['start'])})"
                   + (f", then B-roll {run['clip']}" if run else ", on camera to the end"))
    later = [r for r in plan.get("broll") or [] if r is not run]
    if later:
        nxt += "; later: " + "; ".join(f"B-roll {r['clip']} {mmss(r['seg_in'])}–{mmss(r['seg_out'])} over scenes "
                                       f"{r['scenes'][0]}–{r['scenes'][-1]}, then back to " + common.speak(cfg, "his face") for r in later)
    return [f"- <b>First visual:</b> {first_vis}",
            f"- <b>Opening line:</b> \"{' '.join(line)}\" (source {mmss(words[idx[0]]['start'])})",
            f"- <b>Then:</b> {nxt}",
            (f"- <b>Source used:</b> LIVE CLIP {plan['live'].get('range') or ''} of {plan['live'].get('file')}: cut from the "
             "livestream at original speed with its original audio, played whole; "
             + (f"removed inside it: {plan['live']['removed']}" if plan['live'].get('removed') else "nothing removed inside it")
             + "; no length target" if plan.get("live") else
             f"- <b>Source used:</b> MINIMAL EDIT {mmss(start)}–{mmss(end)}: the start trimmed, then the rest of the "
             "recording uncut: no splices, every pause and the original audio kept through the sign-off (one fixed "
             "volume level, no other processing); not split, no length target, no ending trim"
             if is_full(plan) and start > 0 else
             f"- <b>Source used:</b> FULL TAKE 0:00.0–{mmss(end)}: the whole recording, no splices, every pause and the "
             "original audio kept through the sign-off (one fixed volume level, no other processing); not split, no "
             "length target, no ending trim" if is_full(plan) else
             f"- <b>Source used:</b> {mmss(words[idx[0]]['start'])}–{mmss(end)} of the take, {len(idx)} words kept"),
            f"- <b>Ending:</b> \"…{tail}\" (out-point {mmss(end)})"]


def to_markdown(cfg: dict, plan: dict, man: dict | None = None, approval: str | None = None) -> str:
    """approval: a live highlight's line saying exactly what the reviewer writes to approve this version (one-pass)."""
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
    lift = bool((plan.get("live") or {}).get("lift"))  # a lift-only live clip: no speech, the set as filmed

    def shot_desc(w) -> str:
        if isinstance(w, (list, tuple)):
            c = lib.get(w[0]) or {}
            what = (f"SHIRTLESS {c.get('view') or ''} view".replace("  ", " ") if c.get("shirtless")
                    else (c.get("exercise") or "B-roll"))
            return f"{what} · {w[0].split('#')[0]} source {mmss(w[1])}–{mmss(w[2])}"
        if lift:
            return f"{speaker(cfg)} lifting: the set, one continuous shot from the live"
        return "talking head picture (NOT USED: voice only)" if th.get("voice_only") else f"{speaker(cfg)} on camera (talking head)"
    first = kept[0]["spoken"] if kept else ""

    def clip_desc(name: str) -> str:
        c = lib.get(name) or {}
        return (f"{name} ({c.get('exercise') or 'clip'}; {'SHIRTLESS' if c.get('shirtless') else 'not shirtless'}; "
                f"wearing {c.get('outfit') or 'unknown'}; filmed {(c.get('captured') or '')[:16].replace('T', ' ')})")

    # the planner's overview notes describe the scenes it planned: shown only while the cut still has those scenes
    current = sorted(plan.get("notes_for_drop") or []) == sorted(plan.get("drop") or []) and "notes_for_drop" in plan
    approve = (f"approve it with the one line shown below, written from your own Notion account (as a comment, or as a line "
               f"under \"{common.notes_heading(cfg)}\"); <b>Pre-edit review</b> alone doesn't render it. Or set "
               f"<b>Pre-edit review</b> to <b>Changes requested</b>" if common.one_pass(cfg, plan) else
               f"set <b>Pre-edit review</b> to <b>Approved</b>, or to <b>Changes requested</b>")
    if common.one_pass(cfg, plan) and common.post_mode(cfg):  # one posting instruction: the creator approves nothing
        after = (f"Approving the edit clears rendering only: {common.reviewer(cfg)} then posts the finished package with one "
                 f"instruction in the card's \"{common.reviewer(cfg)} posting\" section. No approval from {speaker(cfg)} is needed.")
    else:
        after = (f"Approving the edit clears rendering only: release needs {speaker(cfg)}'s sign-off on the finished render "
                 "under the card's Founder sign-off heading.")
    L = [f"## {heading(plan)}" + (f" · post {plan['cut']}: {plan.get('cut_name')}" if plan.get("cut") else ""), "",
         f"<b>For {common.reviewer(cfg)}:</b> production renders nothing until this exact version is approved. Correct anything below "
         f"directly (title, subtitle, data card, spoken excerpts to drop, caption spelling, post copy), then {approve} "
         f"with the reason under "
         f"\"{common.notes_heading(cfg)}\". {after}", "", *([approval, ""] if approval else []),
         "<b>Renderer limits</b> (not editorial rules): production can keep, drop or restore whole scenes, remove exact "
         "words inside a scene, set a scene's exact source start or end time, change on-screen text and caption spelling, and pick B-roll; it can't add words, reorder "
         "sentences, crop, reframe, or change speed. A request beyond that is named under \"Not possible from this "
         "take\" and the rest is posted as an option.", "",
         "### Overview",
         f"- <b>Concept:</b> {b.get('name') or plan['title']}"
         + ("" if b else " (no planned card matched; production created this card)"),
         f"- <b>Networks:</b> {', '.join(NET_NAMES.get(n, n) for n in nets)} (one edit for all)",
         f"- <b>Opening:</b> " + (f"{op_len} s opener clip(s) with {speaker(cfg)}'s voice over them, then " if op else "")
         + f"title \"{plan['title']}\"" + (f" / subtitle \"{plan['subtitle']}\"" if plan.get('subtitle') else "")
         + (f", over {speaker(cfg)} setting up for the set (no speech, no captions)" if lift
            else f", first words \"{first[:140]}\""),
         *ending_lines(plan, man, speaker(cfg), cfg),
         *([f"- <b>Context for a new viewer:</b> {plan['context_note']}"] if plan.get("context_note") and current else []),
         *([f"- <b>Payoff lands:</b> {payoff_check(plan)[1]}"] if plan.get("payoff_lands") else []),
         f"- <b>Takeaway:</b> {plan.get('takeaway') or '—'}",
         (f"- <b>Expected duration:</b> about {total} s (the set as filmed: original speed and gym audio, nothing "
          "shortened)" if lift else
          f"- <b>Expected duration:</b> about {total} s (talking head {src['duration_s']} s; "
          + (f"{len(kept)} of {len(plan['scenes'])} spoken scenes kept; " if dropped else "")
          + "natural pauses kept; only silences over ~1.7 s shortened)"),
         (f"- <b>Footage:</b> {src['filename']}, the set cut from the live" if lift else
          f"- <b>Talking head:</b> {src['filename']}, recorded {local_date(src.get('created')) or 'date unknown'}"
          + (f", {speaker(cfg)} wearing {th['outfit']}" if th.get("outfit") else "")),
         f"- <b>Other footage:</b> " + ("; ".join(clip_desc(n) for n in dict.fromkeys(
             [c["clip"] for c in op.get("clips") or []] + [r["clip"] for r in plan.get("broll") or []])) or "none"),
         "- <b>Check before approving:</b>" + ("" if plan.get("flags") else " nothing flagged"),
         *[f"    - {f}" for f in plan.get("flags") or []], ""]
    if plan.get("checks"):
        L += ["<b>Production checks (done before review):</b>", *[f"- {c}" for c in plan["checks"]], ""]
    if plan.get("quality") and current:
        L += [f"<b>Why production thinks this cut works:</b> {plan['quality']}", ""]
    if man:
        L += ["### Visual timeline (exact, no overlaps)",
              ("What is on screen at each moment of the finished video. The gym audio runs underneath as recorded; "
               "nothing is said that needs captions." if lift else
               "What is on screen at each moment of the finished video. The voice runs continuously underneath; the "
               "scenes below say which words are heard when."), ""]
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
            why = (plan.get("left_out_why") or {}).get(str(sc["n"]))
            L += [f"<b>Scene {sc['n']} · left out</b> · \"{sc['spoken'][:90]}{'…' if len(sc['spoken']) > 90 else ''}\""
                  + (f" · why: {why}" if why else ""), ""]
            continue
        a, e = times.get(sc["n"], (sc["out_start"], sc["out_end"]))
        r = broll_of.get(sc["n"])
        see = ((f"Shirtless footage {clip_desc(r['clip'])} " + common.speak(cfg, "while he talks about his physique") + "; label "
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
                + (", measured from the audio: the last word's real end plus a short natural tail" if t.get("measured") == "audio"
                   else ", as measured by the reviewer") for t in plan.get("scene_times") or [] if t["scene"] == sc["n"]],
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
          "### Post copy (separate from on-screen text)",
          f"<b>{common.reviewer(cfg)} writes the post copy; production doesn't.</b> Put it on this card under a heading "
          f"\"{common.release_rules(cfg)['copy_heading']}\", one block per platform (as below). Nothing goes to Metricool "
          "until it's there."]
    for n in nets:
        c = (plan.get("copy") or {}).get(n) or {}
        L.append(f"<b>{NET_NAMES.get(n, n)}</b>")
        if n == "youtube":
            L += [f"- Title: {c.get('title', '')}", f"- Description: {c.get('description', '')}",
                  f"- Tags: {', '.join(c.get('tags') or [])}"]
        else:
            L += ([f"- Title: {c.get('title', '')}"] if n == "tiktok" else []) + [f"- Caption: {c.get('text', '')}"]
    L += ["", f"### {common.notes_heading(cfg)}", "- (write changes requested here)", ""]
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
  "notes": "<everything written under that section's '{notes_heading}' heading plus any page comments made after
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
joining only whole thoughts, no added music, no B-roll or inserts on a room take (an eligible shirtless opener is
optional there; production checks it). Also NOT unsupported (nothing to
render): edits to review-only text such as the growth check, audience or reason to follow, and instructions about
publishing (e.g. leave the platform drafts unpublished: production never publishes on its own).
Return ONLY one JSON object:
{{"changed": true|false,
  "title": "...", "subtitle": "..." or null, "data_card_lines": [..] or null,
  "drop": [scene numbers to leave out],
  "caption_fixes": [{{"scene": n, "from": "word as written in the plan", "to": "corrected word"}}],
  "copy": {{network: {{"title": "...", "text": "..." (TikTok/Instagram) or "description": "..." and "tags": [..] (YouTube)}}}}
          ONLY copy the reviewer wrote; null if they wrote none (production never writes post copy),
  "unsupported": ["any requested change that needs something else, e.g. reordering, new footage, B-roll"]}}
Give the final values (unchanged ones copied from the plan)."""

REVISE_OPENER = """opener {{"use": true|false, "reason": "face_hook|unrelated|null", "why": "..."}} (the same-day shirtless opener: use it
for most posts about training, his body or his progress, with the title on the first frame and his real opening line
over it. use = false ONLY with reason face_hook (his expression or delivery is the hook) or unrelated (the post has
nothing to do with training, his body or progress). Don't decide eligibility: production checks the date, the people in
frame and the size label itself and reports what blocks it),
"""
REVISE_PROMPT = """You revise a pre-edit script for a short video after the reviewer asked for changes.
CURRENT PLAN (JSON): {plan}
EARLIER VERSIONS OF THIS POST (which scenes each one kept; when the reviewer refers to an earlier version, e.g.
"preserve v6's intro and body", take its scenes from here, not from memory):
{history}
WHY A NEW VERSION IS NEEDED: {reason}
Allowed changes from this single take: title, subtitle, data card lines (or none), which whole scenes to leave
out (drop is the COMPLETE list: a scene not in it is kept, so leaving a dropped scene out of it restores it), removing
exact words or a short stretch inside a kept scene (a filler word, a false start, stray words at a join), spelling
fixes to caption words, post copy per network, and B-roll inserts from the library below over kept scenes.
Never invent words the speaker did not say, and never reorder.
B-ROLL LIBRARY (tagged clips; only these can be inserted, only inside a usable set's times):
{library}
Return ONLY one JSON object with the same keys as RECONCILE: changed, title, subtitle, data_card_lines, drop,
caption_fixes [{{"scene": n, "from": "...", "to": "..."}}], copy,
cut_words [{{"scene": n, "text": "the exact words to remove, verbatim from that scene's spoken text"}}],
scene_times [{{"scene": n, "start_at": seconds or null, "end_at": seconds or null}}] (an exact source-time in- or out-point
for a kept scene when the reviewer gives one, e.g. a measured handover between two words; at most half a second from
where the transcript puts that scene's first or last kept word),
broll [{{"scenes": [n, ...consecutive kept scenes], "clip": "file name from the library", "in": seconds, "out": seconds,
"why": "what it shows for these lines"}}] (the COMPLETE list of B-roll inserts for this version, only when the reviewer
asks to add, change or remove one; omit the key to keep the current ones. A lifting insert is the whole set or its
continuous end through the final rep: in/out inside one usable set, out at the set's end),
{opener_key}unsupported (only changes to the cut itself, meaning what is heard, seen or written, that the allowed changes above
can't make, e.g. reordering or words he never said; empty if all were made. Never list what production does
automatically after approval: rendering, the file name, uploading to the ready folder, playback checks at normal
speed, checking joins for clipped words or stray audio. Never list things you can't hear at script stage),
notes_for_reviewer (anything the reviewer should check on this version, e.g. a caption that may be misheard),
left_out_why {{"<scene number>": "why this useful line is left out"}} (for left-out scenes with a substantive example
or point, not for repeats, false starts or filler),
full_take true|false (true when the reviewer's current note asks for the whole take uncut, or uncut after trimming the
start (a "minimal edit"): one continuous take, no splices, every pause kept, the original audio through the sign-off.
Then drop, cut_words and scene_times are ignored: the source plays from the start trim to its end. B-roll then is a
picture-only overlay over his untouched audio. false when the note asks for cuts or cleanup inside the take; omit to
keep the current mode),
start_words (only with full_take true: the exact first words to start on if the note names where to start, e.g. "I'm
trying to get leaner"; null to start at his first word),
and payoff_lands: where the payoff promised by the (new) title/hook lands in the scenes you keep:
{{"promise": "what the title/hook promises", "kind": "spoken|visual|none", "scene": n, "quote": "the speaker's exact
words that deliver it", "clip": "B-roll file name if visual", "visual": "what is seen", "why": "if none: what's missing"}}.
Never pick a line that only restates the plan or gives context; if no kept line or footage delivers it, kind = none.
After you answer, production measures the video's final out-point in the audio (the last kept word's real end plus a
short natural tail, before any next sound) and checks the opener's date, people and size label: don't flag those as
unmeasured, and don't set an end_at for the final scene unless the reviewer gives one."""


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


def broll_library(cfg: dict) -> dict:
    """The tagged B-roll clips, by file name (data/broll-library.json; engine/broll.py)."""
    lp = cfg["data"] / "broll-library.json"
    clips = json.loads(lp.read_text()).get("clips", []) if lp.exists() else []
    return {c["file"]: c for c in clips if not c.get("archived")}


def library_text(lib: dict) -> str:
    out = []
    for c in lib.values():
        day = local_day(c.get("captured"))
        segs = "; ".join(f"usable {s['in']:.2f}–{s['out']:.2f} s ({s.get('kind', '')})" for s in c.get("segments") or [])
        out.append(f"- {c['file']} · {day} · " + ("shirtless physique" if c.get("shirtless") else (c.get("exercise") or "?"))
                   + f" · outfit: {c.get('outfit') or '?'} · {segs or 'no usable set'}")
    return "\n".join(out) or "(no tagged clips)"


def local_day(iso: str | None) -> str:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).astimezone().strftime("%b %-d")
    except ValueError:
        return "?"


def broll_insert(r: dict, by_n: dict, dropped: set, lib: dict, room: bool = False,
                 cfg: dict | None = None) -> tuple[dict | None, str]:
    """A requested B-roll insert, checked against the tagged library: a known clip, inside one usable set, over
    consecutive kept scenes after the opening one (the video opens on his face). Physique clips need their own people
    check, so a revision can't add one, except where privacy is the creator's own check (common.manual_privacy)."""
    name = str(r.get("clip") or "").strip()
    if room:
        return None, f"B-roll {name}: " + common.speak(cfg, "a room take stays on his face after any opener (no filler B-roll)")
    c = lib.get(name) or next((v for k, v in lib.items() if k.lower().startswith(name.lower().split(".")[0]) and name), None)
    if not c:
        return None, f"B-roll {name or '(no clip named)'}: not in the tagged B-roll library"
    if c.get("shirtless") and not common.manual_privacy(cfg):
        return None, f"B-roll {c['file']}: physique footage needs its own people check, so a revision can't add it"
    try:
        run = [int(n) for n in r.get("scenes") or []]
        a, b = float(r.get("in")), float(r.get("out"))
    except (TypeError, ValueError):
        return None, f"B-roll {c['file']}: scenes or times aren't numbers"
    kept = [n for n in sorted(by_n) if n not in dropped]
    if not run or run != list(range(run[0], run[-1] + 1)) or any(n not in kept for n in run):
        return None, f"B-roll {c['file']}: scenes {run} aren't consecutive kept scenes"
    if run[0] == kept[0]:
        return None, f"B-roll {c['file']}: " + common.speak(cfg, "the video opens on his face, so it can't cover the first kept scene")
    seg = next((g for g in c.get("segments") or [] if g["in"] - 0.5 <= a < b <= g["out"] + 0.5), None)
    if not seg:
        return None, (f"B-roll {c['file']} {a:.2f}–{b:.2f} s: not inside one tagged usable set ("
                      + ", ".join(f"{g['in']:.2f}–{g['out']:.2f}" for g in c.get("segments") or []) + ")")
    return {"scenes": run, "clip": c["file"], "seg_in": max(a, seg["in"]), "seg_out": min(b, seg["out"]),
            "exercise": c.get("exercise"), "shirtless": bool(c.get("shirtless")), "why": r.get("why")}, ""


NOTE_STOP = set("""a an and are as at be but by do does for from get got has have he his i if in into is it its just
like me my no not of on or our so than that the their them then there these this those to too up was we were what when
which who will with you your can should would could make made more less keep use same new version please also only""".split())


def note_words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9']+", (text or "").lower()):
        w = re.sub(r"'s$", "", w)
        if len(w) > 2 and w not in NOTE_STOP:
            out.add(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def affected_scenes(plan: dict, note: str) -> set[int]:
    """The scenes an edit note is about: named by number ("scene 3"), quoted from, or sharing two or more of its
    words. Empty when the note names no scene's words (a title or B-roll note, say)."""
    out = {int(n) for n in re.findall(r"\bscenes?\s*#?(\d+)", note or "", re.I)}
    quotes = [q.lower() for q in re.findall(r"[\"“']([^\"“”']{4,})[\"”']", note or "")]
    nw = note_words(note)
    for sc in plan.get("scenes") or []:
        sp = (sc.get("spoken") or "").lower()
        if any(q in sp for q in quotes) or len(nw & note_words(sp)) >= 2:
            out.add(int(sc["n"]))
    return out


REVISE_KEYS = ("title", "subtitle", "data_card", "drop", "broll", "opener", "scene_times", "payoff_lands", "cut")


def revision_view(plan: dict, note: str) -> dict:
    """What a revision needs to see of the plan: its editable choices, the scenes the note is about in full, and every
    other scene only by its first and last words (so drop and broll can still name it). The rest of the plan (checks,
    flags, history, copy) stays where it is: apply_changes merges the answer into the whole plan."""
    hit = affected_scenes(plan, note)
    v = {k: plan[k] for k in REVISE_KEYS if k in plan}
    if isinstance(v.get("opener"), dict):
        v["opener"] = {k: v["opener"].get(k) for k in ("use", "reason", "why", "clip") if k in v["opener"]}
    v.update(full_take_view(plan))
    scenes = []
    for sc in plan.get("scenes") or []:
        if int(sc["n"]) in hit:
            scenes.append({k: sc.get(k) for k in ("n", "spoken", "src_in", "src_out")})
        else:
            w = (sc.get("spoken") or "").split()
            scenes.append({"n": sc["n"], "starts": " ".join(w[:6]), "ends": " ".join(w[-4:]) if len(w) > 6 else ""})
    v["scenes"] = scenes
    return v


FULL_TAKE_RENDERS = ("A full take: the renderer plays the source from start_at to the end of the recording, uncut, at its "
                     "original speed. An empty scene list is intended (only a lift, or no speech), not missing footage. "
                     "Asking for exactly this is not unsupported.")


def full_take_view(plan: dict) -> dict:
    """What a full take renders, said as autoedit.plan_ranges renders it; {} for any other plan, so their prompts are
    unchanged. No file names or other private source data."""
    from autoedit import full_start, is_full
    if not is_full(plan):
        return {}
    v = {"mode": "full_take", "renders": FULL_TAKE_RENDERS, "start_at": full_start(plan)}
    v.update({k: plan[k] for k in ("format", "audio", "captions", "caption_style", "title_style", "music")
              if k in plan})
    if "duration_s" in plan:
        v["planned_duration_s"] = plan["duration_s"]
    if "duration_s" in (plan.get("source") or {}):
        v["source_duration_s"] = plan["source"]["duration_s"]
    live = plan.get("live") or {}
    if live:
        v["live"] = {k: live[k] for k in ("start", "end", "lift", "reps") if k in live}
    return v


FRAME_S = 1 / 30  # renders are 30 fps: lengths that agree to within one frame are the same
FULL_TAKE_CONTEXT = "1"  # what full_take_view says: a new revision allows one new reading of a card held under the old


def bare_full_take(plan: dict) -> bool:
    return plan.get("mode") == "full_take" and not plan.get("scenes")


def full_take_answer(v) -> bool:
    """Whether a reading of an approval note of a bare full take is whole: a verdict and the list of what can't be done,
    and with a change the values the change is made from. Anything less (a cut-off reply) is no answer."""
    def texts(x) -> bool:
        return isinstance(x, list) and all(isinstance(i, str) for i in x)

    def scene(i) -> bool:
        return type(i) is int  # never a bool

    def at(t) -> bool:
        return t is None or type(t) in (int, float)

    def each(key: str, ok) -> bool:  # a list the answer needn't give; what it gives is of its own kind
        x = v.get(key)
        return x is None or (isinstance(x, list) and all(ok(i) for i in x))
    if not (isinstance(v, dict) and isinstance(v.get("changed"), bool) and texts(v.get("unsupported"))):
        return False
    if not (each("drop", scene)
            and each("caption_fixes", lambda f: isinstance(f, dict) and scene(f.get("scene"))
                     and isinstance(f.get("from"), str) and isinstance(f.get("to"), str))
            and each("cut_words", lambda c: isinstance(c, dict) and scene(c.get("scene"))
                     and isinstance(c.get("text"), str))
            and each("scene_times", lambda t: isinstance(t, dict) and scene(t.get("scene"))
                     and at(t.get("start_at")) and at(t.get("end_at")))
            and isinstance(v.get("full_take"), (bool, type(None)))
            and isinstance(v.get("start_words"), (str, type(None)))):
        return False
    if not v["changed"]:
        return True
    lines = v.get("data_card_lines", 0)
    return bool(isinstance(v.get("title"), str) and v["title"].strip() and "subtitle" in v
                and isinstance(v["subtitle"], (str, type(None))) and (lines is None or texts(lines))
                and isinstance(v.get("drop"), list) and isinstance(v.get("caption_fixes", []), list)
                and isinstance(v.get("copy"), (dict, type(None))))


def needs_scenes(v: dict) -> list[str]:
    """What a whole reading of a bare full take asks of scenes it doesn't have. Each is something the render can't do,
    whatever the answer's own verdict says."""
    asked = (("leaving out scenes", v.get("drop")), ("fixing caption words", v.get("caption_fixes")),
             ("cutting words", v.get("cut_words")),
             ("changing scene in or out points", [t for t in v.get("scene_times") or []
                                                  if t.get("start_at") is not None or t.get("end_at") is not None]),
             ("cutting the take into scenes", v.get("full_take") is False))
    return [f"{what}: this full take has no scenes" for what, wanted in asked if wanted]


def full_take_mismatch(plan: dict, man: dict) -> str | None:
    """Why the render wouldn't be the clip the card shows: the recording on this Mac isn't the length the plan was
    made from. None when they agree. Raises when either can't say: a missing or unusable number proves nothing."""
    def seconds(value, what: str, zero: bool = False) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf") \
                or not (value or zero):
            raise RuntimeError(f"can't verify the clip's length: {what} is missing or invalid")
        return float(value)
    length = seconds(man.get("duration_s"), "the manifest's duration")
    source = plan.get("source")
    of_source = seconds(source.get("duration_s") if isinstance(source, dict) else None, "the plan's source duration")
    planned = seconds(plan.get("duration_s"), "the planned duration")
    start = seconds(plan["start_at"] if plan.get("start_at") is not None else 0.0, "the plan's start", zero=True)
    if start >= length:
        raise RuntimeError("can't verify the clip's length: the plan's start is missing or invalid (past the end)")
    out = []
    for what, want, got in (("the plan's source length", of_source, length),
                            ("the planned length", planned, length - start)):
        if abs(want - got) > FRAME_S + 1e-6:
            out.append(f"{what} is {want:.2f} s, but the recording gives {got:.2f} s")
    return "; ".join(out) or None


def relevant_library(library: dict, plan: dict, note: str) -> dict:
    """Only the clips an edit note can need: those already in the cut, and those of the lifts the note or the scenes
    it touches name (the profile's footage classes, loaded by voiceover.configure). Never the whole library for one
    note."""
    from voiceover import families
    hit = affected_scenes(plan, note)
    text = note + " " + " ".join(sc.get("spoken") or "" for sc in plan.get("scenes") or [] if int(sc["n"]) in hit)
    want = set(families(text, parents=True))
    used = {b.get("clip") for b in plan.get("broll") or []} | {(plan.get("opener") or {}).get("clip")}
    return {k: c for k, c in library.items() if c.get("file") in used or k in used
            or (want & set(families(c.get("exercise") or "", parents=True)))}


def revise_call(plan: dict, reason: str, history: str, library: dict, whole: bool = False,
                cfg: dict | None = None) -> dict:
    """The revision, asked again once if its payoff is missing or sits in a scene it leaves out (the old payoff
    would otherwise be checked against a cut that no longer has it). For an edit note (whole=False) Claude sees only
    revision_view and relevant_library; a new post planned from scratch (whole=True) sees the whole plan and library."""
    shown = plan if whole else revision_view(plan, reason)
    lib = library if whole else relevant_library(library, plan, reason)
    template = common.speak(cfg, REVISE_PROMPT.replace("{opener_key}", common.physique(cfg, REVISE_OPENER)))
    ask = template.format(plan=json.dumps(shown, ensure_ascii=False), reason=reason, history=history,
                               library=library_text(lib) if lib or whole else "(none needed for this note)")
    if not whole:
        ask += ("\nScenes the note doesn't touch are shown only by their first and last words: keep them as they are "
                "(drop is still the complete list of scenes left out).")
    ch = json_in(run_claude(ask))
    pay = ch.get("payoff_lands") if isinstance(ch.get("payoff_lands"), dict) else {}
    drop = {int(n) for n in ch.get("drop") or plan.get("drop") or []}
    if common.one_pass(cfg, plan):  # a live highlight needs no landed payoff, so the whole context isn't sent again
        return ch
    if not pay or (pay.get("kind") == "spoken" and pay.get("scene") is not None and int(pay["scene"]) in drop):
        ch = json_in(run_claude(ask + "\nYOUR LAST ANSWER'S payoff_lands was missing or in a scene you leave out. "
                                "Return the whole JSON again with payoff_lands for the (new) title, in a kept scene, "
                                + common.speak(cfg, "quoting his exact words; kind = none if no kept line delivers it.")))
    return ch


def apply_changes(plan: dict, ch: dict, words: list, library: dict | None = None, cfg: dict | None = None) -> dict:
    p = dict(plan)
    p["title"] = ch.get("title") or plan["title"]
    p["subtitle"] = ch.get("subtitle") or None
    lines = ch.get("data_card_lines")
    p["data_card"] = ({**(plan.get("data_card") or {}), "lines": lines[:3]} if lines else None)
    valid = {sc["n"] for sc in plan["scenes"]}
    p["drop"] = sorted({int(n) for n in ch.get("drop") or [] if int(n) in valid} | overlapping(plan["scenes"]))
    fixes = {f["i"]: f for f in plan.get("fixes") or []}
    by_n = {sc["n"]: sc for sc in plan["scenes"]}
    for f in [x for x in as_list(ch.get("caption_fixes")) if isinstance(x, dict)]:
        sc = by_n.get(f.get("scene"))
        if not sc or not f.get("to"):
            continue
        for i in range(sc["words"][0], sc["words"][1] + 1):
            cur = fixes.get(i, {}).get("w") or words[i]["w"]
            if cur.strip(".,?!").lower() == str(f.get("from", "")).strip(".,?!").lower():
                fixes[i] = {"i": i, "w": f["to"]}
                break
    p["fixes"] = sorted(fixes.values(), key=lambda f: f["i"])
    if isinstance(ch.get("copy"), dict):  # per network {text} or {title, description}; anything else is ignored
        new = {n: v if isinstance(v := ch["copy"].get(n), dict) else (plan.get("copy") or {}).get(n)
               for n in plan.get("networks") or []}
        p["copy"] = {n: v for n, v in new.items() if isinstance(v, dict)} or None
        if p["copy"] is None or len(p["copy"]) < len(plan.get("networks") or []):
            p.pop("copy")  # incomplete: the reviewer's copy is read from the card's "Approved post copy" instead
    p["unsupported"] = [str(x) for x in as_list(ch.get("unsupported")) if str(x).strip()]
    if "cut_words" in ch:  # the revision states the complete set of word cuts
        cuts = []
        for c in [x for x in as_list(ch.get("cut_words")) if isinstance(x, dict)]:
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
        for t in as_list(ch.get("scene_times")):
            if not isinstance(t, dict) or (t.get("start_at") is None and t.get("end_at") is None):
                continue  # "leave this scene as it is": nothing to set, nothing blocked
            ok, why = exact_time_ok(t, by_n, words, cut_out, set(p["drop"]))
            if ok:
                p["scene_times"].append(ok)
            else:
                p["unsupported"].append(why)
    if isinstance(ch.get("opener"), dict):  # skipping it is an editorial call only: eligibility is checked by code
        p["opener_wanted"] = bool(ch["opener"].get("use")) or ch["opener"].get("reason") not in ("face_hook", "unrelated")
        p["opener_why"] = str(ch["opener"].get("why") or "")[:200] or None
        if not p["opener_wanted"]:
            p["opener"] = None
    if sorted(p["drop"]) != sorted(plan.get("drop") or []):
        for k in ("quality", "hook_note", "context_note", "duration_s"):
            p.pop(k, None)  # written for the previous scenes
    if ch.get("full_take") is True:  # the take from its start trim, untouched: no splitting, length target or pauses
        p["unsupported"] += make_minimal(p, words, ch.get("start_words"))
    elif ch.get("full_take") is False:
        p.pop("mode", None)
    if isinstance(ch.get("left_out_why"), dict):
        p["left_out_why"] = {str(k): str(v)[:200] for k, v in ch["left_out_why"].items() if int(k) in set(p["drop"])}
    if "broll" in ch:  # the revision states the complete set of B-roll inserts
        p["broll"] = []
        for r in [x for x in as_list(ch.get("broll")) if isinstance(x, dict)]:
            run, why = broll_insert(r, by_n, set(p["drop"]), library or {}, room=p.get("format") == "title_only", cfg=cfg)
            if run:
                p["broll"].append(run)
            else:
                p["unsupported"].append(why)
    if isinstance(ch.get("payoff_lands"), dict):
        p["payoff_lands"] = ch["payoff_lands"]
    if p.get("lane") == "talking_head":  # a revision can't add B-roll, an opener or a data card to a talking head
        p.update(broll=[], opener=None, opener_wanted=False, data_card=None)
    if p.get("mode") == "full_take":  # nothing is left out of a full take, whatever else the revision said
        p["drop"], p["cuts"], p["scene_times"] = [], [], []
    return p


# ---------- minimal edit: trim the start, then the whole take uncut ----------

def minimal_edit_asked(cfg: dict | None, text: str | None) -> bool:
    """The reviewer's note asks for a minimal edit: one of the profile's minimal_edit.phrases, not negated
    ("not a minimal edit"). No phrases in the profile: never (off by default)."""
    t = " ".join((text or "").lower().split())
    for ph in ((cfg or {}).get("minimal_edit") or {}).get("phrases") or []:
        ph = " ".join(str(ph).lower().split())
        for m in re.finditer(re.escape(ph), t) if ph else []:
            if not re.search(r"\b(not|no|don'?t|isn'?t|never)\b(\W+\w+){0,2}\W*$", t[:m.start()]):
                return True
    return False


def named_start(note: str | None) -> str | None:
    """The words the reviewer says to start on: start at/from/with "I'm trying…" (any quote marks)."""
    m = re.search(r"start(?:s|ing)?\s+(?:it\s+)?(?:at|from|with|on)\s+(?:\"([^\"]{2,120})\"|“([^”]{2,120})”|"
                  r"‘([^’]{2,120})’|'(.{2,120}?)'(?!\w))", note or "", re.I)
    return next((g for g in m.groups() if g), None) if m else None


def minimal_start(words: list, start_words: str | None = None, lead: float = 0.25) -> tuple[float, str | None]:
    """(where the minimal edit starts in the source, why the named start couldn't be used or None): just before the
    named words, else just before his first word, and never inside the word before (halfway into a short gap)."""
    norm = lambda x: re.sub(r"[^a-z0-9']", "", x.lower().replace("’", "'"))  # noqa: E731
    ws = [norm(w["w"]) for w in words]
    i, why = 0, None
    if start_words:
        want = [x for x in (norm(t) for t in start_words.split()) if x]
        i = next((k for k in range(len(ws)) if want and ws[k:k + len(want)] == want), None)
        if i is None:
            i, why = 0, f"start on \"{start_words}\": those exact words aren't in the take, so it starts at his first word"
    if not words:
        return 0.0, why
    a = words[i]["start"] - lead
    if i:
        a = max(a, (words[i - 1]["end"] + words[i]["start"]) / 2)
    return round(max(0.0, a), 3), why


def make_minimal(plan: dict, words: list, start_words: str | None = None) -> list[str]:
    """Make the plan a minimal edit: the start trimmed, the rest of the take untouched (a full take from start_at).
    Returns what couldn't be done as asked."""
    a, why = minimal_start(words, start_words)
    plan.update(mode="full_take", start_at=a, drop=[], cuts=[], scene_times=[])
    plan["flags"] = [f for f in plan.get("flags") or [] if not re.match(r"(Runs \d|The take runs about)", str(f))]
    return [why] if why else []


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
    # a livestream and the clips cut from it (workspace/<name>/lives) are live.py's: never a talking-head take
    return con.execute("select id, manifest from sources where id not in (select (case when instr(source_id,'#') > 0 then "
                       "substr(source_id, 1, instr(source_id,'#') - 1) else source_id end) from drafts) "
                       "and path not like '%/lives/%'"
                       + (" and id = ?" if only else ""), (only,) if only else ()).fetchall()


def talking_head_lane(cfg: dict) -> bool:
    """Inbox recordings are talking heads (pipeline.json "inbox_lane": "talking_head"): one post per take, the
    original picture and sound, unnecessary pauses removed, a title and subtitle, captions. No B-roll, physique opener
    or data card, and no splitting into several posts."""
    return cfg.get("inbox_lane") == "talking_head"


def clean_take(cfg: dict, sid: str, man: dict, pin=None) -> dict:
    from autoedit import plan_draft
    plan = plan_draft(cfg, sid, man) if pin is None else plan_draft(cfg, sid, man, pin=pin)
    if not plan:
        return {"posts": [], "not_used": "too little speech to make a post"}
    plan.update(cut=1, lane="talking_head", format="title_only", data_card=None, broll=[], opener=None,
                opener_wanted=False, opener_why="talking head: title and subtitle only")
    plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("No content-calendar entry")] + \
        ([] if plan.get("brief") else ["No calendar brief matched this take, so production started a new draft card."])
    return {"posts": [plan]}


def card_text(cfg: dict, page: str | None) -> str:
    """The card's text (every section), read directly; empty if there's no card or it can't be read now."""
    if not page or not ((cfg or {}).get("minimal_edit") or {}).get("phrases"):
        return ""
    try:
        import notion_api
        return "\n".join(f"{x['heading']}\n" + "\n".join(p["text"] for p in x["paras"])
                         for x in notion_api.sections(cfg, page))
    except Exception as e:  # noqa: BLE001
        print(f"  couldn't read the card for a minimal-edit note ({str(e)[-150:]})")
        return ""


def new_scripts(cfg: dict, con: sqlite3.Connection, only: str | None) -> None:
    rows = unscripted(con, only)
    posted = 0
    for sid, mpath in rows:
        man = json.loads(Path(mpath).read_text())
        print(f"script {sid} {man['filename']}", flush=True)
        try:
            if talking_head_lane(cfg):
                pin = None  # resolved once per take, before any call or write; a take with no speech makes no call
                if len((man.get("transcript") or {}).get("words") or []) >= 8:
                    pin = model_policy.choose(cfg, "pending-edit-direction", autoedit.CLAUDE)
                res = clean_take(cfg, sid, man) if pin is None else clean_take(cfg, sid, man, pin=pin)
            else:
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
                card = card_text(cfg, (plan.get("brief") or {}).get("page_url"))
                if minimal_edit_asked(cfg, card):
                    words = (man.get("transcript") or {}).get("words") or []
                    plan["flags"] = (plan.get("flags") or []) + [
                        f"Minimal edit (the card asks for it): {x}" for x in make_minimal(plan, words, named_start(card))]
                posted += bool(post_new_version(cfg, con, key, man, plan, 1, "first version"))
                con.commit()
        except model_policy.ModelPolicyHold as e:  # not a failure: nothing is recorded, so the take stays unscripted
            print(f"  {e}; not scripted, the take stays waiting")
            continue
        except Exception as e:  # noqa: BLE001
            con.execute("insert or replace into drafts values (?, 'failed', null, null, ?, ?)",
                        (sid, now(), json.dumps({"reason": "script: " + str(e)[-400:]})))
            print(f"  FAILED {str(e)[-300:]}")
            blocked(cfg, sid, f"No script written for the take {man.get('filename') or sid}", str(e)[-600:],
                    for_="creator", unblock="tell the creator: this take needs a look before it can be planned.",
                    contact_class="technical")
        con.commit()
    print(f"SCRIPTS_POSTED={posted}")


def calendar_db(cfg: dict) -> str:
    """The content calendar's database, for direct reads and writes."""
    nc = cfg.get("notion") or {}
    db = nc.get("calendar_db") or (nc.get("decisions_view") or "").split("?")[0]
    if not db:
        raise RuntimeError("no content-calendar database in the profile (notion.calendar_db)")
    return db


def store_version(cfg: dict, con: sqlite3.Connection, key: str, plan: dict, page: str, md: str, note: str) -> None:
    """A posted script version in production's own records."""
    sid, version = base_sid(key), plan["version"]
    con.execute("insert or replace into scripts values (?,?,?,?,?,?,?,?)",
                (key, version, "pending", page, json.dumps(plan), md, now(), note))
    if not con.execute("select 1 from drafts where source_id = ?", (key,)).fetchone():
        con.execute("insert into drafts values (?, 'script', ?, null, ?, null)", (key, plan["title"], now()))
    (cfg["data"] / "drafts" / sid).mkdir(parents=True, exist_ok=True)
    tag = f"-c{plan['cut']}" if plan.get("cut") else ""
    (cfg["data"] / "drafts" / sid / f"script{tag}-v{version}.md").write_text(md)
    print(f"  posted script v{version} → {page}")


def post_live_version(cfg: dict, con: sqlite3.Connection, key: str, man: dict, plan: dict, version: int, note: str,
                      guard=None) -> bool:
    """A live highlight's plan version, written to its card by code exactly once. The write is known by post and version:
    a try that broke off is found on the card and finished, never repeated. guard() runs right before the first write
    and raises when what this version answers has changed."""
    import notion_api
    from logbook import changed
    sid, page = base_sid(key), (plan.get("brief") or {}).get("page_url")
    if page and not notion_api.op_state(cfg, f"plan:{key}:v{version}"):  # a number already on the card isn't used again
        free = max(version, versions_on(notion_api.children(cfg, notion_api.page_id(page))) + 1)
        if free != version:
            plan["flags"] = [re.sub(rf"^v{version} addresses:", f"v{free} addresses:", str(f)) for f in plan.get("flags") or []]
            version = free
    plan.update(version=version, physique_fade=True, opener=None,
                networks=plan.get("networks") or (cfg.get("metricool") or {}).get("networks", ["tiktok"]))
    for k in ("payoff_ok", "payoff_lands", "approved", "held_sig", "pending_sig"):
        plan.pop(k, None)
    settle_ending(plan, man)
    plan["checks"] = preflight(cfg, plan, man, key)
    md, db, ver, op = to_markdown(cfg, plan, man), calendar_db(cfg), f"v{version} · {sid}", f"plan:{key}:v{version}"
    plan["approval_code"] = approval_code(key, version, md)  # names exactly this version as written on the card
    md = to_markdown(cfg, plan, man, approval_text(cfg, version, plan["approval_code"]))
    types = notion_api.schema(cfg, db)
    missing = [k for k in ("Pre-edit review", "Script version") if k not in types]
    if missing:
        raise RuntimeError(f"the content calendar has no property {missing}")

    def props(**vals) -> dict:
        return {k: notion_api.prop_value(types[k], v) for k, v in vals.items() if k in types}
    state = {"Pre-edit review": "Pending", "Script version": ver, "Production status": "Script posted"}
    if guard:
        guard()
    if page:
        notion_api.put_blocks(cfg, op, page, notion_api.md_blocks(md))
        notion_api.write(cfg, f"pages/{notion_api.page_id(page)}", {"properties": props(**state)})
    else:
        page = notion_api.put_page(cfg, op, db, props(**{
            "Name": plan["title"], "Status": "In review", "Platform": [NET_NAMES.get(n, n) for n in plan["networks"]], **state}),
            notion_api.md_blocks(md), {"property": "Script version", "rich_text": {"equals": ver}})["url"]
    plan["brief"] = dict(plan.get("brief") or {}, page_url=page)
    store_version(cfg, con, key, plan, page, md, note)
    con.commit()
    changed(cfg, f"Plan v{version} waiting for review: {plan['title']} · {page.split('?')[0]}"
            + (f" (why: {note[:200]})" if version > 1 else ""))
    return True


def post_new_version(cfg: dict, con: sqlite3.Connection, key: str, man: dict, plan: dict, version: int,
                     note: str, guard=None) -> None:
    if common.one_pass(cfg, plan):
        return post_live_version(cfg, con, key, man, plan, version, note, guard)
    sid = base_sid(key)
    mc = cfg.get("metricool") or {}
    asked = version
    version = max(version, used_version(cfg, (plan.get("brief") or {}).get("page_url")) + 1)
    if version != asked:  # a number already used on the card (e.g. a withdrawn version): this note names the real one
        plan["flags"] = [re.sub(rf"^v{asked} addresses:", f"v{version} addresses:", str(f)) for f in plan.get("flags") or []]
    plan["version"] = version
    plan["physique_fade"] = True  # shirtless inserts fade out into the next shot (new versions; see broll_shots)
    if "payoff_lands" in plan:  # standing rule: a script is only a finished clip if its promised payoff lands
        ok, why = payoff_verified(cfg, plan) if not plan.get("payoff_ok") else (True, "")
        if not ok and plan.get("mode") == "full_take":  # the whole take plays, nothing is cut away: a note, not a hold
            plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Check payoff:")] + \
                [f"Check payoff: {why}"]
        elif not ok:
            source_material(cfg, con, key, plan, why)
            return False
    plan["networks"] = plan.get("networks") or mc.get("networks", ["tiktok"])
    # Post copy is the reviewer's to write (card section "Approved post copy"); the script leaves it blank.
    plan.pop("payoff_ok", None)  # verified for this posting only; a later version is checked again
    settle_ending(plan, man)
    settle_opener(cfg, plan, man, key)
    plan["checks"] = preflight(cfg, plan, man, key)  # the reviewer checks once: verify everything first
    md = to_markdown(cfg, plan, man)
    page = post_script(cfg, plan, md)
    plan["brief"] = dict(plan.get("brief") or {}, page_url=page)  # later versions go on the same card
    if not plan["brief"].get("sig"):  # record the brief of the post's own card, or revise sees it as "changed"
        plan["brief"].update(brief_record(cfg, con, key, page))
    store_version(cfg, con, key, plan, page, md, note)
    emit(cfg, key, "Note", f"Script v{version} posted for review: {plan['title']}",
         (f"Why a new version: {note}" if note else "New post from a recording.") + " Review it on the card.",
         card=page.split("?")[0], for_="reviewer", prod_status="Script posted")
    return True


def settle_opener(cfg: dict, plan: dict, man: dict, key: str | None = None) -> None:
    """The shirtless opener, only when it checks out: same local day as the talking head (or the week's dated photo),
    and a confirmed size label (height from the pipeline, shoot-day weight from the card or the clip's file name).
    Otherwise the post goes out standalone with the reason on the card. The people check is in preflight."""
    from cuts import eligible, first_sentence_s, local_date, opener
    import common
    # a different stretch than other posts' openers where there's room (creator, Dec 12); this post's own versions don't count
    used = common.used_openers(cfg, but=key)
    if plan.get("lane") == "talking_head":  # talking heads never get a physique opener
        plan["opener"] = None
        return
    want = plan.get("opener_wanted")
    optional = plan.get("format") == "title_only"  # room take: an eligible opener is optional, never held (2026-12-10)
    if want is None and plan.get("opener_why"):
        want = False  # the planner chose face-first, with its reason
    if want is False:
        plan["opener"] = None
        return
    _, shirtless = eligible(cfg, local_date(man.get("created")))
    flags = [f for f in plan.get("flags") or [] if not str(f).startswith("Opener:")]
    weight = height = None
    page = (plan.get("brief") or {}).get("page_url")
    if page:
        try:
            import notion_api
            crd = notion_api.card(cfg, page)
            weight, height = crd.get("weight"), crd.get("height")
        except Exception:  # noqa: BLE001
            weight = height = None
    m = re.match(r"\s*(\d{2,3}(?:\.\d)?)", weight or "")  # the card's form is "185 lb · Dec 9": the number only
    weight = m.group(1) if m else None
    dropped = set(plan.get("drop") or [])
    first = next((sc for sc in plan["scenes"] if sc["n"] not in dropped), None)
    op = opener(cfg, shirtless, target=first_sentence_s(plan, first["n"], man) if first else None, weight=weight,
                height=height, used=used) if shirtless and first else None
    why = None
    if not shirtless:
        why = "no shirtless clip from the same local day as this take (or a dated photo from this week)"
    elif not op:
        why = "no front pose among the same-day shirtless clips (the back pose never opens alone)"
    elif op.get("weight_missing"):
        names = ", ".join(sorted({c["file"].split("#")[0] for c in shirtless}))
        why = (f"{names} is from the same day, but there's no confirmed shoot-day weight for the size label: set "
               "\"Shoot-day weight (confirmed)\" on the card, or put the weight in the clip's file name")
        if op.get("height_missing"):
            why += "; and no confirmed height: set \"Height (confirmed)\" on the card (production doesn't guess it)"
        op = None
    elif op.get("height_missing"):
        why = "no confirmed height for the size label: set \"Height (confirmed)\" on the card (production doesn't guess it)"
        op = None
    if shirtless and not why and op:
        op, still_why = clean_front(cfg, plan, op, used)
        why = still_why
    elif shirtless:  # report every blocker, not just the first one
        probe = opener(cfg, shirtless, target=first_sentence_s(plan, first["n"], man) if first else None, weight="0",
                       used=used)
        if probe:
            probe, mouth_why = clean_front(cfg, plan, probe, used)
            if probe:
                plan["opener_proposed"] = {"clips": probe["clips"], "captured": probe.get("captured")}
            if mouth_why:
                why += "; also: " + mouth_why
        else:
            why += "; also: no front pose (the back pose never opens alone)"
    if not why:
        plan.pop("opener_proposed", None)
    plan["opener"] = None if why else op
    plan["opener_held"] = why if (why and shirtless and not optional) else None  # wanted but blocked: no face-first
    if optional and why:
        why = f"optional on a room take, so the post stays face-first with its title. Not eligible: {why}"
    plan["flags"] = flags + [
        (f"Opener: HELD, not face-first. Missing: {why}" if plan["opener_held"] else
         f"Opener: not used, standalone plan. Why: {why}") if why else
        f"Opener: {' then '.join(c['clip'] + ' ' + mmss(c['in']) + '–' + mmss(c['out']) for c in op['clips'])}, label "
        f"\"{' / '.join(op['label'])}\""]


MOUTH_PROMPT = """Look at the image {sheet}: frames of ONE shirtless man facing the camera, every 0.25 s from {a:.2f} s; each
frame's time from that start is printed in its corner. Find where his mouth is closed and still (not talking, not
mid-word). Reply with only JSON: {{"clean": [[start_s, end_s], ...]}} in seconds of the SOURCE clip (add {a:.2f} to the
printed times), longest stretches first; empty list if he's talking throughout."""


STILL_PROMPT = """Look at the image {img}: one frame of a shirtless man facing the camera (the top of the frame). Is his
mouth fully closed (lips together, not mid-word), his eyes open and his head level, facing the camera? Reply with only
JSON: {{"clean": true|false, "why": "short"}}"""


def grab_frame(src: Path, t: float, out: Path, vf: str | None = None) -> None:
    subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", str(t), "-i", str(src), "-map", "0:v:0", "-frames:v", "1",
                    *(["-vf", vf] if vf else []), "-q:v", "2", str(out)], check=True)


def confirm_still(cfg: dict, plan: dict, cache: Path, t: float) -> bool:
    img = cfg["data"] / "drafts" / plan["sid"] / f"still_check_{cache.stem.replace(' ', '_')}_{t:.2f}.jpg"
    img.parent.mkdir(parents=True, exist_ok=True)
    grab_frame(cache, t, img, "crop=iw:ih*0.4:0:0,scale=720:-2")
    return bool(json_in(run_claude(common.speak(cfg, STILL_PROMPT).format(img=img), tools="Read")).get("clean"))


def clean_front(cfg: dict, plan: dict, op: dict, used: list | None = None) -> tuple[dict | None, str | None]:
    """The front pose must be clean: his mouth closed (it plays under his opening line). A clean stretch as long as the
    shot, else one clean frame held as a dated still. (opener, None) or (None, what's missing). Results are kept per
    clip range in data/opener-checks.json, so the same shot isn't read again."""
    c = op["clips"][0]
    name, a, b = c["clip"].split("#")[0], c["in"], c["out"]
    cache = cfg["data"].parent / "broll-cache" / name
    if cache.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic"}:
        return op, None  # a photo: no moving mouth
    from cuts import library
    seg = next((g for x in library(cfg) if x["file"] == c["clip"] for g in x.get("segments") or []), {"in": a, "out": b})
    need = b - a
    store = cfg["data"] / "opener-checks.json"
    seen = json.loads(store.read_text()) if store.exists() else {}
    k = f"{c['clip']}@{seg['in']}-{seg['out']}"
    if k not in seen:
        if not cache.exists():
            return None, f"{name} isn't downloaded yet, so its front pose couldn't be checked"
        sheet = cfg["data"] / "drafts" / plan["sid"] / f"mouth_{name.replace(' ', '_')}_{seg['in']}.jpg"
        sheet.parent.mkdir(parents=True, exist_ok=True)
        n = max(1, int((seg["out"] - seg["in"]) * 4))
        subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", str(seg["in"]), "-t", str(seg["out"] - seg["in"]),
                        "-i", str(cache), "-vf", "fps=4,crop=iw:ih*0.45:0:0,scale=220:-2,"
                        "drawtext=text='%{pts\\:flt\\:2}':x=4:y=4:fontsize=16:fontcolor=yellow,"
                        f"tile=10x{(n + 9) // 10}:padding=2", "-frames:v", "1", str(sheet)], check=True)
        res = json_in(run_claude(common.speak(cfg, MOUTH_PROMPT).format(sheet=sheet, a=seg["in"]), tools="Read"))
        seen[k] = [[float(x), float(y)] for x, y in (res.get("clean") or []) if float(y) > float(x)]
        store.write_text(json.dumps(seen, indent=1))
    clean = sorted(seen[k], key=lambda r: r[0] - r[1])
    # the shared picker, over the mouth-closed stretches only (longest first, as before when nothing is used yet)
    import common
    starts = common.opener_starts(c["clip"], [tuple(r) for r in clean], need, used or [])
    if starts:
        c.update({"in": round(starts[0], 2), "out": round(starts[0] + need, 2)})
        return op, None
    # a dated still: each candidate frame is confirmed on its own, close up (the sheet's ranges are coarse)
    picks = seen.get(k + "#still")
    if picks is None:
        picks = []
        for r in clean:
            for t in (r[0] + (r[1] - r[0]) * f for f in (0.5, 0.25, 0.75)):
                if confirm_still(cfg, plan, cache, round(t, 2)):
                    picks = [round(t, 2)]
                    break
            if picks:
                break
        seen[k + "#still"] = picks
        store.write_text(json.dumps(seen, indent=1))
    if not picks:
        return None, (f"the front pose in {name} ({mmss(seg['in'])}–{mmss(seg['out'])}) " + common.speak(cfg, "shows him talking throughout") + ": no "
                      "clean stretch for the shot and no clean frame for a dated still")
    t = picks[0]
    still = cache.with_name(f"{cache.stem} still {t:.2f}.jpg")
    if not still.exists():
        grab_frame(cache, t, still)
    c.update({"clip": still.name, "in": 0.0, "out": round(need, 2), "still_of": f"{name} at {mmss(t)}"})
    op["label"] = [f"{local_day(op.get('captured'))} still"] + list(op.get("label") or [])
    return op, None


def settle_ending(plan: dict, man: dict) -> None:
    """The video's out-point, measured in the audio: the transcript's word times can end a word early (and clip it),
    so the last kept word ends where its sound really stops, plus a short natural tail, before any next sound.
    This replaces any earlier out-point for that scene (a time read off the transcript can clip the last word).
    If there's no clean silence, say so instead of guessing."""
    from autoedit import audio_levels, is_full, last_word_heard, speech_end, speech_end_candidates
    if is_full(plan):  # a full take plays to the source end: no measured out-point, no trim
        plan["scene_times"] = []
        plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Ending:")] + [
            f"Ending: full take, plays to the source end ({mmss(float(man.get('duration_s') or 0))}) with the original "
            "audio and sign-off; no out-point is set"]
        return
    words = (man.get("transcript") or {}).get("words") or []
    dropped, cut_out = set(plan.get("drop") or []), cut_indices(plan)
    kept = [sc for sc in plan.get("scenes") or [] if sc["n"] not in dropped]
    if not kept or not words or not man.get("path"):
        return
    last = kept[-1]
    idx = [i for i in range(last["words"][0], last["words"][1] + 1) if i not in cut_out]
    times = [dict(t) for t in plan.get("scene_times") or []]
    if not idx:
        return
    w = words[idx[-1]]
    t0 = max(0.0, w["end"] - 1.0)
    heard = None
    try:
        lv = audio_levels(man["path"], t0, w["end"] + 1.7)
        end = speech_end(lv, t0, w["end"], w["end"] + 1.0)
        # checked by ear: the clip must end on the word itself (a transcript running early cuts it, e.g. "warming |up")
        for cand in speech_end_candidates(lv, t0, w["end"], w["end"] + 1.5):
            heard = last_word_heard(man["path"], max(0.0, cand - 4.0), cand, w["w"])
            if heard is None:  # no whisper here: the first pause, as before
                break
            if heard:
                end = cand
                break
    except Exception:  # noqa: BLE001  (no audio tools: the renderer's own padding applies)
        return
    if heard is False:
        plan["scene_times"] = times
        plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Ending:")] + [
            f"Ending: \"{w['w']}\" isn't heard as the last word at any pause within 1.5 s ({mmss(w['end'])}); choose the "
            "out-point on the card"]
        return
    old = next((t for t in times if t["scene"] == last["n"]), None)
    was = old.get("end_at") if old and old.get("measured") != "audio" else None
    if end is None:
        plan["scene_times"] = times
        plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Ending:")] + [
            f"Ending: no clean silence within 1 s after \"{w['w']}\" ({mmss(w['end'])}); choose the out-point on the card"]
        return
    if old:
        old.update(end_at=end, measured="audio")
    else:
        times.append({"scene": last["n"], "end_at": end, "measured": "audio"})
    plan["scene_times"] = times
    plan["flags"] = [f for f in plan.get("flags") or [] if not str(f).startswith("Ending:")] + [
        f"Ending: \"{w['w']}\" measured in the audio; out-point {mmss(end)} ({end:.2f} s; the transcript's word end is "
        f"{w['end']:.2f} s" + (f", the earlier out-point was {was:.2f} s" if was is not None else "") + "), before any next sound"
        + ("; checked by ear: the clip ends on the full word" if heard else "")]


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
         f"To finish it, record: {prompt}", card=page.split("?")[0] if page else None, status="Open", for_="reviewer",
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
        return versions_on(notion_api.children(cfg, notion_api.page_id(page)))
    except notion_api.NotionError:
        return 0


def versions_on(blocks: list) -> int:
    """The highest "Pre-edit script vN" among a card's blocks; 0 if there is none."""
    import notion_api
    heads = [notion_api.plain((b.get(b["type"]) or {}).get("rich_text")) for b in blocks
             if b.get("type", "").startswith("heading_")]
    return max([int(m.group(1)) for h in heads if (m := re.match(r"\s*Pre-edit script v(\d+)\b", h))] or [0])


def as_list(v) -> list:
    """A model's list field, even when it came back as one string."""
    return [v] if isinstance(v, str) else list(v or [])


def base_flags(flags: list | None) -> list:
    """A version's own review flags without the notes written for earlier versions ("Not possible from this take",
    "vN addresses", "New version because"): those stay on the versions they were written for. Items still open
    come back from this revision's own result."""
    return [f for f in flags or [] if not (str(f).startswith(VERSION_NOTES + ("Check:", "Ending:", "Opener:", "Acted on:",
                                                                              "Changed at approval of v"))
                                            or re.match(r"v\d+ addresses:", str(f)) or len(str(f).strip()) < 3)]


def material_changes(before: dict, after: dict) -> list[str]:
    """What would make the video differ from the version that was approved: on-screen text, scenes, cuts, times,
    B-roll, opener, mode. Caption spelling fixes and post copy aren't material (same picture and sound)."""
    def ends(p):
        return {t["scene"]: (round(float(t.get("start_at") or 0), 2), round(float(t.get("end_at") or 0), 2))
                for t in p.get("scene_times") or []}
    out = []
    for k, name in (("title", "title"), ("subtitle", "subtitle")):
        if (before.get(k) or "") != (after.get(k) or ""):
            out.append(f"{name}: \"{before.get(k) or ''}\" → \"{after.get(k) or ''}\"")
    if ((before.get("data_card") or {}).get("lines") or []) != ((after.get("data_card") or {}).get("lines") or []):
        out.append("data card lines")
    if sorted(before.get("drop") or []) != sorted(after.get("drop") or []):
        out.append(f"scenes left out: {sorted(before.get('drop') or [])} → {sorted(after.get('drop') or [])}")
    if [c.get("words") for c in before.get("cuts") or []] != [c.get("words") for c in after.get("cuts") or []]:
        out.append("words cut inside scenes")
    a, b = ends(before), ends(after)
    for n in sorted(set(a) | set(b)):
        if a.get(n) != b.get(n) and not (a.get(n) and b.get(n) and all(abs(x - y) <= 0.02 for x, y in zip(a[n], b[n]))):
            out.append(f"scene {n} in/out point: {a.get(n)} → {b.get(n)} s")
    if [(r.get("clip"), r.get("scenes")) for r in before.get("broll") or []] != \
            [(r.get("clip"), r.get("scenes")) for r in after.get("broll") or []]:
        out.append("B-roll")
    if [c.get("clip") for c in (before.get("opener") or {}).get("clips") or []] != \
            [c.get("clip") for c in (after.get("opener") or {}).get("clips") or []]:
        out.append("opener")
    if before.get("mode") != after.get("mode"):
        out.append(f"mode: {before.get('mode') or 'cut'} → {after.get('mode') or 'cut'}")
    elif abs(float(before.get("start_at") or 0) - float(after.get("start_at") or 0)) > 0.02:
        out.append(f"start trim: {float(before.get('start_at') or 0):.2f} → {float(after.get('start_at') or 0):.2f} s")
    return out


def change_requested(cfg: dict, page: str, version: int, fallback: bool) -> bool:
    """For a rendered post: does its card say Changes requested on the current version? Read directly (cheap, no
    model). If the direct read fails, `fallback` says whether to let Claude read the card instead."""
    import notion_api
    try:
        c = notion_api.card(cfg, page)
    except notion_api.NotionError:
        return fallback
    return c["review"] == "Changes requested" and c["script_version"] == version


RENDER_QUEUE = "render-queue.json"  # data/: post → the version this check saw approved (read by status.py)


def mark_queued(cfg: dict, sid: str, version: int) -> None:
    f = cfg["data"] / RENDER_QUEUE
    try:
        q = json.loads(f.read_text()) if f.exists() else {}
    except ValueError:
        q = {}
    q[sid] = version
    f.write_text(json.dumps(q))


def clear_rejected(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None) -> int:
    """Renders that can't be released leave the ready folder: a talking-head post that is held or banked, or whose
    render a change request superseded (a newer version is pending). Its video and "check before posting" note move to
    <ready>/Not for release (nothing is deleted); a newer render of the post removes them there as usual. Metricool is
    never touched here: a Production log note names the unpublished draft that still holds the old video."""
    from autoedit import NOT_FOR_RELEASE
    if not ready_dir or not ready_dir.is_dir():
        return 0
    has_pub = con.execute("select name from sqlite_master where name='publish'").fetchone()
    rows = con.execute("select s.source_id, s.version, s.status, s.page_url, coalesce(s.note, ''), d.output, "
                       "coalesce(json_extract(s.plan, '$.title'), d.title) "
                       "from scripts s join drafts d on d.source_id = s.source_id "
                       "where d.status = 'ready' and d.output is not null and s.status in ('held', 'pending')").fetchall()
    moved = 0
    from logbook import hold_package, package_held
    for sid, version, status, page, note, output, title in rows:
        if package_held(cfg, con, sid):  # a release package production no longer routes as one: its files stay put
            hold_package(cfg, con, sid, "moved out of the ready folder")
            continue
        if common.one_pass(cfg) and common.one_pass(cfg, json.loads(con.execute(
                "select plan from scripts where source_id = ?", (sid,)).fetchone()[0] or "{}")):
            continue  # a live highlight's earlier render stays where its record says; its package is marked instead
        pub = con.execute("select status from publish where source_id = ?", (sid,)).fetchone() if has_pub else None
        if pub and pub[0] in ("scheduled", "published"):
            continue  # already released: never moved from here
        stem = Path(output).stem
        here = [f for f in (ready_dir / f"{stem}.mp4", ready_dir / f"{stem} - check before posting.txt") if f.exists()]
        if not here:
            continue
        dest = ready_dir / NOT_FOR_RELEASE
        dest.mkdir(exist_ok=True)
        for f in here:
            f.rename(dest / f.name)
        moved += 1
        stored = json.loads(con.execute("select plan from scripts where source_id = ?", (sid,)).fetchone()[0] or "{}")
        why = (f"held or banked ({reportable_note(note, stored)[:240]})" if status == "held" else
               f"superseded: changes were requested and v{version} is the current version")
        print(f"{sid}: {Path(output).name} moved to {ready_dir.name}/{NOT_FOR_RELEASE} ({status})")
        emit(cfg, sid, "Note", f"Moved out of the ready folder: {title or sid}",
             f"{Path(output).name} isn't for release: {why}. It was moved to {ready_dir.name}/{NOT_FOR_RELEASE} "
             "(nothing deleted)."
             + ((" Its unpublished Metricool draft still holds this video. Production doesn't change Metricool for "
                 "this: delete that draft by hand if it isn't wanted.") if pub and pub[0] == "draft" and status == "held"
                else (" Its unpublished Metricool draft keeps this video until the new version is approved and "
                      "rendered; production swaps the new video into it then.") if pub and pub[0] == "draft" else ""),
             card=page.split("?")[0] if page else None, for_="creator")
    con.commit()
    return moved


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
    if card and card[0] and not preview_delivery.active(cfg):
        queue_update(cfg, card[0].split("?")[0], {"Footage or edit": f"Render v{version} · {r.get('file') or ''} · "
                     "SUPERSEDED: changes requested, not for release. The next version is being prepared."})
    print(f"{sid}: render v{version} superseded by the change request")


def retry_swaps(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None, only: str | None = None) -> None:
    """Metricool swaps that failed or didn't verify are retried here, until done or their render is replaced."""
    if not ready_dir or not con.execute("select name from sqlite_master where name='publish'").fetchone():
        return
    from revise import swap_into_metricool
    from logbook import hold_legacy, hold_package, live_route, package_held
    for psid, pmeta in con.execute("select source_id, meta from publish where status = 'draft'").fetchall():
        if only and psid != only:
            continue
        try:  # read here, not in SQL: one record that isn't JSON stops nobody else's retry
            pm = json.loads(pmeta or "{}")
        except ValueError:
            pm = None
        sp = pm.get("swap_pending") if isinstance(pm, dict) else None
        if isinstance(pm, dict) and not (isinstance(sp, dict) and sp.get("output") is not None):
            continue  # no swap pending
        if package_held(cfg, con, psid):  # a release package production no longer routes as one: never swapped
            hold_package(cfg, con, psid, "swapped in Metricool")
            continue
        if not isinstance(pm, dict):
            print(f"{psid}: its publish record can't be read; no Metricool swap retried")
            continue
        if live_route(cfg, con, psid):  # a live highlight under the production review is never swapped in Metricool
            hold_legacy(cfg, con, psid, "swapped in Metricool")
            continue
        if (json.loads((con.execute("select meta from drafts where source_id = ?", (psid,)).fetchone() or ["{}"])[0]
                       or "{}") or {}).get("mode") == "voiceover":
            continue  # voiceover posts retry their own swaps (voiceover.queue_for_metricool)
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


BANK_MARK = "[rules 6]"  # banked or blocked under the current rules; held rows decided before them are read again once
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


CONFLICT_PROMPT = """Two instructions for the same short-video cut. Do they CONFLICT, i.e. following one means not
following the other (e.g. one says keep the whole take uncut, the other says trim it; one keeps a line, the other
removes it)? Additions or clarifications that can both be done are not a conflict.
A (the note on the post's card, {a_when}):
{a}
B (an answer in the Production log, {b_when}):
{b}
Reply with only JSON: {{"conflict": true|false, "why": "one sentence naming the exact point they disagree on, or empty"}}"""


def _ts(x: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(x).replace("Z", "+00:00")) if x else None
    except ValueError:
        return None


def read_replies(path: Path) -> list[dict]:
    """Production log answers kept for a post (sync.save_reply): one JSON object a line; older plain-text lines count
    as written when the file was last changed, about no particular version."""
    if not path.exists():
        return []
    mt = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            if isinstance(d, dict) and "text" in d:
                out.append(d)
                continue
        except ValueError:
            pass
        out.append({"at": mt, "version": None, "row": None, "text": line.strip()})
    return out


def card_instruction(cfg: dict, sid: str, page: str, version: int, model_notes: str, reply_f: Path,
                     ask=None) -> dict:
    """What a revision acts on: the note under "the reviewer's notes" in THIS version's section of the card, read by fixed code
    (with its edit time). A Production log answer is used only if it is about this version and newer than that note;
    an older one is stale and ignored (and recorded as ignored). A newer answer that contradicts the card note isn't
    resolved by production: the result carries "conflict" and the caller holds only this cut."""
    vn = None
    try:
        import notion_api
        vn = notion_api.version_notes(cfg, page, version)
    except Exception:  # noqa: BLE001  (fall back to the model's read of the card)
        vn = None
    note = (vn or {}).get("text") or ""
    note_at = (vn or {}).get("edited")
    source = f"{common.notes_heading(cfg)} on v{version}" + (f" (edited {note_at})" if note_at else "")
    if not note:
        note, source = (model_notes or "").strip(), f"the card's notes and comments for v{version} (read by the model)"
    used, ignored = [], []
    for x in read_replies(reply_f):
        at = _ts(x.get("at"))
        if x.get("version") is not None and int(x["version"]) < version:
            ignored.append({**x, "why": f"about v{x['version']}, older than v{version}"})
        elif note and note_at and at and at <= _ts(note_at):
            ignored.append({**x, "why": "written before the current card note"})
        else:
            used.append(x)
    out = {"post": sid, "version": version, "note": note, "note_at": note_at, "source": source,
           "used": used, "ignored": ignored, "conflict": None}
    if note and used:
        ask = ask or (lambda q: json_in(run_claude(q)))
        b = "\n".join(x["text"] for x in used)
        try:
            v = ask(CONFLICT_PROMPT.format(a=note[-4000:], a_when=note_at or "current", b=b[-4000:],
                                           b_when=", ".join(str(x.get("at")) for x in used)))
        except Exception:  # noqa: BLE001  can't tell: don't guess which wins
            v = {"conflict": True, "why": "production couldn't compare them"}
        if v.get("conflict"):
            out["conflict"] = str(v.get("why") or "they disagree")
    out["text"] = note + "".join(f"\nPRODUCTION LOG ANSWER (newer than the card note, {x.get('at')}):\n{x['text']}"
                                 for x in used)
    return out


def record_acted(cfg: dict, instr: dict, outcome: str) -> str:
    """The post, version and exact note acted on, kept in data/revisions.jsonl. Returns the line for the card."""
    with open(cfg["data"] / "revisions.jsonl", "a") as f:
        f.write(json.dumps({"at": now(), "outcome": outcome, **{k: instr.get(k) for k in (
            "post", "version", "source", "note", "note_at", "used", "ignored")}}, ensure_ascii=False) + "\n")
    line = f"Acted on: {instr['post']} v{instr['version']}, {instr['source']}: \"{instr['note'][:700]}\""
    if instr.get("used"):
        line += " + Production log answer(s) newer than it: " + " | ".join(
            f"\"{x['text'][:300]}\" ({x.get('at')})" for x in instr["used"])
    if instr.get("ignored"):
        line += f". Ignored as stale: {len(instr['ignored'])} older log answer(s)"
    return line


def hold_conflict(cfg: dict, con: sqlite3.Connection, sid: str, plan: dict, version: int, page: str, instr: dict) -> None:
    """Conflicting current instructions: hold only this cut and put both in front of the creator. Nothing else waits."""
    record_acted(cfg, instr, "held: conflicting instructions")
    plan["held_sig"] = card_sig(cfg, page)
    con.execute("update scripts set status = 'held', note = ?, plan = ?, updated_at = ? where source_id = ?",
                ("blocked: conflicting instructions: " + (instr["conflict"] or "")[:300], json.dumps(plan), now(), sid))
    con.commit()
    print(f"{sid}: v{version} held: the card note and a newer Production log answer conflict ({instr['conflict']})")
    render_incidents.render_blocked(cfg, sid, version, plan, "conflict", con)
    blocked(cfg, sid, f"Two instructions conflict: {plan.get('title')} v{version}",
            f"Production holds only this cut until one instruction is chosen. They disagree on: {instr['conflict']}\n\n"
            f"1) Card, {instr['source']}:\n{instr['note'][:1500]}\n\n2) Production log answer(s):\n"
            + "\n".join(f"({x.get('at')}) {x['text'][:1500]}" for x in instr["used"]),
            card=page.split("?")[0], for_="creator",
            unblock="edit the card's note (it then counts as newest) and set Changes requested, or answer in the log.")


# ---------- live highlights in one pass (pipeline.json production_review): cards read and answered by code ----------

LIVE_CARDS = "live-cards.json"  # data/: post → what was last read on its card, and whether that was acted on
QUOTED = r"[\"“]([^\"“”]+)[\"”]"


def live_section(blocks: list[dict], version: int) -> list[dict] | None:
    """The card's blocks for one script version, heading left out; None if the card has no such section."""
    import notion_api
    head = re.compile(rf"^Pre-edit script v{version}\b", re.I)
    lv = notion_api.HEADINGS
    at = [i for i, b in enumerate(blocks) if b.get("type") in lv and head.match(notion_api.block_text(b))]
    if not at:
        return None
    a = at[-1]
    end = next((i for i in range(a + 1, len(blocks)) if blocks[i].get("type") in lv
                and lv[blocks[i]["type"]] <= lv[blocks[a]["type"]]), len(blocks))
    return blocks[a + 1:end]


def card_edits(cfg: dict, blocks: list[dict], md: str, version: int, bot: str | None) -> dict | None:
    """What people changed in this version's section, compared line by line with what production wrote: {"lines": [[was,
    is], …] (None: added or removed), "notes": […] under the notes heading, "copy": the post-copy lines as they stand}.
    Production's own later lines are left out; a line whose author is unknown counts as a person's."""
    import difflib
    import notion_api
    sec = live_section(blocks, version)
    if sec is None:
        return None
    want = [notion_api.sent_text(b) for b in notion_api.md_blocks(md)][1:]
    known = set(want)
    have = [t for b in sec if (t := notion_api.block_text(b)) and (t in known or not notion_api.ours(b, bot))
            and not APPROVE_ANY.fullmatch(t)]  # an approval line is the reviewer's decision, never an edit or a note
    plain = lambda t: t.rstrip(":").replace("’", "'").lower()  # noqa: E731
    stop = plain(common.notes_heading(cfg))

    def split(lines):
        i = next((k for k in range(len(lines) - 1, -1, -1) if plain(lines[k]) == stop), len(lines))
        return lines[:i], lines[i + 1:]
    (w, _), (hv, notes) = split(want), split(have)
    out = []
    for tag, a, b, c, d in difflib.SequenceMatcher(None, w, hv, autojunk=False).get_opcodes():
        if tag != "equal":
            old, new = w[a:b], hv[c:d]
            out += [[old[k] if k < len(old) else None, new[k] if k < len(new) else None] for k in range(max(len(old), len(new)))]
    at = next((k for k, t in enumerate(hv) if t.startswith("Post copy (")), len(hv))
    raw, inside = [], False  # the post copy as typed: spaces, line breaks and blank lines kept
    for b in sec:
        t = notion_api.block_text(b)
        if t.startswith("Post copy ("):
            inside = True
        elif inside and b.get("type") in notion_api.HEADINGS:
            break
        elif inside and b.get("type") in notion_api.TEXT_BLOCKS and (not t or t in known or not notion_api.ours(b, bot)) \
                and not APPROVE_ANY.fullmatch(t):
            raw.append(notion_api.plain((b.get(b["type"]) or {}).get("rich_text")))
    return {"lines": out, "notes": [n for n in notes if not notion_api.PLACEHOLDER.match(n)], "copy": hv[at + 1:],
            "copy_raw": raw, "copy_was": w[next((k for k, t in enumerate(w) if t.startswith("Post copy (")), len(w)) + 1:]}


def direct_changes(plan: dict, ed: dict, nets: list[str]) -> tuple[dict, list]:
    """The edits code can apply by itself (title, subtitle, complete post copy) → (changes, the lines it can't explain)."""
    from release import card_copy, card_copy_exact, copy_missing
    out, left = {}, []
    copy_lines = set(ed["copy"]) | set(ed["copy_was"])
    raw = ed.get("copy_raw", ed["copy"])
    t0, s0 = plan.get("title") or "", plan.get("subtitle")
    titles = set()
    for was, now_ in ed["lines"]:
        if (was is None or was in copy_lines) and (now_ is None or now_ in copy_lines) and (was or now_):
            continue  # the post copy: read as a whole below, never interpreted
        if was and now_ and f'"{t0}"' in was:
            a, b = was.split(f'"{t0}"', 1)
            m = re.fullmatch(re.escape(a) + QUOTED + re.escape(b), now_)
            if m and m[1].strip():
                titles.add(m[1].strip())
                continue
        if was and now_ and was == "Subtitle: " + (f'"{s0}"' if s0 else "none"):
            m = re.fullmatch(r"Subtitle:\s*(?:" + QUOTED + r"|none|)", now_, re.I)
            if m:
                out["subtitle"] = (m[1] or "").strip() or None
                continue
        left.append([was, now_])
    if len(titles) == 1:
        out["title"] = titles.pop()
    elif titles:
        left.append([f'Title: "{t0}"', "two different new titles: " + " / ".join(sorted(titles))])
    got = card_copy_exact(raw)  # spacing, line breaks and blank lines inside a caption are changes too
    if ed["copy"] != ed["copy_was"] or got != card_copy(ed["copy"]):  # taken whole, as typed, or not at all
        gaps = copy_missing(got, nets, "Post copy") if nets else ["the plan names no platform"]
        extra = sorted(set(got) - set(nets))
        if gaps or extra:
            out["copy_problem"] = "; ".join(gaps + ([f"the post copy has a block for {', '.join(extra)}, which the plan "
                                                     "doesn't post to"] if extra else []))
        else:
            out["copy"] = {n: got[n] for n in nets}
    return out, left


def live_card(cfg: dict, pg: dict, md: str, version: int, replies: list[dict], answered: list[str],
              blocks: list[dict] | None = None, code: str | None = None) -> dict:
    """One live highlight's card as it stands now, read by code. `sig` changes only when something a person decides
    changes: review, version, their edits to this version's section, their notes, comments, log answers and whether the
    reviewer's approval line for this version (code: its approval code) stands. An approval line is never a note."""
    import notion_api
    pid = notion_api.page_id(pg["id"])
    every = notion_api.human_comments(cfg, pid)
    comments = [c for c in every if common.digest([c["id"], c["text"]], 16) not in answered
                and not APPROVE_ANY.fullmatch((c.get("text") or "").strip())]
    blocks = notion_api.page_blocks(cfg, pid) if blocks is None else blocks
    ed = card_edits(cfg, blocks, md, version, notion_api.bot_id(cfg))
    r = {"review": notion_api.prop(pg, "Pre-edit review"), "version": (notion_api.prop(pg, "Script version") or "").strip(),
         "edits": ed, "comments": [[c["id"], c["text"]] for c in comments], "replies": [x.get("text") for x in replies],
         "approval": approval_why(cfg, pid, version, code, blocks, every) if code else "missing"}
    r["sig"] = common.digest([version, r], 24)
    return r


class CardMoved(Exception):
    """The card changed between reading it and acting on it."""


def ask_once(cfg: dict, kind: str, prompt: str, keep=bool) -> dict:
    """A model's answer to one scoped question, asked once: a retry after a failure further on reuses it."""
    import live
    return common.cached(cfg, kind, "1", [common.digest(prompt)], lambda: live.ask(prompt, cfg=cfg), keep=keep)


BANK_WORDS = re.compile(r"\b(bank\w*|shelve\w*|scrap\w*|kill\w*|abandon\w*|don'?t (?:make|post|use) (?:it|this)|"
                        r"no longer)\b", re.I)  # sounds like a bank: never inferred, never revised either


def bank_command(cfg: dict, page: str, version: int) -> str | None:
    """None when the reviewer's own Notion account (production_review.identities.reviewer) wrote exactly "Bank v<version>"
    on the card, as a line or a comment, and nobody else edited it; otherwise why not. Banking is the reviewer's
    decision alone and is never read into other words, by code or by a model."""
    import notion_api
    uid, rev = common.identity(cfg, "reviewer"), common.reviewer(cfg)
    if not uid:
        return (f"no Notion account is set for {rev} (production_review.identities.reviewer), so a bank can't be "
                f"verified as {rev}'s")
    want = re.compile(rf"^\s*bank\s+v{int(version)}\s*[.!]?\s*$", re.I)
    pid = notion_api.page_id(page)
    lines = [b for b in notion_api.page_blocks(cfg, pid) if want.match(notion_api.block_text(b))]
    said = [c for c in notion_api.human_comments(cfg, pid) if want.match(c.get("text") or "")]
    if any(notion_api.by_person(b, uid) for b in lines) or any(c.get("by") == uid for c in said):
        return None
    if lines or said:
        return f"\"Bank v{version}\" on the card wasn't written by {rev}'s own Notion account"
    return f"the card has no \"Bank v{version}\" from {rev}'s own Notion account"


# The reviewer approves one exact private render plan with one line, from their own Notion account: "Approve v<N> · <code>",
# the code naming that version as production wrote it on the card. The Pre-edit review property, or who last edited the
# page, never approves by itself: Notion can't say who set a property.
SEP = r"\s*[·:\-–—]?\s*"
APPROVE_ANY = re.compile(rf"\s*approve\s+v\d+{SEP}[0-9a-f]{{12}}\s*[.!]?\s*", re.I)


def approval_code(key: str, version: int, md: str) -> str:
    return common.digest([key, int(version), md], 12)


def approval_line(version: int, code: str) -> str:
    return f"Approve v{int(version)} · {code}"


def approval_text(cfg: dict, version: int, code: str) -> str:
    return (f"<b>To approve exactly this version for rendering</b>, {common.reviewer(cfg)} writes this one line on the card "
            f"(as a comment, or as a line under \"{common.notes_heading(cfg)}\") from their own Notion account: "
            f"{approval_line(version, code)}")


def plan_code(key: str, version: int, plan: dict, md: str | None) -> str:
    """The approval code of a posted version: recorded when it was posted, or (posted before codes) made from the card
    text production stored for it."""
    return plan.get("approval_code") or approval_code(key, version, md or "")


def approval_why(cfg: dict, page: str, version: int, code: str, blocks: list[dict] | None = None,
                 comments: list[dict] | None = None) -> str | None:
    """None when the reviewer's own Notion account wrote exactly "Approve v<version> · <code>" on the card, as a line or a
    comment, after this version's section was put there; otherwise notion_api.command_by's word for why not."""
    import notion_api
    blocks = notion_api.page_blocks(cfg, page) if blocks is None else blocks
    head = re.compile(rf"^Pre-edit script v{int(version)}\b", re.I)
    at = [b.get("created_time") for b in blocks if b.get("type") in notion_api.HEADINGS and head.match(notion_api.block_text(b))]
    return notion_api.command_by(cfg, page, re.compile(rf"\s*approve\s+v{int(version)}{SEP}{code}\s*[.!]?\s*", re.I),
                                 common.identity(cfg, "reviewer"), at[-1] if at else None, blocks, comments)


def approval_said(cfg: dict, version: int, code: str, why: str) -> str:
    import notion_api
    return notion_api.command_why(why, common.reviewer(cfg), approval_line(version, code), f"an approval of v{version}")


def approval_problem(cfg: dict, page: str, version: int, code: str, blocks: list[dict] | None = None,
                     comments: list[dict] | None = None) -> str | None:
    """approval_why, said for the reviewer: None, or why this version isn't approved for rendering."""
    why = approval_why(cfg, page, version, code, blocks, comments)
    return why and approval_said(cfg, version, code, why)


def check_live(cfg: dict, con: sqlite3.Connection, rows: list, ready_dir: Path | None, no_render: bool) -> dict:
    """Every live highlight's card, in one query; only a card where a person changed something is read further or acted
    on, each on its own. Approved as posted renders with no model call; a title, subtitle or copy edited on the card
    is taken verbatim; a model is asked only what a note means, and sees only that."""
    import notion_api
    from logbook import batch_done
    n = {"rendered": 0, "revised": 0, "held": 0, "banked": 0}
    if not rows:
        return n
    with common.single_writer(cfg) as mine:
        if not mine:
            print("live cards: another production run is writing; this one leaves them to that run")
            return n
        with common.ledger(cfg, "live cards"):
            db, sids, pages = calendar_db(cfg), sorted({base_sid(r[0]) for r in rows}), {}
            try:
                for i in range(0, len(sids), 50):
                    for p in notion_api.query(cfg, db, {"filter": {"or": [
                            {"property": "Script version", "rich_text": {"contains": s}} for s in sids[i:i + 50]]}}):
                        pages[notion_api.page_id(p["id"])] = p
                trouble_cleared(cfg, "live-cards", "reading the live highlights' cards")
            except notion_api.NotionError as e:
                print(f"live cards: not read ({str(e)[:200]}); will retry")
                trouble(cfg, "live-cards", "reading the live highlights' cards", str(e)[-400:], contact_class="technical")
                return n
            store = cfg["data"] / LIVE_CARDS
            for r in rows:
                seen = common.read_json(store, {})
                st, t0 = seen.get(r[0]) or {}, time.time()
                try:
                    did = live_post(cfg, con, r, pages.get(notion_api.page_id(r[2])), st, ready_dir, no_render)
                    trouble_cleared(cfg, r[0], "acting on the card")
                except CardMoved:
                    print(f"{r[0]}: the card changed while production worked on it; read again on the next check")
                    did = "read again"
                except notion_api.Conflict as e:
                    blocked(cfg, r[0], f"The card holds something production didn't expect: {json.loads(r[3]).get('title')}",
                            str(e), card=r[2].split("?")[0], unblock="remove the unfinished section on the card, or say "
                            "what to keep. Nothing was written over it.")
                    did = "held"
                except Exception as e:  # noqa: BLE001  (this card only; the others go on)
                    print(f"{r[0]}: not done yet ({str(e)[-300:]}); will retry")
                    trouble(cfg, r[0], "acting on the card", str(e)[-400:], card=r[2].split("?")[0], contact_class="technical")
                    did = "retry: " + str(e)[-120:]
                if did:
                    common.clip_stage(r[0], "card", did, t0)
                if did in n:
                    n[did] += 1
                seen = common.read_json(store, {})
                seen[r[0]] = st
                common.write_json(store, seen)
                con.commit()
                if did == "rendered" and not no_render:
                    preview_delivery.reconcile(cfg, only=r[0])  # now, not after the other cards
            batch_done(cfg)
    return n


def live_post(cfg: dict, con: sqlite3.Connection, row: tuple, pg: dict | None, st: dict, ready_dir: Path | None,
              no_render: bool) -> str | None:
    """One live highlight's card: what changed, and the one thing to do about it. `st` (kept between runs) says what was
    last read and answered. Returns what was done, or None."""
    import notion_api
    from logbook import changed, unblocked
    key, version, page, plan_s, _, mpath, status = row
    plan = json.loads(plan_s)
    try:
        man = json.loads(Path(mpath).read_text())
    except (OSError, ValueError) as e:  # the caller's trouble path: retried, and nothing renders meanwhile
        raise RuntimeError("can't verify the clip: its manifest is missing or unreadable") from e
    url, base = page.split("?")[0], base_sid(key)
    md = con.execute("select markdown from scripts where source_id = ?", (key,)).fetchone()[0] or ""
    if not pg or pg.get("archived") or pg.get("in_trash"):
        if status != "held":
            blocked(cfg, key, f"The card of \"{plan.get('title')}\" can't be matched to its plan",
                    f"No card on the content calendar has v{version} · {base} as its Script version (archived, deleted or "
                    f"edited). Nothing renders or goes out from it. Last known card: {url}",
                    unblock=f"put the Script version back to \"v{version} · {base}\", or reply that it can be dropped.")
        return None
    reply_f = cfg["data"] / "drafts" / base / f"reply-{key.split('#')[1]}.txt"
    replies = [x for x in read_replies(reply_f) if x.get("version") is None or int(x["version"]) >= version]
    answered = st.get("answered") or []
    review, ver = notion_api.prop(pg, "Pre-edit review"), (notion_api.prop(pg, "Script version") or "").strip()
    comments = [[c["id"], c["text"]] for c in notion_api.human_comments(cfg, pg["id"])]
    quick = common.digest([pg.get("last_edited_time"), comments, [x.get("text") for x in replies], version, status, review, ver], 24)
    # a bare full take held after approval by a reading that didn't know what a full take renders: read once more, and
    # only from a record that is up to date with the card (so a finished reading never costs another look)
    def reading_of(sig) -> str:
        return common.digest([key, version, sig, FULL_TAKE_CONTEXT], 24)
    held = common.read_json(cfg["data"] / "blocked.json", {}).get(key) or {}
    again = bool(st.get("done") and st.get("sig")) and status == "pending" and bare_full_take(plan) \
        and st.get("quick") == quick and st.get("full_take_read") != reading_of(st.get("sig")) \
        and (held.get("entry"), held.get("card")) == (f"Not rendered after approval: {plan.get('title')} v{version}"[:180],
                                                      url)
    if not again and st.get("done") and st.get("settled") and st.get("quick") == quick:
        return None
    settled = notion_api.settled(pg.get("last_edited_time"))
    code = plan_code(key, version, plan, md)
    now_ = live_card(cfg, pg, md, version, replies, answered, code=code)
    again = again and st.get("sig") == now_["sig"]  # a changed card goes the usual way
    if not again and st.get("done") and st.get("sig") == now_["sig"]:
        st.update(quick=quick, settled=settled)
        return None
    st.update(sig=now_["sig"], quick=quick, settled=settled, done=False)

    def finished() -> None:
        st["done"] = True

    def unchanged() -> None:
        fresh = notion_api.get(cfg, f"pages/{notion_api.page_id(page)}")
        if fresh.get("archived") or live_card(cfg, fresh, md, version, replies, answered, code=code)["sig"] != now_["sig"]:
            raise CardMoved()

    def answer() -> None:  # these comments and replies are dealt with: the next version isn't asked to do them again
        st["answered"] = (answered + [common.digest(c, 16) for c in comments])[-200:]
        reply_f.unlink(missing_ok=True)
    same = ver == f"v{version}" or ver.startswith(f"v{version} ")
    cards_title = f"{plan.get('title')} v{version}"
    if same and status == "pending" and review != "Changes requested":  # a change request wins: it only ever posts a
        appr, line = now_["approval"], approval_line(version, code)       # new version to review, never a render
        if appr is None:  # one action approves: the reviewer's own line, never the property alone
            review = "Approved"
        elif review == "Approved" or appr in ("other", "stale"):
            blocked(cfg, key, f"Not approved for rendering yet: {cards_title}", f"Pre-edit review is {review or 'empty'}, "
                    f"but {approval_said(cfg, version, code, appr)}. Setting the property alone doesn't render a live "
                    "highlight, so nothing was rendered.", card=url, key=f"approve? {now_['sig']}",
                    unblock=f"{common.reviewer(cfg)} writes \"{line}\" on the card (a comment, or a line under "
                            f"\"{common.notes_heading(cfg)}\") from their own Notion account.")
            finished()
            return "held"
    if not same or review not in ("Approved", "Changes requested") or (
            status in ("rendered", "held") and review != "Changes requested"):
        finished()
        return None
    if review == "Approved" and bare_full_take(plan) and (mismatch := full_take_mismatch(plan, man)):
        blocked(cfg, key, f"Not rendered, the clip's length doesn't match its plan: {cards_title}", mismatch +
                ". Rendering it would make a different video from the one approved, so nothing was rendered.", card=url,
                unblock=f"tell {common.creator(cfg)}: the clip or its plan needs a fix.")
        finished()
        return "held"
    ed = now_["edits"]
    if ed is None:
        raise notion_api.Conflict(f"the section \"Pre-edit script v{version}\" isn't on the card any more")
    nets = plan.get("networks") or []
    ch, left = direct_changes(plan, ed, nets)
    notes = ed["notes"] + [t for _, t in now_["comments"]] + [t for t in now_["replies"] if t]
    text = "\n".join(notes)
    if ch.get("copy_problem"):  # an incomplete edit of the post copy: never filled in from the copy it replaces
        blocked(cfg, key, f"Post copy incomplete: {cards_title}", "The post copy on the card was edited, but "
                f"{ch['copy_problem']}. Production takes edited copy whole, as typed, and doesn't fill gaps from the "
                "earlier copy, so nothing was rendered or revised.", card=url, key=f"copy {now_['sig']}",
                unblock="complete every platform's copy under \"Post copy\" on the card (or put the earlier copy back).")
        finished()
        return "held"
    import live
    fmt, fmt_why = live.asked_format([text])  # "format: …" is an instruction code follows; the rest of the note stands
    text = re.sub(r"\n\s*\n+", "\n", live.ASKED.sub("", text)).strip(" \n.;")
    used = (plan.get("format_use") or {}).get("format")
    if review == "Changes requested" and not (ch or left or text or fmt or fmt_why):
        blocked(cfg, key, f"Changes requested, but none given: {cards_title}", "The card asks for changes and has no note, "
                "comment or edit for this version.", card=url, unblock=f"write the change under {common.notes_heading(cfg)} on the card.")
        finished()
        return "held"
    bank = False
    if review == "Changes requested" and BANK_WORDS.search(text):  # only an explicit, verified "Bank vN" banks
        why_not = bank_command(cfg, url, version)
        if why_not:
            blocked(cfg, key, f"Bank or change? {cards_title}", f"The note sounds like a request to bank v{version}, but "
                    f"{why_not}. Production never reads a bank into other words, so nothing was banked or revised.",
                    card=url, key=f"bank? {now_['sig']}",
                    unblock=f"to bank it, {common.reviewer(cfg)} writes \"Bank v{version}\" on the card from their own "
                            "Notion account; to change it instead, reword the note without asking to bank.")
            finished()
            return "held"
        bank = True
    if bank:
        con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                    (f"banked by the reviewer {BANK_MARK}: {text[:400]}", now(), key))
        queue_update(cfg, url, {"Production status": "Banked"})
        changed(cfg, f"Banked by {common.reviewer(cfg)}: {cards_title}")
        answer(), finished(), unblocked(cfg, key)
        print(f"{key}: v{version} banked by the reviewer; no new version")
        return "banked"
    words = (man.get("transcript") or {}).get("words") or []
    edits = "\n".join(f"- {'was: ' + a if a else 'added'} {'→ now: ' + b if b else '→ removed'}" for a, b in left)
    nxt, why = {**plan}, []
    if left or text:  # only what code can't read for itself goes to the model: the note and the edited lines
        asked = "\n".join(x for x in (text, ("Lines edited on the card:\n" + edits) if edits else "") if x)
        if review == "Approved":
            bare = bare_full_take(plan)
            usable = full_take_answer if bare else bool
            got = ask_once(cfg, "approval note", RECONCILE_PROMPT.format(
                plan=json.dumps(revision_view(plan, asked), ensure_ascii=False), section=edits or "(no lines edited)",
                notes=text), keep=usable)
            if bare:
                if not usable(got):  # not an answer: nothing renders on it, and the usual retry asks again
                    raise RuntimeError("the reading of the approval note gave no usable answer")
                st["full_take_read"] = reading_of(now_["sig"])
            nxt = apply_changes(plan, got, words, cfg=cfg) if got.get("changed") else nxt
            if bare:  # what can't be done is never dropped because nothing "changed", or ignored for want of a scene
                said = nxt["unsupported"] if got["changed"] else got["unsupported"]
                nxt["unsupported"] = [x for x in [*said, *needs_scenes(got)] if x.strip()]
        else:
            got = common.cached(cfg, "revision", "1", [common.digest([key, version, asked, plan["title"]])],
                                lambda: revise_call(plan, asked, version_history(cfg, key), {}, cfg=cfg), keep=bool)
            nxt = apply_changes(plan, got, words, cfg=cfg)
        cant = list(nxt.pop("unsupported", None) or [])
        why = [f"Not possible from this take: {x}" for x in cant][:5] + \
            [f"Check: {x}" for x in as_list(got.get("notes_for_reviewer")) if str(x).strip()][:5]
        if review == "Approved" and cant:
            blocked(cfg, key, f"Not rendered after approval: {cards_title}", "The approval asks for things production can't "
                    "do:\n- " + "\n- ".join(cant), card=url, unblock="say which can be ignored in a reply here or on the card.")
            finished()
            return "held"
    nxt["copy"] = plan.get("copy")  # post copy is only ever what a person typed, never a model's reading of it
    nxt.update(ch)
    material = material_changes(plan, nxt)
    if fmt or fmt_why or used:  # the format this version uses, checked again against Notion and the files on disk
        nxt["flags"] = list(plan.get("flags") or [])
        bad = [fmt_why] if fmt_why else live.use_format(cfg, fmt or used, nxt, man, plan["live"].get("reps"), fresh=True)
        if bad:  # only this use waits; nothing is swapped in for it
            blocked(cfg, key, f"The format can't be used for {cards_title}", "- " + "\n- ".join(bad), card=url,
                    unblock="write \"format: one-off\" on the card to review this clip on its own, or name an approved "
                    "version that fits (\"format: <name> v<N>\").")
            return "held"
        if (nxt.get("format_use") or {}).get("digest") != (plan.get("format_use") or {}).get("digest"):
            material.append(f"format: {used or 'none'} → {(nxt.get('format_use') or {}).get('format') or 'none (one-off)'}")
        plan = {**plan, "flags": [f for f in nxt["flags"] if str(f).startswith("Format ")] + [
            f for f in plan.get("flags") or [] if not str(f).startswith("Format ")]}
    if review == "Changes requested" or material:
        if review == "Changes requested" and not material and not (nxt.get("copy") != plan.get("copy")) and not why:
            blocked(cfg, key, f"Nothing to change found: {cards_title}", f"The request reads: {(text or edits or 'only a format that is already used')[:600]}. "
                    "It changes nothing production can render.", card=url, unblock="say what should look or sound different.")
            finished()
            return "held"
        if status == "rendered":
            supersede(cfg, con, key, version)
        reason = "; ".join(material) or "post copy"
        nxt["flags"] = base_flags(plan.get("flags")) + (
            [f"Changed at approval of v{version}, so not rendered under that approval: {reason}. Approve this version to render it."]
            if review == "Approved" else [f"v{version + 1} addresses: {(text or reason)[:300]}"]) + \
            [f"What changed from v{version}: {reason}"] + why
        post_new_version(cfg, con, key, man, nxt, version + 1, (text or reason)[:500], guard=unchanged)
        answer(), finished(), unblocked(cfg, key)
        return "revised"
    mark_queued(cfg, key, version)
    if no_render:
        print(f"{key}: v{version} approved; not rendered in this test run")
        return None
    unchanged()
    final = {**nxt, "approved": True}
    print(f"{key}: v{version} approved — rendering", flush=True)
    try:
        with render_incidents.owned(cfg, key, version, final) as proof:
            res = render_plan(cfg, base, man, final, False, ready_dir)
    except Exception as e:  # noqa: BLE001
        if not qa_failure(e):
            render_incidents.render_blocked(cfg, key, version, final, e, con)
            if render_incidents.said(e).startswith(REUSE_REFUSED):  # the caller reports what it gets: fixed words
                raise RuntimeError(reportable(e)) from None
            raise
        con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                    (qa_note(e), now(), key))
        blocked(cfg, key, f"Render failed playback checks: {cards_title}", qa_note(e) + ".\nNothing was shared or sent.",
                card=url, unblock=f"tell {common.creator(cfg)}: the render or its checks need a fix.")
        render_incidents.render_failed(cfg, key, version, final, e, con)
        finished()
        return "held"
    con.execute("update drafts set status = 'ready', title = ?, output = ?, meta = ? where source_id = ?",
                (res["title"], res["output"], json.dumps(res), key))
    con.execute("update scripts set status = 'rendered', plan = ?, updated_at = ? where source_id = ?",
                (json.dumps(final), now(), key))
    queue_update(cfg, url, {"Production status": "Rendered"})
    changed(cfg, f"Rendered and checked: {cards_title} ({Path(res['output']).name})")
    answer(), finished(), unblocked(cfg, key)
    print(f"{key}: rendered {Path(res['output']).name}")
    # only with diagnosis still on after the render: the close rests on the saved record
    if proof and render_incidents.enabled(render_incidents.switch(cfg)):
        con.commit()
        render_incidents.render_verified(cfg, base, key, version, final, res, proof=proof)
    return "rendered"


def check_scripts(cfg: dict, con: sqlite3.Connection, ready_dir: Path | None, only: str | None,
                  no_render: bool = False) -> None:
    # Waiting scripts, plus rendered posts not yet scheduled or published: the reviewer may still ask for changes
    # after watching the render (RENDERED_OPEN_SQL, shared with watch.sh's "is a check due" test).
    rows = con.execute("select s.source_id, s.version, s.page_url, s.plan, s.updated_at, src.manifest, s.status from scripts s "
                       "join sources src on src.id = (case when instr(s.source_id,'#') > 0 then substr(s.source_id, 1, instr(s.source_id,'#') - 1) else s.source_id end) "
                       f"where (s.status = 'pending' or ({RENDERED_ANY_SQL}) or ({HELD_WATCH_SQL}))"
                       + (" and s.source_id = ?" if only else ""), (only,) if only else ()).fetchall()
    rendered = revised = held = banked = 0
    from logbook import hold_package, package_held
    kept = []
    for r in rows:  # a release package production no longer routes as one is held before any step reads it, live or not
        try:
            is_held = package_held(cfg, con, r[0])
        except Exception:  # noqa: BLE001  (a hold that can't be told is a hold, never ordinary)
            is_held = True
        if is_held:
            hold_package(cfg, con, r[0], "read, revised, rendered or swapped")
        else:
            kept.append(r)
    rows = kept
    if common.one_pass(cfg):  # live highlights are read and answered by code; every other post stays on the steps below
        live_rows = [r for r in rows if common.one_pass(cfg, json.loads(r[3]))]
        rows = [r for r in rows if r not in live_rows]
        n = check_live(cfg, con, live_rows, ready_dir, no_render)
        rendered, revised, held, banked = n["rendered"], n["revised"], n["held"], n["banked"]
    recent = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds")
    retry_swaps(cfg, con, ready_dir, only)
    if not only:
        clear_rejected(cfg, con, ready_dir)
    revised += cuts_from_takes(cfg, con, only)
    library = broll_library(cfg)
    from logbook import hold_package, package_held
    for sid, version, page, plan_s, since, mpath, status in rows:
        if package_held(cfg, con, sid):  # a release package production no longer routes as one: on these steps its
            hold_package(cfg, con, sid, "read, revised, rendered or swapped")  # card isn't read and nothing is made
            continue
        if status == "rendered" and not change_requested(cfg, page, version, fallback=since >= recent):
            continue  # a rendered post: only a change request on its current version matters
        plan, man = json.loads(plan_s), json.loads(Path(mpath).read_text())
        base, ctag = (sid.split("#")[0], f"-{sid.split('#')[1]}") if "#" in sid else (sid, "")
        reply_f = cfg["data"] / "drafts" / base / f"reply{ctag}.txt"
        if "qa_failed" in plan:  # a reason stored before the fixed words (the plan goes into model prompts)
            old = plan["qa_failed"]
            plan["qa_failed"] = {**old, "why": render_incidents.qa_known(old.get("why"))} if type(old) is dict else {}
        if status == "held":  # read again only when its card has something new (or a Production log answer)
            sig = card_sig(cfg, page)
            if sig and reply_f.exists():  # a Production log answer counts as something new, once
                import hashlib
                sig += hashlib.sha1(reply_f.read_bytes()).hexdigest()[:6]
            if sig is None or sig == plan.get("held_sig"):
                continue
            card_same = str(plan.get("held_sig") or "").split(":", 1)[-1] == sig.split(":", 1)[-1]
            if (not plan.get("held_sig") or card_same) and not reply_f.exists() and not str(note_of(con, sid)).startswith(
                    ("blocked", "source material", "QA failed")):  # a bank, or only the rules changed: keep watching it
                remember_held(con, sid, plan, sig)
                continue
            plan["held_sig"] = sig
        psig = pending_sig(cfg, page) if status == "pending" else None
        if psig and psig == plan.get("pending_sig"):
            continue  # waiting for review and nothing on the card changed since it was last read in full
        try:
            r = json_in(run_claude(READ_PROMPT.format(page=page, heading=heading(plan), since=since,
                                                      notes_heading=common.notes_heading(cfg)),
                                   tools=NOTION_READ, timeout=600))
        except Exception as e:  # noqa: BLE001
            print(f"{sid}: could not read Notion ({str(e)[-200:]}); will retry")
            trouble(cfg, sid, "reading the card", str(e)[-400:], card=page.split("?")[0], contact_class="technical")
            continue
        trouble_cleared(cfg, sid, "reading the card")
        review, ver = (r.get("review") or "").strip(), (r.get("version") or "")
        same = ver.strip().startswith(f"v{version} ") or ver.strip() == f"v{version}"
        if psig and not (same and review in ("Approved", "Changes requested")):
            # read in full and nothing to act on: don't read it again until the card changes
            plan["pending_sig"] = psig
            con.execute("update scripts set plan = ? where source_id = ? and status = 'pending'", (json.dumps(plan), sid))
            con.commit()
        instr = None
        if same and review in ("Approved", "Changes requested"):
            # the current card's note for THIS version drives it; a Production log answer counts only if it is newer
            instr = card_instruction(cfg, sid, page, version, r.get("notes") or "", reply_f)
            r["notes"] = instr["text"]
            if instr.get("conflict"):
                hold_conflict(cfg, con, sid, plan, version, page, instr)
                held += 1
                continue
        words = (man.get("transcript") or {}).get("words") or []
        if status in ("rendered", "held") and not (review == "Changes requested" and same):
            if status == "held":
                remember_held(con, sid, plan, plan.get("held_sig"))
            continue  # rendered or held: only a change request on this version matters
        if review == "Approved" and same:  # seen approved by this check: the status page shows it in the render queue
            mark_queued(cfg, sid, version)
        if review == "Approved" and same and no_render:
            print(f"{sid}: v{version} approved; not rendered in this test run")
            continue
        if review == "Approved" and same:
            ch = json_in(run_claude(RECONCILE_PROMPT.format(plan=json.dumps(plan, ensure_ascii=False),
                                                            section=r.get("section") or "", notes=r.get("notes") or "")))
            # Only what this approval asks for can hold it. What an earlier revision couldn't do was already shown to
            # the reviewer as "Not possible from this take" on the version they approved.
            final = apply_changes(plan, ch, words, cfg=cfg) if ch.get("changed") else {**plan, "unsupported": []}
            if minimal_edit_asked(cfg, r.get("notes")) and final.get("mode") != "full_take":
                final["flags"] = (final.get("flags") or []) + [  # the mode changes, so this posts a new version
                    f"Minimal edit: {x}" for x in make_minimal(final, words, named_start(r.get("notes")))]
            if final.get("unsupported"):
                con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                            ("approved with changes production can't make: " + "; ".join(final["unsupported"]), now(), sid))
                held += 1
                print(f"{sid}: HELD approved v{version} asks for {final['unsupported']}")
                blocked(cfg, sid, f"Not rendered after approval: {final.get('title') or plan.get('title')} v{version}",
                        "The approval asks for things production can't do:\n- " + "\n- ".join(final["unsupported"]),
                        card=page.split("?")[0], for_="reviewer",
                        unblock="reply in the log: say which of these can be ignored, or what to do instead. The script "
                                "is checked again with your answer.")
                con.commit()
                continue
            if final.get("opener_held") and not re.search(r"face[- ]first", (r.get("notes") or ""), re.I):
                con.execute("update scripts set status = 'held', note = ?, updated_at = ? where source_id = ?",
                            ("approved, but the physique opener is held: " + final["opener_held"], now(), sid))
                con.commit()
                held += 1
                print(f"{sid}: v{version} approved; not rendered: the physique opener is held ({final['opener_held']})")
                blocked(cfg, sid, f"Approved but not rendered: {plan.get('title')} v{version}",
                        f"The physique opener is held, and the rule is no face-first render instead. Missing: "
                        f"{final['opener_held']}.", card=page.split("?")[0], for_="creator",
                        unblock="fix that (e.g. set the card's Shoot-day weight (confirmed)) and set Changes requested, "
                                f"or approve again with \"face-first\" in {common.notes_heading(cfg)} to render without it.")
                continue
            if not final.get("mode") == "full_take":
                settle_ending(final, man)  # the out-point comes from the audio, also for versions posted before this rule
            changed = material_changes(plan, final)
            if changed:  # never render something other than what was approved: post it as a new Pending version
                acted = record_acted(cfg, instr, f"approval of v{version} changed the video: new v{version + 1}") \
                    if instr else None
                nxt = {k: v for k, v in final.items() if k not in ("approved", "unsupported", "held_sig")}
                why = "; ".join(changed)
                nxt["flags"] = base_flags(final.get("flags")) + [
                    f"Changed at approval of v{version}, so not rendered under that approval: {why}. "
                    f"Approve this version to render it."] + ([acted] if acted else [])
                if post_new_version(cfg, con, sid, man, nxt, version + 1,
                                    f"approval of v{version} would change the video ({why})"[:500]):
                    revised += 1
                    reply_f.unlink(missing_ok=True)
                    emit(cfg, sid, "Note", f"Not rendered: approval would change the video: {plan.get('title')}",
                         f"v{version} was approved, but rendering it would change: {why}. Production posted v{version + 1} "
                         "with those changes as Pending instead. Approve that version to render.",
                         card=page.split("?")[0], for_="reviewer")
                con.commit()
                continue
            final["approved"] = True
            if instr:
                record_acted(cfg, instr, f"approved v{version}: rendering")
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
                with render_incidents.owned(cfg, sid, version, final) as proof:
                    res = render_plan(cfg, base_sid(sid), man, final, False, ready_dir)
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED render {reportable(e)[-300:]}")  # the log is read into Production log answers
                # a broken video (said by the check's message or its qa_code): hold it rather than re-render every check
                if qa_failure(e):
                    # the card as it stood at the failure: Changes requested after it counts as new (see the held read)
                    plan["held_sig"] = card_sig(cfg, page) or plan.get("held_sig")
                    plan["qa_failed"] = {"version": version, "at": now(), "why": render_incidents.qa_report(e)}
                    con.execute("update scripts set status = 'held', note = ?, plan = ?, updated_at = ? where source_id = ?",
                                (qa_note(e), json.dumps(plan), now(), sid))
                    con.commit()
                    blocked(cfg, sid, f"Render failed playback checks: {plan.get('title')} v{version}",
                            qa_note(e) + ".\nNothing was sent to Drive or Metricool.", card=page.split("?")[0],
                            for_="reviewer", unblock=f"tell {common.creator(cfg)}: production's render or its checks "
                                                     "need a fix.")
                    render_incidents.render_failed(cfg, sid, version, final, e, con)
                    continue
                render_incidents.render_blocked(cfg, sid, version, final, e, con)
                if render_failed_again(cfg, sid, version, reportable(e)) == RENDER_STUCK_AFTER:  # told once, not every try
                    blocked(cfg, sid, f"Render failed {RENDER_STUCK_AFTER} times: {plan.get('title')} v{version}",
                            reportable(e)[-900:] + "\nProduction keeps retrying on every card check, but the same render keeps "
                            "failing. Nothing was sent to Drive or Metricool.", card=page.split("?")[0], for_="reviewer",
                            unblock=f"tell {common.creator(cfg)}: the render needs a fix.")
                continue
            con.execute("update drafts set status = 'ready', title = ?, output = ?, meta = ? where source_id = ?",
                        (res["title"], res["output"], json.dumps(res), sid))
            con.execute("update scripts set status = 'rendered', plan = ?, updated_at = ? where source_id = ?",
                        (json.dumps(final), now(), sid))
            con.commit()
            render_incidents.render_verified(cfg, base_sid(sid), sid, version, final, res, proof=proof)
            rendered += 1
            print(f"{sid}: rendered {Path(res['output']).name}")
            link = None
            if ready_dir:  # the exact preview that passed the export checks, on the card for the creator's sign-off
                try:
                    from logbook import link_preview
                    from publish import drive_link
                    if not preview_delivery.active(cfg):  # else delivery below is the only writer of the link
                        link = drive_link(ready_dir / Path(res["output"]).name, 180)
                        link_preview(cfg, con, sid, link)
                except Exception as e:  # noqa: BLE001  publish.py links it again once Drive has synced
                    print(f"{sid}: couldn't link the preview on the card yet ({str(e)[-200:]})")
            emit(cfg, sid, "Rendered", f"Rendered: {res['title']} (v{version})",
                 f"{Path(res['output']).name} (v{version}) passed the playback and by-ear export checks and "
                 + ("goes to its card as a private preview" if preview_delivery.active(cfg) else "is in the Drive ready folder")
                 + (f": {link}" if link else "")
                 + (" (approved with corrections: " + json.dumps({k: ch.get(k) for k in ("title", "subtitle", "drop") if ch.get(k)},
                                                                ensure_ascii=False)[:300] + ")" if ch.get("changed") else "")
                 + ". Metricool drafts follow.", card=page.split("?")[0], prod_status="Rendered")
            preview_delivery.reconcile(cfg, only=sid)  # after the committed rows; off unless the profile enables it
            pub = con.execute("select status from publish where source_id = ?", (sid,)).fetchone() \
                if con.execute("select name from sqlite_master where name='publish'").fetchone() else None
            if pub and pub[0] == "draft" and ready_dir:  # already in Metricool: swap the video in place
                from revise import swap_into_metricool
                swap_into_metricool(cfg, con, sid, res, ready_dir)
        elif review == "Changes requested" and same and (bank := bank_requested(r.get("notes") or "", version)) is None:
            print(f"{sid}: couldn't tell whether the reviewer asked to bank v{version}; will retry")
            continue
        elif review == "Changes requested" and same and bank:
            con.execute("update scripts set status = 'held', note = ?, plan = ?, updated_at = ? where source_id = ?",
                        (f"banked by the reviewer {BANK_MARK}: " + (r.get("notes") or "")[:400], json.dumps(plan), now(), sid))
            banked += 1
            print(f"{sid}: v{version} banked by the reviewer; no new version")
            emit(cfg, sid, "Banked", f"Banked: {plan.get('title')} v{version}", "Reviewer notes asked to bank it; "
                 "nothing renders. Set Publish decision or reply here to revive it.", card=page.split("?")[0],
                 prod_status="Banked")
        elif review == "Changes requested" and same:
            if status == "rendered":
                supersede(cfg, con, sid, version)
            reason = (r.get("notes") or "").strip() or "the reviewer asked for changes without notes"
            recut, brief_ = [], ""
            if (plan.get("live") or {}).get("source") and not (plan.get("live") or {}).get("lift"):
                import live  # the clip may stop mid-sentence: its ends are checked against the live's own audio
                try:
                    got = live.recut_for_revision(cfg, sid, plan, man)
                except Exception as e:  # noqa: BLE001  (the revision goes on; the card says the check didn't run)
                    got = (None, None, [f"the clip's ends couldn't be checked against the live: {str(e)[-200:]}"])
                if got:
                    if got[0]:
                        man, plan = got[0], got[1]
                        words = (man.get("transcript") or {}).get("words") or []
                        brief_ = plan.pop("_recut_brief", "")
                    recut = got[2]
            ch = revise_call(plan, reason + (f"\n\nPRODUCTION NOTE: {brief_ or ' '.join(recut)}" if recut else ""),
                             version_history(cfg, sid), library, cfg=cfg)
            nxt = apply_changes(plan, ch, words, library, cfg=cfg)
            if minimal_edit_asked(cfg, reason):  # the reviewer's words decide, not the revision's reading of them
                nxt["unsupported"] = [x for x in nxt.get("unsupported") or [] if "start on" not in x] + \
                    make_minimal(nxt, words, named_start(reason) or ch.get("start_words"))
            nxt.pop("held_sig", None)
            nxt.pop("qa_failed", None)
            acted = record_acted(cfg, instr, f"revised to v{version + 1}") if instr else None
            nxt["acted_on"] = {k: instr.get(k) for k in ("post", "version", "source", "note", "note_at")} if instr else None
            # what can't be done doesn't stop the rest: the version is posted with it named on the card
            cant = list(nxt.get("unsupported") or [])
            nxt["flags"] = base_flags(plan.get("flags")) + [f"v{version + 1} addresses: {reason[:300]}"] + \
                ([acted] if acted else []) + recut + \
                [f"Not possible from this take: {x}" for x in cant][:5] + \
                [f"Check: {x}" for x in as_list(ch.get("notes_for_reviewer")) if str(x).strip()][:5]
            nxt["unsupported"] = []
            if cant:
                print(f"{sid}: v{version + 1} posts without: {cant}")
            try:
                if post_new_version(cfg, con, sid, man, nxt, version + 1, reason[:500]):
                    revised += 1
                    reply_f.unlink(missing_ok=True)  # answered by this version
                    if cant:
                        emit(cfg, sid, "Note", f"v{version + 1} posted without part of the request: {nxt.get('title')}",
                             "Posted for review as an option. Not in this version, and why:\n- " + "\n- ".join(cant),
                             card=page.split("?")[0], for_="creator")
                else:
                    held += 1
                    remember_held(con, sid, json.loads(con.execute("select plan from scripts where source_id = ?",
                                                                   (sid,)).fetchone()[0]), plan.get("held_sig"))
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: FAILED posting the next version: {str(e)[-300:]}")
                emit(cfg, sid, "Held", f"Couldn't post the next version: {plan.get('title')}",
                     f"{common.reviewer(cfg)} asked for changes on v{version}; production made the revision but couldn't post it: "
                     f"{str(e)[-500:]}. It tries again on the next check.", card=page.split("?")[0], status="Open", for_="reviewer")
        con.commit()
    print(f"RENDERED={rendered}\nREVISED={revised}\nHELD={held}\nBANKED={banked}")


# Held posts, read by code (card_sig) and in full only when the card changed. A version that failed playback QA is
# watched too: it is never rendered again, but Changes requested on it makes one new Pending version.
HELD_WATCH_SQL = ("s.status = 'held' and s.page_url is not null and s.updated_at >= datetime('now', '-21 days')")


def note_of(con: sqlite3.Connection, sid: str) -> str:
    return (con.execute("select note from scripts where source_id = ?", (sid,)).fetchone() or [""])[0] or ""


def card_sig(cfg: dict, page: str | None) -> str | None:
    """What a held post is re-read on, read by code (no model): the card's review state, version and the reviewer's notes."""
    import hashlib
    import notion_api
    try:
        c = notion_api.card(cfg, page)
        notes = notion_api.section_lines(cfg, page, common.notes_heading(cfg)) or []
    except Exception:  # noqa: BLE001  (unreadable now: try on the next check)
        return None
    text = "\n".join([str(c.get("review")), str(c.get("script_version_text"))] + [n.strip() for n in notes if n.strip()])
    return BANK_MARK + ":" + hashlib.sha1(text.encode()).hexdigest()[:12]  # new rules: blocked posts are read once more


RENDER_STUCK_AFTER = 3


REUSE_REFUSED = "Cannot reuse this edit"  # a finished file that no longer passes; its words follow the check's


def qa_failure(e: BaseException) -> bool:
    """A broken video, said by the check's qa_code or its message: held rather than re-rendered."""
    return render_incidents.qa_code(e) is not None or "QA failed" in render_incidents.said(e)


def qa_note(e: BaseException) -> str:
    """A playback hold's note. It names "QA failed", which the held read and the status page go by. Never the error's
    own words: a check's message can carry text from a file, a tool or a model."""
    return "QA failed: " + render_incidents.qa_report(e)


def reportable(e: BaseException) -> str:
    """What a render failure may be logged, stored or reported as."""
    words = render_incidents.said(e)
    if words.startswith(REUSE_REFUSED):
        return f"{REUSE_REFUSED}: {render_incidents.qa_report(e)}"
    return qa_note(e) if qa_failure(e) else words


def reportable_note(note: str, plan: dict) -> str:
    """A held post's stored note as it may be passed on: one written before the fixed words is not repeated."""
    if note.startswith(("banked", "blocked", "approved", "source material")):
        return note
    if "QA failed" not in note and not plan.get("qa_failed"):
        return note
    return "QA failed: " + render_incidents.qa_known(note.removeprefix("QA failed: "))


def render_failed_again(cfg: dict, sid: str, version: int, why: str) -> int:
    """Count this render's failures (per post and version, in data/render-failures.json); returns the count."""
    p = cfg["data"] / "render-failures.json"
    try:
        seen = json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        seen = {}
    k = f"{sid}|v{version}"
    seen[k] = {"tries": (seen.get(k) or {}).get("tries", 0) + 1, "last": why[-300:], "at": now()}
    p.write_text(json.dumps(seen, indent=1, ensure_ascii=False))
    return seen[k]["tries"]


def pending_sig(cfg: dict, page: str | None) -> str | None:
    """What a pending card is re-read on, read by code (no model): card_sig (review, version, the reviewer's notes) plus the
    page's comments. None when any of it can't be read, and then the card is read in full as before."""
    import hashlib
    import notion_api
    base = card_sig(cfg, page)
    if not base:
        return None
    try:
        cs, cursor = [], None
        while True:
            r = notion_api.get(cfg, f"comments?block_id={notion_api.page_id(page)}&page_size=100"
                               + (f"&start_cursor={cursor}" if cursor else ""))
            cs += [(c.get("id"), c.get("last_edited_time"), notion_api.plain(c.get("rich_text") or []))
                   for c in r.get("results") or []]
            if not r.get("has_more"):
                break
            cursor = r.get("next_cursor")
    except Exception:  # noqa: BLE001
        return None
    return base + ":" + hashlib.sha1(json.dumps(cs).encode()).hexdigest()[:12]


def remember_held(con: sqlite3.Connection, sid: str, plan: dict, sig: str | None) -> None:
    """A held post read with nothing to do: don't read it again until its card changes."""
    if sig:
        plan["held_sig"] = sig
        con.execute("update scripts set plan = ? where source_id = ?", (json.dumps(plan), sid))
        con.commit()


CUT_QUEUE = "cut-requests.json"


def queue_cut(cfg: dict, key: str, request: str, row: str | None = None) -> bool:
    """A cut asked for from a take already in production (e.g. an idea held as source material that never got a
    card). Queued once per post: the same request again doesn't make a second card."""
    qf = cfg["data"] / CUT_QUEUE
    q = json.loads(qf.read_text()) if qf.exists() else {}
    import hashlib
    h = hashlib.sha1(request.strip().encode()).hexdigest()[:10]
    item = q.get(key)
    if item and h in item.get("seen", []):
        return False  # this exact request was queued before (an open row read again): nothing new
    if item and item.get("status") == "queued":
        item["request"] += "\n" + request
        item["seen"].append(h)
    else:
        q[key] = {"status": "queued", "request": request, "at": now(), "seen": (item or {}).get("seen", []) + [h]}
    if row:
        q[key]["row"] = row
    qf.write_text(json.dumps(q, indent=1, ensure_ascii=False))
    return True


def cuts_from_takes(cfg: dict, con: sqlite3.Connection, only: str | None) -> int:
    """Queued cuts from takes already transcribed: plan each from the take's scenes with the request, and post it
    Pending on its own new card. Nothing renders until it's approved."""
    qf = cfg["data"] / CUT_QUEUE
    q = json.loads(qf.read_text()) if qf.exists() else {}
    posted = 0
    for key, item in q.items():
        if item.get("status") != "queued" or (only and key != only):
            continue
        if con.execute("select 1 from scripts where source_id = ?", (key,)).fetchone():
            item.update(status="done", result="already has a card: requests go on that card")
            continue
        sib = con.execute("select plan from scripts where source_id like ? order by updated_at desc limit 1",
                          (base_sid(key) + "#%",)).fetchone()
        row = con.execute("select manifest from sources where id = ?", (base_sid(key),)).fetchone()
        if not sib or not row:
            item.update(status="failed", result="no planned scenes for this take yet")
            continue
        man = json.loads(Path(row[0]).read_text())
        words = (man.get("transcript") or {}).get("words") or []
        base = json.loads(sib[0])
        keep = ("scenes", "sid", "source", "format", "talking_head", "noise_db", "on_camera_beat_s", "duration_s",
                "networks", "director", "quality", "audience", "pillar")
        plan = {k: base[k] for k in keep if k in base}
        m = re.search(r"#c(\d+)$", key)
        plan.update(cut=int(m.group(1)) if m else 1, title=item.get("title") or "New cut", subtitle=None, drop=[],
                    broll=[], opener=None, fixes=[], flags=[], brief={})
        library = broll_library(cfg)
        try:
            ch = revise_call(plan, "NEW POST from this take, planned from scratch (drop every scene it doesn't use). "
                             "The request:\n" + item["request"], "(none: a new post from this take)", library,
                             whole=True, cfg=cfg)
        except Exception as e:  # noqa: BLE001
            print(f"{key}: couldn't plan the requested cut ({str(e)[-200:]}); will retry")
            trouble(cfg, key, "planning the requested cut", str(e)[-400:], for_="reviewer")
            continue
        trouble_cleared(cfg, key, "planning the requested cut")
        nxt = apply_changes(plan, ch, words, library, cfg=cfg)
        if minimal_edit_asked(cfg, item["request"]):
            nxt["unsupported"] = [x for x in nxt.get("unsupported") or [] if "start on" not in x] + \
                make_minimal(nxt, words, named_start(item["request"]) or ch.get("start_words"))
        cant = list(nxt.pop("unsupported", None) or [])
        nxt["flags"] = ["New post planned from the existing take on request"] + \
            [f"Not possible from this take: {x}" for x in cant][:5] + \
            [f"Check: {x}" for x in as_list(ch.get("notes_for_reviewer")) if str(x).strip()][:5]
        try:
            ok = post_new_version(cfg, con, key, man, nxt, 1, "requested cut from the existing take")
        except Exception as e:  # noqa: BLE001
            import traceback
            where = traceback.extract_tb(e.__traceback__)[-1]
            print(f"{key}: couldn't post the requested cut ({type(e).__name__}: {str(e)[-300:]} at "
                  f"{Path(where.filename).name}:{where.lineno}); will retry")
            trouble(cfg, key, "posting the requested cut", f"{type(e).__name__}: {str(e)[-300:]}", for_="creator",
                    contact_class="technical")
            continue
        trouble_cleared(cfg, key, "posting the requested cut")
        con.commit()
        row = con.execute("select page_url from scripts where source_id = ?", (key,)).fetchone()
        item.update(status="done", result=(f"posted v1 Pending: {row[0]}" if ok and row else
                                           "not posted: the planned cut's payoff doesn't land (see the Production log)"))
        if not ok and not row:  # keep the plan as source material, so the same request isn't planned again
            emit(cfg, key, "Held", f"Requested cut not posted: {nxt.get('title')}",
                 "The cut was planned from the existing take, but its title's payoff doesn't land in the kept lines. "
                 "Reply with a different angle or title to plan it again.", status="Open", for_="reviewer", prod_status="Banked")
        posted += bool(ok)
        print(f"{key}: requested cut → {item['result']}")
        if item.get("row"):  # close the request with what was delivered
            from logbook import queue_update
            queue_update(cfg, item["row"], {"Status": "Done", "Reply": f"Production: {item['result']}"})
    if q:
        qf.write_text(json.dumps(q, indent=1, ensure_ascii=False))
    return posted


def checks_due(con: sqlite3.Connection, cfg: dict) -> int:
    """Rows and queued cuts the card check would look at (watch.sh runs the check only when this is above 0)."""
    n = con.execute(f"select count(*) from scripts s where s.status = 'pending' or ({RENDERED_ANY_SQL}) "
                    f"or ({HELD_WATCH_SQL})").fetchone()[0]
    qf = cfg["data"] / CUT_QUEUE
    q = json.loads(qf.read_text()) if qf.exists() else {}
    return n + sum(1 for v in q.values() if v.get("status") == "queued")


def new_version_for(cfg: dict, con: sqlite3.Connection, sid: str, reason: str) -> None:
    """A rendered draft whose brief changed: write the next script version (re-planned from the new brief). Never for a
    release package production no longer routes as one (logbook.package_held), whoever asks: nothing is written."""
    from logbook import hold_package, package_held
    if package_held(cfg, con, sid):
        hold_package(cfg, con, sid, "given a new script version")
        return
    row = con.execute("select manifest from sources where id = ?", (base_sid(sid),)).fetchone()
    man = json.loads(Path(row[0]).read_text())
    prev = con.execute("select version, plan from scripts where source_id = ?", (sid,)).fetchone()
    if "#" in sid:  # one of several posts from a take: keep its cut, just restate it for review
        plan = json.loads(prev[1])
        plan.pop("approved", None)
    else:
        plan = plan_draft(cfg, sid, man)  # the brief was just refreshed by the caller
    own = plan.get("flags") or []
    last = max((k for k, f in enumerate(own) if re.match(r"v\d+ addresses:", str(f))), default=None)
    mine = [f for f in own[last + 1:] if str(f).startswith(("Check:", "Not possible from this take:"))
            and len(str(f)) > 10] if last is not None else []
    plan["flags"] = [f"New version because: {reason}"] + base_flags(own) + mine
    # this version answers the brief as it is now: record that, so the same change isn't answered again after render
    plan["brief"] = dict(plan.get("brief") or {}, **brief_record(cfg, con, sid))
    post_new_version(cfg, con, sid, man, plan, (prev[0] if prev else 0) + 1, reason)
    con.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["new", "check", "version", "show", "pending", "due"])
    ap.add_argument("sid", nargs="?")
    ap.add_argument("--only")
    ap.add_argument("--ready-dir", type=Path)
    ap.add_argument("--reason", default="manual request")
    ap.add_argument("--no-render", action="store_true", help="test runs: approved scripts wait instead of rendering")
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    import voiceover
    voiceover.configure(cfg)  # the profile's footage classes, for edit notes that name a lift
    if not (cfg.get("notion") or {}).get("calendar"):
        sys.exit("no notion.calendar in pipeline.json: the pre-edit approval step needs it")
    con = db(cfg)
    table(con)
    if a.cmd == "pending":  # how many transcribed videos still need a script (watch.sh)
        print(len(unscripted(con, a.only)))
    elif a.cmd == "due":  # how many cards and queued cuts the check looks at (watch.sh)
        print(checks_due(con, cfg))
    elif a.cmd == "new":
        new_scripts(cfg, con, a.only)
    elif a.cmd == "check":
        check_scripts(cfg, con, a.ready_dir, a.only, no_render=a.no_render)
    elif a.cmd == "version":
        new_version_for(cfg, con, a.sid, a.reason)
    elif a.cmd == "show":
        man = json.loads(Path(con.execute("select manifest from sources where id = ?", (a.sid,)).fetchone()[0]).read_text())
        plan = plan_draft(cfg, a.sid, man)
        plan["version"], plan["networks"] = 0, (cfg.get("metricool") or {}).get("networks", ["tiktok"])
        print(to_markdown(cfg, plan, man))
        (cfg["data"] / "drafts" / a.sid / "plan-preview.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()

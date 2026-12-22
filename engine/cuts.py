#!/usr/bin/env python3
"""Cut planner: turn one talking-head take into one or more short posts, using tagged B-roll where it fits.

Rules come from pipelines/<name>/pipeline.json ("cuts", "broll") and style-notes.md:
  - each post under cuts.target_max_s (60 s), never over cuts.hard_max_s (90 s): key moments of the take, kept in the
    speaker's order, joined into one cohesive clip; meaning never changed
  - as many distinct posts as the take and the B-roll support, with little repetition between them
  - B-roll only when its outfit matches the talking head and it is still current (lift footage 30 days); a lifting
    shot is the whole set, or a continuous end-of-set excerpt including the final rep
  - a shirtless clip from the same day opens the video (front alone 4-5 s, or front + back >= 6 s) with the height/weight/
    condition label; it may break the outfit rule; the profile can exclude locker-room shots showing bystanders
The B-roll library is workspace/<name>/data/broll-library.json (clips with tagged, usable segments).

Usage: python3 engine/cuts.py <pipeline> <src_xxx>        prints the cut plans as JSON (renders and posts nothing)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autoedit import FFMPEG, plan_draft  # noqa: E402
import common  # noqa: E402
import model_policy  # noqa: E402
import publish  # noqa: E402
from common import pipeline  # noqa: E402
from publish import json_in, run_claude  # noqa: E402

PHYSIQUE_CURRENT = " Physique footage shown as current must be from the same day as the voiceover."
PHYSIQUE_FIRST = " unless the post opens with a shirtless clip"
SHIRTLESS_OPENER = """- Shirtless opener: if a shirtless clip is listed, MOST posts open with it (front alone 4-5 s, or front + back at least
  6 s; exempt from the outfit rule): the title on the first frame and his real opening line over the shot, then cut to him
  speaking or to the lift that supports the point. Set "face_first": true (with "opener_why") only when his expression or
  delivery is the hook, or when the post has nothing to do with training, his body or his progress.
  If the speaker talks about his physique for a stretch (not a passing mention), you may ALSO put that shirtless clip
  over those consecutive scenes as a B-roll run (same entry format, clip = the shirtless file).
"""
FACE_FIRST_JSON = """             "face_first": false, "opener_why": "only if face_first: why this post opens on his face",
"""
CUT_PROMPT = """You are the editor for {display}. About the creator: {creator}

A talking-head take was recorded {th_when}. The speaker wears: {th_outfit}.{voice_only}
Its spoken thoughts, in order (n · seconds · words):
{scenes}

Usable B-roll for this take (already filtered for date; YOU check that the outfit matches the talking head):
{broll}

Make posts from this take. Rules:
- Each post: under {target} s (absolute max {hard} s) of spoken scenes. Choose the key moments; keep them in the
  original order; together they must read as one cohesive clip with a hook at the start and a payoff at the end,
  and must not change what the speaker meant. Never start on a scene that depends on an earlier one for context.
- CONTEXT: keep the shortest real lead-in from the take that tells a new viewer why the clip matters. Open on the
  strongest line; but when that hook would confuse a new viewer without it, a short, real setup line may come BEFORE
  the hook (never a greeting or a long preamble). Check the lines just before your excerpt for it. If the clip is
  already self-contained, add nothing. Never invent a reason. Name the context beat in "context" for every post: quote
  it, or say 'self-contained'.
- PAYOFF: a clear, complete talking-head thought is a payoff; a post doesn't need a formal lesson. Set "hold" only
  for a setup the take never resolves, and say so in "quality".
- PAYOFF LANDS: for every post, state what its title and hook promise the viewer, and where that is actually
  delivered: the speaker's exact words in one kept scene, or a clear visual/action in footage the post uses. A line
  that only restates the plan, gives context or gives advice without the promised reason does NOT deliver a "why"
  title. {first_title}If nothing in the take delivers it, set kind "none", "hold": true and a recording prompt for the
  missing line: that take is source material, not a finished clip. Never invent the payoff.
- ENDING: end on the speaker's own close ({signoff_eg}the take's natural sign-off) ONLY together with
  the statement he said right before it, as one contiguous stretch. If that can't fit, leave the sign-off out and end
  on a complete statement. Never tack the sign-off onto an unrelated line.
- Never END a post on a trailing filler tag ("right?", "you know?", "okay?"): end the last scene on the meaningful
  word before it and add a caption fix turning its comma into a full stop.
- Make as many genuinely distinct posts as the take supports ({max_posts} at most), each with its own hook and
  payoff. Avoid repeating scenes between posts; one short shared scene is allowed only if it is essential context.
  If only one good post exists, return one. If none reaches a decent standard, return none and say why.
- B-roll: may cover a run of consecutive scenes in a post ONLY if the clip's outfit matches the talking head's outfit
  (hybrid edits; a workout-only post with no talking-head picture is exempt) and the footage honestly illustrates
  what is said: when he talks about a specific movement, show that movement or a relevant variation of it (it needn't
  be the exact variation); when he talks about training in general (even listing several lifts), any same-session
  workout set may cover it.{physique_current}
  Don't put B-roll on the first scene (the speaker should be seen first){physique_first}.
  A lifting shot must cover at least {min_shot} s of lines (only the working part of a set is used: first rep to
  final rep, no setup, walking or racking). It's fine for a post to have no B-roll.
{shirtless_opener}- Planner brief from the content calendar (follow it where it applies): {brief}
- B-roll already used in other posts (prefer different clips or sets; reuse only if nothing else fits): {avoid}
- A run's lines must not last longer than the chosen set's usable length; pick the set with "segment" (its number).
- ONE WORKOUT PER POST: B-roll in a post shows a single exercise, one set, in full. Don't hop between lifts.
- No two posts (in the order you return them) may use the same exercise; also differ from the last exercise already
  used in the backlog: {last_exercise}.
- Transitions: {transitions}
- Joins: {joins}
- Length: {length}
- Title: {title_rules}
- {growth}
- {lanes}
- Pillar: give each post ONE primary pillar from: {pillars}
- Holds: {holds}{noisy}
- Creator's standing rules: {rules}

Return ONLY one JSON object:
{{"posts": [{{"name": "short working name", "scenes": [n, ...], "title": "on-screen title (see the title rule)",
             "subtitle": "short or null", "hook": "why the opening grabs", "context": "the line or scene that tells a new viewer why this matters, or 'self-contained'", "payoff": "what the viewer leaves with",
             "broll": [{{"scenes": [n, ...consecutive], "clip": "file name", "segment": 1, "why": "what it shows for these lines"}}],
{face_first_json}             "audience": "who exactly this is for", "follow_reason": "specific reason to follow the series, or null",
             "quality": "why this is good enough to post", "pillar": "one pillar name", "hold": false, "recording_prompt": "if held: the missing payoff to film, else null",
             "payoff_lands": {{"promise": "what the title/hook promises", "kind": "spoken|visual|none", "scene": n,
                               "quote": "the speaker's exact words that deliver it", "clip": "file name if visual",
                               "visual": "what is seen", "why": "if none: what's missing"}}}}],
  "not_used": "what was left out and why"}}"""


def library(cfg: dict) -> list[dict]:
    p = cfg["data"] / "broll-library.json"
    return json.loads(p.read_text()).get("clips", []) if p.exists() else []


def local_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return iso[:10]


def talking_head_look(cfg: dict, sid: str, man: dict, pin=None) -> dict:
    """What the speaker wears (and whether shirtless), read from frames of the take. Cached."""
    cache = cfg["data"] / "drafts" / sid / "look.json"
    if cache.exists():
        return json.loads(cache.read_text())
    sheet = cfg["data"] / "drafts" / sid / "look.jpg"
    sheet.parent.mkdir(parents=True, exist_ok=True)
    n = max(1, int(man["duration_s"] // 6))
    subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", man["path"], "-vf",
                    f"fps=1/6,scale=320:-2,tile={min(n, 6)}x{(n + 5) // 6}:padding=4:color=white", "-frames:v", "1",
                    str(sheet)], check=True)
    out = run_claude(common.speak(cfg, f"Look at the image {sheet} (frames from one video of the same person). Describe ONLY what the "
                     "main speaker wears, as a short phrase (garment types and colours, e.g. 'black sleeveless top, grey "
                     "sweatpants'), " + common.physique(cfg, "whether he is shirtless, ") + "and where he is filming: 'room' (indoors at home, e.g. bedroom or "
                     "living room), 'gym', 'car' or 'other', and whether his FACE is on camera (visible and facing the camera in "
                     "most frames; false if the frames show only his body, the floor, a wall or the room without his face). "
                     "Reply with only JSON: "
                     '{"outfit": "...", ' + common.physique(cfg, '"shirtless": true|false, ')
                     + '"setting": "room|gym|car|other", "face_visible": true|false}'), tools="Read",
                     **({} if pin is None else {"pin": pin}))
    look = json_in(out)
    if look.get("face_visible") is False:  # he speaks off camera: the take supplies audio only
        look["voice_only"], look["voice_only_reason"] = True, common.speak(cfg, "his face is not on camera")
    cache.write_text(json.dumps(look))
    return look


def exercise_key(ex: str | None) -> str:
    """'chest-supported T-bar row (set 2)' and '... T-bar row (same machine ...)' are the same workout."""
    ex = re.sub(r"\(.*?\)", "", (ex or "").lower())
    return re.sub(r"[^a-z ]", "", ex).replace("chestsupported", "").strip()


def noise_db(man: dict) -> float | None:
    """Background level (RMS dBFS) in the take's pauses: road/gym noise between words. None if there are no pauses."""
    w = (man.get("transcript") or {}).get("words") or []
    gaps = [(a["end"] + 0.05, b["start"] - 0.05) for a, b in zip(w, w[1:]) if b["start"] - a["end"] > 0.6][:40]
    if not gaps:
        return None
    expr = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in gaps)
    r = subprocess.run([str(FFMPEG), "-v", "info", "-i", man["path"], "-vn", "-af",
                        f"aselect='{expr}',astats=metadata=0:reset=0", "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"RMS level dB: (-?[\d.]+)", r.stderr)
    return round(float(m[-1]), 1) if m else None


PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic"}


def eligible(cfg: dict, th_date: str) -> tuple[list[dict], list[dict]]:
    """(B-roll lift/detail clips still current on the take's date, shirtless clips from the same day)."""
    days = ((cfg.get("broll") or {}).get("current_days") or {}).get("lift_body_visible", 30)
    d0 = datetime.fromisoformat(th_date).date() if th_date else None
    lifts, shirtless = [], []
    for c in library(cfg):
        cd = local_date(c.get("captured"))
        if not d0 or not cd:
            continue
        age = (d0 - datetime.fromisoformat(cd).date()).days
        if c.get("shirtless"):
            if not common.physique_on(cfg):  # a profile without the physique opener never uses shirtless clips
                continue
            photo = Path(c["file"].split("#")[0]).suffix.lower() in PHOTO_EXT
            if c.get("segments") and (age == 0 or (photo and 0 <= age <= 6)):  # weekly photo opener (dated snapshot)
                shirtless.append(dict(c, photo=photo, age_days=age))
        elif 0 <= age <= days and c.get("segments"):
            lifts.append(c)
    return lifts, shirtless


def brief_title(cfg: dict, sid: str) -> str | None:
    f = cfg["data"] / "drafts" / sid / "brief.json"
    return (json.loads(f.read_text()).get("on_screen") or {}).get("title") if f.exists() else None


def plan_cuts(cfg: dict, sid: str, man: dict, avoid: list[str] | None = None, last_exercise: str | None = None) -> dict:
    look_pin = cut_pin = None  # both resolved before any call or derived file; a take with no speech makes no call
    if len((man.get("transcript") or {}).get("words") or []) >= 8:
        cut_pin = model_policy.choose(cfg, "cut-plan", publish.CLAUDE)
        if not (cfg["data"] / "drafts" / sid / "look.json").exists():  # a cached look makes no call
            look_pin = model_policy.choose(cfg, "footage-look", publish.CLAUDE)
    base = plan_draft(cfg, sid, man)
    if base is None:
        return {"posts": [], "not_used": "no speech"}
    th_date = local_date(man.get("created"))
    look = talking_head_look(cfg, sid, man) if look_pin is None else talking_head_look(cfg, sid, man, pin=look_pin)
    lifts, shirtless = eligible(cfg, th_date)
    room = look.get("setting") == "room" and not look.get("voice_only")
    if room:  # room talking head: the creator on camera with title and subtitle; no B-roll or inserts. An eligible physique
        lifts = []  # opener is optional (founder 2026-12-10); production adds it only if every check passes
    cc = cfg.get("cuts") or {}
    noise = noise_db(man)
    noisy = noise is not None and noise > (cfg.get("audio") or {}).get("noisy_db", -26)
    dur = {sc["n"]: round(sc["out_end"] - sc["out_start"], 1) for sc in base["scenes"]}
    scenes_txt = "\n".join(f"{sc['n']} · {dur[sc['n']]}s · {sc['spoken']}" for sc in base["scenes"])
    br = [f"- {c['file']}: {c.get('exercise')}; outfit: {c.get('outfit')}; filmed {local_date(c.get('captured'))}; "
          f"sets: " + ", ".join(f"segment {k} = {s['kind']} {round(s['out'] - s['in'], 1)} s"
                                for k, s in enumerate(c["segments"], 1)) for c in lifts]
    br += [f"- {c['file']}: SHIRTLESS {c.get('view', '')} physique clip, same day, "
           f"{round(sum(s['out'] - s['in'] for s in c['segments']), 1)} s usable (opener; also physique talk)" for c in shirtless]
    notes = cfg["dir"] / "style-notes.md"
    b = base.get("brief") or {}
    def phys(t: str) -> str:  # a piece only profiles with the physique opener get, in the profile's pronoun
        return common.physique(cfg, common.speak(cfg, t))
    prompt = common.speak(cfg, CUT_PROMPT).format(
        physique_current=phys(PHYSIQUE_CURRENT), physique_first=phys(PHYSIQUE_FIRST),
        shirtless_opener=phys(SHIRTLESS_OPENER), face_first_json=phys(FACE_FIRST_JSON),
        display=cfg.get("display_name", cfg["name"]), creator=cfg.get("creator", ""),
        signoff_eg=f"\"{cfg['signoff']}\" or " if cfg.get("signoff") else "",
        th_when=f"on {th_date}" if th_date else "(date unknown)", th_outfit=look.get("outfit", "unknown"),
        scenes=scenes_txt, broll="\n".join(br) or "(none)", target=cc.get("target_max_s", 60),
        hard=cc.get("hard_max_s", 90), max_posts=max(1, min(4, int(sum(dur.values()) // 20))),
        brief=(f"{b.get('name')}: {json.dumps(json.loads((cfg['data'] / 'drafts' / sid / 'brief.json').read_text()).get('edit_notes'))}"
               if b else "none matched"),
        rules=notes.read_text() if notes.exists() else "(none)",
        first_title=(f"Post 1 goes on the planned card with the exact title \"{base['title']}\": its payoff must "
                     "answer that title. " if b and brief_title(cfg, sid) else ""),
        avoid=", ".join(avoid or []) or "none",
        title_rules=cc.get("title_rules") or "short, truthful, first person",
        transitions=cc.get("transitions") or "each cut lands on a line that leads into it",
        joins=cc.get("joins") or "join only at sentence boundaries",
        length=cc.get("length") or "under 60 s, max 90 s",
        voice_only=(f"\nAUDIO ONLY: this take's picture can't be used ({look.get('voice_only_reason') or 'a blank wall'}). "
                    "Every scene of every post must be covered by real B-roll that fits what is said"
                    + phys(" (after the shirtless opener)") + ", never filler, so a post may only use as many lines as the B-roll can cover; the first scene "
                    "may start on B-roll. If nothing fits, make fewer or no posts." if look.get("voice_only") else ""),
        min_shot=(cfg.get("broll") or {}).get("min_shot_s", 6),
        last_exercise=last_exercise or "none",
        growth=cc.get("growth") or "", lanes=cc.get("lanes") or "", holds=cc.get("holds") or "",
        pillars="; ".join(cfg.get("pillars") or []) or "none defined",
        noisy=common.speak(cfg, ("\n- NOISY TAKE: this take has loud background noise. Viewers must see him speaking (in sync) "
               "before any workout B-roll: " + phys("right after the shirtless opener, or ") + "on the first scene, keep him on "
               "camera for a beat." if noisy and not look.get("voice_only") else "")
              + ("\n- ROOM TAKE: he is talking on camera in his room. Room format: keep him on camera the whole time "
                 "with an on-screen title and a short contextual subtitle (what this is about, in a few words), verbatim "
                 "captions and natural audio; no B-roll, no data card or other inserts. "
                 + (phys("An eligible shirtless opener is optional (production adds it only if it passes every check); "
                         "after it, he stays on camera to the end. ") or "He stays on camera to the end. ")
                 + "A complete room thought stands on its own without B-roll."
                 if room else "")))
    res = json_in(run_claude(prompt, timeout=600, **({} if cut_pin is None else {"pin": cut_pin})))
    by_file = {c["file"]: c for c in lifts + shirtless}
    valid = {sc["n"] for sc in base["scenes"]}
    posts, used = [], []
    for k, p in enumerate(res.get("posts") or [], 1):
        sc = sorted({int(n) for n in p.get("scenes") or [] if int(n) in valid})
        length = round(sum(dur[n] for n in sc), 1)
        if not sc or length > cc.get("hard_max_s", 90):
            used.append(f"post {k} rejected: {length} s")
            continue
        broll = []
        for r in p.get("broll") or []:
            c = by_file.get(r.get("clip"))
            run = [int(n) for n in r.get("scenes") or [] if int(n) in sc]
            if not c or not run or run != list(range(run[0], run[-1] + 1)) \
                    or (run[0] == sc[0] and not shirtless and not look.get("voice_only")):
                continue
            k_seg = int(r.get("segment") or 0)
            seg = c["segments"][k_seg - 1] if 1 <= k_seg <= len(c["segments"]) \
                else max(c["segments"], key=lambda s: s["out"] - s["in"])
            if not c.get("shirtless") and sum(dur[n] for n in run) > seg["out"] - seg["in"] + 0.5:
                continue  # the lines outlast the set: we'd have to cut back to the speaker mid-run
            if not c.get("shirtless") and sum(dur[n] for n in run) < (cfg.get("broll") or {}).get("min_shot_s", 6):
                continue  # a lifting shot shorter than this looks like a flash; stay on the speaker
            broll.append({"scenes": run, "clip": c["file"], "seg_in": seg["in"], "seg_out": seg["out"],
                          "exercise": c.get("exercise") or ("physique" if c.get("shirtless") else None),
                          "shirtless": bool(c.get("shirtless")), "why": r.get("why")})
        prev_ex = (posts[-1]["broll"][0]["exercise"] if posts and posts[-1]["broll"] else last_exercise) or ""
        if broll and not broll[0].get("shirtless") and exercise_key(broll[0]["exercise"]) == exercise_key(prev_ex):
            used.append(f"post {k}: B-roll dropped, same exercise as the post before it ({prev_ex})")
            broll = [b for b in broll if b.get("shirtless")]
        covered = {n for b in broll for n in b["scenes"]}
        if look.get("voice_only") and set(sc) - covered:
            used.append(f"post {k} rejected: voice-only scenes {sorted(set(sc) - covered)} have no footage")
            continue
        plan = json.loads(json.dumps(base))
        plan.update({"cut": k, "cut_name": p.get("name"), "drop": [n for n in sorted(valid) if n not in sc],
                     "notes_for_drop": [n for n in sorted(valid) if n not in sc],  # the overview notes describe these scenes
                     "title": p.get("title") or base["title"], "subtitle": p.get("subtitle"),
                     "takeaway": p.get("payoff") or base.get("takeaway"), "broll": broll,
                     "opener": None if p.get("face_first") else opener(cfg, shirtless, target=first_sentence_s(base, sc[0], man)),
                     "opener_why": (p.get("opener_why") or common.speak(cfg, "face-first: his delivery is the hook")) if p.get("face_first") and shirtless
                     else None, "duration_s": length,
                     "quality": p.get("quality"), "pillar": p.get("pillar"), "hook_note": p.get("hook"), "context_note": p.get("context"), "audience": p.get("audience"),
                     "follow_reason": p.get("follow_reason"), "hold": bool(p.get("hold")),
                     "recording_prompt": p.get("recording_prompt"), "noise_db": noise,
                     "on_camera_beat_s": ((cfg.get("audio") or {}).get("on_camera_beat_s", 3.0)
                                          if noisy and not look.get("voice_only") and not room else 0),
                     "format": "title_only" if room else "default",
                     "talking_head": {"date": th_date, "outfit": look.get("outfit"),
                                      "voice_only": bool(look.get("voice_only"))}})
        if b and brief_title(cfg, sid) and k == 1:
            plan["title"] = base["title"]  # the brief's exact title goes on its own card's post
        plan["payoff_lands"] = p.get("payoff_lands") or {"kind": "none", "why": "the plan didn't say where the payoff lands"}
        from script import payoff_verified
        ok, why = payoff_verified(cfg, plan)
        plan["payoff_ok"] = ok  # posting doesn't ask again for the same plan
        if not ok:  # checked by code: an unverifiable payoff is not a finished clip
            plan["hold"], plan["payoff_why"] = True, why
            plan["recording_prompt"] = p.get("recording_prompt") or f"the line that delivers: {plan['payoff_lands'].get('promise') or plan['title']}"
        if posts:  # only the first post goes on the matched calendar card; the others get their own cards
            plan["brief"] = None
        if length > cc.get("target_max_s", 60):
            plan["flags"] = plan["flags"] + [f"Runs {length} s: over the {cc.get('target_max_s', 60)} s target."]
        posts.append(plan)
    return {"posts": posts, "not_used": res.get("not_used"), "rejected": used}


def first_sentence_s(base: dict, n: int, man: dict, cap: float = 10.0) -> float:
    """Length of the first sentence of scene n (the opener lasts about that long), capped: it's a quick glance."""
    words = (man.get("transcript") or {}).get("words") or []
    sc = next(x for x in base["scenes"] if x["n"] == n)
    a, b = sc["words"]
    t0 = words[a]["start"]
    end = next((words[i]["end"] for i in range(a, b + 1) if re.search(r"[.?!]$", words[i]["w"].strip())), words[b]["end"])
    return round(min(cap, max(4.0, end - t0 + 0.2)), 2)


def opener(cfg: dict, shirtless: list[dict], target: float | None = None, weight: str | None = None,
           height: str | None = None, used: list | None = None) -> dict | None:
    """Shirtless opener about as long as the first statement (target, seconds); 4-5 s front / 6 s front+back are guides."""
    if not shirtless:
        return None
    video = [c for c in shirtless if not c.get("photo")]
    shirtless = video or sorted(shirtless, key=lambda c: c.get("age_days", 0))[:1]  # same-day video first, else the week's photo
    front = [c for c in shirtless if "back" not in (c.get("view") or "").lower()]
    back = [c for c in shirtless if "back" in (c.get("view") or "").lower()]
    clips = []
    if not front:  # founder rule 2026-12-10: never open on the back pose alone; the back only ever follows a front pose
        return None
    min_clip = float(cfg.get("min_clip_s") or 4.0)
    picks = front[:1] + (back[:1] if (target or 0) >= 2 * min_clip else [])  # both need time to read, else front alone
    if len(picks) == 1:
        lens = [max(min_clip, target or 4.5)]
    else:
        each = max(min_clip, (target or 2 * min_clip) / 2)
        lens = [each, each]
    import common
    for c, want in zip(picks, lens):
        s = c["segments"][0]
        length = min(want, s["out"] - s["in"])
        # the shared picker: a stretch of the pose other posts' openers haven't used, where there's room (creator, Dec 12)
        a = (common.opener_starts(c["file"], [(s["in"], s["out"])], length, used or []) or [s["in"]])[0]
        clips.append({"clip": c["file"], "in": a, "out": round(a + length, 2), "view": c.get("view")})
    lab = (cfg.get("broll") or {}).get("physique_label") or {}
    source = "card: Shoot-day weight (confirmed)" if weight else None
    weight = weight or next((str(c["weight_lb"]) for c in shirtless if c.get("weight_lb")), None)
    source = source or ("clip tag" if weight else None)
    for c in ([] if weight else shirtless):  # weight typed into the file name, e.g. "front 185lb.mov" (camera names like IMG_0231 don't count)
        stem = re.sub(r"^(IMG|DSC|PXL|VID)_?\d+", "", Path(c["file"]).stem, flags=re.I)
        m = re.search(r"(?<!\d)(\d{2,3}(?:\.\d)?)\s*(lbs?|kg)?(?![\d\w])", stem, re.I)
        if m:
            weight, source = m.group(1), f"file name {Path(c['file']).name}" + ("" if m.group(2) else " (no unit)")
            break
    # founder 2026-12-10: never guess the size: height only from the card's "Height (confirmed)"
    first = " · ".join(filter(None, [height, f"{weight} lb" if weight else None]))
    if any(c.get("photo") for c in picks):  # a reused photo is a dated snapshot, never presented as today
        d = datetime.fromisoformat(local_date(picks[0].get("captured")))
        first = f"{d:%b} {d.day} check-in" + (" · " + first if first else "")
    return {"clips": clips, "label": [x for x in [first, lab.get("condition")] if x],
            "weight_missing": weight is None, "weight_lb": weight, "weight_source": source,
            "height": height, "height_missing": not height, "captured": local_date(picks[0].get("captured")) if picks else None,
            "photo": any(c.get("photo") for c in picks)}


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    import sqlite3
    c = pipeline(sys.argv[1])
    con = sqlite3.connect(c["data"] / "studio.db")
    man = json.loads(Path(con.execute("select manifest from sources where id = ?", (sys.argv[2],)).fetchone()[0]).read_text())
    try:
        out = plan_cuts(c, sys.argv[2], man)
    except model_policy.ModelPolicyHold as e:
        print(e, file=sys.stderr)
        sys.exit(75)  # held, not failed: run it again after the model choice changes
    (c["data"] / "drafts" / sys.argv[2] / "cuts-preview.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    for p in out["posts"]:
        print(f"POST {p['cut']} · {p['cut_name']} · {p['duration_s']} s · title {p['title']!r} · scenes "
              f"{[s['n'] for s in p['scenes'] if s['n'] not in p['drop']]} · broll {[(b['clip'], b['scenes']) for b in p['broll']]}"
              f" · opener {bool(p['opener'])}\n   quality: {p.get('quality')}")
    print("NOT USED:", out.get("not_used"), out.get("rejected"))

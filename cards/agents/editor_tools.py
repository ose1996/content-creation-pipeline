"""The Editor's only tools. Started by Claude for one version of one clip; VDIR is that version's folder."""
import base64
import json
import os
from pathlib import Path
import re
import time

from cards.creator import pack, profile
from cards.media import clip, media
from cards.agents.mcp import NUMBER, TEXT, many, obj, one_of, serve
from cards.media.sheet import sheet
from cards.agents.source_tools import Look, show

MAX_DRAFTS, MAX_FINISHED = 6, 4
TAKEN = 3 * 3600      # seconds a shot stays with the clip that picked it; longer than one edit can run
OPENING = {"strongest_line": 3, "why_it_matters": 8, "first_proof": 15}    # by when, in seconds of the clip, each has begun


class Editor(Look):
    def __init__(self, folder: Path):
        super().__init__(clip.Material(folder))
        self.dir = folder

    def numbered(self, kind: str) -> list[int]:
        return sorted(int(m[1]) for f in self.dir.glob(f"{kind}*.mp4") if (m := re.fullmatch(rf"{kind}(\d+)\.mp4", f.name)))

    def footage(self, words=None) -> str:
        """What else may be shown."""
        c = self.m.card
        some = [f for f in c.get("footage", []) if not words or words.lower() in json.dumps(f).lower()]
        lines = [f"OPENER footage {f['footage']}: {f['start_s']}-{f['end_s']} s, {f['view'] or ''} {f['label']}, filmed {str(f['filmed_at'])[:10]}, "
                 f"used {f['times_used']} times" for f in c.get("opener", [])]
        lines += [f"footage {f['footage']} ({f['kind']}): {f['start_s']}-{f['end_s']} s, {f['label']}, filmed {f['filmed_on']}, "
                  f"used {f['times_used']} times, {json.dumps(f['details'])}"
                  + (f". The Producer chose it for this clip: {f['for_this']}" if f.get("for_this") else "") for f in some[:60]]
        return "\n".join(lines) or "Nothing in the library fits."

    def frames(self, times, source=None, footage=None) -> dict:
        if footage is not None:
            source = self._item(footage)["source"]
        look = super().frames(times, source)
        size = media.shape(self.m.video(int(source or self.m.card["source"]))["path"])
        return {**look, "text": f"picture {size['width']}x{size['height']}; {look['text']}"}

    def _item(self, number) -> dict:
        for f in [*self.m.card.get("opener", []), *self.m.card.get("footage", [])]:
            if f["footage"] == int(number):
                return f
        raise ValueError(f"there is no footage {number} for this clip")

    def _named(self, shots: list) -> list:
        """A shot from the library is given by its footage number; the video and the limits follow from that."""
        out = []
        for s in shots:
            s = dict(s)
            if s.get("footage") is not None:
                f = self._item(s["footage"])
                s.update(footage=f["footage"], source=f["source"])
                if s["start"] < f["start_s"] - 0.05 or s["end"] > f["end_s"] + 0.05:
                    raise ValueError(f"footage {f['footage']} runs from {f['start_s']} to {f['end_s']} s")
            else:
                self.allowed(s.get("source"), float(s["start"]), float(s["end"]))
            if (b := s.get("beside")):                            # the other half runs as long as the first
                [b] = self._named([{**b, "end": b["start"] + s["end"] - s["start"]}])
                s["beside"] = {k: x for k, x in b.items() if k != "end"}
            out.append(s)
        return out

    def _opener(self, shots: list) -> None:
        if (faults := clip.opener_faults(self.m, shots)):
            raise ValueError("; ".join(faults))

    def _varied(self, shots: list) -> None:
        """Of a kind that varies, a clip shows one that was used least and that no other clip is being made with (ADR-0032)."""
        c, chosen = self.m.card, {s["footage"] for s in shots if s.get("footage") is not None}
        others = {n for f in self.dir.parent.parent.glob("card*/v*/picked.json") if f.parent.parent != self.dir.parent and time.time() - f.stat().st_mtime < TAKEN
                  for n in json.loads(f.read_text())}
        note = set(re.findall(r"[a-z]{5,}", (c.get("note") or "").lower()))
        for kind in {k for x in clip.wanted(self.m) for k in x["kinds"]} & pack.kinds_that_are("varied"):
            named = lambda f: any(w in note and not w.startswith(kind) for w in re.findall(r"[a-z]{5,}", f["label"].lower()))     # asked for in the redo
            ours = [f for f in c.get("footage", []) if f["kind"] == kind and not f.get("for_this") and f["footage"] not in (c.get("had") or []) and not named(f)]
            free = [f for f in ours if f["footage"] not in others] or ours
            best = [f for f in free if f["times_used"] == min(x["times_used"] for x in free)]
            if wrong := sorted(chosen & {f["footage"] for f in ours} - {f["footage"] for f in best}):
                raise ValueError(f"footage {', '.join(map(str, wrong))}: other clips show it already. Take a {kind} shot that was used least: "
                                 + "; ".join(f"{f['footage']} {f['label'][:60]}" for f in best[:12]))
        media.save(self.dir / "picked.json", sorted(chosen))

    def opening(self, **plan) -> str:
        judged = {x["plan"]: x for x in self.m.card.get("judge") or []}
        about = {k: plan.pop(k, None) or {"what": "", "adds": [], "why": ""} for k in judged}
        for k, x in about.items():
            if x["what"].strip() and not x["why"].strip():
                raise ValueError(f"{k}: why does that footage add to the point, or why is it better without")
            x["adds"] = list(dict.fromkeys(x["adds"])) if x["what"].strip() else []
        media.save(self.dir / "opening.json", {**plan, "about": about})
        return " ".join(["saved.", *(f"So it is about {judged[k]['about']}. {clip.how_to_show({**judged[k], 'kinds': x['adds']})}" for k, x in about.items() if x["adds"]),
                         "Now make the draft; it tells you when each line is heard."])

    def draft(self, shots, sound, sets) -> str:
        if not (self.dir / "opening.json").exists():
            raise ValueError("plan the first 15 seconds with the opening tool before the first draft")
        n = (self.numbered("d") or [0])[-1] + 1
        if n > MAX_DRAFTS:
            raise ValueError("no drafts left: finish your best one or say you are stuck")
        shots = self._named(shots)
        for s in sound:
            self.allowed(s.get("source"), float(s["start"]), float(s["end"]))
        self._opener(shots)
        if (faults := clip.comparison_faults(self.m, shots, sound) + clip.show_faults(self.m, shots, sound)):
            raise ValueError("; ".join(faults))
        self._varied(shots)
        length = sum(round((s["end"] - s["start"]) * clip.FPS) for s in shots) / clip.FPS
        if (talk := clip.topic_talk(self.m, sound, length)):
            raise ValueError("a restricted topic is only used from where the creator pack allows it. Leave these lines out: "
                             + ", ".join(f"{f['at']} s {f['word']} ({f['topic']})" for f in talk) + ". If a word isn't about that topic, say you are stuck and ask")
        edit, out = {"shots": shots, "sound": sound, "sets": sets}, self.dir / f"d{n}.mp4"
        part = self.dir / f"d{n}.part.mp4"
        with clip.render_turn("draft", self.dir):
            edit["duration"] = clip.draft(self.m, shots, sound, part)
        Path(f"{part}.wav").replace(f"{out}.wav")
        media.save(self.dir / f"d{n}.json", edit)
        part.replace(out)
        return f"draft {n}, {edit['duration']:.2f} s. {MAX_DRAFTS - n} drafts left.\n" + self.said(edit)

    def said(self, edit: dict) -> str:
        turns, first = [], []
        faults = clip.cut_faults(self.m, edit["sound"], edit["duration"], turns)
        slow = clip.opening_faults(self.m, edit["shots"], edit["sound"], edit["sets"], edit["duration"])
        said, plan = clip.planned(self.m, edit["sound"], edit["duration"]), json.loads((self.dir / "opening.json").read_text())
        for key, latest in OPENING.items():
            if (line := plan[key]["said"]).strip():
                at = clip.heard_at(said, line)
                first.append(f'{key}: "{line}" ' + ("is not heard" if at is None else f"starts at {at:.1f} s" + (f", planned before {latest} s" if at > latest else "")))
        dates = ", ".join(f"{d.get('side', '')} {d['text']} {d['size'] or '(no measurements known)'} from {d['from']:.1f} to {d['to']:.1f} s" for d in clip.date_labels(self.m, edit["shots"]))
        return ("the voice says: " + show(clip.planned(self.m, edit["sound"], edit["duration"])) + "\n"
                + ("CUTS TO FIX (the automatic checks send a clip back for these): " + "; ".join(f"{f['at']} s: {f['why']}" for f in faults) if faults
                   else "No cut lands inside a word or a sentence.")
                + ("\nOPENING TO FIX (the automatic checks send a clip back for these): " + "; ".join(f"{f['at']} s: {f['why']}" for f in slow) if slow else "")
                + ("\nThe opening you planned: " + "; ".join(first) if first else "")
                + (f"\nWritten above for you: {dates}" if dates else "")
                + "".join(f"\nAt {t['at']} s it stops at a pause after \"{t['after']}\", where they went on with \"{t['next']}\". Keep that only if the thought is complete."
                          for t in turns))

    def _draft(self, n) -> Path:
        if int(n) not in self.numbered("d"):
            raise ValueError("there is no such draft")
        return self.dir / f"d{int(n)}.mp4"

    def finished(self) -> Path:
        if self.m.card.get("keep_clip"):                          # only the copy was sent back
            return Path(self.m.card["keep_clip"])
        f = self.dir / "edit.json"
        if not f.exists():
            raise ValueError("finish a clip first")
        return self.dir / json.loads(f.read_text())["file"]

    def view(self, times, draft=None) -> dict:
        return sheet(self.finished() if draft is None else self._draft(draft), times)

    def clip_words(self) -> str:
        j = clip.heard(self.finished())
        return f"{j['duration']:.2f} s. words: {show(j['words'])}\ncaptions as shown: {' '.join(w[2] for w in j['captions'])}"

    @staticmethod
    def _top(top) -> float:
        lo, hi = clip.TITLE_AREA
        if not lo <= top <= hi:
            raise ValueError(f"title_top is from {lo} to {hi}")
        return top

    def _titles(self, title, subheader, sound, shots=()) -> None:
        if not title.strip() or not subheader.strip():
            raise ValueError("the clip needs a title and a subheader")
        if len(subheader) > clip.SUBHEADER:
            raise ValueError(f"the subheader is one short line: at most {clip.SUBHEADER} characters, this is {len(subheader)}")
        if subheader.strip().lower() == title.strip().lower():
            raise ValueError("the subheader adds something the title doesn't say")
        if (faults := clip.question_faults(self.m, sound, subheader) + clip.comparison_text_faults(self.m, shots, f"{title} {subheader}")):
            raise ValueError("; ".join(faults))

    def try_title(self, draft, title, subheader, title_top, at) -> dict:
        source = self._draft(draft)
        plan = json.loads(source.with_suffix(".json").read_text())
        self._titles(title, subheader, plan["sound"], plan["shots"])
        total = plan["duration"]
        if not 0 <= at < total:
            raise ValueError(f"that draft runs from 0 to {total:.2f} s")
        out = self.dir / f"title-{os.getpid()}.jpg"
        try:
            with clip.render_turn("title picture", self.dir):
                clip.title_look(source, title, subheader, self._top(title_top), at, total, out, clip.date_labels(self.m, plan["shots"]))
            return {"text": f"the title at {title_top} px, {at} s into the clip", "image": base64.b64encode(out.read_bytes()).decode()}
        finally:
            out.unlink(missing_ok=True)

    def finish(self, draft, title, subheader, parts, title_seconds=5, caption_fixes=(), title_top=clip.TITLE_TOP) -> dict:
        source, n = self._draft(draft), (self.numbered("final-") or [0])[-1] + 1
        if n > MAX_FINISHED:
            raise ValueError("finished too many times: submit, or say you are stuck")
        edit = json.loads((self.dir / f"d{int(draft)}.json").read_text())
        self._titles(title, subheader, edit["sound"], edit["shots"])
        if (tangents := [p for p in parts if p["point_lands_without_it"] == "yes"]):
            raise ValueError("take out what the point doesn't need, then finish: " + "; ".join(f"{p['from']}-{p['to']} s, {p['what']}" for p in tangents))
        if not parts and clip.planned(self.m, edit["sound"], edit["duration"]):
            raise ValueError("list every part of the talk under parts, and whether the point lands without it")
        edit.update(draft=int(draft), title=title, subheader=subheader, parts=parts, title_seconds=title_seconds, title_top=self._top(title_top), caption_fixes=list(caption_fixes), file=f"final-{n}.mp4")
        out = self.dir / edit["file"]
        with clip.render_turn("finished clip", self.dir):
            edit["sha256"] = clip.finish(self.m, source, edit, out)
        media.save(self.dir / "edit.json", edit)                   # from here on this is the finished clip
        look = sheet(out, [round(edit["duration"] * (i + 0.5) / 16, 2) for i in range(16)])
        come, go = clip.title_times(self.m, edit)
        look["text"] = (f"finished clip, {edit['duration']:.2f} s, title and subheader on from {come:.2f} to {go:.2f} s. Its transcript: "
                        f"{show(clip.heard(out)['words'])}\nframes {look['text']}")
        return look

    def submit(self, **handover) -> str:
        final = self.finished()
        copy = profile.complete(handover["copy"])
        if (faults := profile.copy_faults(copy)):
            raise ValueError("fix the copy: " + "; ".join(faults))
        edit = json.loads((final.parent / "edit.json").read_text())
        written = " ".join([edit["title"], edit.get("subheader", ""), *(f"{c['title']} {c['caption']}" for c in copy.values())])
        spoken = " ".join(w[2] for w in clip.heard(final)["captions"])
        if (faults := clip.facts_faults(self.m, spoken, written, handover.get("facts") or [])):
            raise ValueError("; ".join(faults))
        if (faults := clip.comparison_text_faults(clip.Material(final.parent), edit.get("shots", []), written)):
            raise ValueError("; ".join(faults))
        if (same := self.same_as_before(final, edit, copy)):
            raise ValueError(f"this is the same video, copy and edit plan as version {same}, so nothing changed. Read again why it was sent back "
                             "and change that, or use stuck if the footage can't do it")
        opening = self.dir / "opening.json"
        media.save(self.dir / "submit.json", {**handover, "copy": copy, **({"opening_plan": json.loads(opening.read_text())} if opening.exists() else {})})
        return "handed over. You are done."

    def same_as_before(self, final: Path, edit: dict, copy: dict) -> int | None:
        """An earlier version of this card with the same video, copy and edit plan, which the database would refuse."""
        sha, plan = None, clip.plan_sha(edit)
        for d in sorted(self.dir.parent.glob("v*")):
            if d == self.dir or not (d / "submit.json").exists():
                continue
            had = json.loads((d / "submit.json").read_text())
            card = json.loads((d / "card.json").read_text()) if (d / "card.json").exists() else {}
            folder = Path(card["keep_clip"]).parent if card.get("keep_clip") else d
            if not (folder / "edit.json").exists():
                continue
            before = json.loads((folder / "edit.json").read_text())
            if clip.plan_sha(before) != plan or had.get("copy") != copy:
                continue
            sha = sha or edit.get("sha256") or media.sha256(final)
            if before.get("sha256") == sha:
                return int(d.name[1:])
        return None

    def already_right(self, why, with_them) -> str:
        media.save(self.dir / "submit.json", {"unchanged": why, "with_them": with_them})
        return "recorded. The last version goes on as it is. You are done."

    def stuck(self, reason) -> str:
        media.save(self.dir / "submit.json", {"stuck": reason})
        return "recorded. You are done."


def tools(e: Editor) -> list:
    changed = {"what_changed": {**TEXT, "description": "what is different from the last version and why, in one or two short plain sentences for the admin"}} if e.m.card.get("redo") else {}
    copy = obj({"title": TEXT, "caption": TEXT, "hashtags": many(TEXT)})
    platforms = obj({p: copy for p in e.m.card["platforms"]})
    known = ", ".join(e.m.card.get("known_people") or [])
    people = {"with_them": {**many(TEXT), "description": "who else talks with them or is clearly in the picture with them in this clip, each in a few words, such as \"the "
              "barber\", so the admin can tag them. A stranger passing by is not one. Empty if nobody" + (f". Already known, use the same words: {known}" if known else "")}}
    listed = "; ".join(f"{t['name']}: {t['facts']}" for t in pack.topics() if t.get("facts"))
    facts = {"facts": {**many(obj({"at": NUMBER, "fact": TEXT, "said_or_shown": one_of("said", "shown")})), "description": f"for each topic ({listed}) "
             "what the clip, its titles and its copy say or show, so it can be confirmed before posting. Only what was really said or shown. Empty if there is none"}} if listed else {}
    view = ("view", "Frames of a draft, or of the finished clip if no draft is given, at times in the clip.",
            obj({"draft": NUMBER, "times": many(NUMBER)}, ["times"]), e.view)
    clip_words = ("clip_words", "The finished clip's saved transcript and its captions.", obj({}), e.clip_words)
    stuck = ("stuck", "Say the footage cannot do what was asked: what is missing and what you need, in at most three short sentences, for reading on a phone. Ends the job.", obj({"reason": TEXT}), e.stuck)
    if e.m.card.get("keep_clip"):
        return [view, clip_words, ("submit", "Hand over the new copy. The video stays as it is. Ends the job.",
                                   obj({"what_changed": TEXT, **people, **facts, "copy": platforms}), e.submit), stuck]
    stretch = {"start": NUMBER, "end": NUMBER}
    source = {**NUMBER, "description": "source number; left out: the clip's own video"}
    shot = obj({"footage": {**NUMBER, "description": "a number from the footage list, for a shot from the library"}, "source": source, **stretch,
                "crop": obj({"x": NUMBER, "y": NUMBER, "width": NUMBER}), "join_to_next": one_of("cut", "dissolve", "fade"),
                **({"beside": {**obj({"footage": NUMBER, "start": NUMBER, "crop": obj({"x": NUMBER, "y": NUMBER, "width": NUMBER})}, ["footage", "start"]),
                               "description": ("last shot only" if clip.is_comparison(e.m) else "only for the older and the recent one side by side") + ": the newer one, on the right; the shot itself is the older one, on the left. Both play from their own "
                               "start for as long as the shot lasts. Crop of one alone: height = width x "
                               f"{clip.SINGLE[1] / clip.SINGLE[0]:.3f}; of both beside each other: height = width x {clip.HALF[1] / clip.HALF[0]:.3f}"}}
                   if clip.is_comparison(e.m) or e.m.card.get("inset") else {})}, ["start", "end"])
    return [
        ("transcript", "Stored transcript between two times (seconds). Rough: times can be several seconds off.",
         obj({**stretch, "source": source}, ["start", "end"]), e.transcript),
        ("words", "Saved word times and sound stretches, up to 120 s at a time. Word starts are close to exact. Asking again gives the same answer.",
         obj({**stretch, "source": source}, ["start", "end"]), e.words),
        ("frames", "Still frames of an original video, up to 24 times, as one sheet, and its picture size. For library footage give its footage number: "
         "look here first, a draft is not needed for that.",
         obj({"times": many(NUMBER), "source": source, "footage": NUMBER}, ["times"]), e.frames),
        ("footage", "The library: OPENER footage this clip may open on, then everything else it may show. Optionally only what matches some words.",
         obj({"words": TEXT}, []), e.footage),
        ("seen", "What the Producer saw in the picture around this clip, with times, if it looked.", obj({}),
         lambda: "\n".join(f"source {x['source_id']} {x['start_s']}-{x['end_s']} s {x['kind'] or ''} {x['view'] or ''}: {x['what']}"
                           for x in e.m.card.get("seen", [])) or "Nothing was saved."),
        ("opening", "Plan the first 15 seconds as one piece, before the first draft: 0-3 s their strongest line on the point, 3-8 s why it matters, 8-15 s "
         "the first proof or useful detail. said: their exact words, empty if the picture does it alone; shown: what is on screen. "
         "considered: the other openings you weighed and why this one wins. Call it again if the plan changes."
         + "".join(f" {x['plan']}: what: {x['judge']} adds: which of {', '.join(x['kinds'])} footage makes that point clearer or stronger for a stranger: one, more, or none. "
                   "Take one only if the viewer understands or believes the point better by seeing it; none is a good answer, their face can carry it. why: what it adds, "
                   "or why it is better without." for x in e.m.card.get("judge") or []),
         obj({**{k: obj({"said": TEXT, "shown": TEXT}) for k in OPENING}, "considered": TEXT, **{x["plan"]: obj({"what": TEXT, "adds": many(one_of(*x["kinds"])), "why": TEXT}) for x in e.m.card.get("judge") or []}}), e.opening),
        ("draft", 'Put a version together without title or captions. Shots play one after another; "at" is seconds into the clip. The picture is silent, '
         "so list every sound you want, the shots' own sound included. level 1 = the voice, about 0.1 = low under it. A join takes no extra time "
         '(dissolve 0.27 s, fade 0.5 s). "sets": every continuous action the clip shows whole, from its start to its end, in seconds of its video; empty if none. '
         "A moment of one used as a cutaway over their words is not shown whole: leave it out. Tells you what the voice "
         "says and any cut that lands inside a word or sentence.",
         obj({"shots": many(shot), "sound": many(obj({"source": source, **stretch, "at": NUMBER, "level": NUMBER}, ["start", "end", "at"])),
              "sets": many(obj({"source": source, **stretch}, ["start", "end"]))}), e.draft),
        view, clip_words,
        ("try_title", "One frame of a draft with title and subheader on it, in about 20 seconds. title_top is pixels from the top of the 1920 high frame, "
         f"{clip.TITLE_AREA[0]} to {clip.TITLE_AREA[1]}; captions start at 1180. On an opener shot they may cover their face but never what the shot is there to show. On any other shot they "
         "stay clear of their face and of what it shows.",
         obj({"draft": NUMBER, "title": TEXT, "subheader": TEXT, "title_top": NUMBER, "at": NUMBER}), e.try_title),
        ("finish", 'Make the finished clip from a draft: 1080x1920, title, subheader and word-by-word captions. Slow, so do it once the draft is right. '
         f'subheader: one short line under the title, at most {clip.SUBHEADER} characters. It adds something and does not give away the best line. '
         'title_seconds is how long both stay; with an opener they always come in with it and stay until its fade is done, so it is not used. '
         'parts: every part of the talk, and whether the point still lands without it. Any part with "yes" has to go first. '
         'caption_fixes corrects only words the transcript misheard: "heard" is the caption word, "at" its time in the clip, "correct" what is really '
         "said, empty to drop a word that was not said.",
         obj({"draft": NUMBER, "title": TEXT, "subheader": TEXT, "title_seconds": NUMBER, "title_top": NUMBER,
              "parts": many(obj({"from": NUMBER, "to": NUMBER, "what": TEXT, "point_lands_without_it": one_of("yes", "no")})), "caption_fixes": many(obj({"at": NUMBER, "heard": TEXT, "correct": TEXT}))},
             ["draft", "title", "subheader", "parts"]), e.finish),
        ("submit", "Hand over the finished clip and its copy. Ends the job.",
         obj({**changed, "point_in_one_sentence": TEXT, "openings_considered": TEXT, "opening_and_why": TEXT, "ending_and_why": TEXT, "footage_and_why": TEXT,
              "left_out": TEXT, "doubts": TEXT, **people, **facts, "copy": platforms}), e.submit),
        *([("already_right", "Everything in the last version keeps to the rules, so it goes on as it is. why: one short plain sentence for the admin. Ends the job.",
            obj({"why": TEXT, **people}), e.already_right)] if e.m.card.get("rules") else []),
        stuck]


if __name__ == "__main__":
    serve(tools(Editor(Path(os.environ["VDIR"]))), os.environ["WHO"])

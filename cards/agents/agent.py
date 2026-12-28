"""What the listener starts for a role. Checks is plain code; the Editor, the Critic and the second look run Claude.

It holds a run token, does the job, punches the card, and writes a short report for the listener ($CARDS_REPORT). Finished
work is saved in the version's folder first, so a run that is cut off is carried on (ADR-0004).
"""
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import sys
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from cards.agents import publisher, runner, timing, trial
from cards.creator import pack, profile, slots
from cards.db import server
from cards.media import account, clip, media, metricool, share

NEAR = 300                                                       # seconds around the moment the Editor may use
BUDGET = {"editor": 8, "critic": 3, "producer.second_look": 2, "strategist": 4, "strategist.platform": 0.5,     # dollars for one run, a stop for a run that went wrong
          "producer": 5, "producer.picture": 1.5, "producer.words": 1.25, "producer.match": 0.5}
REVIEW, MOMENT = 1.25, 0.06                                        # the Producer's review after the passes: a start, and more for each moment to decide (ADR-0017)
TASKS = {
    "picture": "Picture pass. Go through the whole video and save what is seen, with times, in the kinds and views below. Don't pick moments.",
    "words": "Words pass. Read the whole transcript and save every moment that could be a clip, weak ones too with what may be missing. "
             "Don't decide what is made: the review does.",
    "match": "Match pass. For each moment, find footage from the library filmed the same day that shows what is said, and save it, "
             "or say that nothing fits.",
    "review": "Review. Look at every moment you are given with fresh eyes, and at what the video holds that they missed. Make each one a card, "
              "set it aside or drop it, then say you are done.",
    "alone": "Find the moments worth making in this whole video. Make each one a card, set it aside or drop it, then say you are done.",
}
PAUSED = 75                                                      # exit code of a pause (ADR-0006)
STEP = {"editor": 3, "checks": 4, "critic": 5}


class Agent:
    def __init__(self):
        self.con = server.connect("cards_agent")
        self.job = self.ask("my_job")
        self.role, self.report = self.job["agent"], {}
        self.work = self.role + (f".{self.job['pass']}" if self.job.get("pass") else "")   # the role, or one of its passes

    def ask(self, function: str, *args):
        """Call one of the database's functions with this run's token."""
        q = f"select {function}({', '.join(['%s'] * (len(args) + 1))})"
        fit = [Jsonb(a) if isinstance(a, (dict, list)) else Decimal(str(a)) if isinstance(a, float) else a for a in args]
        return self.con.execute(q, [os.environ["CARDS_TOKEN"], *fit]).fetchone()[0]

    def write_report(self, **more) -> None:
        self.report.update({k: v for k, v in more.items() if v is not None})
        if "CARDS_REPORT" in os.environ:
            media.save(Path(os.environ["CARDS_REPORT"]), self.report)

    def brief(self) -> str:
        b = self.job["brief"]
        return "\n".join(f"{name}: {b[key]}" for name, key in (("Goal", "goal"), ("Look for", "look_for"), ("Avoid", "avoid"), ("Tone", "tone"),
                                                              ("Must-have", "must_have")) if b[key])

    def claude(self, task: str, folder: Path, tools: str, env: dict, budget: float | None = None, prompt: str | None = None) -> None:
        prompt = prompt or self.role                              # another prompt than the role's own, for a small job within its run
        name = f"{prompt}-{len(list(folder.glob(f'{prompt}-*.jsonl'))) + 1}"
        skills = profile.skills(prompt)
        self.write_report(skills=", ".join(s[1] for s in skills))
        creator = profile.load()["creator"]
        system = folder / f"{name}.system.md"
        brief = ["# The brief\n" + self.brief()] if self.job.get("brief") else []          # the Strategist works for no one brief
        system.write_text("\n\n".join([skills[0][2].replace("{creator}", creator), *brief, *(s[2] for s in skills[1:])]))
        (folder / f"{name}.task.txt").write_text(task)
        config = folder / "mcp.json"
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "PYTHONPATH": str(media.ROOT),
               "CARDS_HOME": str(server.home()), "CARDS_STUDIO": str(media.STUDIO), "WHO": f"{self.role} {folder.parent.name} {folder.name}",
               **{k: os.environ[k] for k in ("CARDS_RUN", "CARDS_DISK_WAIT", "CARDS_FFMPEG", "CARDS_PORT") if k in os.environ}, **env}
        media.save(config, {"mcpServers": {"clip": {"command": sys.executable, "args": ["-m", f"cards.agents.{tools}"], "env": env}}})
        held = folder / "paused"
        held.unlink(missing_ok=True)

        def watch():
            if held.exists():
                raise runner.Paused("disk", "The disk is almost full")
        model = self.job["model"]
        try:
            got = runner.run(runner.Job(task, model, system, config, budget or BUDGET[self.work], folder, name, watch=watch),
                             self.job.get("provider") or "claude_code")
        except runner.Paused as p:
            spent = getattr(p, "spent", {})
            self.write_report(cost=spent.get("cost"), session=spent.get("session"), turns=spent.get("turns"), model=spent.get("model"))
            self.log_call(spent, model, f"paused: {p.kind}")
            raise
        self.write_report(cost=got.get("cost"), session=got.get("session"), turns=got.get("turns"), model=got.get("model"))
        self.log_call(got, model, got.get("subtype") or "ok")
        print(f"{name}: {got.get('turns')} turns, {got.get('subtype')}: {str(got.get('result'))[:300]}", flush=True)

    def log_call(self, got: dict, model: str, ended: str) -> None:
        try:
            self.ask("log_inference", runner.record(got, model, ended))
        except psycopg.Error as e:                                # the run's own work matters more than its log line
            print(f"the model call was not logged: {e}", flush=True)

    def refused(self, e: psycopg.errors.RaiseException) -> None:
        """The database said no on purpose. Stop the card with its own reason, so it isn't counted as a crash and run again for nothing."""
        if self.role not in STEP:
            raise e
        c = self.card()
        card = c["card"] if "card" in c else c["id"]
        version = c["version"]["version"] if isinstance(c["version"], dict) else c["version"]
        if self.role == "editor":                                 # ADR-0004
            done = self.folder(card, version) / "submit.json"
            if done.exists():
                done.rename(done.with_name("refused.json"))
        why = f"The database turned down the {self.role}'s work: {e.diag.message_primary}"
        self.ask("punch", card, version, STEP[self.role], "stuck", None, {"owner": "system", "refused": e.diag.message_detail}, why)
        self.write_report(refused=why)
        print(why, flush=True)

    def card(self) -> dict:
        return self.job["cards"][0]

    def folder(self, card: int, version: int) -> Path:
        d = server.home() / "clips" / f"card{card}" / f"v{version}"
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        return d

    def sources(self, *lists) -> dict:
        """Every video this job may open, by number."""
        s, out, kinds = self.job["source"], {}, {}
        for r in ({**s, "source": s["id"], "source_kind": s.get("kind")}, *(x for some in lists for x in some)):
            n = str(r.get("source") or r["source_id"])
            kinds[n] = kinds.get(n) or r.get("source_kind")
            out[n] = {"path": r["path"], "sha256": r["content_hash"], "origin": r["origin"], "kind": kinds[n]}
        return out

    def transcript_of(self, stretch: dict) -> list:
        """The stored transcript of a stretch's video: [[start, end, text]]."""
        s = self.job["source"]
        sha = stretch.get("content_hash") or s["content_hash"]
        f = media.store(sha) / "transcript.json"
        return json.loads(f.read_text()) if f.exists() else []

    def editor(self) -> None:
        c = self.card()
        v = c["version"]
        folder = self.folder(c["id"], v["version"])
        done = folder / "submit.json"
        if not done.exists():
            self.prepare_edit(c, v, folder)
            self.claude(self.edit_task(c, v, folder), folder, "editor_tools", {"VDIR": str(folder)})
        if not done.exists():
            sys.exit("the Editor ended without handing over")
        answer = json.loads(done.read_text())
        if "stuck" in answer:
            done.rename(folder / "stuck.json")
            self.ask("ask", c["id"], v["version"], answer["stuck"])
            return
        if "unchanged" in answer:                                 # it already keeps to the rules: the last version's clip and copy go on (ADR-0034)
            last = folder.parent / f"v{v['version'] - 1}"
            card, before = json.loads((folder / "card.json").read_text()), json.loads((last / "card.json").read_text())
            card["keep_clip"] = before.get("keep_clip") or str(last / json.loads((last / "edit.json").read_text())["file"])
            share.bring_back(c["id"], Path(card["keep_clip"]))
            media.save(folder / "card.json", card)
            answer = {"what_changed": f"nothing, it already keeps to your rules. {answer['unchanged']}", "with_them": answer.get("with_them") or [], "copy": v["copy"]}
        material = clip.Material(folder)
        final = Path(material.card["keep_clip"]) if material.card.get("keep_clip") else None
        edit = json.loads(((final.parent if final else folder) / "edit.json").read_text())
        final = final or folder / edit["file"]
        self.ask("punch", c["id"], v["version"], 3, "pass", None, {
            "clip_path": str(final), "video_sha256": edit["sha256"], "edit_sha256": clip.plan_sha(edit), "duration_s": edit["duration"],
            "summary": answer.get("what_changed") or answer.get("point_in_one_sentence") or "Copy changed",
            "copy": profile.complete(answer["copy"]),
            "used": clip.used(clip.Material(final.parent), edit), "handover": {k: x for k, x in answer.items() if k != "copy"}}, None)

    def prepare_edit(self, c: dict, v: dict, folder: Path) -> None:
        """Writes card.json: exactly what this version may use."""
        plan, keep = c["plan"], v["clip_path"] if v["redo_scope"] == "copy" else None
        if keep:
            share.bring_back(c["id"], Path(keep))
        p, compare = pack.load(), pack.comparison()
        opening = (p.get("opener") or {}).get("kind")
        latest = pack.kinds_that_are("latest")                    # ADR-0032
        opener = self.ask("opener_for", opening in latest) if plan.get("opener") and not keep else []
        if opening in latest:
            pass                                                  # the same one may open every clip
        elif v["version"] == 1:
            opener = [f for f in opener if not f["times_used"]] or opener
        else:                                                     # a redo keeps the shots it had, and its note may ask for any of them
            had = {y.get("footage") for e in folder.parent.glob("v*/edit.json") for x in json.loads(e.read_text())["shots"] for y in (x, x.get("beside") or {})}
            opener.sort(key=lambda f: (f["footage"] not in had, f["times_used"] > 0))
        # The transcript is rough and may miss a word, so what the Producer wrote down counts too. The checks go by the timed words.
        said = " ".join([c.get("label") or "", c.get("point") or "", plan.get("hook") or "", *(x[2] for s in [c, *(s for s in c["stretches"] if s["use"] != "picture")] for x in self.transcript_of(s)
                        if x[1] > float(s["start_s"]) - 5 and x[0] < float(s["end_s"]) + 5)]) if not keep else ""
        plain = not (compare and c["type"] == compare["type"])     # ADR-0026: what the words in it ask to be shown
        inset = bool(plain and pack.inset() and pack.inset()["found"].search(said))
        note = (c.get("last_redo") or {}).get("reason") or ""
        show = [{k: x[k] for k in ("kinds", "about", "words") if x.get(k)} for x in pack.show() if plain and not keep and (
            x["found"] and x["found"].search(said))]
        judge = [{k: x[k] for k in ("kinds", "about", "plan", "judge")} for x in pack.show() if plain and not keep and x.get("plan")]     # ADR-0031, ADR-0033
        opener = [] if inset else opener[:6]                      # the two side by side already show it
        subject = p["types"].get(c["type"], {}).get("opener") == "subject"
        library = [] if keep else [f for f in self.ask("find_footage") if f["kind"] != opening or subject]
        if compare and (inset or c["type"] == compare["type"]) and not keep:  # asked for by itself, or the oldest would fall off the end of the list
            library = self.ask("find_footage", compare["kind"]) + [f for f in library if f["kind"] != compare["kind"]]
        for kind in dict.fromkeys(k for x in show for k in x["kinds"]):          # how it is now, so no old photos unless they are compared
            library = [f for f in self.ask("find_footage", kind) if inset or not (f.get("details") or {}).get("photo")] + [
                f for f in library if f["kind"] != kind]
        for kind in dict.fromkeys(k for x in judge for k in x["kinds"]):         # there in case the Editor finds it is needed, or the note asks for it
            if not any(f["kind"] == kind for f in library):
                library += [f for f in self.ask("find_footage", kind) if not (f.get("details") or {}).get("photo")]
        for kind in latest - ({compare["kind"]} if compare and (inset or c["type"] == compare["type"]) else set()):     # a comparison needs an older one too
            days = [f["filmed_on"] for f in library if f["kind"] == kind and f["filmed_on"] and not (f.get("details") or {}).get("photo")]
            library = [f for f in library if f["kind"] != kind or not days or f["filmed_on"] == max(days) or f["source"] == c["source_id"]]
        had = sorted({x.get("footage") for e in folder.parent.glob("v*/edit.json") if e.parent != folder for x in json.loads(e.read_text())["shots"]} - {None})
        matched = {f["footage"]: f["use"] for f in plan.get("footage") or [] if f.get("footage") is not None}     # what the Producer's match pass chose (ADR-0016)
        for f in library:
            if f["footage"] in matched:
                f["for_this"] = matched[f["footage"]]
        library.sort(key=lambda f: "for_this" not in f)
        sources = self.sources(c["stretches"], opener, library)
        for f in [*opener, *library]:                             # where a file is does not concern the agent
            for k in ("path", "content_hash", "origin"):
                del f[k]
        copied = profile.load()["copy_from"]
        old = folder.parent / f"v{v['version'] - 1}" / "card.json"
        same = keep and old.exists()                              # the kept clip's captions came from that version's words
        media.save(folder / "card.json", {
            "speech": json.loads(old.read_text()).get("speech", media.SMALL) if same else media.speech_model(),
            "source": c["source_id"], "near": [max(0, float(c["start_s"]) - NEAR), float(c["end_s"]) + NEAR], "type": c["type"], "keep_clip": keep,
            "stretches": [{"source": s["source_id"], **{k: s[k] for k in ("start_s", "end_s", "use", "note")}} for s in c["stretches"]],
            "opener": opener, "must_open": bool(opener), "inset": inset, "show": show, "judge": judge, "had": had, "note": note, "redo": v["version"] > 1, "rules": bool(v["version"] > 1 and (c.get("last_redo") or {}).get("rules")), "topics_free": self.job.get("topics_free") or [], "footage": library, "sources": sources, "seen": self.job.get("seen") or [], "known_people": self.job.get("known_people") or [],
            "question": plan.get("question"),
            "topics_allowed": [t["name"] for t in pack.topics() if any(t["found"].search(a["question"]) for a in c.get("answers") or [])],
            "platforms": [p for p in profile.PLATFORMS if p not in copied]})

    def edit_task(self, c: dict, v: dict, folder: Path) -> str:
        plan, n = c["plan"], v["version"]
        t = [f"Edit card {c['id']}, version {n}. Type: {c['type']}.",
             f"Title idea: {c['label']}", f"Moment: {c['start_s']} to {c['end_s']} seconds in source {c['source_id']}. This is where the material is, not the cut.",
             f"Point: {c['point']}"]
        t += [f"{name}: {plan[key]}" for name, key in (("Hook line", "hook"), ("Why someone stays", "stay"), ("Notes", "notes")) if plan.get(key)]
        if plan.get("made_for"):
            t.append(f"Made for {plan['made_for']}: {plan['made_for_how']} It is posted on the other platforms too, each with its own copy, so it still has to work there.")
        if plan.get("question"):
            t.append(f"A viewer asked: {plan['question']}. The subheader says that this answers a viewer; the caption may use the question.")
        if (compare := pack.comparison()) and c["type"] == compare["type"]:
            t.append(f"A comparison, one point and nothing else: they say it to the camera, then the older {compare['kind']} footage, then the newer one, then both "
                     "beside each other, while they keep talking. The day and measurements are written above for you, and the title leaves when the first one comes.")
        card = json.loads((folder / "card.json").read_text())
        inset = card.get("inset")
        for x in card.get("show") or []:
            t.append(f"This clip is about {x['about']}. {clip.how_to_show(x)}")
        for x in card.get("judge") or []:
            if plan.get(x["plan"]):
                t.append(f"The Producer found {x['about']} in it: {plan[x['plan']]} Decide in the opening tool whether {' or '.join(x['kinds'])} footage adds to the point.")
        if inset:
            t.append(f"They talk about {pack.inset()['about']} here. If you keep those words, show an older and a recent {compare['kind']} shot side by side while they "
                     f"are said: one shot with beside, {clip.INSET[0]:g} to {clip.INSET[1]:g} s, that fades in and out. The days are written above them for you, and the voice carries on.")
        for s in c["stretches"]:
            t.append(f"Also use source {s['source_id']}, {s['start_s']} to {s['end_s']} s, for its {s['use']}. {s['note']}")
        kind = (pack.opener() or {}).get("kind", "opener")
        if json.loads((folder / "card.json").read_text())["must_open"]:
            t.append(f"Open on the {kind} footage: {plan.get('opener_why')}. Choose the stretch from the OPENER list, the first one listed unless the picture says otherwise.")
        elif plan.get("opener") and not inset:
            t.append(f"This clip should open on {kind} footage, but there is none recent. Open on its strongest picture instead.")
        for a in c["answers"] or []:
            t.append(f"A question was asked: {a['question']}\nThe answer: {a['answer']}")
        redo, before = c["last_redo"], folder.parent / f"v{n - 1}"
        if n > 1 and redo:
            t.append(f"This is a redo. {redo['by'].capitalize()} sent version {n - 1} back ({redo['scope']}): {redo['reason']}")
            held = (f"your skill and these notes as they are now: they may be newer than version {n - 1}. Look at its opening, ending, cuts, every shot from the library, "
                    "titles, copy and hashtags. Change what no longer keeps to them, and keep everything else as it was.")
            if redo.get("rules"):
                t.append(f"Hold it against {held} If all of it is still right, use already_right.")
            elif redo["by"] == "admin":
                t.append(f"First change what was asked. Then hold the rest against {held} What they asked for goes before a rule."
                         + (" Only the copy can change here: the video stays." if redo["scope"] == "copy" else ""))
            else:
                t.append("Change only what was asked and keep the rest.")
            for name, what in (("edit.json", "edit"), ("submit.json", "handover and copy")):
                if (before / name).exists():
                    old = {k: x for k, x in json.loads((before / name).read_text()).items() if k not in ("sha256", "file")}
                    t.append(f"Version {n - 1}'s {what}: {json.dumps(old, ensure_ascii=False)}")
            for i in range(1, n - 1):                             # a note may ask for something an older version had
                if (f := folder.parent / f"v{i}/edit.json").exists():
                    t.append(f"Version {i}'s edit, only if the note asks for it: {json.dumps(json.loads(f.read_text()), ensure_ascii=False)}")
        saved = {f.stem: json.loads(f.read_text()) for f in sorted(folder.glob("d*.json")) if f.with_suffix(".mp4").exists()}
        if saved:
            t.append("An earlier run on this same version was cut off. Its drafts are saved, so carry on from them instead of starting over: " + json.dumps(saved))
        if (folder / "edit.json").exists():
            t.append("A finished clip was also made: look at it with view.")
        return "\n".join(t)

    def checks(self) -> None:
        c = self.card()
        v = c["version"]
        final = Path(v["clip_path"])
        share.bring_back(c["id"], final)
        edit = json.loads((final.parent / "edit.json").read_text())
        result = clip.checks(clip.Material(final.parent), final, edit, v["copy"], v["video_sha256"])
        media.save(self.folder(c["id"], v["version"]) / "checks.json", result)
        bad = {name: r["detail"] for name, r in result["checks"].items() if not r["ok"]}
        scope = None if not bad else "copy" if set(bad) == {"copy_rules"} else "both" if "copy_rules" in bad else "edit"
        self.ask("punch", c["id"], v["version"], 4, "redo" if bad else "pass", scope, result,
                 "; ".join(f"{name}: {detail}" for name, detail in bad.items()) or None)

    def critic(self) -> None:
        c = self.card()
        folder = self.folder(c["card"], c["version"])
        answer = folder / "verdict.json"
        if not answer.exists():
            share.bring_back(c["card"], Path(c["clip_path"]))
            task = "Review this finished clip.\nCopy that goes with it: " + json.dumps(c["copy"], ensure_ascii=False)
            self.claude(task, folder, "critic_tools", {"CLIP": c["clip_path"], "VERDICT": str(answer)})
        if not answer.exists():
            sys.exit("the Critic ended without a verdict")
        v = json.loads(answer.read_text())
        reason = "; ".join(f"{d['at_seconds']} s: {d['what']} Fix: {d['smallest_fix']}" for d in v["defects"]) or v["reason"]
        if (near := self.same_lesson(c, folder)):
            v["close_to"] = near
        self.ask("punch", c["card"], c["version"], 5, v["result"], None, v, reason)

    def same_lesson(self, c: dict, folder: Path) -> dict | None:
        """An earlier post or planned clip that already gives this clip's lesson (ADR-0019). It holds the post time; it is no part of the verdict."""
        days = slots.load().get("same_lesson_days")
        since = datetime.now().astimezone() - timedelta(days=days or 0)
        near = [x for x in self.job.get("recent") or [] if datetime.fromisoformat(x["on"]) > since]
        if not days or not near:
            return None
        answer = folder / "repeats.json"
        if not answer.exists():
            listed = "\n".join(f"{i}. {x['on'][:10]}, {x['state']}: {json.dumps(x['about'], ensure_ascii=False)}" for i, x in enumerate(near, 1))
            self.claude(f"The clip: {c['label']}\nIts point: {c['point']}\nIts copy: {json.dumps(c['copy'], ensure_ascii=False)}\n\nThe earlier ones:\n{listed}",
                        folder, "repeat_tools", {"ANSWER": str(answer), "MANY": str(len(near))}, 0.5, "repeats")
            if not answer.exists():
                sys.exit("the look for the same lesson ended without an answer")
            got = json.loads(answer.read_text())
            media.save(answer, {**got, "near": near[got["number"] - 1] if got["number"] else None})     # the list changes by the day
        got = json.loads(answer.read_text())
        return {**got["near"], "why": got["why"]} if got.get("near") else None

    def second_look(self) -> None:
        """The Producer's second pass over a moment it set aside (ADR-0010)."""
        h = self.job["shelved"]
        folder = server.home() / "clips/shelf" / str(h["id"])
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        answer = folder / "answer.json"
        if not answer.exists():
            sources = self.sources()
            media.save(folder / "card.json", {"source": h["source_id"], "sources": sources,
                                              "near": [max(0, float(h["start_s"]) - NEAR), float(h["end_s"]) + NEAR]})
            self.claude(f"Second look. Today is {datetime.now():%A %Y-%m-%d}. Look again at this moment: {h['start_s']} to {h['end_s']} seconds.\nTitle idea: {h['label']}\nPoint: {h['point']}\nType: {h['type']}\n"
                        f"Why it was set aside: {h['reason']}\nWhat was tried: {h['tried']}\nWhat would rescue it: {h['rescue']}"
                        + (f"\nThe admin was asked: {h['question']}\nThe admin said: {h['answer']}" if h.get("answer") else ""),
                        folder, "look_tools", {"VDIR": str(folder)})
        if not answer.exists():
            sys.exit("the second look ended without an answer")
        a = json.loads(answer.read_text())
        try:
            self.ask("second_look", a["choice"], a["note"], a["start"], a["end"], a["title"],
                     date.fromisoformat(a["post_by"]) if a.get("post_by") else None, a.get("post_by_why"))
        except psycopg.errors.RaiseException as e:                # a clip already, or a restricted topic from where it may not come
            if e.diag.message_detail not in ("same_moment", "topic_source", "retired_type"):
                raise
            self.ask("second_look", "agree", f"{a['note']}\n(It stays here: {e.diag.message_primary})")


    def producer(self) -> None:
        """The Producer's main work on one video, in passes or alone (ADR-0016). Each pass's work is in the database as it goes."""
        if self.job["job"].get("card"):
            return self.decide_card()
        s, step = self.job["source"], self.job.get("pass") or "review"
        folder = server.home() / "producer" / f"source{s['id']}" / step
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        day = str(s["filmed_at"])[:10] if s.get("filmed_at") else None
        library = self.ask("find_footage", None, None, day) if day and step in ("match", "review") else []
        sources = self.sources(library)
        for f in library:
            for k in ("path", "content_hash", "origin"):
                del f[k]
        media.save(folder / "card.json", {"source": s["id"], "near": [0, float(s["duration_s"])], "footage": library, "sources": sources})
        media.save(folder / "job.json", {k: self.job.get(k) or [] for k in ("seen", "moments", "posted", "shelf")})
        left = [m for m in self.job["moments"] if m["left"]]
        kind = "alone" if step == "review" and not self.job["moments"] else step
        p = pack.load()
        kinds = "\n".join(f"- {k}: {v.get('about', '')}" + (f" Views: {', '.join(v['views'])}." if v.get("views") else "")
                          for k, v in p["kinds"].items())
        types = "\n".join(f"- {t['name']} (opener: {t['opener']}): {t['about']}" for t in self.job["types"])
        today = f"Today is {datetime.now():%A %Y-%m-%d}."          # to judge until when something makes sense
        done = "\n".join(f"The {k} pass: {v}" for k, v in self.job.get("passes", {}).items())
        task = "\n\n".join(x for x in [
            TASKS[kind],
            f"Video {s['id']}: {float(s['duration_s']):.0f} s, filmed {day or 'on a day not known'}.",
            today if step == "review" else "",
            f"Footage kinds:\n{kinds}" if step == "picture" else "",
            f"Video types:\n{types}" if step in ("words", "review") else "",
            f"What the passes before said:\n{done}" if done else "",
            f"{len(self.job['seen'])} things seen are saved: read them with the seen tool." if self.job["seen"] and step != "picture" else "",
            f"Saved so far by an earlier try: {len(self.job['seen'])} things seen, up to {max(float(x['end_s']) for x in self.job['seen']):.0f} s. "
            "Carry on from there." if self.job["seen"] and step == "picture" else "",
            f"{len(self.job['moments'])} moments are saved, {len(left)} of them still to decide: read them with the moments tool."
            if self.job["moments"] and step in ("match", "review", "words") else "",
        ] if x)
        self.claude(task, folder, "producer_tools", {"PDIR": str(folder), "PASS": step, "CARDS_TOKEN": os.environ["CARDS_TOKEN"]},
                    budget=min(BUDGET["producer"], round(REVIEW + MOMENT * len(left), 2)) if kind == "review" else None)

    def decide_card(self) -> None:
        """One clip that waits for the Producer: its redos are used up, or another agent could not go on (ADR-0023)."""
        c = next(x for x in self.job["cards"] if x["id"] == self.job["job"]["card"])
        v = c["version"]
        folder = self.folder(c["id"], v["version"]) / "producer"
        folder.mkdir(mode=0o700, exist_ok=True)
        media.save(folder / "card.json", {"source": c["source_id"], "near": [max(0, float(c["start_s"]) - NEAR), float(c["end_s"]) + NEAR],
                                          "sources": self.sources()})
        handed = folder.parent / "submit.json"
        doubts = json.loads(handed.read_text()).get("doubts") if handed.exists() else None
        said = self.job.get("admin_said")
        self.claude("\n".join(x for x in [
            f"One clip is waiting for you: card {c['id']}, version {v['version']}. Decide about this clip only.",
            f"Title idea: {c['label']}\nPoint: {c['point']}\nMoment: {c['start_s']} to {c['end_s']} seconds. Type: {c['type']}.",
            f"Hook line: {c['plan'].get('hook')}\nWhy someone stays: {c['plan'].get('stay')}",
            f"Why it waits: {c['stuck_reason']}" + (" Its redos are used up." if c["redo_limit_hit"] else ""),
            f"What the Editor said about it: {doubts}" if doubts else "",
            *(f"The admin was asked: {a['question']}\nThe admin said: {a['answer']}" for a in c["answers"] or []),
            f"The admin watched this version and said: {said}" if said else ""] if x),
            folder, "card_tools", {"PDIR": str(folder), "CARD": str(c["id"]), "VERSION": str(v["version"]), "CARDS_TOKEN": os.environ["CARDS_TOKEN"]},
            budget=BUDGET["producer.second_look"])

    def publisher(self) -> None:
        """What was approved, as posts: a dry run while posting is off (ADR-0018), else scheduled in Metricool (ADR-0020). Plain code, with the
        Publisher's own login."""
        c = self.card()
        v, token = c["version"], os.environ["CARDS_TOKEN"]
        with server.connect("cards_publisher") as con:
            on = con.execute("select posting_enabled from settings").fetchone()[0]
            approved = con.execute("""select proof from punches where card_id = %s and version = %s and step = 6 and result = 'pass'
                                       order by id desc limit 1""", [c["id"], v["version"]]).fetchone()[0]
            path, sha, link, size, wrong = Path(approved["clip_path"]), approved["video_sha256"], "", 0, []
            if path.exists() and media.sha256(path) != sha:
                wrong.append("the video file is not the one that was approved")
            else:
                try:                                              # the Mac copy goes once Drive has it (ADR-0022)
                    if path.exists():
                        size, link = path.stat().st_size, share.upload(c["id"], v["version"], path, sha)
                        con.execute("select clip_uploaded(%s, %s, %s)", [token, c["id"], v["version"]])
                    else:
                        link, size = share.there(c["id"], sha)
                    if not share.opens(link):
                        wrong.append("the Drive link doesn't open for everyone")
                except ValueError as e:
                    wrong.append(f"the video has no link: {e}")
            cfg = profile.load()["metricool"]
            zone = cfg.get("timezone", "UTC")
            posts = publisher.build(approved, link, float(v["duration_s"]), size, zone,
                                    datetime.now().astimezone(), wrong)
            if not on:
                con.execute("select dry_run(%s, %s, %s, %s, %s)", [token, c["id"], v["version"], Jsonb(posts), publisher.told(posts, zone)])
                return
            sent = dict(con.execute("select platform, state from posts where card_id = %s", [c["id"]]).fetchall())
            posts = {p: x for p, x in posts.items() if sent.get(p, "failed") == "failed"}      # one that failed only after a look that finds nothing
            faults = [f"{p.capitalize()}: {f}" for p, x in posts.items() for f in x["faults"]]
            if not cfg.get("brand"):
                faults.append("profile.json has no Metricool brand")
            fits = [p for p, x in posts.items() if not x["faults"]] if cfg.get("brand") else []
            if not faults:
                try:
                    account.ready()
                except ValueError as e:                           # nobody can post now, so it waits for the admin as a whole
                    faults, fits = [str(e)], []
            if faults:                                            # nothing goes out while something is wrong anywhere
                con.execute("select post_held(%s, %s, %s, %s, %s)", [token, c["id"], v["version"], "Not posted:\n" + "\n".join(faults), Jsonb(fits)])
                return

            def begin(p: str) -> None:
                if p in sent:
                    if (found := metricool.look(posts[p]["send"], cfg["brand"]))["matches"]:
                        raise ValueError("It is in Metricool's planner already, so look at it there")
                    con.execute("select post_absent(%s, %s, %s, %s, %s)", [token, c["id"], v["version"], p, Jsonb(found)])
                con.execute("select post_begin(%s, %s, %s, %s)", [token, c["id"], v["version"], p])
            told = publisher.send(
                posts, begin,
                lambda p, state, uuid, said: con.execute("select post_update(%s, %s, %s, %s, %s, %s, null, null, %s)",
                                                         [token, c["id"], v["version"], p, state, uuid, said]),
                cfg["brand"], self.folder(c["id"], v["version"]) / "posts")
            when = datetime.fromisoformat(approved["post_time"]).astimezone(ZoneInfo(zone))
            con.execute("select post_told(%s, %s, %s, %s)", [token, c["id"], v["version"], f"{c['label']}, {when:%a %d %b %H:%M}\n" + "\n".join(told)])

    def platform(self) -> None:
        """ADR-0021: which platform this clip is made for, before the Editor starts."""
        c = self.card()
        folder = self.folder(c["id"], c["version"])
        answer = folder / "platform.json"
        if not answer.exists():
            plan, f = c["plan"], media.store(self.job["source"]["content_hash"]) / "transcript.json"
            said = "\n".join(x[2] for x in (json.loads(f.read_text()) if f.exists() else []) if x[1] > float(c["start_s"]) and x[0] < float(c["end_s"]))
            before = Counter(self.job["made_for"])
            found = timing.summary(self.job["timing"], str(slots.zone()))
            t = [f"The clip: {c['label']}. Type: {c['type']}.", f"Its point: {c['point']}",
                 *(f"{name}: {plan[key]}" for name, key in (("Hook line", "hook"), ("Why someone stays", "stay"), ("A viewer asked", "question")) if plan.get(key)),
                 f"The moment, {float(c['end_s']) - float(c['start_s']):.0f} s before the cut:\n{said or 'nothing is said'}",
                 "Made for each platform lately: " + ", ".join(f"{p} {before[p]}" for p in profile.PLATFORMS),
                 "How clips did a week after posting, against the usual post of each platform: "
                 + json.dumps({k: found[k] for k in ("by_platform_and_type", "by_made_for")}, ensure_ascii=False)]
            self.claude("\n".join(t), folder, "platform_tools", {"ANSWER": str(answer)}, prompt="platform")
        if not answer.exists():
            sys.exit("no platform was chosen")
        a = json.loads(answer.read_text())
        self.ask("choose_platform", a["platform"], a["why"], a["how"])

    def strategist(self) -> None:
        """ADR-0015: the admin's waiting words, the clips behind them and the skills. One answer: a proposal or no change."""
        folder = server.home() / "strategist" / f"run{self.job['job']['run']}"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        answer = folder / "answer.json"
        if not answer.exists():
            media.save(folder / "job.json", {k: self.job[k] for k in ("feedback", "cards", "proposals", "timing")})
            words = "\n".join(f"#{f['id']} {f['kind']}" + (f" on card {f['card']} v{f['version']}" if f["card"] else "")
                              + (f" (a reply to proposal {f['proposal']})" if f["proposal"] else "") + ": " + json.dumps(f["words"], ensure_ascii=False)
                              for f in self.job["feedback"])
            clips = "\n".join(f"Card {c['card']} ({c['type']}, {c['status']}): {c['label']}. Versions: "
                              + ", ".join(str(v["version"]) for v in c["versions"] or []) for c in self.job["cards"]) or "none"
            past = "\n".join(f"Proposal {p['id']} ({p['state']}) to {p['skill']}: {p['why']}"
                             + (f" The admin replied: {json.dumps(p['replies'], ensure_ascii=False)}" if p["replies"] else "")
                             for p in self.job["proposals"]) or "none yet"
            self.claude(f"The admin's words that wait for you:\n{words}\n\nThe clips they are about:\n{clips}\n\nEarlier proposals:\n{past}",
                        folder, "strategist_tools", {"SDIR": str(folder)})
        if not answer.exists():
            sys.exit("the Strategist ended without an answer")
        a = json.loads(answer.read_text())
        self.ask("strategist_answer", a["why"], a["covers"], a["skill"], a["old_text"], a["new_text"])


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))         # so everything open is closed properly
    a = Agent()
    print(a.role, "run", a.job.get("job", {}).get("run"), flush=True)
    role = {"editor": a.editor, "checks": a.checks, "critic": a.critic, "producer.second_look": a.second_look, "strategist": a.strategist, "strategist.platform": a.platform, "publisher": a.publisher,
            **{f"producer{p}": a.producer for p in ("", ".picture", ".words", ".match")},
            "trial": lambda: trial.run(a)}.get(a.work)
    if role is None:
        sys.exit(f"the {a.work} is not built yet")
    try:
        role()
    except psycopg.errors.RaiseException as e:                    # ADR-0006
        a.refused(e)
    except runner.Paused as p:
        a.write_report(paused={"kind": p.kind, "reason": p.reason, "retry_at": p.retry_at})
        print(f"paused: {p.reason}", flush=True)
        sys.exit(PAUSED)
    a.write_report()


if __name__ == "__main__":
    main()

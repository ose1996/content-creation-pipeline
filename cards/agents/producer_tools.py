"""Tools for the Producer's work on one video (ADR-0016): one set for each pass, and for its main run, the review.

What a pass finds is saved in the database at once, so a run that is cut off carries on from it. The database says no to anything
that breaks a rule, and the refusal is told to the agent.
"""
from decimal import Decimal
import json
import os
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from cards.agents.mcp import NUMBER, TEXT, many, obj, serve
from cards.agents.source_tools import Look
from cards.db import server
from cards.media import clip

ANY = {"type": "object", "description": "a JSON object"}
STRETCH = {"start": NUMBER, "end": NUMBER}


class Producer(Look):
    def __init__(self, folder: Path):
        super().__init__(clip.Material(folder))
        self.job = json.loads((folder / "job.json").read_text())
        self.con = server.connect("cards_agent")

    def ask(self, function: str, *args):
        q = f"select {function}({', '.join(['%s'] * (len(args) + 1))})"
        try:
            fit = [Jsonb(a) if isinstance(a, (dict, list)) else (int(a) if a.is_integer() else Decimal(str(a))) if isinstance(a, float) else a
                   for a in args]                                  # the database takes exact numbers, and whole ones as numbers of things
            return self.con.execute(q, [os.environ["CARDS_TOKEN"], *fit]).fetchone()[0]
        except psycopg.errors.RaiseException as e:
            raise ValueError(e.diag.message_primary) from None

    def seen(self, start, end) -> str:
        rows = [x for x in self.job["seen"] if float(x["end_s"]) > float(start) and float(x["start_s"]) < float(end)]
        return "\n".join(f"{x['start_s']}-{x['end_s']} s {x['kind'] or ''} {x['view'] or ''}: {x['what']}"
                         + (f" People: {x['people']}." if x["people"] else "") + (f" Sound: {x['sound']}." if x["sound"] else "")
                         for x in rows) or "Nothing was saved there."

    def moments(self) -> str:
        return "\n".join(f"Moment {m['id']}{' (done)' if not m['left'] else ''}: {m['start_s']}-{m['end_s']} s, {m['label']}. Point: {m['point']}. "
                         f"{json.dumps(m['plan'], ensure_ascii=False)}"
                         + (f" Footage: {json.dumps(m['footage'], ensure_ascii=False)} ({m['match_note']})" if m["match_note"] else "")
                         for m in self.job["moments"]) or "No moments were saved."

    def footage(self, words=None) -> str:
        some = [f for f in self.m.card.get("footage", []) if not words or words.lower() in json.dumps(f).lower()]
        return "\n".join(f"footage {f['footage']} ({f['kind']}): {f['start_s']}-{f['end_s']} s, {f['view'] or ''} {f['label']}, "
                         f"filmed {f['filmed_on']}, used {f['times_used']} times" for f in some[:60]) or "No footage from this day fits."

    def posted(self, words=None) -> str:
        some = [p for p in self.job["posted"] if not words or words.lower() in json.dumps(p).lower()]
        return "\n".join(f"{p['on']} {p['platform']}: {p['title']}. {p['lesson'] or p['caption'] or ''}" for p in some[:80]) or "Nothing found."

    def shelf(self) -> str:
        return "\n".join(f"Shelf {h['id']} ({h['kind']}, {h['state']}): {h['start_s']}-{h['end_s']} s, {h['label']}. {h['reason']}"
                         for h in self.job["shelf"]) or "Nothing from this video is on the shelf."


def main() -> None:
    folder, step = Path(os.environ["PDIR"]), os.environ["PASS"]
    p = Producer(folder)
    look = [
        ("transcript", "Stored transcript between two times (seconds), up to 900 s at a time. Rough times.", obj(STRETCH), p.transcript),
        ("words", "Saved word times and sound stretches, up to 120 s at a time.", obj(STRETCH), p.words),
        ("frames", "Still frames, up to 24 times, as one sheet. source: another video's number, such as footage from the library.",
         obj({"times": many(NUMBER), "source": NUMBER}, ["times"]), p.frames)]
    done = ("done", "You have finished with the whole video. Ends the job.", obj({"note": TEXT}),
            lambda note: json.dumps(p.ask("pass_done", note)) + " You are done.")
    seen = ("seen", "What the picture pass saw between two times.", obj(STRETCH), p.seen)
    moments = ("moments", "The moments the words pass found, with footage from the match pass.", obj({}), p.moments)
    library = ("footage", "Library footage filmed the same day as this video. Optionally only what matches some words.", obj({"words": TEXT}, []), p.footage)
    if step == "picture":
        tools = [*look, ("save", "Save what is seen. Each item: start_s, end_s, what (what happens, plainly), and if it fits one: kind and view, "
                         "from the kinds given. Also people (who else is there) and sound (worth keeping or not).",
                         obj({"items": many(ANY)}), lambda items: f"saved {p.ask('see', items)}"), done]
    elif step == "words":
        tools = [*look, seen, ("posted", "What was already posted. Optionally only what matches some words.", obj({"words": TEXT}, []), p.posted),
                 ("shelf", "What from this video is already on the shelf.", obj({}), p.shelf),
                 ("save", "Save one moment. Keys: label, start_s, end_s, point, hook (the words said), stay (why someone stays), type, and as needed: "
                          "question, stretches, weak (what may be missing).", obj({"moment": ANY}), lambda moment: json.dumps(p.ask("propose", moment))),
                 done]
    elif step == "match":
        tools = [*look, seen, moments, library,
                 ("match", "Footage for one moment: a list of {start_s, end_s, use} for a stretch of this video, or {footage, use} from the "
                           "library (use: what it shows and where it goes); empty when nothing fits.",
                  obj({"moment": NUMBER, "footage": many(ANY), "note": TEXT}),
                  lambda moment, footage, note: json.dumps(p.ask("match_footage", moment, footage, note))), done]
    else:                                                         # the review: the main run, which alone makes cards
        def pick(label, start, end, point, why, type, plan, moment=None):
            given = next((m for m in p.job["moments"] if m["id"] == moment), None) if moment is not None else None
            if moment is not None and given is None:
                raise ValueError(f"there is no moment {moment}")
            if given and "footage" not in plan and "stretches" not in plan:          # what the match pass chose goes on to the Editor
                plan = {**plan, "footage": [f for f in given["footage"] if f.get("footage") is not None],
                        "stretches": [{"start_s": f["start_s"], "end_s": f["end_s"], "use": "picture", "note": f["use"]}
                                      for f in given["footage"] if f.get("footage") is None]}
                plan = {k: v for k, v in plan.items() if v != []}
            return json.dumps(p.ask("pick_moment", label, start, end, point, why, type, plan))
        tools = [*look, seen, moments, library,
                 ("posted", "What was already posted. Optionally only what matches some words.", obj({"words": TEXT}, []), p.posted),
                 ("shelf", "What from this video is already on the shelf.", obj({}), p.shelf),
                 ("pick", "Make a moment a card for the Editor. plan: hook, stay, and as needed question, opener, opener_why, stretches, footage, "
                          "post_by and post_by_why, and what the creator's notes ask for. "
                          "moment: its number, if it came from the words pass.",
                  obj({"label": TEXT, "start": NUMBER, "end": NUMBER, "point": TEXT, "why": TEXT, "type": TEXT, "plan": ANY, "moment": NUMBER},
                      ["label", "start", "end", "point", "why", "type", "plan"]), pick),
                 ("shelve", "Set a moment aside, or drop it (off_direction: true). Keys: label, start_s, end_s, reason, and for the shelf also tried, "
                            "rescue, point, type; kind: clip, live_audio or footage; use_by and use_by_why for what only makes sense until a day.",
                  obj({"item": ANY}), lambda item: json.dumps(p.ask("shelve", item))),
                 ("ask", "Ask the creator about something on the shelf that only they can settle. shelf: its number. question: one question that "
                         "can be understood without having seen the shelf, with what they said in the video and why you ask.",
                  obj({"shelf": NUMBER, "question": TEXT}), lambda shelf, question: json.dumps(p.ask("ask_shelf", float(shelf), question))),
                 ("done", "You have finished with the whole video. Ends the job.", obj({"note": TEXT}),
                  lambda note: json.dumps(p.ask("producer_done", note)) + " You are done.")]
    serve(tools, os.environ["WHO"])


if __name__ == "__main__":
    main()

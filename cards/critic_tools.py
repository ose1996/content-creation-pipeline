"""The Critic's only tools: the finished clip, its saved transcript and one verdict. It never sees who made it or how."""
import json
import os
from pathlib import Path

from . import clip, media
from .mcp import NUMBER, TEXT, many, obj, one_of, serve
from .sheet import sheet
from .source_tools import show, spans


def main() -> None:
    video, answer = Path(os.environ["CLIP"]), Path(os.environ["VERDICT"])
    j = clip.heard(video)
    first = answer.with_name("first15.json")                      # judged before the rest is seen, so the rest can't excuse it
    until = min(clip.FIRST, j["duration"])

    def opening() -> dict:
        look = sheet(video, [0.1, *(t for t in range(1, 16) if t < until - 0.1)])
        said = [w for w in j["words"] if w[0] < until]
        return {**look, "text": f"the first {until:.0f} s. words: {show(said)}\nstretches with sound: {spans([s for s in j['sound'] if s[0] < until])}\nframes {look['text']}"}

    def judge_opening(**v) -> str:
        if v["stranger"] == "scrolls_away" and not 0 <= v["at_seconds"] <= until:
            raise ValueError(f"name the second, from 0 to {until:.0f}")
        media.save(first, {**v, "at_seconds": v["at_seconds"] if v["stranger"] == "scrolls_away" else None})
        return "recorded. Now look at the whole clip."

    def opened() -> None:
        if not first.exists():
            raise ValueError("judge the opening first: opening, then judge_opening")

    def words() -> str:
        opened()
        return (f"{j['duration']:.2f} s. words (start-end word, ? = unsure):\n{show(j['words'])}\nstretches with sound above the background: "
                f"{spans(j['sound'])}\ncaptions as shown: {' '.join(w[2] for w in j['captions'])}")

    def view(times) -> dict:
        opened()
        return sheet(video, [min(float(t), j["duration"] - 0.05) for t in times])

    def verdict(**v) -> str:
        opened()
        v["opening"] = json.loads(first.read_text())
        # a tangent is a defect like any other: when it starts, what it is and what to cut
        starts = [t["from_seconds"] for t in v["tangents"]]
        v["defects"] = [d for d in v["defects"] if not (d["what"].lower().startswith("tangent") and any(abs(d["at_seconds"] - s) < 1 for s in starts))] + [{"at_seconds": t["from_seconds"], "what": f"Tangent: {t['what']}",
                                        "smallest_fix": f"Cut {t['from_seconds']} to {t['to_seconds']} s"} for t in v["tangents"]]
        if (v["result"] == "would_send_back") != bool(v["defects"]):
            raise ValueError("would_send_back needs at least one defect or tangent, and pass has none (use suggestions for the rest)")
        media.save(answer, v)
        return "recorded. You are done."

    score = {"type": "integer", "enum": [1, 2, 3, 4, 5]}
    serve([
        ("opening", "Start here: frames and words of the first 15 seconds alone.", obj({}), opening),
        ("judge_opening", "Your verdict on the first 15 seconds alone, as a stranger who has never heard of him. Advice only: it never decides the result. "
         "at_seconds: the second where a stranger would scroll away; 15 if they stay. why: what makes them leave or stay there, in one or two plain sentences.",
         obj({"stranger": one_of("stays", "scrolls_away"), "at_seconds": NUMBER, "why": TEXT}), judge_opening),
        ("words", "The finished clip's saved transcript: word times, sound stretches and the captions as shown. Made once from this exact file.", obj({}), words),
        ("view", "Still frames of the finished clip at up to 24 times.", obj({"times": many(NUMBER)}), view),
        ("verdict", "Your verdict. Ends the job. pass: ready. would_send_back: only for a real defect. Your verdict is advice; the clip is shown either way. "
         "Scores are notes and never decide the result.",
         obj({"one_idea_or_two_and_why": TEXT, "result": one_of("pass", "would_send_back"), "reason": TEXT,
              "tangents": {**many(obj({"from_seconds": NUMBER, "to_seconds": NUMBER, "what": TEXT})), "description": "parts that leave the story for another subject. Don't repeat them under defects. Empty if none"},
              "defects": many(obj({"at_seconds": NUMBER, "what": TEXT, "smallest_fix": TEXT})),
              "scores": obj({k: score for k in ("opens_strong", "one_point", "fits_brief", "captions", "ends_cleanly", "copy_matches")}),
              "suggestions": TEXT, "could_not_check": TEXT}), verdict)], os.environ["WHO"])


if __name__ == "__main__":
    main()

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

    def words() -> str:
        return (f"{j['duration']:.2f} s. words (start-end word, ? = unsure):\n{show(j['words'])}\nstretches with sound above the background: "
                f"{spans(j['sound'])}\ncaptions as shown: {' '.join(w[2] for w in j['captions'])}")

    def view(times) -> dict:
        return sheet(video, [min(float(t), j["duration"] - 0.05) for t in times])

    def verdict(**v) -> str:
        if (v["result"] == "would_send_back") != bool(v["defects"]):
            raise ValueError("would_send_back needs at least one defect, and pass has none (use suggestions for the rest)")
        media.save(answer, v)
        return "recorded. You are done."

    score = {"type": "integer", "enum": [1, 2, 3, 4, 5]}
    serve([
        ("words", "The finished clip's saved transcript: word times, sound stretches and the captions as shown. Made once from this exact file.", obj({}), words),
        ("view", "Still frames of the finished clip at up to 24 times.", obj({"times": many(NUMBER)}), view),
        ("verdict", "Your verdict. Ends the job. pass: ready. would_send_back: only for a real defect. Your verdict is advice; the clip is shown either way. "
         "Scores are notes and never decide the result.",
         obj({"first_15_seconds": TEXT, "one_idea_or_two_and_why": TEXT, "result": one_of("pass", "would_send_back"), "reason": TEXT,
              "defects": many(obj({"at_seconds": NUMBER, "what": TEXT, "smallest_fix": TEXT})),
              "scores": obj({k: score for k in ("opens_strong", "one_point", "fits_brief", "captions", "ends_cleanly", "copy_matches")}),
              "suggestions": TEXT, "could_not_check": TEXT}), verdict)], os.environ["WHO"])


if __name__ == "__main__":
    main()

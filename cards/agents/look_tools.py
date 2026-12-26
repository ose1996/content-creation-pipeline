"""Tools for the one second look at something the Producer set aside."""
import json
import os
from pathlib import Path

from cards.media import clip, media
from cards.agents.mcp import NUMBER, TEXT, many, obj, one_of, serve
from cards.agents.source_tools import Look


def main() -> None:
    folder = Path(os.environ["VDIR"])
    look = Look(clip.Material(folder))

    def answer(choice, note, start=None, end=None, title=None) -> str:
        if (start is None) != (end is None):
            raise ValueError("give both a start and an end, or neither")
        if start is not None:
            look.allowed(None, *clip.span(start, end, 1800))
        media.save(folder / "answer.json", {"choice": choice, "note": note, "start": start, "end": end, "title": title})
        return "recorded. You are done."

    stretch = {"start": NUMBER, "end": NUMBER}
    serve([
        ("transcript", "Stored transcript between two times (seconds). Rough times.", obj(stretch), look.transcript),
        ("words", "Saved word times and sound stretches, up to 120 s at a time.", obj(stretch), look.words),
        ("frames", "Still frames of the video, up to 24 times, as one sheet.", obj({"times": many(NUMBER)}), look.frames),
        ("answer", "Your answer. Ends the job. agree: it stays on the shelf. make: it is good enough to be edited; add a better start, end or title if you found one.",
         obj({"choice": one_of("agree", "make"), "note": TEXT, **stretch, "title": TEXT}, ["choice", "note"]), answer)], os.environ["WHO"])


if __name__ == "__main__":
    main()

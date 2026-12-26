"""The labeler's only tools: look at the pictures of one new video, and say what is in it."""
import json
import os
from pathlib import Path

from cards.creator import pack
from cards.media import clip, media
from cards.agents.mcp import NUMBER, TEXT, many, obj, one_of, serve
from cards.media.sheet import sheet
from cards.agents.source_tools import Look

def faults(rows: list, length: float, photo: bool) -> list[str]:
    kinds = pack.load()["kinds"]
    out = [] if 1 <= len(rows) <= 20 else ["give 1 to 20 stretches"]
    for i, r in enumerate(rows, 1):
        if not 0 <= r["start"] < r["end"] <= length + 0.05 or r["end"] - r["start"] < min(1, length):
            out.append(f"stretch {i}: start and end lie between 0 and {length:.1f} s, a second or more apart")
        if not r["label"].strip():
            out.append(f"stretch {i} has no label")
        views = kinds.get(r["kind"], {}).get("views")
        if r["kind"] not in kinds:
            out.append(f"stretch {i}: the kind is one of {', '.join(kinds)}")
        elif views and r.get("view") not in views:
            out.append(f"stretch {i}: say which view it is: {', '.join(views)}")
        elif not views and r.get("view"):
            out.append(f"stretch {i}: {r['kind']} footage has no view")
    if photo and (len(rows) != 1 or rows[0]["start"] > 0 or rows[0]["end"] < length - 0.05):
        out.append(f"this is a photo: one stretch, 0 to {length:g}")
    ordered = sorted(rows, key=lambda r: r["start"])
    out += [f"the stretches at {a['start']} and {b['start']} s overlap" for a, b in zip(ordered, ordered[1:]) if b["start"] < a["end"] - 0.05]
    return out


def main() -> None:
    folder = Path(os.environ["VDIR"])
    look = Look(clip.Material(folder))
    card = look.m.card

    def frames(times) -> dict:                                   # few pictures are shown large: a grip or a second arm is lost in a small one
        return sheet(look.allowed(None, min(map(float, times)), max(map(float, times)))["path"], times, 380 if len(times) <= 8 else 190)

    def answer(stretches) -> str:
        if (wrong := faults(stretches, card["near"][1], card["photo"])):
            raise ValueError("; ".join(wrong))
        media.save(folder / "answer.json", stretches)
        return "recorded. You are done."

    kinds = pack.load()["kinds"]
    views = sorted({v for k in kinds.values() for v in k.get("views") or []})
    row = obj({"kind": one_of(*kinds), "start": NUMBER, "end": NUMBER, "label": TEXT, **({"view": one_of(*views)} if views else {}), "outfit": TEXT,
               "others": TEXT, "question": TEXT},
              ["kind", "start", "end", "label", "outfit", "others"])
    serve([("frames", "Still frames of the video, up to 24 times (seconds), as one sheet. Up to 8 come twice as large.", obj({"times": many(NUMBER)}), frames),
           ("answer", "Everything usable in this video. Ends the job.", obj({"stretches": many(row)}), answer)], os.environ["WHO"])


if __name__ == "__main__":
    main()

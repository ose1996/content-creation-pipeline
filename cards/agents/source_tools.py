"""Tools for looking into the original videos, used by the Editor and by the second look. They only read saved work."""
import json
from pathlib import Path

from cards.media import clip, media
from cards.media.sheet import sheet


def show(words: list) -> str:
    return " ".join(f"{w[0]:.2f}-{w[1]:.2f} {w[2]}{'?' if w[3] < 0.4 else ''} |" for w in words) or "(no words)"


def spans(sound: list) -> str:
    return " ".join(f"{a:.2f}-{b:.2f}" for a, b in sound) or "(none)"


class Look:
    def __init__(self, material: clip.Material):
        self.m = material

    def allowed(self, source, a: float, b: float) -> dict:
        """An agent works near its own moment and with what it was given. Looking for other moments is the Producer's job."""
        card, source = self.m.card, int(source or self.m.card["source"])
        ranges = [card["near"]] if source == card["source"] else []
        ranges += [[x["start_s"] - 30, x["end_s"] + 30] for x in card.get("stretches", []) if x["source"] == source]
        ranges += [[x["start_s"], x["end_s"]] for x in [*card.get("physique", []), *card.get("footage", [])] if x["source"] == source]
        if not any(lo - 0.05 <= a and b <= hi + 0.05 for lo, hi in ranges):
            raise ValueError(f"source {source} may be used here: " + ("; ".join(f"{max(0, lo):.1f} to {hi:.1f}" for lo, hi in ranges) or "not at all"))
        return self.m.video(source)

    def transcript(self, start, end, source=None) -> str:
        a, b = clip.span(start, end, 900)
        f = media.store(self.allowed(source, a, b)["sha256"]) / "transcript.json"
        said = json.loads(Path(f).read_text()) if f.exists() else []
        return "\n".join(f"{x[0]:.0f}-{x[1]:.0f} {x[2]}" for x in said if x[1] > a and x[0] < b) or "(no words)"

    def words(self, start, end, source=None) -> str:
        a, b = clip.span(start, end, 120)
        w = clip.words(self.allowed(source, a, b), a, b)
        return ("words (start-end word, ? = unsure):\n" + show([x for x in w["words"] if a <= x[0] < b])
                + "\nstretches with sound above the background: " + spans([x for x in w["sound"] if x[1] > a and x[0] < b]))

    def frames(self, times, source=None) -> dict:
        return sheet(self.allowed(source, min(map(float, times)), max(map(float, times)))["path"], times)

"""The one tool of the Strategist's platform pass: which platform a clip is made for (ADR-0021)."""
import os
from pathlib import Path

from cards.agents.mcp import TEXT, obj, one_of, serve
from cards.creator import profile
from cards.media import media


def main() -> None:
    out = Path(os.environ["ANSWER"])

    def answer(platform, why, how) -> str:
        if not why.strip() or not how.strip():
            raise ValueError("say why this platform, and how the edit should suit it")
        media.save(out, {"platform": platform, "why": why, "how": how})
        return "recorded. You are done."
    serve([("answer", "platform: the one this clip is made for. why: one plain sentence, for the admin. how: at most four short sentences for the "
            "Editor on the opening, pace and title. How long it runs and which parts stay is up to the Editor.", obj({"platform": one_of(*profile.PLATFORMS), "why": TEXT, "how": TEXT}), answer)],
          os.environ["WHO"])


if __name__ == "__main__":
    main()

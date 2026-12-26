"""The one tool of the look for an earlier post with the same lesson (ADR-0019)."""
import os
from pathlib import Path

from cards.agents.mcp import TEXT, obj, serve
from cards.media import media


def main() -> None:
    out, many = Path(os.environ["ANSWER"]), int(os.environ["MANY"])

    def answer(number, why) -> str:
        if not 0 <= number <= many:
            raise ValueError(f"number is 1 to {many}, or 0 for none")
        media.save(out, {"number": number, "why": why})
        return "recorded. You are done."
    serve([("answer", "number: the earlier one with the same lesson, or 0 when there is none. why: one plain sentence.",
            obj({"number": {"type": "integer"}, "why": TEXT}), answer)], os.environ["WHO"])


if __name__ == "__main__":
    main()

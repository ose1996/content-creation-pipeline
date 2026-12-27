"""Tools for the Producer when one clip waits for its decision (ADR-0023)."""
import json
import os
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from cards.agents.mcp import NUMBER, TEXT, many, obj, one_of, serve
from cards.agents.source_tools import Look
from cards.db import server
from cards.media import clip


def main() -> None:
    look, con = Look(clip.Material(Path(os.environ["PDIR"]))), server.connect("cards_agent")
    token, card, version = os.environ["CARDS_TOKEN"], int(os.environ["CARD"]), int(os.environ["VERSION"])

    def call(q: str, *args) -> str:
        try:
            return json.dumps(con.execute(q, args).fetchone()[0]) + " You are done."
        except psycopg.errors.RaiseException as e:
            raise ValueError(e.diag.message_primary) from None

    def decide(choice, reason, tried="", rescue="") -> str:
        if choice == "ask":
            return call("select ask(%s, %s, %s, %s)", token, card, version, reason)
        if choice == "shelve":
            return call("select shelve(%s, %s, %s)", token, Jsonb({"reason": reason, "tried": tried, "rescue": rescue}), card)
        return call("select producer_decide(%s, %s, %s, %s)", token, card, choice, reason)

    stretch = {"start": NUMBER, "end": NUMBER}
    serve([
        ("transcript", "Stored transcript of the original video between two times (seconds). Rough times.", obj(stretch), look.transcript),
        ("words", "Saved word times and sound stretches of the original, up to 120 s at a time.", obj(stretch), look.words),
        ("frames", "Still frames of the original, up to 24 times, as one sheet.", obj({"times": many(NUMBER)}), look.frames),
        ("decide", "Your decision about this clip. Ends the job. send: it goes to the admin for approval. ask: the admin watches it and answers; "
                   "reason is then your question to them. shelve: set aside, with tried and rescue. drop: it is not worth making. resolve: the "
                   "agent that stopped goes on, with your reason as its answer.",
         obj({"choice": one_of("send", "ask", "shelve", "drop", "resolve"), "reason": TEXT, "tried": TEXT, "rescue": TEXT}, ["choice", "reason"]), decide)],
          os.environ["WHO"])


if __name__ == "__main__":
    main()

"""Tools for the Strategist: read the skills and the clips behind the admin's words, then answer once (ADR-0015)."""
import json
import os
from pathlib import Path

from cards.agents import timing
from cards.agents.mcp import TEXT, many, obj, serve
from cards.creator import skillbook, slots
from cards.db import server
from cards.media import media

FILES = ("edit.json", "submit.json", "checks.json", "verdict.json", "first15.json")
MOST = 1500                                       # characters a change may add: the smallest change, never a new section


def main() -> None:
    folder = Path(os.environ["SDIR"])
    job = json.loads((folder / "job.json").read_text())
    book = skillbook.editable()

    def skills() -> str:
        return json.dumps([{"name": n, "roles": s["roles"], "version": skillbook.label(s["path"].read_text())} for n, s in sorted(book.items())])

    def skill(name) -> str:
        if name not in book:
            raise ValueError(f"no such skill; these can change: {', '.join(sorted(book))}")
        return book[name]["path"].read_text()

    def clip(card, version) -> str:
        if int(card) not in {c["card"] for c in job["cards"]}:
            raise ValueError("only the clips behind the waiting feedback can be opened")
        where = server.home() / "clips" / f"card{int(card)}" / f"v{int(version)}"
        if not where.is_dir():
            raise ValueError(f"card {card} has no version {version}")
        out = {f: json.loads((where / f).read_text()) for f in FILES if (where / f).exists()}
        tasks = sorted(where.glob("editor-*.task.txt"))
        if tasks:
            out["editor_task"] = tasks[-1].read_text()           # what the Editor was asked, with the redo note
        return json.dumps(out, ensure_ascii=False)[:40000]

    def times() -> str:
        return json.dumps(timing.summary(job.get("timing") or [], str(slots.zone())), ensure_ascii=False)[:40000]

    def answer(why, covers, skill=None, old_text=None, new_text=None) -> str:
        waiting = {f["id"] for f in job["feedback"]}
        if not covers or not set(covers) <= waiting:
            raise ValueError(f"covers lists the feedback this answers, from: {sorted(waiting)}")
        if skill is not None:
            if skill not in book:
                raise ValueError(f"no such skill; these can change: {', '.join(sorted(book))}")
            if not new_text or new_text == old_text:
                raise ValueError("a proposal changes the wording: give new_text")
            if len(new_text) - len(old_text or "") > MOST:
                raise ValueError(f"that adds more than {MOST} characters. Make the smallest change; prefer replacing or removing a line")
            after = skillbook.changed(book[skill]["path"].read_text(), old_text or "", new_text)    # refuses wording that isn't there once
            if skill == slots.NAME:
                slots.read(after)
        media.save(folder / "answer.json", {"why": why, "covers": covers, "skill": skill, "old_text": old_text, "new_text": new_text})
        return "recorded. You are done."

    serve([
        ("skills", "The skills you may change, with the roles that use them and their versions.", obj({}), skills),
        ("skill", "One skill's whole text.", obj({"name": TEXT}), skill),
        ("clip", "What one version of a clip was made from: the edit plan, the Editor's handover and task, the checks and the Critic's verdict.",
         obj({"card": {"type": "integer"}, "version": {"type": "integer"}}), clip),
        ("timing", "How posts did by time of day, by day and by kind of clip, a week after they went up.", obj({}), times),
        ("answer", "Your one answer. Ends the job. With skill, old_text and new_text it proposes a change: old_text is quoted exactly "
                   "from the skill (empty adds new_text at the end). Without them it says no change, and why says what is missing.",
         obj({"why": TEXT, "covers": many({"type": "integer"}), "skill": TEXT, "old_text": TEXT, "new_text": TEXT}, ["why", "covers"]), answer),
    ], os.environ["WHO"])


if __name__ == "__main__":
    main()

# ADR-0016: The Producer finds moments in passes, and only its review makes cards

**TL;DR:** The Producer's work on a video can come in passes, each its own run: picture (what is seen), words (every moment that could
be a clip), match (footage from the same day for each), then the review, its main run, which alone makes cards, sets moments aside or
drops them. Each pass is switched on by name; with none, the main run does everything alone, as before.

**Status:** accepted, 2026-12-26. It builds on ADR-0010 (the second look is a pass of the Producer).

**Context.** One run that reads an hour-long video, looks at its picture, finds the moments, finds footage for them and judges them all
does each of those things less well, and leaves nothing behind when it stops. The admin's verdicts showed moments the words alone
miss (footage that shows what is said) and weak moments kept or good ones lost.

**Decision.**
- Passes of the one Producer role, in this order, each switched on in `agents.json` (`"passes": ["picture", "words", "match", "review",
  "second_look"]`); `review` is the main run. Without `passes` the role is its main run and the second look, as before.
- Each pass saves its work in the database as it goes (`seen`, `candidates`) and ends with `pass_done`; the same event then goes on to
  the next pass that is on, without counting as an attempt. A pass that ends without saying it is done is tried again, then the admin is told.
- Picture saves what is seen with times, in the pack's kinds and views; the Editor reads it too. Words saves moments, also weak ones, and
  can't drop or shelve. Match gives each moment footage from the same day: a stretch of the same video, or library footage filmed that
  day; the database refuses any other day. The review sees all of it and decides each moment: the database refuses `producer_done`
  while one is left. The footage it chose goes on to the Editor, first in its list.
- What a good moment is lives only in the role prompt and the creator's pack and skills: nothing creator-specific in code.
- `cards produce` on a video starts its passes again.

**Consequences.** Each pass is smaller and can be judged on its own, and a run that stops leaves its work for the next try. A video costs
more runs. A video without a filming day has no library footage that counts as the same day; only its own picture can be matched.

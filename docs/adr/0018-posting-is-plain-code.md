# ADR-0018: Posting is plain code, tried as a dry run, at times the results can change

**TL;DR:** The Publisher is code, not AI: it takes exactly what the admin approved and builds each platform's post. While posting is off it only
keeps a dry run, in its own table, and shows it to the admin. Post times are picked by code from a small settings file. The Strategist may
propose a change to that file when results show one; only the admin's yes writes it.

**Status:** accepted, 2026-12-26. It builds on ADR-0001 (posting is off in the database), ADR-0003 (plain code where no judgment is needed) and
ADR-0015 (the Strategist). Sending is not built.

**Context.** After an approval nothing is left to judge: words, video, platforms and time are fixed. A model there could only change something
the admin already approved. Before anything is really posted, the admin should see what would be. Which time and day suit which kind of clip is
not known: earlier posts nearly all went out at the same hours, and their numbers were read at different ages.

**Decision.**
- `cards/agents/publisher.py` builds what each platform would be given from the approval's own record, word for word. It checks the file's
  hash, that the link opens for anyone, each platform's limits and that the time is still to come.
- With posting off, the result goes into `dry_runs` and one message. Never into `posts`: a dry run can't be mistaken for a post, and the
  database refuses one while posting is on. An approval gets one dry run; a new approval gets a new one.
- `cards/creator/slots.py` picks the next free time from `posting.json`: a few times a day, a most per day, a least distance between two posts,
  and days or times for one video type if set. The time used least comes first, so times can be compared. The admin can name another time.
- Results are compared fairly: views a week after posting, against the middle post of the same platform (`cards/agents/timing.py`). After 40 more
  clips are a week old, the database asks the Strategist to look. It answers like it answers the admin's words: a proposal or no change.
- A change of times isn't tried in a copy, because old clips can't show it. It keeps the rest of ADR-0015: the admin's yes, old version kept,
  roll back.

**Consequences.** Learning needs weeks: numbers must be read daily, and posts must be linked to their clip before the kind of clip is known.
Code can't tell that two clips are about the same thing, so the admin is told what goes out just before and after. Platform limits are written
in the code with the day they were read, and can go out of date.

# ADR-0019: One place a day for what draws people, and a wait before the same lesson again

**TL;DR:** A creator can name a footage kind that must be posted every day; code keeps one place a day for it. A clip whose lesson was posted, or
is planned, less than a set number of days before waits until they are over. A small model finds the earlier one; code does the rest.

**Status:** accepted, 2026-12-26. It builds on ADR-0018 and settles what its consequences left open: two clips about the same thing.

**Context.** Some kinds of clips draw far more people, and are fewer than the rest, so a first-come schedule uses them up in a few days and then
has none. The Producer compares a moment with old posts, but not with clips that are approved and not out yet, and not by how long ago.

**Decision.**
- `daily` in `posting.json` names a footage kind of the pack. A clip that shows it goes to the first day without one; other clips leave its place
  free. A day without such a clip posts one less, and the admin is told which days miss one.
- `same_lesson_days` turns on the look for the same lesson. It runs inside the Critic's run, after the verdict and apart from it, with its own
  prompt (`agents/repeats.md`) and one tool. The verdict never depends on it.
- The clip is held, not dropped: its post time is the first free one after the wait. The admin sees the earlier one with the clip and can name
  another time.

**Consequences.** One more small model call per clip. It sees titles and captions only, so a repeat that no caption shows is missed. The place
kept free costs reach on days when the kind runs out; filming more of it is the fix.

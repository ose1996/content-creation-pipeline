# ADR-0021: A clip is made for one platform and posted on all of them

**TL;DR:** Every clip goes to every platform, but its edit is made to do well on one. The Strategist chooses which, before the Editor starts, from
a strategy the admin approved and from results. Every platform gets its own copy, and words on screen stay clear of every app's buttons.

**Status:** accepted, 2026-12-26. It builds on ADR-0015 (the Strategist) and ADR-0018 (results compared per platform).

**Context.** One edit and nearly one caption went to all platforms, so nothing was made for how people watch on any of them. An edit per platform
would cost four times as much and need four approvals. The platforms also differ in where their buttons cover the picture.

**Decision.**
- The Strategist gets a second pass, `platform`. It runs for each new card before the Editor and saves `made_for`, `made_for_why` and
  `made_for_how` in the card's plan. The Editor is told; the admin sees the choice with the clip. The other platforms get the same video.
- What works on which platform is a private skill, read by this pass and by the Editor, and changed like any other: a proposal, a trial, the
  admin's yes. The engine holds no opinion about a platform.
- The review after every 40 week-old clips also shows how clips did by the platform they were made for, so the strategy is held to its results.
- A choice that can't be made never stops a clip: after two failed tries it is made without one.
- No platform's copy is taken from another's by default. `copy_from` in the profile stays for a creator who wants that.
- Title, subheader and captions keep inside the area no app covers: 288 px from the top, 160 px from both sides, two lines of captions at most.

**Consequences.** One more small model call per clip. A clip made for one platform may do a little worse on the others; that is meant. Whether the
choice helps shows only after weeks of posts. The covered areas are the platforms' present ones and are written in the code.

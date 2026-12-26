# ADR-0004: Each job has one owner, and no work is done twice

**TL;DR:** Every step has one owner, the database refuses anyone else, finished work is kept and passed on, and a redo must change something.

**Status:** accepted, 2026-12-24

**Context.** Agents that redo each other's work waste money and contradict each other.

**Decision.** Every step belongs to one actor (`steps.actor`), and the database refuses a punch from anyone else. Finished work is saved on the
card and passed on, not made again: one transcript and one set of word times per video, a run that is cut off carries on from what it
saved. A redo must change the video, the copy or the edit plan. A moment is never picked twice from the same video.

**Consequences.** A crash costs only the unfinished part. A redo that changes nothing is refused, with the reason given to the agent.

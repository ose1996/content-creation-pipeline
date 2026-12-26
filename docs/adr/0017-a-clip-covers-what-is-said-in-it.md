# ADR-0017: A clip covers what is said in it, and the review's limit grows with its moments

**TL;DR:** Two clips are the same moment only when they share more than half of what is said in the shorter one, not when the outer start
and end of one happen to run over the other. The Producer's review gets a cost limit that grows with the number of moments it has to decide.

**Status:** accepted, 2026-12-26. It refines ADR-0008 (no double moments) and ADR-0016 (passes).

**Context.** A clip can be made of lines that are minutes apart. Its start and end then span everything between them, so another moment in
there was refused as a double, and could count as decided without anybody looking at it. The review also had one fixed limit, which was
enough for about 28 moments; a longer video was cut off with moments left.

**Decision.**
- What a clip covers is its stretches with voice in its own video; without any, its start to its end. Footage used only as picture covers
  nothing.
- A moment is refused as a double when both hold: the spans share more than half of the shorter one, as before, and so do the words. The
  rule can only refuse less than before.
- A moment is decided when a card says something in it, a card uses a stretch of it, or the shelf holds it.
- The review's limit is a fixed start plus an amount for each moment left, never more than the limit of a Producer working alone.

**Consequences.** Two clips may come from the same talk when they use different lines of it. A video with many moments may cost more; one
with few costs the same.

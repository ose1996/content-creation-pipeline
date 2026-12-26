# ADR-0010: A second look is a pass of the Producer, not an agent of its own

**TL;DR:** The Producer reads a video, then goes back over what it set aside and argues for each one in a second pass. One agent fewer, one
owner for which moments become clips.

**Status:** accepted, 2026-12-26

**Context.** The second look was its own agent with its own prompt, tools and runs, but its question (is there an honest clip in this moment
after all?) is the Producer's question asked again. Two agents owning one decision went against ADR-0004.

**Decision.** The Producer works in passes. After it has covered a video, it takes each moment it set aside, with what it tried, and argues
for it with fresh eyes: a different start or end, a smaller point, a title built on what is really said. It makes the clip or agrees and
says what is missing. The shelf and its rules stay as they are.

**Consequences.** The second look's role, prompt and tools go away; its instructions become the Producer's second pass. Old runs keep their
role in history.

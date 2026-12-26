# ADR-0003: The listener has no AI in it

**TL;DR:** Starting, stopping, retrying, checking, rendering, uploading, posting and Telegram are plain code. AI runs only inside an agent's own job.

**Status:** accepted, 2026-12-24

**Context.** Something has to start agents, stop them and decide what happens after a failure. If that were an agent, its mistakes would be
the hardest to see.

**Decision.** The listener, the checks, rendering, uploads, posting and Telegram's buttons are plain code. The database is the queue: what to
start comes from the card as it is now, not from an event. AI is used only inside an agent's run.

**Consequences.** Scheduling, retries and limits behave the same way every time and are covered by tests.

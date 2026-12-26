# ADR-0005: One render at a time, under a lock the renderer owns

**TL;DR:** Agents may work side by side, but only one renders at a time, under a lock it took itself, and never on a nearly full disk.

**Status:** accepted, 2026-12-24

**Context.** Renders are heavy, the Mac also runs the older pipeline, and the disk fills up.

**Decision.** Several agents may work at once (`max_runs` in `agents.json`), but only one renders. A render waits for the render lock, records who holds it, and
releases only a lock it took; nobody removes another process's lock. Waiting is not counted against a run's time. A role that renders isn't started with
less than 16 GB free, and rendering stops below 15 GB.

**Consequences.** Renders queue instead of competing, and a stuck lock is a question for the admin, never something an agent clears.

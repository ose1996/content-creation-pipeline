# ADR-0002: The database is the only source of truth

**TL;DR:** Everything the system knows is in its own database. Files are referred to from it, history is only ever added to, and no other system's data is written.

**Status:** accepted, 2026-12-24

**Context.** The older pipeline kept state in Notion, files and logs, and they disagreed.

**Decision.** Every card, step, decision, run and event is in the system's own PostgreSQL database. Each step is punched with proof; punches,
reversals, events and briefs are append-only. Files on disk (clips, conversation logs) are referred to from the database, never the other
way round. The system never writes to the older pipeline's data, Notion or Obsidian.

**Consequences.** What happened is always answerable from one place. Fixing history means a new row, never an edit.

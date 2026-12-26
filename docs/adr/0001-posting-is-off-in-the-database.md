# ADR-0001: Posting is off in the database itself

**TL;DR:** Posting is off unless the admin turns it on by hand in the database; no agent, login or function can turn it on.

**Status:** accepted, 2026-12-24

**Context.** Agents run without anyone watching. A setting in a file or a flag in code can be changed by mistake, by an agent or by a bad merge.

**Decision.** `settings.posting_enabled` and `settings.critic_may_send_back` live in the database. No login and no function can change them;
the admin changes them by hand, on purpose. While posting is off, no post can be started.

**Consequences.** Turning posting on is a deliberate step outside the system. Tests check that no login can change either setting.

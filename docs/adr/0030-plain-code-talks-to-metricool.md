# ADR-0030: Plain code talks to Metricool

**TL;DR.** No model sits between us and Metricool any more. The admin signs in once in the browser, and code makes every call itself. A failed post
can be sent again after a look in the planner that finds nothing.

**Context.** Claude Code held the login, so a small model relayed one fixed call (ADR-0018). On 2026-12-27 it answered "done" three times without
making the call, and three approved posts were never sent. Nothing tried again, although it was certain that nothing had gone out.

**Decision.** `cards metricool connect` signs in with OAuth (a code with PKCE, handed back to this Mac). `cards/media/account.py` keeps the login in
`metricool.json`, readable by this user only and left out of backups, renews it, and calls Metricool's own server. The numbers are read the same way.
It tells apart what was not sent, what was refused and what is unclear. Only what was certainly not sent is tried again by itself.

When Metricool can't be used at all, the clip is held as a whole and the admin gets Try again. `cards retry-post` looks in the planner a day around
the time, and sends the failed platforms only when no post for that platform with the same words or time is there.

**Consequences.** Posting and reading numbers cost nothing. If the login ends, the admin signs in again. Replaces the relay in ADR-0018 and ADR-0020; their checks stay.

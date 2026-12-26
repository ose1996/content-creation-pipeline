# ADR-0014: Code is in folders by what it serves

**TL;DR:** `db` (the database), `runtime` (what keeps work going), `agents` (running agents and their tools), `media` (clips, Drive),
`creator` (profile and pack) and `interfaces` (terminal and Telegram).

**Status:** accepted, 2026-12-26

**Context.** About 25 modules sat side by side in one folder.

**Decision.** `cards/db`: server, backup, migrations, functions, logins. `cards/runtime`: listener, launcher, service, processes, chores.
`cards/agents`: the agent job, the runner and providers, the tool servers for each role. `cards/media`: media, clips, sheets, Drive,
sharing, results. `cards/creator`: profile and pack. `cards/interfaces`: the terminal and Telegram. Entry points stay
`python -m cards.<folder>.<module>` and the `bin/cards` command.

**Consequences.** A module that serves two folders is split, or lives where its main caller is.

# ADR-0035: The bot listens while it sends

**TL;DR.** The Telegram bot uploads and sends clips in one thread and listens in another, so a button is answered at once.

**Context.** The bot did one thing at a time. While a clip was uploaded to Drive, for a minute or more, a press got no answer. On 2026-12-28 two
approvals pressed during a restart and an upload never reached the database.

**Decision.** Sending has its own thread and database connection, and goes on after any error. A press is acknowledged first, then carried out, also when it is
too old to acknowledge. Each press is written to the log.

**Consequences.** Both threads use the same token; only one asks for updates, as Telegram requires. While the bot is restarted, presses still wait a few seconds.

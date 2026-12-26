# ADR-0013: Agents run through one runner, with a provider and model chosen per role

**TL;DR:** The code that runs an agent doesn't know which company's model it uses. A provider adapter does; each role's provider and model
are set in the database. Claude Code is the first adapter.

**Status:** accepted, 2026-12-26

**Context.** The runner was written for Claude Code: its command line, its output and its pauses. Another provider would have meant
rewriting the agent code.

**Decision.**
- A runner takes a task, a role's prompt, its tools, a model and a budget, and returns how it ended, the model that answered, tokens, cost
  and turns, or a pause (ADR-0006).
- A provider adapter (`cards/agents/providers/`) does this for one provider. The model that answers must be the one that was asked for.
- `role_models` holds the provider with the model for each role; only the admin changes them. Every call is logged the same way whatever the
  provider.

**Consequences.** Adding a provider is one adapter and its tests. Roles can use different providers.

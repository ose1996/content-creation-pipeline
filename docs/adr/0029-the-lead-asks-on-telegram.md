# ADR-0029: The lead asks on Telegram

**TL;DR.** What the lead needs to know from the admin is asked on Telegram, with Yes, No and Answer. The answer is only saved; the lead reads it.

**Context.** The admin answers on Telegram and not in the lead's own session. The bot could only ask about a moment on the shelf, and an answer to
that sends the Producer to work on it.

**Decision.** A message of the kind `lead` holds a question about the system itself. `cards question "..."` sends one, and `cards question` shows the
last answers. An answer emits no event, so no agent acts on it.

**Consequences.** Nothing happens until the lead has read the answer. Each question has to make sense by itself, without the lead's session.

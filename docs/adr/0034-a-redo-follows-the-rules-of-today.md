# ADR-0034: A redo follows the rules of today

**TL;DR.** Every redo by the admin also holds the rest of the clip against the rules as they are now. "Update to my rules" on Telegram does only that, with no
words to type, and may find that nothing has to change.

**Context.** Rules change while clips wait. The Editor was told to change only what the note asked and keep the rest, so the admin had to spell out rules
that were already written down.

**Decision.**
- The Editor's task for a redo by the admin: first what was asked, then hold the rest against the skill and the notes as they are now. The note goes before a
  rule. A redo by the automatic checks still changes only what failed.
- "Update to my rules" is a redo with `rules` in its proof. It is not the admin's words, so it is not kept as feedback, and it does not count as a clip
  sent back when a skill change or the Critic is judged.
- If the clip already keeps to the rules, the Editor says so with `already_right`. The last version's video and copy go on through the checks and the
  Critic. This is the one case where a version may be the same as the one before it.
- The clip message says what changed.

**Consequences.** A redo may change more than was asked, and the message says what. A changed rule still reaches a waiting clip only when it is sent back.

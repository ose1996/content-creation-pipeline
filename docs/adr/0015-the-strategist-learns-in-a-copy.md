# ADR-0015: The Strategist proposes one skill change at a time, tried in a copy of the system

**TL;DR:** The admin's words are kept as said. The Strategist turns them into the smallest change to one skill, or into no change. Code tries
the change in a throwaway copy of the whole system, and the skill changes only when the admin says yes; the old version is always kept.

**Status:** accepted, 2026-12-26. It carries out ADR-0007.

**Context.** ADR-0007 says skills change only through a tested proposal the admin approves. That needs the admin's words kept exactly,
an agent that reads them against the clips and the skills, a test that can't touch real cards, and a way back.

**Decision.**
- Feedback: the words with a redo or a drop, a reply to a proposal, and anything the admin says that answers no message (a rule) are kept
  word for word in `feedback`, by the database, whichever way the admin said them (Telegram or the CLI).
- One Strategist run takes all the waiting feedback and answers once: a proposal (one skill, the old wording quoted exactly, the new
  wording, why, what it covers) or no change, with the reason, which the admin is told. Its tools refuse an unknown skill, wording that is
  not in it exactly once, and a change that adds more than 1,500 characters. It may change the private skills and the pack's notes,
  never the roles' prompts in `agents/`, which are code.
- One proposal at a time: new feedback waits until the admin has decided.
- The trial is code, not AI. It dumps the database and the private files, restores them into a new folder with its own server, puts the
  new wording in, takes each clip behind the words back to the version they were about and gives it the same words again, and edits a
  few approved clips again. A listener of its own runs only the Editor, the checks and the Critic there, as they are set in the real
  `agents.json`. The old side is what really happened. It stops when every clip is done, at the proposal's dollar limit
  (`settings.proposal_usd`, $15) or after 8 hours. Then the copy is deleted; the new clips are kept under `trials/` and linked on Drive.
- The admin answers Yes or No on Telegram or with `cards proposal`. On yes the listener writes the new wording, raises the skill's version
  and keeps the old text under `versions/<hash>.md`. If 3 or more of the next 5 decisions are redos, and more than before, the admin is
  offered a rollback once. Nothing rolls back by itself.

**Consequences.** A change is never live untested, and the test can't move a real card, send a message or post. A trial costs real model
use and hours. A run that is going when the limit is reached still finishes, so the total can pass the limit by one run. A drop or a
rule has no clip to redo, so its proposal is tried on the approved clips alone.

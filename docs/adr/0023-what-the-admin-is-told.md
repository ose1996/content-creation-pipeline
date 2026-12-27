# ADR-0023: What the admin is told, and one clip that waits

**TL;DR.** Every video ends with a summary on Telegram, and a question from the Producer is its own message with an answer that is acted on.
An alert says in plain words what is wrong, with a link to the clip. The Producer decides about one waiting clip on its own, not the whole
video, and may send a clip that failed a check only after the admin has watched it.

**Context.** In the first full run a good clip was stopped by a check: over gym noise after the last word, the speech model repeated one made-up
sentence, which counted against the words. The Producer was then given its whole-video task, could not answer about one clip, and failed twice.
The admin got two alerts they could not read. Its questions, the summary and the request for new footage were only in the records.

**Decision.** The check leaves out a phrase heard at least three times where no speech is planned. Everything else heard there still counts. A
waiting clip has its own task and tools: send, ask, shelve, drop or resolve. `send` after a failed check needs the admin's answer about that
version. A question belongs to something on the shelf; any answer but no gives it a second look with the admin's words, saved audio too. An
upload that takes too long counts as a failed try instead of stopping the bot.

**Consequences.** A used up redo is no longer an alert of its own, since the Producer decides first. The clip of an alert is uploaded to Drive.

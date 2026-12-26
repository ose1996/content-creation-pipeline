# ADR-0020: A draft first, then the time, and live only when it is seen

**TL;DR:** With posting on, each platform's post is made as a draft, compared with what was approved, and only then set to publish. A post counts
as live when the platform's own numbers list it. Anything in doubt goes to the admin and is never sent twice.

**Status:** accepted, 2026-12-26. It completes ADR-0018 and keeps ADR-0001 (posting is off in the database).

**Context.** Metricool is reached through Claude Code's login, so a small model passes the call on. It could change a word. A call can also go
through without its answer coming back, and sending again would post twice.

**Decision.**
- Two fixed calls per platform. The first can only make a draft, which never publishes itself. The server's own copy of it is compared with the
  approval: words, title, time, platform, video. Only a match is set to publish, and that answer is compared again.
- The database writes down each post before it is sent. Refused before anything was made: failed. Everything else that isn't clearly right:
  unclear, with a message. Neither is tried again by code.
- A fault on any platform holds the whole clip before the first call.
- Approvals made while posting was off stay unsent when it is turned on, until the admin sends that clip. Turning posting on never releases a pile.
- After each read of the numbers, a scheduled post is matched to one on the profile by platform, words and time. That gives its address, links its
  results to the clip, and closes the card once all platforms are live. One that isn't found a day later is reported.

**Consequences.** A post is confirmed as late as the numbers are read. Sending a failed platform again is done by hand in Metricool for now.

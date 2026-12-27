# ADR-0025: A clip that only makes sense for a while is posted in time

**TL;DR.** The Producer gives such a clip a last day and says why. The next free time is then looked for before that day, also in the place kept
for the daily kind. The admin sees the date, is warned when a time is later, and is reminded once when an answer is still missing.

**Context.** A clip about the holidays was planned for January 11, because every clip took the next free time. The shelf had a last day for it, and
that was lost when the shelf item became a card.

**Decision.** `post_by` and `post_by_why` are on the card, set when the Producer picks a moment or by its second look; a last day from the shelf
goes along. The Producer judges this because it reads the whole video. The scheduler stays plain code. It first tries a normal place, then the one
kept for the daily kind. It never moves a clip that is approved, and it still respects the wait after the same lesson. When nothing is free in time,
it says so instead of choosing. `cards post-by` lets the admin set or remove the date.

**Consequences.** On a day where the kept place is used, no clip of the daily kind fits any more.

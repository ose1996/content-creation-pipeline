# ADR-0006: A pause is not a failure

**TL;DR:** A usage limit, an outage or a full disk pauses that kind of work and tells the admin once. It isn't a failure and isn't retried as one.

**Status:** accepted, 2026-12-24

**Context.** A usage limit, an outage, being signed out, a model that isn't available or a full disk isn't an agent's fault. Counting it as a
failure would use up retries and drop good work.

**Decision.** Such a stop pauses all work of that kind: the work goes back, one run tries again later, and the admin is told once. No other
model steps in. A run the database turns down on purpose is not retried either: the card stops with the database's reason.
Only a real crash is tried once more.

**Consequences.** Work survives outages. The daily run cap (`settings.daily_runs`) is a pause too, reported once.

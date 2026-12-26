# Architecture decisions

System-wide decisions for the content agents system. What one agent does or must not do is in its own file in `agents/`.
Code that follows a decision points here (`ADR-0001`), so the reason is written once.

| ADR | Decision |
|---|---|
| [0001](0001-posting-is-off-in-the-database.md) | Posting is off in the database itself |
| [0002](0002-the-database-is-the-only-source-of-truth.md) | The database is the only source of truth |
| [0003](0003-no-ai-in-the-listener.md) | The listener has no AI in it |
| [0004](0004-one-owner-per-job.md) | Each job has one owner, and no work is done twice |
| [0005](0005-one-render-at-a-time.md) | One render at a time, under a lock the renderer owns |
| [0006](0006-a-pause-is-not-a-failure.md) | A pause is not a failure |
| [0007](0007-skills-change-through-approved-tests.md) | Skills change only through a tested proposal the admin approves |

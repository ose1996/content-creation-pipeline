# Architecture decisions

System-wide decisions for the content agents system. What one agent does or must not do is in its own file in `agents/`.
Code that follows a decision points here (`ADR-0001`), so the reason is written once. Each starts with a TL;DR.

| ADR | Decision |
|---|---|
| [0001](0001-posting-is-off-in-the-database.md) | Posting is off in the database itself |
| [0002](0002-the-database-is-the-only-source-of-truth.md) | The database is the only source of truth |
| [0003](0003-no-ai-in-the-listener.md) | The listener has no AI in it |
| [0004](0004-one-owner-per-job.md) | Each job has one owner, and no work is done twice |
| [0005](0005-one-render-at-a-time.md) | One render at a time, under a lock the renderer owns |
| [0006](0006-a-pause-is-not-a-failure.md) | A pause is not a failure |
| [0007](0007-skills-change-through-approved-tests.md) | Skills change only through a tested proposal the admin approves |
| [0008](0008-the-database-guards-itself.md) | The database guards itself, and login names are kept in one place |
| [0009](0009-a-creator-pack.md) | The engine is the same for every creator; a creator pack holds what is theirs |
| [0010](0010-the-second-look-is-a-producer-pass.md) | A second look is a pass of the Producer, not an agent of its own |
| [0011](0011-no-platform-only-helpers.md) | Media work runs on any system |
| [0012](0012-functions-in-files-tables-in-migrations.md) | Functions live in their own files; migrations change tables |
| [0013](0013-a-runner-for-any-model.md) | Agents run through one runner, with a provider and model chosen per role |
| [0014](0014-folders-by-what-the-code-serves.md) | Code is in folders by what it serves |
| [0015](0015-the-strategist-learns-in-a-copy.md) | The Strategist proposes one skill change at a time, tried in a copy of the system |
| [0016](0016-the-producer-finds-in-passes.md) | The Producer finds moments in passes, and only its review makes cards |
| [0017](0017-a-clip-covers-what-is-said-in-it.md) | A clip covers what is said in it, and the review's limit grows with its moments |
| [0018](0018-posting-is-plain-code.md) | Posting is plain code, tried as a dry run, at times the results can change |
| [0019](0019-the-daily-kind-and-the-same-lesson.md) | One place a day for what draws people, and a wait before the same lesson again |
| [0020](0020-a-draft-first-then-the-time.md) | A draft first, then the time, and live only when it is seen |
| [0021](0021-made-for-one-posted-on-all.md) | A clip is made for one platform and posted on all, each with its own copy |
| [0022](0022-tidy-after-the-upload.md) | The Mac is freed after the upload to Drive, not once a day |
| [0023](0023-what-the-admin-is-told.md) | A summary of each video, questions that are acted on, and alerts in plain words |
| [0024](0024-post-to-the-others.md) | A clip one platform does not take can go to the others with one tap |
| [0025](0025-post-by.md) | A clip that only makes sense for a while gets a last day, and a time before it |
| [0026](0026-words-that-ask-for-a-picture.md) | Words that need a picture (side by side, or footage of one kind), and a topic that is free away from one place |
| [0027](0027-pictures-that-take-judgment.md) | A clip built on an analogy shows the footage it is about |
| [0028](0028-shots-that-come-and-go-calmly.md) | Footage shown with the talk stays 4 seconds or more and fades in and out |
| [0029](0029-the-lead-asks-on-telegram.md) | Withdrawn: the lead asks on Telegram |
| [0030](0030-plain-code-talks-to-metricool.md) | Plain code talks to Metricool, without a model in between |
| [0031](0031-the-editor-judges-every-clip.md) | The Editor judges every clip for what it should show, also on a redo |
| [0032](0032-latest-and-varied-footage.md) | Physique-like footage is always the latest, lifting-like footage varies |
| [0033](0033-shown-only-if-it-adds.md) | Lifting and physique go with an analogy only if they add to the point |
| [0034](0034-a-redo-follows-the-rules-of-today.md) | A redo follows the rules of today, with or without a note |
| [0035](0035-the-bot-listens-while-it-sends.md) | The Telegram bot listens while it sends |
| [0036](0036-what-the-bot-can-be-told-and-asked.md) | Status on request, tags for people, true post times, holes in the sound |

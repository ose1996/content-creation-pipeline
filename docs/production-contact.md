# Reviewer contact for production notices

Off by default. With `"production_contact": {"enabled": true}`, a **new, open** Production log row that would go to the
creator goes to `people.reviewer` instead, when its call site classes it as below. The reviewer is a contact, not an
authority: nothing about approval, sign-off, release, `Who`, the card or the requester changes, and no extra review is
added.

## Turning it on

`people.creator` and `people.reviewer` must both be written in the profile and differ (compared without case, spaces or
dashes; `Everyone` and `Production` are not names). When `production_review.identities` holds both, they must be two
different Notion IDs, except on a shared account as below. `For` uses names, so a name never proves who anyone is. An
unusable setup leaves every notice with the creator, prints one warning per distinct problem and shows one item on the status page. No log row is written for it.

## Shared account

When the creator and the reviewer use one Notion account, both identities are the same ID. That is accepted only with
`"shared_account_roles": true` (off by default; no other value counts) in `production_contact`, and a valid delegated
final sign-off (`production_review.delegated_final_signoff` with everything it requires, including the profile-name
pin). The two names must still differ: the `For` name is all that tells the roles apart. With the switch on, a missing
or invalid identity also makes the setup unusable. Two different IDs route the same with or without it. It only changes
who is asked and grants no authority.

## Classes

| Class | Who is asked | Status page |
| --- | --- | --- |
| `operational` | reviewer follows up | Reviewer follow-up |
| `technical` | reviewer follows up; Production owns the work (`For` is never set to `Production`) | Technical work |
| `owner-relay` | reviewer passes it to the creator, who alone decides | Owner decision to relay |
| `protected` | creator, directly | unchanged |

A call site without a class stays direct. So does any notice whose text names a safety, security, device, sign-in,
permission, quota or disk problem. That text match can only keep a notice direct, so it errs that way: a read that
mentions "safety bars" also stays with the creator.

## Creator-facing call sites

| Call site | Class | Why |
| --- | --- | --- |
| `intake.py` Drive copy or file ID stuck | operational | someone checks the upload |
| `intake.py` transcription gave up | technical | a production step failed |
| `broll.py` clip couldn't be tagged | technical | a production step failed |
| `voiceover.py` Drive copy stuck | operational | someone checks the upload |
| `voiceover.py` recording couldn't be read; plan failed | technical | a production step failed |
| `voiceover.py` waiting for its card | operational; `owner-relay` when a take needs re-recording | only the creator records |
| `voiceover.py` rendered on the wrong card | owner-relay | the creator's choice; production doesn't act on the reply |
| `voiceover.py` footage needed | owner-relay | only the creator films |
| `voiceover.py` plan not posted (creator's) | operational | card or footage fix |
| `script.py` no script; card read, card action or requested cut failing | technical | a production step failed |
| `live.py` live step, decision or moment failing | technical | a production step failed |
| `publish.py` package step failing | technical | a production step failed |
| `sync.py` log send or read, Metricool read, format write failing | technical | a production step failed |
| `sync.py` a question production can't finish (blocked, request, records don't answer) | operational | unresolved follow-up; the creator when the whole text is protected or the setup is unusable |
| `sync.py` the whole sync failing | protected | may be a sign-in |
| `sync.py` supervised hand-off and its withdrawal | unclassed, direct | a person acts in Metricool |
| `sync.py` release stopped or blocked after sign-off; size conflict | unclassed, direct | release and the creator's facts |
| `sync.py` a question the answerer calls a decision | unclassed; the creator when it is the creator's, protected, or the setup is unusable | a model's label decides nothing |
| `sync.py` the reviewer's own question passed to the creator | unchanged | sending it back would loop |
| `script.py` two instructions conflict; approved but opener held | unclassed, direct | a log reply is used as the choice and isn't verified as the creator's |
| `release.py`, `revise.py`, `dot_requests.py`, `watcher_health.py` alerts | untouched | not reserved, reviewer-facing already, or protected |
| `Done` notes to the creator (rendered, drafts, matched, packages ready) | unchanged | nothing is unresolved |

## Who reads a routed row

| Reader | Effect of `For` = reviewer |
| --- | --- |
| `watcher_health.decisions` | no creator alert; the status page lists it under its recorded class |
| `sync.inbox` | unchanged: production's own rows are read only once they have a `Reply`, whatever `For` says |
| `sync.inbox` reply handling | a reply is never a sign-off or approval, and who replied isn't verified |
| `sync.inbox` on an `owner-relay` row | a reply neither closes it nor is used: it stays open, whoever `For` names, until a person closes it |
| `sync.inbox` answer labelled a decision | with the switch on, protected text or an unusable setup goes to the creator whatever the label says; otherwise as before |
| `live.open_requests` | unchanged: skips production's own rows |
| `dot_requests` intake | unchanged: production's notices carry no request marker |
| release and sign-off checks | unchanged: they read the card and verified comments, never `For` |

## Owner-relay marker

A routed `owner-relay` row carries the line `[owner-relay] A log reply doesn't close this.` in its `Details`. It keeps
the row open even if the local record is lost or `For` is reassigned. It only stops a reply from closing the row: it
classifies nothing and proves nothing about who decided. Production records no evidence of the creator's decision, so a
person closes the row.

## Route records

Before a routed row is created, `data/contact-routes/<op>.json` records its class and contact. After the API creates it,
the row is read back by `[log <op>]` and its ID is added. A missing, corrupt or unbound record leaves the row
unclassified, as are all older rows. A record failure never blocks, delays or repeats a notice; an `owner-relay` notice
that can't be recorded goes to the creator. The status page classifies a row only while it is still Open, written by
Production, assigned to the recorded contact, with the recorded `Ref` and its `[log <op>]` marker.

A routed row whose API create may have arrived is retried only through the API, which reads it back first. A routed row
given to the model write whose success isn't confirmed is never created again, by the model or the API: it is removed only
once the readback finds it, and is reported as stuck meanwhile. If it never arrived, a person has to send it.

Turning the switch off or changing the reviewer changes no existing row. The status page reads only local records.

## Resolved voiceover holds (eligibility only)

`production_contact.resolve_holds` (off, separate from `enabled`) is read by one pure function,
`logbook.hold_ineligible`. **Nothing calls it and nothing is closed.** It answers "eligible" only when every item below
is proven:

- **The original hold:** op, row, log database, card and author (strict Notion IDs), `vo_` source, failed version,
  posted `Type` and `For`, content digest, and the issue `<kind>:<source>:v<version>`.
- **The publication:** the same source and card, naming that issue, at a higher version rendered exactly, verified after
  the hold, with an ID for each intended platform (`tiktok`, `youtube`, `instagram`).
- **The row, just read:** the original one, still Open and Production's, same `Ref`, `Type`, `For`, `Card`, content and
  times, with no reply or comment.
- **The outbox:** nothing unsent that names the source, the op, the row or the card in any field.

Two things are missing before any automatic `Done`:

- Notion has no proven conditional update, so a person's reply or edit between the last read and the write can't be
  excluded. Its edit time is also rounded to the minute, and on a shared account the editor doesn't identify a person.
- Production records neither a hold identity nor a link from a later version to the issue it resolves, so real records
  can't meet the proof today.

A write path needs an authorized race policy or a safe mechanism, those two records, and its own release decision.

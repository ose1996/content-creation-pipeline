# ADR-0009: The engine is the same for every creator; a creator pack holds what is theirs

**TL;DR:** The engine knows general ideas only (video types, footage kinds, an opener, a restricted topic, a comparison with measurements).
Each creator's pack, chosen in profile.json, fills them in: their types, footage, rules, words and notes for each agent.

**Status:** accepted, 2026-12-26

**Context.** The first creator's world (physique, food, weight, lifts, meals, then-and-now) was written into the schema, the checks, the
prompts and the renderer. Another creator would have had to change the engine.

**Decision.**
- The engine has these ideas and nothing more specific:
  - **video types**, each with a description agents read, whether it opens on the opener footage (always, may, it is the whole clip,
    never) and an optional restricted topic;
  - **footage kinds**, which the Labeler gives footage it looks at, with the views it names, whether cleanup keeps them and whether their
    day matters (without the camera's date they have none until the admin gives it). "other" is always there;
  - an **opener**: a footage kind, how recent it must be, how long it lasts and what the admin is told to film when there is none;
  - a **restricted topic**: a subject found by a list of words that may only be talked about over certain footage kinds or in a voiceover,
    optionally with every fact said or shown listed for the admin to confirm;
  - a **comparison**: a video type showing two shots of one kind filmed at least some days apart, side by side, labelled with their day
    and **measurements** (a number with its unit, checked against a range, or a text).
- A pack is a folder: `pack.json` with these, and a notes file named after a role for each agent that wants one. Notes are added to that
  agent's prompt after its own instructions and before the creator's skills. `"pack"` in profile.json names the folder in the private
  home; without it, `packs/example` is used.
- Setup checks the pack and copies it into the database (`footage_kinds`, `topics`, `video_types`, the opener in `settings`), so cards
  keep referring to rows. A kind or type the pack no longer has is marked retired, never deleted, while footage or cards use it.
- The repo has `packs/example`, a made-up home baker, for the tests and for new installs. A real creator's pack is never committed.
- File names say nothing: footage arrives as "other", unlabelled, and the Labeler gives it its kind by looking at it.
- `cards measured` takes the pack's measurements by name (`cards measured 30 rise=9 flour=500`).

**Consequences.** A new creator writes a pack, not code. An idea no pack can express yet is a change to the engine, made general, with its
own ADR. The baseline still records the first creator's schema as it was at 0012, so that older databases match it; 0004 turns it into
the general one.

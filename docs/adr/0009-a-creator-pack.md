# ADR-0009: The engine is the same for every creator; a creator pack holds what is theirs

**TL;DR:** The engine knows general ideas only (video types, footage kinds, an opener, a restricted topic, a comparison with measurements).
Each creator's pack, chosen in profile.json, fills them in: their types, footage, rules, words and notes for each agent.

**Status:** accepted, 2026-12-26

**Context.** The first creator's world (physique, food, weight, lifts, meals, then-and-now) was written into the schema, the checks, the
prompts and the renderer. Another creator would have had to change the engine.

**Decision.**
- The engine has these ideas and nothing more specific:
  - **video types**, each with a description agents read;
  - **footage kinds**, which the Labeler gives footage it looks at;
  - an **opener**: a kind of footage a video type always opens on, or may open on when it makes the point stronger;
  - a **restricted topic**: a subject that may only be talked about over certain footage kinds or in a voiceover, found by a list of words;
  - a **comparison**: two shots of one kind filmed at least some days apart, side by side, labelled with their day and **measurements**.
- A pack is a folder in the private home (`pack` in profile.json) with `pack.json` (types, kinds, openers, restricted topics, comparisons,
  measurements and units) and a notes file for each agent that wants them. The notes are added to that agent's prompt like a skill.
- Setup reads the pack into the database (video types and footage kinds), so cards keep referring to rows.
- The repo has `packs/example`, a made-up creator, for tests and new installs. A real creator's pack is never committed.
- File names say nothing: footage is labelled by looking at it.

**Consequences.** A new creator writes a pack, not code. An idea no pack can express yet is a change to the engine, made general, with its
own ADR.

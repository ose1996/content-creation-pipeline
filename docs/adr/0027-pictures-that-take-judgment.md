# ADR-0027: A clip built on an analogy shows what it is about

**TL;DR.** The Producer writes in the plan when a clip makes its point through a comparison. The Editor then gets lifting and physique footage, and
the draft and the checks want each of them in the clip.

**Context.** The admin wants clips with an analogy to show them lifting and their physique, not only the talk. ADR-0026 finds words with code, but
no list of words finds an analogy.

**Decision.** `show` in the pack is a list now. Each entry says which footage kinds, and when: words that are said, or a field in the plan that the
Producer fills in by judgment. `asked` are words in the admin's redo note that mean the same, for clips made before. Each kind is shown for 2
seconds or more. If the library has none of a kind, that kind isn't asked for.

**Also changed.** The Strategist no longer tells the Editor how long a clip should be or what to leave out. It had asked for about 20 seconds and no
intro on three talking clips, and the admin turned down all three because the lead-up to the point was missing.

**Consequences.** The outfit differs from the talk in these clips. Which footage and where stays the Editor's choice. A missed analogy is only
caught by the admin.

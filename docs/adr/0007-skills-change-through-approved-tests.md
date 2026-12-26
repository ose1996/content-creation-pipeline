# ADR-0007: Skills change only through a tested proposal the admin approves

**TL;DR:** Clips get better only through skills, and a skill changes only after a tested proposal the admin says yes to.

**Status:** accepted, 2026-12-25

**Context.** The pipeline has to get better from the admin's feedback after nobody is building it. Fixing one clip by hand teaches it nothing,
and one-off rules pile up and contradict each other.

**Decision.** The admin's words on a clip go to its agent verbatim. Lasting improvement happens only in skills, and a skill changes only through
a proposal that was tested old against new on past clips and that the admin approved. The Strategist makes the proposals. Nothing outside the pipeline writes a card's content.

**Consequences.** Every change to how clips are made is versioned, tested and reversible, and the test results say what the pipeline does by itself.

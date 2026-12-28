# ADR-0032: Some footage is always the latest, some varies from clip to clip

**TL;DR.** A footage kind in the creator pack can be `latest`, so every clip shows what was filmed last and may repeat it, or `varied`, so a clip shows a
shot that was used least. For the first creator, physique is latest and lifting is varied.

**Context.** The Editor saw how often a shot was used and was asked to take one used least, but nothing held it to that. A shot counted as used only
when its clip was handed over, so clips made at the same time could choose the same one. An opener left out the shot of the last post, so it could
show an older physique than the newest.

**Decision.**
- `latest`: the Editor is offered only the last day it was filmed, for openers and for cutaways. The opener may repeat the last post's. In a comparison
  the newer side is the latest from that side, and the older one is still free.
- `varied`: when a rule asks for that kind, a draft with a shot that was used more than the others is refused, with the ones to take. The shots of a draft are
  written to `picked.json` in the version's folder, and other clips leave them alone for three hours.
- Not held to it: a shot the Producer matched to the clip, one an earlier version of the clip had, and one named in the note of a redo.

**Consequences.** Physique repeats until new footage is filmed. Lifting goes through the whole library before a shot comes back.

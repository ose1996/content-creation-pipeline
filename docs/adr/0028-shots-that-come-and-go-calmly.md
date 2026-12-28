# ADR-0028: Footage shown with the talk comes and goes calmly

**TL;DR.** Footage the pack asks for with some words or an analogy stays 4 seconds or more in one shot, and fades in and out. The two side by side
do the same, and so do the days above them.

**Context.** The admin found it jarring when these shots are rushed. ADR-0026 and ADR-0027 asked for 2 seconds in all, which several short shots
could add up to, and the side by side was made to come and go with a plain cut.

**Decision.** Each such shot is checked by itself: 4 seconds or more, and `join_to_next` is `fade` on it and on the shot before it. Where the clip
starts or ends there is nothing to fade with. The side by side stays 4 to 7 seconds. Its black page can now fade like any other picture.

**Consequences.** A clip with an analogy spends 8 seconds or more on this footage, so its talk has to be long enough to carry it. The comparison type
(ADR-0009) keeps its plain cuts.

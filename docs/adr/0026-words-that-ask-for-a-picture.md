# ADR-0026: Words that ask for a picture, and a topic that is free away from one place

**TL;DR.** The creator pack can now name words that need a picture: when they are said, the clip shows an older and a recent shot side by side, or
recent footage of one kind. And a restricted topic can be free in every video where some kinds of footage, such as lifts, were not seen.

**Context.** The admin wants their transformation beside each other whenever they talk about transforming their body, and their physique as well when
they talk about appearance. Side by side only existed as a clip type of its own. They also want food talk as clips, as long as it isn't in the gym;
until now it could only come from meal footage or a voiceover, so a whole grocery live gave nothing.

**Decision.**
- `comparison.inset` in the pack: words, found in the stored transcript when the Editor's job is prepared. The Editor then gets the footage, and the
  draft and the automatic checks want one shot with both, 2.5 to 6 seconds, on screen while the words are said. The rules for what may be compared
  stay: same view, a year apart, days known, the newer one a video. The title keeps its own time, above the days.
- `show` in the pack: words, a footage kind. The clip shows that footage for 2 seconds or more. No old photos.
- `topics.away_from`: footage kinds. The topic is free in a video where the picture pass looked and saw none of them. A video nobody looked at
  stays restricted. Facts are still listed for the admin to confirm.
- Finding the words is code, so it can't be forgotten. Where it goes and which footage is the Editor's choice.

**Consequences.** One lift anywhere in a video keeps the topic out of all of it. Clips made before this are not changed. If the Editor cuts the
words, the picture isn't needed either.

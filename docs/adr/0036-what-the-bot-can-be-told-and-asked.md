# ADR-0036: Status on request, tags for people, and true times

**TL;DR.** The admin can ask the bot where everything is, and gives someone's @ once per video. Post times from Metricool are read as UTC. Holes in a live's sound are
filled, so words and captions stay in place.

**Status.** "status" or "where is the pipeline" is answered from the database by plain code, at no cost. It is not kept as feedback.

**Tags.** The Editor hands over who else is in a clip (`with_them`). The clip message has a Tag button for each of them. The answer is kept per video and person in `tags`,
Instagram unless another platform is named, because the same name can be someone else there. The approval writes down the tags, and the Publisher adds "With @name" under the
caption. A real tag on the picture is not made: a mention works on every platform. Not answering never holds a clip.

**Post times.** Metricool gives them in UTC, whatever zone was asked for. The ids of 91 TikTok and Instagram posts, which hold the real time, showed 4 hours in summer
and 5 in winter. Before this no clip was seen to be live. The next snapshot corrects the saved ones. A clip that goes live gives one message, not one per platform.

**Sound.** A live has holes where the stream dropped. Reading a stretch closed them, so all that followed came early, by 1.5 s in one clip, and by another amount for
each place reading started. They are now filled with silence. The large speech model runs for one clip at a time, since each takes 2 GB.

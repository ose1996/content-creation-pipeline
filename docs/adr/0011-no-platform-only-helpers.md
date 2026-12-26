# ADR-0011: Media work runs on any system

**TL;DR:** Pictures and video are made with ffmpeg and Pillow, which run anywhere. A check that only a Mac can do is an extra on a Mac, never
needed.

**Status:** accepted, 2026-12-26

**Context.** Dissolves, fades, pages with one or two videos, photos and a playback check were small Swift programs, so the system only ran on
a Mac, and it borrowed the older pipeline's ffmpeg.

**Decision.**
- Joins, zoom and drift, and one or two videos on a page: ffmpeg's own filters.
- Photos (HEIC included): turned upright, sized and dated with Pillow and pillow-heif.
- "Does it play": ffmpeg decodes every frame. On a Mac the system player is also asked; elsewhere that check is skipped and says so.
- A full ffmpeg is this system's own dependency, found through `CARDS_FFMPEG` or on the path.

**Consequences.** Nothing has to be compiled at setup: the one Swift file left, `cards/media/mac/play.swift`, is the optional Mac
player check, built by `cards setup` only on a Mac with Xcode's command line tools. A dissolve mixes by each picture's time, not by
ffmpeg's frame counter, which counts differently between versions. The renderer (Remotion) is unchanged and keeps its own ffmpeg.

# Review one recording offline

Use synthetic inputs only. Run from a checkout with the local FFmpeg installed by setup, including drawtext, libx264 and AAC. Set FOOTAGE_FONT to a local font path if the macOS Arial font is unavailable. The command never polls the watcher or contacts a service. Nothing in the review directory grants permission to upload or schedule.

```sh
python3 -B engine/footage.py /path/to/private-review --bundle fixture.json --source synthetic.mp4
python3 -B engine/footage.py /path/to/private-review --search 'full set with a reaction'
python3 -B engine/footage.py /path/to/private-review --search 'exchange about choosing weight'
```

Open review.html in that directory. Each player above a plan shows the original continuous interval, including proposed removals. The proof player appears separately after a simulated approval. Search returns JSON with exact seconds, trim mapping, evidence, uses and clip filenames relative to the private directory. Banked and uncertain hits retain their reasons and have no new media or approvals. No automatic status changes occur.

## Inputs

See `fixture(sha)` in tests/test_footage.py for a working example. Supply an offline JSON snapshot with these keys.

- Set offline_review to true, access to private and max_bytes to a positive integer. Use an empty, owner-only local directory for each live. The trust boundary is a local simulation. No remote permissions or account identity are verified.
- Set reviewer to the simulated account ID and source_hash to the full lowercase SHA-256 of the local MP4 or MOV.
- Provide live and manifest from the same synthetic analysis. Use existing sid, duration_s, sets, candidates, banked and transcript.words records. Use manifest.has_audio false for video without an audio stream and request mute on those edits. This consumes existing observations. It does not infer people or transcribe a recording.
- For speech, include the successful seen observation with exact range and media hash. Provide optional references, topic, reaction and noise on candidates. Use uses records with sid, id or start/end, status proposed or confirmed, and url. Set owner_minutes if measured. Missing time remains unknown.
- Key plans by candidate ID. Without a plan a candidate awaits review. Ranges are ordered absolute source seconds. Captions and overlays are arrays of text, start and end in seconds on the resulting cut. Overlays appear at 12% of frame height, captions at 80%. Use source framing, straight cuts and source or muted audio. Review framing and motion before setting framing_ok and freeze_free. Captioned edits also need caption_ok. Supply context for an exchange and payoff for instructional voiceover. Check text fit manually. Copy is independent of the proof.

## One revision and proof

Edit that option in the input, rerun without approvals and compare its changes. To simulate a later reviewer comment, supply --approvals comments.json on the same command. Key comments by option ID. Each must contain account, digest, created_at (timezone-aware ISO timestamp after the version was posted), and text matching the displayed approval line exactly. Never reuse those comments for another version. The offline renderer supports one source and timed text. It shares timeline preflight and video QA with production, without running the delivery stages of the production renderer.

Record usable options, elapsed seconds to generate the first review, revisions by option and measured owner minutes. A shortfall stays visible. Performance on synthetic material does not establish weekly savings.

## Recovery

A second unchanged invocation reuses checks and confirmed files. A changed display blocks proof until regenerated and reviewed. A missing, changed or unconfirmed media file stops processing for reconciliation. Never remove another process's lock. Budget room for the old and replacement packet during atomic updates. If storage is full, review the retained files before allocating more capacity. There is no automatic deletion of prior clips or proofs. Any real pilot, external write, or live cleanup needs Ose’s separate authorization.

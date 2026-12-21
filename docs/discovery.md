# Discover viewer questions without rendering

Use an isolated checkout with synthetic inputs. This command reads a local recording for its SHA-256 and consumes an existing analysis snapshot. It never starts transcription, makes clips, contacts a model, updates Notion or enters a watcher queue. Dot retains editorial ownership. Real recordings require separate authorization.

## Supply one matching snapshot

Start with the fixture in tests/test_discovery.py. Provide a local JSON object with these fields.

- Set offline_discovery to true. Set max_bytes to the positive storage cap for this pipeline.
- Supply source_hash as the bare lowercase SHA-256 of the recording. The live object must contain sid and duration_s. Include its candidates, banked rows and checks. Supply manifest with matching source_id and duration_s, and transcript.words with w, start and end in absolute seconds. Set has_audio to false for silent footage.
- Pin policy and analyzer to the applicable version identifiers. An old description or a contact sheet never verifies a clip. A trusted seen record needs media, range, policy, analyzer and boolean ok. Use trusted local exports. The tool cannot authenticate the person providing an export.
- Supply prior uses as a list in uses. Include the sid, id or URL, interval and status where available. Missing history limits duplicate detection. Optional profile.viewer_cues contains extra phrases. Optional profile.synonyms maps canonical words to lists of alternate words.
- Keep inputs and output private. The report includes words from the local transcript. Never commit any snapshot or report.

```sh
python3 -B engine/discovery.py example snapshot.json synthetic.mp4
```

Read historical for spoken moments and individual holds, suggestions for distinct new viewer questions, and overlaps for references to existing material. Metrics count historical evidence by status, new questions, overlaps and question cache reuse. A matching check only describes visibility. It never clears a bank decision or authorizes an edit.

The scanner requires an attribution cue and a timed question and answer. It considers up to two answer sentences, flags uncertainty and uses local wording and source overlap to identify duplicates. Check the surrounding words and the footage before making editorial decisions. Indirect questions, transcription errors and paraphrases can be missed.

## Record a human observation

Watch the exact range on the matching local source. When the output offers a recheck token, provide the token and both observations together. For example, the following records a visible exchange. Supply the actual answers only after review.

```sh
python3 -B engine/discovery.py example snapshot.json synthetic.mp4 --recheck TOKEN --on-camera yes --focus exchange
```

Focus accepts him, exchange or other. Omit the observation entirely if uncertain. Conflicting records remain on hold. No history is rewritten. Rechecks have no connection to production approvals.

Content privacy is not part of discovery (OF-013). Private messages or text on screen, sensitive audio and old privacy bank reasons or `private_chat` answers do not hold, fail or prioritize anything. The retired `--private-chat` option is still accepted so old commands run, but it is ignored and not stored. Older observations that carry `private_chat` stay in the store unchanged and are read for camera and focus only. A row banked for privacy stays banked: nothing here moves it back to a candidate.

The owner-only directory workspace/&lt;pipeline&gt;/data/offline-review/ retains only versioned visual outcomes and provenance plus question offsets, flags and opaque identifiers. Writes stop on insufficient capacity, ambiguous interrupted saves or unsupported schemas. Preserve disputed files for manual reconciliation. Files are never automatically evicted. New analyzer or policy versions require fresh applicable evidence.

## Optional automatic visual recheck

Set `automatic_visual_recheck` to the JSON boolean `true` alongside `offline_discovery` in the local snapshot, then use the same discovery command without a human observation. Omit the flag to disable it. Use the project Python environment on macOS with PyObjC Vision and FFmpeg (tools/bin/ffmpeg or the installed imageio-ffmpeg binary). The isolated feature has no watcher trigger.

The command examines missing or stale checks on spoken candidates and new questions. It keeps previously banked rows banked. Existing holds, uncertain boundaries, conflicting observations, duplicate questions and matching trusted checks skip analysis. An explicit human recheck runs separately. Results live under each row’s automatic field and in metrics.automatic.

- **review** gives a priority for manual review: playback first, then framing, speaker attribution and the meaning of the clip. All results still need editorial review. Focus measures centering in the picture. It does not measure lens sharpness or identify the speaker.
- **trusted** means OF-009 already had matching evidence. **held** preserves an unresolved issue.
- **unavailable** reports a missing tool, unstable input or processing failure. **deferred** means the scan reached its batch limit.

FFmpeg inspects original local MP4, MOV or M4V intervals up to 120 seconds. Sampling uses up to six frames a second. Vision checks up to 32 adjacent pairs for face position, obstruction, multiple people and mouth motion aligned to audio activity and timed words. A speaking cue is an estimate. A passerby, occlusion or cut between samples can be missed. Review the original before acting.

The command attempts up to 64 new windows per run, with a 45-second decode deadline and a 75-second Vision deadline per window. The private directory also holds versioned machine results with fixed codes and digests. Cache reuse depends on recording bytes, exact range, timing, expected role, policy, analyzer, software and local rules. No text detection or OCR runs. No frame, voice sample, landmark or transcript is saved by these checks. Cached results from the earlier version (schema 1, which carried a privacy signal) are left in place and never read. Failed analyses are never cached. No automatic result writes a human observation or authorizes a render.

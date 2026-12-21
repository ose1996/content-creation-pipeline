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

Watch the exact range on the matching local source. When the output offers a recheck token, provide the token and all three observations together. For example, the following records a visible exchange with no readable chat. Supply the actual answers only after review.

```sh
python3 -B engine/discovery.py example snapshot.json synthetic.mp4 --recheck TOKEN --on-camera yes --focus exchange --private-chat no
```

Focus accepts him, exchange or other. Omit the observation entirely if uncertain. Reported privacy concerns and conflicting records remain on hold. No history is rewritten. Rechecks have no connection to production approvals.

The owner-only directory workspace/&lt;pipeline&gt;/data/offline-review/ retains only versioned visual outcomes and provenance plus question offsets, flags and opaque identifiers. Writes stop on insufficient capacity, ambiguous interrupted saves or unsupported schemas. Preserve disputed files for manual reconciliation. Files are never automatically evicted. New analyzer or policy versions require fresh applicable evidence.

# ADR-0022: The Mac is freed after the upload, not once a day

**TL;DR.** Once Drive has a finished clip, checked against the file, its Mac copy and rough cuts are deleted. A live is deleted once every clip
from it is approved, dropped or shelved. An upload or a decision starts this job; there is no daily cleanup any more. Nothing in Drive is deleted.

**Context.** A daily job removed Mac copies after 7 and 14 days, and finished clips never. Several lives in two weeks could fill the disk.
A finished clip is in Drive before the admin sees it, so the Mac copy has no use after that, whether the post is live or not.

**Decision.** `cards/runtime/tidy.py`, plain code and no model, switched on with `"tidy": true` in `agents.json`. The listener starts it when a
clip was uploaded, approved, dropped, shelved or posted since its last run, at most every five minutes. A file goes only when Drive lists the
identical one by hash and size and no agent works on that clip. The live stays until the last decision because every clip is cut from it.
Footage of a kind the pack keeps always stays; other footage stays 14 days after its last use. Whoever needs a file again gets it from Drive:
the Editor and the Critic for a redo of only the words, and the Publisher uses the link that is already there.

**Consequences.** A redo of the edit after every clip from a live was decided downloads that live again. A version that was sent back before the
admin saw it was never uploaded, so its finished file stays on the Mac. Drive grows by every finished clip.

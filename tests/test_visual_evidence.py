"""Outcome-only visual evidence for offline discovery."""
from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import visual_evidence as visual  # noqa: E402

SHA = "a" * 64
CAP = 8192
ROW = dict(start=2, end=6)
SEEN = dict(media="sha256:" + SHA, range=[2, 6], ok=True, policy="p1", analyzer="v1")


def record(**overrides):
    return visual.human(2, 6, SHA, "p1", "v1", **dict({"on_camera": True, "focus": "exchange"}, **overrides))


def legacy(chat=True, **overrides):
    """An observation as stored before OF-013, with its private chat answer."""
    return record(private_chat=chat, **overrides)


def status(row, *observations):
    return visual.evaluate(row, SHA, "p1", "v1", observations)["status"]


class Historical(unittest.TestCase):
    def test_eight_spoken_rows(self):
        cases = [
            (dict(ROW, seen=SEEN), "verified"),
            (dict(ROW, shown="talking", sheet="2-6.jpg"), "missing"),
            (dict(ROW, seen=dict(media=SHA, range=[2, 6], ok=True)), "unknown"),
            (dict(ROW, seen=dict(SEEN, ok=False)), "failed"),
            (dict(ROW, seen=dict(SEEN, policy="old")), "stale"),
            (dict(ROW, seen=dict(SEEN, analyzer="v0")), "stale"),
            (dict(ROW, seen=dict(SEEN, media="b"*64)), "stale"),
            (dict(ROW, end=6.001, seen=SEEN), "stale"),
        ]
        before = deepcopy(cases)
        self.assertEqual([status(row) for row, _ in cases], [expected for _, expected in cases])
        self.assertEqual(cases, before)
        self.assertEqual(status(cases[2][0], record()), "verified")
        self.assertEqual(status(cases[3][0], record()), "conflict")

    def test_evidence_does_not_transfer_or_override_a_concern(self):
        self.assertEqual(status(ROW, record()), "verified")
        self.assertNotIn("private_chat", record())
        self.assertEqual(status(dict(ROW, end=7), record()), "missing")
        self.assertEqual(status(ROW, dict(record(), media="b"*64)), "stale")
        self.assertEqual(status(ROW, record(focus="other")), "failed")
        self.assertEqual(status(ROW, record(on_camera=False)), "failed")
        self.assertEqual(status(ROW, record(), record(focus="him")), "conflict")
        self.assertEqual(status(dict(ROW, seen=dict(SEEN, origin="unknown"))), "unknown")
        # A failed historical check stays failed whatever caused it: nothing rejected is promoted.
        self.assertEqual(status(dict(ROW, seen=dict(SEEN, ok=False)), record()), "conflict")

    def test_privacy_never_decides(self):
        """OF-013: private chat answers, flags and reasons are ignored for every outcome."""
        native = "private chat is readable on screen"
        self.assertEqual(status(ROW, legacy()), "verified")
        self.assertEqual(status(ROW, record(), legacy()), "verified")
        self.assertEqual(status(ROW, legacy(False), legacy(True)), "verified")
        self.assertEqual(status(ROW, record(), dict(legacy(), range=[3, 7])), "verified")
        self.assertEqual(status(ROW, record(), dict(legacy(), policy="p0")), "verified")
        self.assertEqual(status(dict(ROW, end=7), dict(legacy(), range=[3, 7])), "missing")
        self.assertEqual(status(ROW, legacy(focus="other")), "failed")
        for fields in (dict(reason=native), dict(acted={"why": native}), dict(private_chat=True)):
            self.assertEqual(status(dict(ROW, seen=SEEN, **fields)), "verified")
            self.assertEqual(status(dict(ROW, **fields), record()), "verified")
        # A seen record with an unexpected field has no trusted provenance; it is rechecked, never passed.
        self.assertEqual(status(dict(ROW, seen=dict(SEEN, private_chat=True))), "unknown")
        self.assertFalse(hasattr(visual, "privacy_hold"))


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "workspace/example/data/offline-review"
        self.path = self.folder / visual.NAME

    def test_replay_and_cap(self):
        self.assertEqual(visual.load(self.folder, CAP), [])
        self.assertTrue(visual.append(self.folder, CAP, record()))
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        before = self.path.stat()
        self.assertFalse(visual.append(self.folder, CAP, record()))
        self.assertTrue(os.path.samestat(before, self.path.stat()))
        (self.folder / "cache").write_bytes(bytes(1000))
        with self.assertRaisesRegex(ValueError, "capacity"):
            visual.append(self.folder, 1200, record(focus="him"))
        self.assertEqual(visual.load(self.folder, CAP), [record()])
        visual.append(self.folder, CAP, record(focus="him"))
        self.assertEqual(status(ROW, *visual.load(self.folder, CAP)), "conflict")

    def test_legacy_store_read_and_kept_verbatim(self):
        self.folder.mkdir(mode=0o700, parents=True)
        old = json.dumps(dict(version=1, observations=[legacy(), legacy(False, focus="him")]),
                         sort_keys=True, separators=(",", ":"))
        self.path.write_text(old)
        self.path.chmod(0o600)
        self.assertEqual(visual.load(self.folder, CAP), [legacy(), legacy(False, focus="him")])
        self.assertTrue(visual.append(self.folder, CAP, record(focus="other")))
        stored = visual.load(self.folder, CAP)
        self.assertEqual(stored, [legacy(), legacy(False, focus="him"), record(focus="other")])
        self.assertEqual(json.dumps(stored[:2], sort_keys=True, separators=(",", ":")),
                         json.dumps(json.loads(old)["observations"], sort_keys=True, separators=(",", ":")))

    def test_outcomes_only(self):
        for changes in (dict(frames=[]), dict(focus="unverified"), dict(on_camera=1),
                        dict(private_chat="no"), dict(range=[True, 5]), dict(range=[1, float("inf")]),
                        dict(media="unknown"), dict(policy=""), dict(origin="other")):
            with self.assertRaises(ValueError):
                visual.append(self.folder, CAP, dict(record(), **changes))
        self.assertFalse(self.path.exists())

    def test_unsupported_or_ambiguous_schema_never_rewritten(self):
        visual.append(self.folder, CAP, record())
        for doc in ('{"version":2,"observations":[]}', '{"version":1,"version":1,"observations":[]}',
                    json.dumps(dict(version=1, observations=[dict(record(), note="x")]))):
            self.path.write_text(doc)
            with self.assertRaises(ValueError):
                visual.append(self.folder, CAP, record())
            self.assertEqual(self.path.read_text(), doc)

    def test_interrupted_save(self):
        visual.append(self.folder, CAP, record())
        before = self.path.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            visual.append(self.folder, CAP, record(focus="other"))
        self.assertEqual(before, self.path.read_bytes())
        with self.assertRaisesRegex(ValueError, "Interrupted"):
            visual.load(self.folder, CAP)

    def test_private_path(self):
        with self.assertRaises(ValueError):
            visual.append(self.folder.parent, CAP, record())
        visual.append(self.folder, CAP, record())
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            visual.load(self.folder, CAP)
        self.path.rename(self.folder / "original")
        self.path.symlink_to(self.folder / "original")
        with self.assertRaises(ValueError):
            visual.load(self.folder, CAP)


class LegacyHolds(unittest.TestCase):
    def test_focus_holds_despite_positive_checks(self):
        for fields in (dict(on_camera=False), dict(focus="other"),
                       dict(reason="he isn't the focus on camera there"),
                       dict(reason="he isn't the focus on camera here (someone else is the subject, or he's only "
                                   "listening or out of frame)"),
                       dict(acted={"why": "they aren't the focus on camera there"})):
            row = dict(ROW, seen=SEEN, **fields)
            self.assertEqual(status(row, record()), "failed")

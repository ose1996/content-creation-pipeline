"""Synthetic, isolated integration checks for the discovery-only CLI."""
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import discovery


def transcript(text, start):
    return [dict(start=start+i/2, end=start+i/2+0.4, w=token) for i, token in enumerate(text.split())]


class Discovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for mock in (patch.object(discovery, "ROOT", self.root),
                     patch("socket.socket.connect", side_effect=AssertionError("network call")),
                     patch("subprocess.Popen", side_effect=AssertionError("subprocess"))):
            mock.start()
            self.addCleanup(mock.stop)
        self.folder = self.root / "workspace" / "example" / "data" / "offline-review"
        self.source = self.root / "placeholder"
        self.source.write_bytes(b"synthetic only")
        self.sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        legacy = [dict(id=f"L{i}", kind="Insight", start=10*i, end=10*i+6, shown="old description",
                       title=f"Topic {i}") for i in range(8)]
        words = [w for i in range(8) for w in transcript("Recorded example.", 10*i+1)]
        words += transcript("So one of you guys asked me, do I do cardio? Yes, on days like these.", 90)
        self.snapshot = dict(offline_discovery=True, max_bytes=100_000, policy="visibility-1", analyzer="view-1",
                             source_hash=self.sha, live=dict(sid="fixture", duration_s=180, candidates=legacy),
                             manifest=dict(source_id="fixture", duration_s=180, transcript=dict(words=words)))
        self.good = dict(on_camera=True, focus="him")

    def scan(self, observation=None):
        return discovery.discover(self.snapshot, self.source, "example", observation)

    def test_legacy_and_omitted_question(self):
        before = copy.deepcopy(self.snapshot)
        first = self.scan()
        self.assertEqual(first["metrics"]["checks"], {"missing": 8})
        self.assertEqual(first["metrics"]["new_questions"], 1)
        hit, = first["suggestions"]
        self.assertIn("cardio?", hit["question"])
        self.assertFalse(hit["ready"])
        self.assertEqual(hit["visual"]["status"], "missing")
        token = first["historical"][0]["visual"]["recheck"]
        with patch.object(discovery.questions, "discover", side_effect=AssertionError("duplicate analysis")):
            checked = self.scan(dict(self.good, recheck=token))
            self.assertTrue(checked["metrics"]["cache_hit"])
            self.assertEqual(checked["metrics"]["checks"], {"verified": 1, "missing": 7})
            self.assertEqual(checked, self.scan())
            self.assertEqual(hit, checked["suggestions"][0])
            self.assertEqual(checked["historical"][0]["issues"], [])
            with self.assertRaisesRegex(ValueError, "resolved"):
                self.scan(dict(self.good, recheck=token))
        self.assertEqual(before, self.snapshot)
        self.assertEqual(len(list(self.folder.iterdir())), 2)
        for f in self.folder.iterdir():
            self.assertFalse(f.stat().st_mode & 0o077)
            for secret in ("cardio", "description", "Recorded example"):
                self.assertNotIn(secret, f.read_text())

    def test_preserve_history_and_prior_use(self):
        candidate = dict(id="B1", kind="Q&A", reason="coverage", start=90, end=100)
        self.snapshot["live"]["banked"] = [candidate]
        report = self.scan()
        self.assertFalse(report["suggestions"])
        self.assertEqual(report["overlaps"][0]["references"], ["B1"])
        self.assertEqual(report["historical"][-1]["reason"], "coverage")
        self.assertTrue(report["historical"][-1]["banked"])
        self.snapshot["live"]["banked"] = []
        self.snapshot["uses"] = [dict(sid="fixture", id="previous", start=91, end=100, status="confirmed")]
        self.assertEqual(self.scan()["overlaps"][0]["references"], ["previous"])
        self.snapshot["uses"][0]["sid"] = "another"
        self.assertEqual(len(self.scan()["suggestions"]), 1)

    def test_cli_hold_and_version_changes(self):
        candidate = self.snapshot["live"]["candidates"][0]
        candidate["seen"] = dict(media=self.sha, range=[0, 6], ok=True, policy="visibility-1", analyzer="view-1")
        candidate["acted"] = dict(result="blocked")
        path = self.root / "fixture.json"
        path.write_text(json.dumps(self.snapshot))
        with patch.object(sys, "argv", ["discovery", "example", str(path), str(self.source)]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            discovery.main()
            item = json.loads(out.getvalue())["historical"][0]
        self.assertEqual(item["visual"]["status"], "verified")
        self.assertIn("needs human review", item["issues"])
        self.snapshot["policy"] = "visibility-2"
        self.assertEqual(self.scan()["historical"][0]["visual"]["status"], "stale")
        self.snapshot["manifest"]["transcript"]["words"][-1]["end"] += .2
        self.assertFalse(self.scan()["metrics"]["cache_hit"])
        self.source.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "Recording changed"):
            self.scan()

    def test_holds_and_cache_integrity(self):
        self.snapshot["offline_discovery"] = False
        with self.assertRaises(ValueError):
            self.scan()
        self.assertFalse(self.folder.exists())
        self.snapshot.update(offline_discovery=True, max_bytes=4)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.scan()
        self.snapshot["max_bytes"] = 100_000
        self.scan()
        cache, = self.folder.glob("questions*")
        cache.write_text('{"schema":2}')
        with self.assertRaisesRegex(ValueError, "damaged"):
            self.scan()
        (self.folder / ".questions.pending").touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "interrupted"):
            self.scan()

    def test_no_audio(self):
        self.snapshot["manifest"]["has_audio"] = False
        self.assertFalse(self.scan()["suggestions"])

    def test_old_privacy_record_no_longer_blocks(self):
        """OF-013: an old privacy bank reason is kept as history, holds nothing and promotes nothing."""
        reason = "private chat is readable on screen"
        self.snapshot["live"]["banked"] = [dict(id="B2", kind="Insight", start=93, end=95, reason=reason)]
        before = copy.deepcopy(self.snapshot)
        result = self.scan()
        self.assertEqual(result["overlaps"][0]["visual"]["status"], "missing")
        banked = result["historical"][-1]
        self.assertEqual(banked["visual"]["status"], "missing")
        self.assertIn("recheck", banked["visual"])
        self.assertTrue(banked["banked"])
        self.assertEqual(banked["reason"], reason)
        self.assertFalse(result["suggestions"])
        self.assertEqual(before, self.snapshot)

    def test_private_chat_answer_retired(self):
        token = self.scan()["historical"][0]["visual"]["recheck"]
        checked = self.scan(dict(self.good, recheck=token, private_chat=True))
        self.assertEqual(checked["historical"][0]["visual"]["status"], "verified")
        stored, = discovery.visual.load(self.folder, 100_000)
        self.assertNotIn("private_chat", stored)
        path = self.root / "fixture.json"
        path.write_text(json.dumps(self.snapshot))
        token = checked["historical"][1]["visual"]["recheck"]
        base = ["discovery", "example", str(path), str(self.source)]
        with patch.object(sys, "argv", base + ["--private-chat", "yes"]), \
                patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            discovery.main()
        with patch.object(sys, "argv", base + ["--recheck", token, "--on-camera", "yes", "--focus", "him",
                                               "--private-chat", "yes"]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            discovery.main()
        self.assertEqual(json.loads(out.getvalue())["historical"][1]["visual"]["status"], "verified")
        self.assertEqual([r for r in discovery.visual.load(self.folder, 100_000) if "private_chat" in r], [])

    def test_labeled_positive_negative_and_duplicate(self):
        words = self.snapshot["manifest"]["transcript"]["words"]
        words.extend(transcript("Chat asked me, do I do cardio? Yes, on days like these.", 110))
        words.extend(transcript("Do I even need to ask? Absolutely.", 135))
        words.extend(transcript("Chat asked how often? [BLANK_AUDIO]", 150))
        report = self.scan()
        self.assertEqual(len(report["suggestions"]), 1)
        self.assertEqual(len(report["overlaps"]), 1)
        found, = report["suggestions"]
        self.assertLess(found["end"], 110)
        self.assertEqual(report["overlaps"][0]["references"], [found["id"]])
        self.assertFalse(found["ready"])

    def test_reworked_interval_and_native_block_reasons(self):
        c = self.snapshot["live"]["candidates"][0]
        reason = "private chat is readable on screen"
        c["history"] = [dict(start=90, end=97, version=1, reason=reason)]
        c["acted"] = dict(result="blocked", why=["unrelated", reason])
        report = self.scan()
        self.assertFalse(report["suggestions"])
        self.assertEqual(report["historical"][0]["visual"]["status"], "missing")
        self.assertEqual(report["overlaps"][0]["references"], ["L0"])
        self.assertEqual(report["overlaps"][0]["visual"]["status"], "missing")
        self.assertEqual(c["history"][0]["reason"], reason)

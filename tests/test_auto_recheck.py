"""Local OF-010 integration. Every generated file and lock belongs to the temporary workspace."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import auto_recheck as auto
import discovery
from footage import render_lock


SIGNALS = dict(visibility="face_visible", framing="framed", focus="central_subject",
               obstruction="landmarks_visible", speech="likely_speaking",
               role="talking_consistent")


class Automatic(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "local.mp4"
        self.source.write_bytes(b"fixture")
        self.folder = self.root / "workspace/example/data/offline-review"
        self.row = dict(id="a", kind="Insight", start=0, end=3, shown="legacy")
        self.words = [dict(w="sensitive-placeholder", start=0.3, end=1.6)]
        self.bundle = dict(offline_discovery=True, automatic_visual_recheck=True,
                           policy="p1", analyzer="v1", source_hash=hashlib.sha256(b"fixture").hexdigest(),
                           live=dict(sid="s", duration_s=3, candidates=[self.row]),
                           manifest=dict(source_id="s", duration_s=3, transcript=dict(words=self.words)),
                           max_bytes=65536)
        root = patch.object(discovery, "ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)

    def scan(self):
        return discovery.discover(self.bundle, self.source, "example")

    def mocks(self):
        active = []
        for mock in (patch.object(auto, "fingerprint", return_value="fixture"),
                     patch.object(auto.frame_probe, "probe", return_value=dict(frames=[], audio=[], issues=[])),
                     patch.object(auto, "assess", return_value=SIGNALS)):
            active.append(mock.start())
            self.addCleanup(mock.stop)
        return active

    def test_opt_in_and_cache_keys(self):
        tools, probe, signals = self.mocks()
        del self.bundle["automatic_visual_recheck"]
        self.assertNotIn("automatic", self.scan()["metrics"])
        probe.assert_not_called()
        self.bundle["automatic_visual_recheck"] = True
        before = copy.deepcopy(self.bundle)
        result = self.scan()["historical"][0]
        self.assertEqual(result["visual"]["status"], "missing")
        self.assertEqual(result["automatic"]["priority"], "inspect_context")
        self.assertEqual(self.scan()["metrics"]["automatic"]["reused"], 1)
        self.assertEqual(self.bundle, before)
        probe.assert_called_once()
        self.assertNotIn("w", signals.call_args.args[1][0])
        self.row["title"] = "irrelevant"
        self.scan()
        self.assertEqual(probe.call_count, 1)
        self.words[0]["end"] = 1.7
        self.scan()
        self.row["end"] = 2.8
        self.scan()
        self.bundle["policy"] = "p2"
        self.scan()
        tools.return_value = "different"
        self.scan()
        self.assertEqual(probe.call_count, 5)
        for path in self.folder.iterdir():
            self.assertNotIn("sensitive-placeholder", path.read_text())

    def test_held_and_trusted_windows(self):
        _, probe, _ = self.mocks()
        self.row["seen"] = dict(ok=True, media=self.bundle["source_hash"], range=[0, 3],
                                policy="p1", analyzer="v1")
        self.assertEqual(self.scan()["historical"][0]["automatic"]["status"], "trusted")
        self.row["seen"]["ok"] = False
        self.assertEqual(self.scan()["metrics"]["automatic"]["held"], 1)
        self.row.pop("seen")
        self.row["references"] = [dict(start=1, end=3)]
        self.assertEqual(self.scan()["metrics"]["automatic"]["held"], 1)
        probe.assert_not_called()

    def test_old_privacy_reason_neither_holds_nor_prioritizes(self):
        """OF-013: a historical privacy reason is kept on its record but no longer holds the window."""
        _, probe, _ = self.mocks()
        old = dict(start=1, end=2, reason="private chat is readable on screen")
        self.row["history"] = [dict(old)]
        result = self.scan()["historical"][0]
        self.assertEqual(result["automatic"]["status"], "review")
        self.assertEqual(result["automatic"]["priority"], "inspect_context")
        self.assertEqual(self.row["history"], [old])
        probe.assert_called_once()

    def test_banked_stays_banked(self):
        _, probe, _ = self.mocks()
        self.bundle["live"]["banked"] = self.bundle["live"].pop("candidates")
        for reason in ("prior coverage", "private chat is readable on screen"):
            self.row["reason"] = reason
            row = self.scan()["historical"][0]
            self.assertTrue(row["banked"])
            self.assertEqual(row["reason"], reason)
            self.assertEqual(row["automatic"]["priority"], "inspect_context")
        probe.assert_called_once()

    def test_unavailable_incomplete_or_untrusted_output(self):
        tools, probe, signals = self.mocks()
        tools.return_value = None
        self.assertEqual(self.scan()["metrics"]["automatic"]["unavailable"], 1)
        probe.assert_not_called()
        tools.return_value = "present"
        probe.side_effect = ValueError("incomplete_decode")
        self.assertEqual(self.scan()["historical"][0]["automatic"]["reason"], "incomplete_decode")
        probe.side_effect = None
        signals.return_value = dict(SIGNALS, privacy="possible_text")   # retired code is refused
        self.assertEqual(self.scan()["historical"][0]["automatic"]["reason"], "analysis_failed")
        self.assertFalse(list(self.folder.glob("visual-*")))

    def test_changed_source_or_tools(self):
        tools, probe, signals = self.mocks()
        tools.side_effect = ["v1", "v2"]
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.scan()
        tools.side_effect = None

        def drift(*args):
            self.source.write_bytes(b"changed")
            return SIGNALS
        signals.side_effect = drift
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.scan()
        self.assertFalse(list(self.folder.glob("visual-*")))

    def test_capacity_and_corrupt_receipt(self):
        self.mocks()
        self.bundle["max_bytes"] = 300
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.scan()
        self.bundle["max_bytes"] = 65536
        self.scan()
        path, = self.folder.glob("visual-*")
        payload = json.loads(path.read_text())
        payload["result"]["signals"]["speech"] = "forged"
        path.write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "cache"):
            self.scan()

    def test_local_decoder_and_vision_process(self):
        if not auto.fingerprint():
            self.skipTest("Local FFmpeg or Vision bindings unavailable")
        with render_lock(self.root / "workspace"):
            subprocess.run([auto.FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "lavfi",
                            "-i", "color=black:s=160x240:r=30", "-f", "lavfi", "-i", "sine=f=500",
                            "-t", "3", "-c:v", "libx264", "-c:a", "aac", self.source], check=True)
        self.bundle["source_hash"] = auto.file_hash(self.source)
        item = self.scan()["historical"][0]["automatic"]
        if item.get("reason") == "vision_unavailable":
            self.skipTest("Local Vision runtime unavailable, correctly held")
        self.assertEqual(item["status"], "review", item)
        self.assertIn("freeze", item["issues"])
        self.assertEqual(item["signals"]["visibility"], "face_missing")
        self.assertEqual(self.scan()["metrics"]["automatic"]["reused"], 1)

    def test_schema_one_receipts_left_untouched(self):
        self.mocks()
        self.folder.mkdir(mode=0o700, parents=True)
        old = self.folder / ("visual-" + "c" * 64 + ".json")
        legacy = json.dumps(dict(version=1, key="c" * 64, result=dict(
            signals=dict(SIGNALS, privacy="possible_text"), issues=[]), checksum="d" * 64)).encode()
        old.write_bytes(legacy)
        old.chmod(0o600)
        self.assertEqual(self.scan()["historical"][0]["automatic"]["status"], "review")
        self.assertEqual(old.read_bytes(), legacy)
        new, = (p for p in self.folder.glob("visual-*") if p != old)
        self.assertEqual(json.loads(new.read_text())["version"], auto.SCHEMA)
        self.assertNotIn("privacy", json.loads(new.read_text())["result"]["signals"])

    def test_exact_fit_no_eviction_and_readback(self):
        self.folder.mkdir(parents=True)
        old = self.folder / "other.json"
        old.write_bytes(b"kept")
        result = dict(signals=SIGNALS, issues=["freeze"])
        key = "a" * 64
        needed = len(auto.receipt(key, result)) + old.stat().st_size
        self.assertFalse(auto.persist(self.folder, needed - 1, key, result))
        self.assertEqual(old.read_bytes(), b"kept")
        self.assertTrue(auto.persist(self.folder, needed, key, result))
        path = self.folder / f"visual-{key}.json"
        self.assertEqual(auto.read(path, key), result)
        path.write_bytes(auto.receipt("b" * 64, result))
        with self.assertRaisesRegex(ValueError, "cache"):
            auto.read(path, key)

    def test_question_and_historical_duplicate_share_one_assessment(self):
        _, probe, signals = self.mocks()
        self.bundle["live"]["candidates"].append(dict(self.row, id="same"))
        self.bundle["live"]["duration_s"] = self.bundle["manifest"]["duration_s"] = 12
        query = "Someone asked do you run? Yes I run daily."
        self.words.extend(dict(start=4+i/2, end=4.4+i/2, w=w) for i, w in enumerate(query.split()))
        outcome = self.scan()
        self.assertEqual(outcome["metrics"]["automatic"]["fresh"], 2)
        self.assertEqual(outcome["metrics"]["automatic"]["reused"], 1)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(signals.call_args.args[-1], "exchange")
        self.assertFalse(outcome["suggestions"][0]["ready"])

    def test_policy_change_cannot_evict_existing_receipts(self):
        _, probe, _ = self.mocks()
        self.scan()
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        self.assertEqual(len(before), 2)
        self.bundle["max_bytes"] = sum(map(len, before.values()))
        self.bundle["policy"] = "changed"
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.scan()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.folder.iterdir()})
        self.bundle["policy"] = "p1"
        self.assertEqual(self.scan()["metrics"]["automatic"]["reused"], 1)
        self.assertEqual(probe.call_count, 2)

    def test_prior_success_on_older_recording(self):
        _, probe, _ = self.mocks()
        self.row["seen"] = dict(ok=True, media="a"*64, range=[0, 3], policy="p1", analyzer="v1")
        result = self.scan()["historical"][0]
        self.assertEqual(result["visual"]["status"], "stale")
        self.assertEqual(result["automatic"]["status"], "review")
        probe.assert_called_once()
        for change in (dict(ok=False), dict(range=[1, 3]), dict(private_chat=True), dict(unexpected=True)):
            old = self.row["seen"]
            self.row["seen"] = dict(old, **change)
            self.assertEqual(self.scan()["metrics"]["automatic"]["held"], 1)
            self.row["seen"] = old
        self.row["acted"] = dict(result="blocked")
        self.assertEqual(self.scan()["metrics"]["automatic"]["held"], 1)
        probe.assert_called_once()

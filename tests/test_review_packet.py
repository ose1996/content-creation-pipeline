"""Offline option tests. No account, media or network access."""
import sys
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from review_packet import authorize, prepare


class Packet(unittest.TestCase):
    def setUp(self):
        self.row = dict(id="a", purpose="set", ready=True, banked=False, source_hash="s", preview_hash="p",
                        tools="v1", full_set=True, start=1, end=11)
        self.plan = dict(framing_ok=True, freeze_free=True)
        self.cache = {}

    def option(self, previous=None, **changes):
        return prepare(self.row, {**self.plan, **changes}, previous, self.cache)

    def comment(self, packet):
        return dict(text=f"Approve v{packet['version']} · {packet['code']}", account="editor",
                    digest=packet["digest"], created_at=datetime.now(timezone.utc).isoformat())

    def test_private_proof_without_copy(self):
        packet = self.option()
        self.assertFalse(packet["issues"])
        self.assertEqual(packet, self.option(packet, copy={"draft": 1}))
        proof = authorize(packet, self.row, self.plan, self.comment(packet), "editor", self.cache)
        self.assertEqual(proof, packet["plan"])
        proof["ranges"].clear()
        self.assertEqual(packet["plan"]["ranges"], [[1, 11]])

    def test_approval(self):
        packet = self.option()
        approval = self.comment(packet)
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        for bad in (dict(text="Approved"), dict(account="other"), dict(digest="old"),
                    dict(created_at=packet["posted_at"]), dict(created_at=future)):
            with self.assertRaises(ValueError):
                authorize(packet, self.row, self.plan, {**approval, **bad}, "editor", self.cache)
        for changed in (dict(id="b"), dict(tools="v2"), dict(source_hash="new"),
                        dict(preview_hash="other"), dict(banked=True)):
            with self.assertRaises(ValueError):
                authorize(packet, {**self.row, **changed}, self.plan, approval, "editor", self.cache)
        packet["plan"]["audio"] = "mute"
        with self.assertRaises(ValueError):
            authorize(packet, self.row, self.plan, approval, "editor", self.cache)

    def test_checks_and_revision(self):
        packet = self.option()
        count = len(self.cache)
        self.assertEqual(packet, self.option(packet))
        self.assertEqual(count, len(self.cache))
        updated = self.option(packet, overlays=[dict(text="Set", start=0, end=2)])
        self.assertEqual(len(self.cache), count + 1)
        self.assertEqual(updated["version"], 2)
        self.assertIn("plan.overlays", updated["changes"])
        with self.assertRaises(ValueError):
            authorize(updated, self.row, updated["plan"], self.comment(packet), "editor", self.cache)
        self.assertTrue(self.option(ranges=[[1, 10]])["issues"])
        self.assertTrue(self.option(framing_ok=None)["issues"])
        self.assertTrue(self.option(freeze_free=False)["issues"])

    def test_talk(self):
        self.row.update(purpose="exchange", words=[dict(start=3, end=4, w="How?"),
                                                  dict(start=7, end=8, w="Slowly.")])
        self.assertIn("context", self.option()["checks"])
        self.plan.update(context="Question then reply", ranges=[[1, 5], [6, 11]])
        self.assertFalse(self.option()["issues"])
        self.assertTrue(self.option(ranges=[[1, 3.5], [6, 11]])["issues"])
        self.assertTrue(self.option(format="voiceover")["issues"])
        self.assertFalse(self.option(format="voiceover", payoff="Move slowly")["issues"])
        self.assertTrue(self.option(audio="mute")["issues"])
        self.plan.update(caption_ok=True)
        self.assertFalse(self.option(captions=[dict(text="Slowly", start=5, end=6)])["issues"])
        self.assertTrue(self.option(captions=[dict(text="Quickly", start=5, end=6)])["issues"])

    def test_bad_input(self):
        title = dict(text="Title", start=1, end=2)
        self.row.update(ranges=[[1, 4], [5, 11]])
        for bad in (dict(ranges=[[1, 11]]), dict(ranges=[[0, 3]]), dict(transition="fade"),
                    dict(ranges=[[1, float("nan")]]), dict(overlays=[dict(title, text=chr(0))]), dict(logo=True), dict(crop="fill"),
                    dict(overlays=[title, title]), dict(captions=[dict(title, end=12)])):
            with self.assertRaises(ValueError):
                self.option(**bad)

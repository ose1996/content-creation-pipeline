"""Exercise one private packet end to end with a generated picture and tone."""
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import footage


def fixture(sha):
    def observed(a, b):
        return dict(range=[a, b], ok=True, media=sha)

    live = dict(sid="synthetic", duration_s=15,
                sets={"0": dict(n=1, reps=3, setup_at=1, end_at=4, continuous=True, in_frame=True)},
                candidates=[dict(id="lift", kind="Lift", set=1, start=0, end=5, reaction=True),
                            dict(id="talk", kind="Q&A", start=5, end=10, seen=observed(5, 10)),
                            dict(id="tip", kind="Insight", start=10, end=15, seen=observed(10, 15))],
                banked=[dict(id="hold", kind="Insight", start=11, end=15, reason="prior use")])
    words = [dict(start=6, end=7, w="Choosing weights?"), dict(start=8, end=9, w="Ten."),
             dict(start=11, end=12, w="Start light.")]
    plan = dict(framing_ok=True, freeze_free=True)
    return dict(offline_review=True, access="private", reviewer="editor", source_hash=sha,
                max_bytes=20_000_000, live=live, manifest=dict(transcript=dict(words=words)),
                plans=dict(lift=plan, talk=dict(plan, context="Question and reply"),
                           tip=dict(plan, caption_ok=True, captions=[dict(text="Start light.", start=1, end=2)])))


class Offline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / "fixture.mp4"
        self.folder = self.root / "review"
        self.ffmpeg = Path(os.environ.get("FIXTURE_FFMPEG", footage.autoedit.FFMPEG)).resolve()
        for mock in [patch.object(footage, "ROOT", self.root), patch.object(footage.autoedit, "FFMPEG", self.ffmpeg)]:
            mock.start()
            self.addCleanup(mock.stop)

    def test_one_live(self):
        with footage.render_lock(self.root / "workspace"):
            subprocess.run([self.ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=160x240:r=30",
                            "-f", "lavfi", "-i", "sine=f=440", "-t", "15", "-c:v", "libx264",
                            "-c:a", "aac", self.video], check=True)
        bundle = fixture(footage.autoedit.file_sha256(self.video))

        def run(approvals=None):
            return footage.run(bundle, self.video, self.folder, approvals)

        first = run()
        self.assertEqual(first["shortfall"], 0)
        self.assertEqual(len(first["clips"]), 3)
        self.assertFalse(first["proofs"])
        self.assertFalse(any(x["issues"] for x in first["options"]))
        self.assertIn("prior use", (self.folder / "review.html").read_text())
        bundle["plans"]["tip"]["overlays"] = [dict(text="Test 100%", start=0, end=1)]
        revised = run()
        self.assertEqual([p["version"] for p in revised["options"]], [1, 1, 2])
        option = revised["options"][2]
        approval = {"tip": dict(account="editor", digest=option["digest"],
                                text=f"Approve v2 · {option['code']}", created_at=datetime.now(timezone.utc).isoformat())}
        proof = run(approval)
        media = self.folder / proof["proofs"][option["digest"]]["file"]
        self.assertNotEqual(footage.autoedit.file_sha256(media), proof["clips"]["tip"]["sha256"])
        self.assertAlmostEqual(footage.autoedit.stream_seconds(media, "v"), 5, delta=0.2)
        with patch.object(footage, "encode_clip", side_effect=AssertionError), \
                patch.object(footage.moment_index, "build", side_effect=AssertionError):
            self.assertEqual(proof, run(approval))
            (self.folder / "review.html").write_text("modified")
            with self.assertRaisesRegex(ValueError, "display"):
                run(approval)
            self.assertEqual(proof, run())
            bundle["plans"]["tip"]["overlays"][0]["end"] = 0.8
            with self.assertRaisesRegex(ValueError, "review"):
                run(approval)
            media.write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "changed media"):
                bundle["plans"]["tip"]["overlays"][0]["end"] = 1
                run(approval)

    def test_limits_and_ownership(self):
        self.video.touch()
        with self.assertRaises(PermissionError):
            footage.run(dict(offline_review=True, access="public"), self.video, self.folder)
        store = footage.Store(self.folder, 100)
        with self.assertRaisesRegex(ValueError, "limit"):
            store.put("large", bytes(101))
        with footage.render_lock(self.root / "workspace"):
            with self.assertRaises(FileExistsError):
                with footage.render_lock(self.root / "workspace"):
                    self.fail()
            self.assertTrue((self.root / "workspace/.render.lock").exists())
        with self.assertRaisesRegex(ValueError, "storage"):
            store.media(self.video, {}, "tools")
        with self.assertRaisesRegex(ValueError, "Unconfirmed"):
            store.limit = 1000
            spec = dict(ranges=None, audio=None, captions=None, overlays=None)
            (self.folder / ("clip-" + footage.key([spec, "other"]) + ".mp4")).touch()
            store.media(self.video, {}, "other")

    def test_proof_receipt_survives_process_boundary(self):
        # Only the proof map changes on approval. Check persisted state, then
        # exercise recovery independently of the in-memory candidate objects.
        with footage.render_lock(self.root / "workspace"):
            subprocess.run([self.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=s=240x320:r=30", "-t", "5", "-an", "-c:v", "libx264", self.video], check=True)
        bundle = fixture(footage.autoedit.file_sha256(self.video))
        bundle["live"].update(duration_s=5, candidates=bundle["live"]["candidates"][:1], banked=[])
        bundle["manifest"] = dict(has_audio=False)
        bundle["plans"] = dict(lift=dict(framing_ok=True, freeze_free=True, audio="mute",
                                         overlays=[dict(text="Lift", start=0, end=1)]))
        state = footage.run(bundle, self.video, self.folder)
        self.assertEqual(state["shortfall"], 2)
        opt = state["options"][0]
        comments = {"lift": dict(account="editor", created_at=datetime.now(timezone.utc).isoformat(),
                                 text=f"Approve v1 · {opt['code']}", digest=opt["digest"])}
        proof = footage.run(bundle, self.video, self.folder, comments)
        self.assertEqual(footage.read(self.folder / "packet.json"), proof)
        self.assertIn(opt["digest"], proof["proofs"])
        with patch.object(footage, "encode_clip", side_effect=AssertionError), \
                patch.object(footage.moment_index, "build", side_effect=AssertionError):
            self.assertEqual(footage.run(bundle, self.video, self.folder, comments), proof)
            (self.folder / "review.html").write_text("interrupted")
            with self.assertRaisesRegex(ValueError, "display"):
                footage.run(bundle, self.video, self.folder, comments)
            self.assertEqual(footage.run(bundle, self.video, self.folder), proof)
            bundle["plans"]["lift"]["overlays"][0]["text"] = "Changed"
            with self.assertRaisesRegex(ValueError, "review"):
                footage.run(bundle, self.video, self.folder, comments)
            bundle["plans"]["lift"]["overlays"][0]["text"] = "Lift"
            (self.folder / proof["proofs"][opt["digest"]]["file"]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed media"):
                footage.run(bundle, self.video, self.folder, comments)

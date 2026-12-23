"""QA evidence across a sampler change, and the three export paths (script render, reuse, voiceover). Everything
outside the check itself is mocked; no render, model or service call."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autoedit
import frame_coverage
import locker_room as room
import logbook
import voiceover

ON = {"locker_room_exclusion": True}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        (self.root / "data").mkdir()
        (self.root / "out").mkdir()
        self.cfg = {"name": "t", "data": self.root / "data", "out": self.root / "out", "dir": self.root,
                    "env": {}, "broll": dict(ON)}
        self.file = self.root / "out" / "a.mp4"
        self.file.write_bytes(b"synthetic export")
        self.sha = autoedit.file_sha256(self.file)


class Evidence(Base):
    def saved(self, name, check):
        d = self.cfg["data"] / "drafts" / "s"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps(check))

    def test_neither_version_reads_the_other(self):
        legacy = "export-check-v1.json"
        new = logbook.check_name(self.cfg, "", 1)
        self.assertEqual(new, f"export-check-v1.{frame_coverage.SAMPLER}.json")
        self.saved(legacy, {"problems": [], "sha256": self.sha})
        self.assertIsNone(logbook.export_check(self.cfg, "s", 1))  # new code, old pass
        for bad in ({"problems": [], "sha256": self.sha},
                    {"problems": [], "sha256": self.sha, "locker": {"sampler": "old", "policy": room.VERSION,
                                                                    "sha256": self.sha}},
                    {"problems": [], "sha256": "other", "locker": {"sampler": frame_coverage.SAMPLER,
                                                                   "policy": room.VERSION, "sha256": self.sha}}):
            self.saved(new, bad)
            self.assertIsNone(logbook.export_check(self.cfg, "s", 1))
        with patch("locker_room.inspect", return_value=(True, "", None)):
            problems, binding = room.finished(self.cfg, self.file, 3.0)
        check = autoedit.qa_evidence(self.cfg["data"] / "drafts" / "s" / new, {"problems": []}, self.file, self.sha,
                                     binding)
        self.saved(new, check)
        self.assertEqual((problems, logbook.export_check(self.cfg, "s", 1)), ([], check))
        # earlier code reads only the old name, which the new check never writes
        (self.cfg["data"] / "drafts" / "s" / legacy).unlink()
        off = dict(self.cfg, broll={})
        self.assertIsNone(logbook.export_check(off, "s", 1))

    def test_rule_off_is_unchanged(self):
        self.cfg["broll"] = {}
        self.assertEqual(logbook.check_name(self.cfg, "-c2", 3), "export-check-c2-v3.json")
        self.saved("export-check-v1.json", {"problems": []})
        self.assertEqual(logbook.export_check(self.cfg, "s", 1), {"problems": []})
        self.assertEqual(room.finished(self.cfg, self.file, 3.0), ([], None))

    def test_a_render_from_other_sampling_rules_is_not_the_same_render(self):
        man = {"path": str(self.file), "source_id": "s", "transcript": {}}
        with patch("autoedit.pins", return_value={}):
            on, off = autoedit.render_key(self.cfg, {}, man), autoedit.render_key(dict(self.cfg, broll={}), {}, man)
            with patch("locker_room.SAMPLER", "next"):
                self.assertNotEqual(autoedit.render_key(self.cfg, {}, man), on)
        self.assertNotEqual(on, off)


class Exports(Base):
    def reuse(self, verdict):
        made = {"output": str(self.file), "sha256": self.sha, "check": {"problems": [], "sha256": self.sha},
                "res": {"status": "ready", "meta": {}, "expected_s": 3.0}}
        with patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", **verdict):
            return autoedit.reuse_render(self.cfg, "s", {"version": 1}, made, self.root / "ready")

    def test_reuse(self):
        for verdict, code in (({"return_value": False}, "exclusion"), ({"return_value": None}, "unknown"),
                              ({"side_effect": frame_coverage.QAError("short")}, "coverage")):
            with self.assertRaises(frame_coverage.QAError) as caught:
                self.reuse(verdict)
            self.assertEqual(caught.exception.qa_code, code)
            self.assertFalse((self.root / "ready").exists())
            self.assertIsNone(logbook.export_check(self.cfg, "s", 1))
            (self.cfg["data"] / "locker-room-checks.json").unlink(missing_ok=True)
        self.reuse({"return_value": True})
        self.assertEqual(logbook.export_check(self.cfg, "s", 1)["locker"]["sampler"], frame_coverage.SAMPLER)

    def test_script_export(self):
        plan = {"scenes": [], "version": 1, "mode": "full_take", "title": "A"}
        man = {"path": str(self.file), "filename": "a.mov", "duration_s": 3.0, "transcript": {"words": []}}
        ran = subprocess.CompletedProcess([], 0, "", "")

        def render(cfg, job, props, out, **kw):
            out.write_bytes(b"synthetic export")

        def run(verdict):
            with patch("autoedit.RENDER", self.root / "render"), patch("autoedit.cut", return_value=3.0), \
                    patch("autoedit.broll_shots", return_value=([], 0, 0, [], 3.0)), patch("autoedit.run", return_value=ran), \
                    patch("autoedit.render", side_effect=render), patch("autoedit.clips_cover", return_value=[]), \
                    patch("autoedit.checked_export", return_value={"problems": []}), \
                    patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", **verdict):
                (self.root / "render" / "src").mkdir(parents=True, exist_ok=True)
                (self.root / "render" / "src" / "Short.tsx").write_text("x")
                return autoedit.render_plan(self.cfg, "src_s", man, plan, False, self.root / "ready")
        with self.assertRaises(frame_coverage.QAError) as caught:
            run({"return_value": False})
        self.assertEqual(caught.exception.qa_code, "exclusion")
        self.assertIn("QA failed", str(caught.exception))
        self.assertFalse((self.root / "ready").exists())
        self.assertEqual(len(list(self.cfg["out"].glob("*(FAILED QA).mp4"))), 1)
        (self.cfg["data"] / "locker-room-checks.json").unlink(missing_ok=True)
        res = run({"return_value": True})
        got = logbook.export_check(self.cfg, "src_s", 1)
        self.assertEqual((got["locker"]["expected_s"], got["sha256"]),
                         (3.0, autoedit.file_sha256(Path(res["output"]))))

    def test_voiceover_export(self):
        take = {"id": "vo_abcdef", "version": 1, "local": str(self.root / "take" / "r.m4a")}
        (self.root / "take").mkdir()
        plan = {"title": "B", "hash": "h", "voice": {"from": 0, "to": 3, "seconds": 3.0},
                "take": {"narration": "n.wav"}, "captions": [], "overlay": {"title": "B", "label": None},
                "timeline": [{"clip": "c.mov", "in": 0, "out": 3, "from": 0, "to": 3}]}
        ran = subprocess.CompletedProcess([], 0, "", "")

        def render(cfg, job, props, out, **kw):
            out.write_bytes(b"synthetic voiceover")

        def run(verdict):
            with patch("autoedit.RENDER", self.root / "render"), patch("autoedit.static_gain", return_value=0), \
                    patch("autoedit.run", return_value=ran), patch("autoedit.broll_clip", return_value=3.0), \
                    patch("autoedit.clips_cover", return_value=[]), patch("autoedit.render", side_effect=render), \
                    patch("autoedit.qa_video", return_value=[]), \
                    patch("autoedit.verify_export", return_value={"problems": []}), \
                    patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", **verdict):
                return voiceover.render(self.cfg, take, plan)
        with self.assertRaises(frame_coverage.QAError) as caught:
            run({"side_effect": frame_coverage.QAError("incomplete frame coverage")})
        self.assertEqual(caught.exception.qa_code, "coverage")
        self.assertEqual(list((self.root / "take").glob("export-check*")), [])
        (self.cfg["data"] / "locker-room-checks.json").unlink(missing_ok=True)
        out = run({"return_value": True})
        saved = json.loads((self.root / "take" / logbook.check_name(self.cfg, "", 1)).read_text())
        self.assertTrue(room.bound(saved))
        self.assertEqual(saved["sha256"], autoedit.file_sha256(out))


if __name__ == "__main__":
    unittest.main()

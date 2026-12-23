"""QA evidence across a sampler change, and the three export paths (script render, reuse, voiceover). Everything
outside the check itself is mocked; no render, model or service call."""
import json
from pathlib import Path
import sqlite3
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


def passed(sha, **changes):
    locker = {"sampler": frame_coverage.SAMPLER, "policy": room.VERSION, "sha256": sha, "expected_s": 3.0,
              "interval": [0.0, 3.0], "picture_s": 3.0, **changes}
    return {"problems": [], "sha256": sha, "locker": {k: v for k, v in locker.items() if v is not None}}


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
        ends = patch.object(frame_coverage.Coverage, "picture_s", lambda self: 3.0)  # nothing here is a real video
        ends.start()
        self.addCleanup(ends.stop)

    def approved(self, ref, seconds=3.0, version=1):
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        con.execute("create table if not exists drafts (source_id text primary key, meta text)")
        con.execute("insert or replace into drafts values (?, ?)",
                    (ref, json.dumps({"expected_s": seconds, "meta": {"script_version": version}})))
        con.commit()
        con.close()


class ApprovedLength(Base):
    def saved(self, check):
        d = self.cfg["data"] / "drafts" / "s"
        d.mkdir(parents=True, exist_ok=True)
        (d / logbook.check_name(self.cfg, "", 1)).write_text(json.dumps(check))
        return logbook.export_check(self.cfg, "s", 1)

    def test_only_a_whole_export_pass_of_the_approved_length_counts(self):
        good = passed(self.sha)
        self.assertIsNone(self.saved(good))  # production has no record of an approved length
        self.approved("s")
        self.assertEqual(self.saved(good), good)
        for changes in ({"interval": None}, {"expected_s": None}, {"interval": "whole"}, {"interval": [1.0, 3.0]},
                        {"interval": [0.0, 9.0]}, {"expected_s": 2.5}, {"sampler": "old"}, {"sha256": "other"}):
            self.assertIsNone(self.saved(passed(self.sha, **changes) | {"sha256": self.sha}), changes)
        self.approved("s", version=2)
        self.assertIsNone(self.saved(good))
        (self.cfg["data"] / "voiceover.json").write_text(json.dumps(
            {"takes": {"s": {"version": 1, "plan": {"voice": {"seconds": 3.0}}}}}))
        self.assertEqual(self.saved(good), good)

    def test_an_export_without_an_approved_length_is_held(self):
        with patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", return_value=True):
            for length in (None, 0, float("nan")):
                problems, binding = room.finished(self.cfg, self.file, length)
                self.assertEqual((problems[0].qa_code, binding), ("coverage", None), length)
            problems, binding = room.finished(self.cfg, self.file, 3.0)
        self.assertEqual((problems, binding["interval"], binding["expected_s"]), ([], [0.0, 3.0], 3.0))


class UnchangedBehaviour(Base):
    def test_rule_off_is_unchanged(self):
        self.cfg["broll"] = {}
        self.assertEqual(logbook.check_name(self.cfg, "-c2", 3), "export-check-c2-v3.json")
        d = self.cfg["data"] / "drafts" / "s"
        d.mkdir(parents=True)
        (d / "export-check-v1.json").write_text(json.dumps({"problems": []}))
        self.assertEqual(logbook.export_check(self.cfg, "s", 1), {"problems": []})
        self.assertEqual(room.finished(self.cfg, self.file, 3.0), ([], None))

    def test_a_render_from_other_sampling_rules_is_not_the_same_render(self):
        man = {"path": str(self.file), "source_id": "s", "transcript": {}}
        with patch("autoedit.pins", return_value={}):
            on, off = autoedit.render_key(self.cfg, {}, man), autoedit.render_key(dict(self.cfg, broll={}), {}, man)
            with patch("locker_room.SAMPLER", "next"):
                self.assertNotEqual(autoedit.render_key(self.cfg, {}, man), on)
        self.assertNotEqual(on, off)


class BoundExports(Base):
    def reuse(self, verdict):
        made = {"output": str(self.file), "sha256": self.sha, "check": {"problems": [], "sha256": self.sha},
                "res": {"status": "ready", "meta": {}, "expected_s": 3.0}}
        with patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", **verdict):
            return autoedit.reuse_render(self.cfg, "s", {"version": 1}, made, self.root / "ready")

    def test_reused_export_is_bound_and_reports_its_numbers(self):
        for verdict, code in (({"return_value": False}, "exclusion"), ({"return_value": None}, "unknown"),
                              ({"side_effect": frame_coverage.QAError("short", qa_facts={"decoded_s": 2.0})},
                               "coverage")):
            with self.assertRaises(frame_coverage.QAError) as caught:
                self.reuse(verdict)
            self.assertEqual(caught.exception.qa_code, code)
            self.assertEqual(caught.exception.qa_facts, {"decoded_s": 2.0} if code == "coverage" else {})
            self.assertFalse((self.root / "ready").exists())
            self.assertIsNone(logbook.export_check(self.cfg, "s", 1))
            (self.cfg["data"] / "locker-room-checks.json").unlink(missing_ok=True)
        self.reuse({"return_value": True})
        self.approved("s")
        self.assertEqual(logbook.export_check(self.cfg, "s", 1)["locker"]["sampler"], frame_coverage.SAMPLER)

    def test_script_export_is_bound_to_its_approved_length(self):
        plan = {"scenes": [], "version": 1, "mode": "full_take", "title": "A"}
        man = {"path": str(self.file), "filename": "a.mov", "duration_s": 3.0, "transcript": {"words": []}}
        ran = subprocess.CompletedProcess([], 0, "", "")

        def render(cfg, job, props, out, **kw):
            out.write_bytes(b"synthetic export")

        def run(verdict, short=()):
            with patch("autoedit.RENDER", self.root / "render"), patch("autoedit.cut", return_value=3.0), \
                    patch("autoedit.broll_shots", return_value=([], 0, 0, [], 3.0)), patch("autoedit.run", return_value=ran), \
                    patch("autoedit.render", side_effect=render), \
                    patch("autoedit.clips_cover", return_value=list(short)), \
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
        self.approved("src_s")
        got = logbook.export_check(self.cfg, "src_s", 1)
        self.assertEqual((got["locker"]["expected_s"], got["sha256"]),
                         (3.0, autoedit.file_sha256(Path(res["output"]))))

    def test_changed_bytes_and_short_clips_carry_a_code(self):
        for call in (lambda: autoedit.qa_evidence(self.root / "c.json", {"problems": []}, self.file, "0" * 64),
                     lambda: self.short_clip_render()):
            with self.assertRaises(frame_coverage.QAError) as caught:
                call()
            self.assertEqual(caught.exception.qa_code, "unknown")

    def short_clip_render(self):
        plan = {"scenes": [], "version": 1, "mode": "full_take", "title": "A"}
        man = {"path": str(self.file), "filename": "a.mov", "duration_s": 3.0, "transcript": {"words": []}}
        (self.root / "render" / "src").mkdir(parents=True, exist_ok=True)
        (self.root / "render" / "src" / "Short.tsx").write_text("x")
        with patch("autoedit.RENDER", self.root / "render"), patch("autoedit.cut", return_value=3.0), \
                patch("autoedit.broll_shots", return_value=([], 0, 0, [], 3.0)), \
                patch("autoedit.run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                patch("autoedit.clips_cover", return_value=["c.mov has 1 s of picture"]):
            autoedit.render_plan(self.cfg, "src_s", man, plan, False, None)

    def test_voiceover_export_is_bound_to_its_read(self):
        take = {"id": "vo_abcdef", "version": 1, "local": str(self.root / "voiceover" / "vo_abcdef" / "r.m4a")}
        (self.root / "voiceover" / "vo_abcdef").mkdir(parents=True)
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
        self.assertEqual(list((self.root / "voiceover" / "vo_abcdef").glob("export-check*")), [])
        (self.cfg["data"] / "locker-room-checks.json").unlink(missing_ok=True)
        out = run({"return_value": True})
        (self.cfg["data"] / "voiceover.json").write_text(json.dumps(
            {"takes": {"vo_abcdef": {"version": 1, "plan": {"voice": {"seconds": 3.0}}}}}))
        saved = logbook.export_check(self.cfg, "vo_abcdef", 1)
        self.assertEqual(saved["sha256"], autoedit.file_sha256(out))


class Eligibility(Base):
    def test_no_approved_length_means_nothing_is_inspected(self):
        with patch("locker_room.inspect", side_effect=AssertionError("inspected")):
            for length in (None, 0, -1, True, float("nan"), float("inf"), "3"):
                problems, binding = room.finished(self.cfg, self.file, length)
                self.assertEqual((problems[0].qa_code, binding), ("coverage", None), length)
        self.assertFalse((self.cfg["data"] / "locker-room-checks.json").exists())

    def test_a_length_near_the_approved_one_is_not_the_checked_endpoint(self):
        def bound(**changes):
            return room.bound(passed(self.sha, **changes), 3.0)
        self.assertTrue(bound())
        for changes in ({"interval": [0.0, 2.5]}, {"picture_s": None}, {"interval": [0.0, 3.4]},
                        {"picture_s": 2.4, "interval": [0.0, 2.4]}):
            self.assertFalse(bound(**changes), changes)

    def test_an_unreadable_file_says_so(self):
        why = logbook.evidence_problem(self.cfg, "s", self.root / "out" / "gone.mp4", 1)
        self.assertIn("couldn't be read", why)
        self.assertNotIn("no passed playback check", why)


class Upgrade(Base):
    def test_a_verdict_for_other_bytes_is_not_bound(self):
        def inspect(cfg, path, expected_s=None, known=None, **kw):
            known.update(sha256="0" * 64, end=3.0, picture_s=3.0)
            return True, "", None
        with patch("locker_room.inspect", inspect):
            problems, binding = room.finished(self.cfg, self.file, 3.0)
        self.assertEqual((problems[0].qa_code, binding), ("coverage", None))

    def test_an_earlier_verdict_holds_the_export_without_a_call(self):
        s = self.file.stat()
        old = "locker:" + room.common.digest([str(self.file.resolve()), s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns,
                                             s.st_ctime_ns, 0.0, 3, room.VERSION], 48)
        (self.cfg["data"] / "locker-room-checks.json").write_text(json.dumps({old: True}))
        with patch("ingest.probe", return_value={"duration_s": 3}), \
                patch("locker_room._sample", side_effect=AssertionError("a visual call")):
            problems, binding = room.finished(self.cfg, self.file, 3.0)
        self.assertEqual((problems[0].qa_code, binding), ("coverage", None))
        self.assertIn(room.EARLIER, problems[0])

    def held_without_a_call(self, record: str, words: str, path=None):
        store = self.cfg["data"] / "locker-room-checks.json"
        store.write_text(record)
        with patch("ingest.probe", return_value={"duration_s": 3}), \
                patch("locker_room._sample", side_effect=AssertionError("a visual call")):
            ok, why, code = room.inspect(self.cfg, path or self.file, 0.0, 3.0)
        self.assertEqual((ok, code), (None, "coverage"), why)
        self.assertIn(words, why)
        self.assertEqual(store.read_text(), record)  # nothing migrated or rewritten

    def test_any_earlier_verdict_stops_new_checks_of_every_file(self):
        other = self.root / "out" / "substitute.mp4"
        other.write_bytes(b"another clip")
        for path in (self.file, other):
            self.held_without_a_call(json.dumps({"locker:of-some-other-range": True}), room.EARLIER, path)

    def test_a_record_that_cannot_be_read_holds(self):
        for record in ("{", "[]", "null"):
            self.held_without_a_call(record, room.BAD_CACHE)

    def test_a_current_pass_is_still_read_beside_earlier_verdicts(self):
        store = self.cfg["data"] / "locker-room-checks.json"
        with patch("locker_room._sample", return_value=True):
            self.assertIs(room.inspect(self.cfg, self.file, 0.0, 3.0)[0], True)
        store.write_text(json.dumps(dict(json.loads(store.read_text()), **{"locker:x": True})))
        with patch("locker_room._sample", side_effect=AssertionError("a visual call")):
            self.assertIs(room.inspect(self.cfg, self.file, 0.0, 3.0)[0], True)
        key = next(k for k in json.loads(store.read_text()) if k != "locker:x")
        self.held_without_a_call(json.dumps({key: True}), room.BAD_CACHE)

    def test_a_render_recorded_before_the_upgrade_is_reused_not_made_again(self):
        plan = {"scenes": [], "version": 1, "mode": "full_take"}
        man = {"path": str(self.file), "source_id": "s", "transcript": {}}
        with patch("autoedit.pins", return_value={}), patch("common.one_pass", return_value=True), \
                patch("autoedit.reuse_render", return_value="reused") as reuse:
            key = autoedit.render_key(self.cfg, plan, man, sampled=False)
            (self.cfg["data"] / autoedit.RENDERS).write_text(json.dumps(
                {key: {"output": str(self.file), "sha256": self.sha}}))
            self.assertEqual(autoedit.render_plan(self.cfg, "s", man, plan, False, None), "reused")
        reuse.assert_called_once()


if __name__ == "__main__":
    unittest.main()

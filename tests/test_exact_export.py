"""require_exact_export with the locker-room rule off: every release boundary still holds a post to the exact bytes of
a passed export check, with no visual call. The boundary tests are the locker-room ones, run under that policy.
Synthetic files; every service is mocked."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
import frame_coverage
import locker_room
import logbook
import release
import script
import status
import voiceover
import test_metricool_auto as tm
import test_preview_delivery as tp

EXACT = {"require_exact_export": True, "broll": {"locker_room_exclusion": False}}


def no_visual_calls(case):
    for name in ("_sample", "_still"):
        p = patch.object(locker_room, name, side_effect=AssertionError("a visual check"))
        p.start()
        case.addCleanup(p.stop)


class PublishBoundaries(tp.ReleaseBoundaries):
    """Sharing by link (every attempt), each direct send, the package and its last moment."""
    test_the_release_gate_refuses_the_other_versions_evidence = None

    def rule_on(self):
        no_visual_calls(self)
        self.cfg.update(EXACT)
        self.new_p = self.check_p  # the plain name, and no record until current() writes one
        self.check_p.unlink()

    def test_release_local_change_package_assets_and_the_gate(self):
        self.eligible()
        render = {"file": self.out.name, "sha256": tp.SHA, "version": 1}
        pk = {**render, "version": 1}
        with patch.object(release, "drive_check", return_value=None):
            assets = lambda: release.package_asset_problems(self.cfg, self.con, tp.REF, pk)  # noqa: E731
            self.assertIn("no passed playback check", assets()[0])
            self.assertIn("playback check", tp.pd.release_gate(self.cfg, tp.REF, tp.CARD, self.out)[0])
            for bad in ("not json", "[]", json.dumps({"problems": []}), json.dumps({"sha256": tp.SHA}),
                        json.dumps({"problems": ["x"], "sha256": tp.SHA})):
                self.check_p.write_text(bad)
                self.assertTrue(assets(), bad)
                self.assertTrue(logbook.evidence_problem(self.cfg, tp.REF, self.out, 1), bad)
            self.current()
            self.assertEqual(assets(), [])
            self.assertIsNone(tp.pd.release_gate(self.cfg, tp.REF, tp.CARD, self.out)[0])
            self.assertIsNone(logbook.file_problem(self.cfg, self.synced))
        self.assertIsNone(release.local_change(self.cfg, self.con, tp.REF, render))
        self.out.write_bytes(b"changed")
        self.assertIn("changed since", release.local_change(self.cfg, self.con, tp.REF, render))
        self.assertTrue(logbook.evidence_problem(self.cfg, tp.REF, self.out, 1))
        self.assertTrue(logbook.file_problem(self.cfg, self.synced))
        self.assertIn("couldn't be read", logbook.evidence_problem(self.cfg, tp.REF, self.root / "gone.mp4", 1))

    def test_both_off_is_unchanged(self):
        for extra in ({}, {"require_exact_export": False}):
            cfg = {**self.cfg, **extra}
            if not extra:
                del cfg["require_exact_export"]
            self.assertIsNone(logbook.sha_problem(cfg, tp.REF, 1, "0" * 64))
            self.assertIsNone(logbook.evidence_problem(cfg, tp.REF, self.root / "gone.mp4", 1))
            self.assertIsNone(release.local_change(cfg, self.con, tp.REF, {"file": self.out.name, "sha256": "0"}))
            self.assertEqual(logbook.playback({"problems": []}, cfg), logbook.playback({"problems": []}))


class AutomaticCopy(tm.EvidenceAtShare):
    """The automatic release's Drive copy asks again between the copy's readback and its link."""

    def ready_with_evidence(self):
        no_visual_calls(self)
        pk = self.go()
        self.w.cfg.update(require_exact_export=True, broll={"locker_room_exclusion": False})
        saved = self.w.cfg["data"] / "drafts" / self.key.partition("#")[0]
        cut = self.key.partition("#")[2]
        saved = saved / logbook.check_name(self.w.cfg, f"-{cut}" if cut else "", pk["version"])
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps({"problems": [], "sha256": pk["sha256"]}))
        return saved


class Policy(tp.Base):
    def setUp(self):
        super().setUp()
        no_visual_calls(self)
        self.cfg.update(EXACT)
        self.ref = tp.REF

    def test_an_option_that_is_not_true_or_false_is_an_error(self):
        for bad in (None, "true", 1, 0):
            with self.assertRaises(ValueError):
                logbook.sha_problem({**self.cfg, "require_exact_export": bad}, self.ref, 1, tp.SHA)
        (self.root / "p").mkdir()
        (self.root / "p" / "pipeline.json").write_text(json.dumps({"require_exact_export": "yes"}))
        with patch.object(common, "PIPELINES", self.root), self.assertRaises(SystemExit) as caught:
            common.pipeline("p", create=False)
        self.assertIn("require_exact_export", str(caught.exception))

    def test_evidence_saved_with_the_rule_on_is_read_as_it_is_and_the_rule_still_needs_its_own(self):
        sampled = self.check_p.parent / f"export-check-v1.{frame_coverage.SAMPLER}.json"
        self.check_p.rename(sampled)
        before = sampled.read_bytes()
        self.assertIsNone(logbook.sha_problem(self.cfg, self.ref, 1, tp.SHA))
        self.assertTrue(logbook.sha_problem(self.cfg, self.ref, 2, tp.SHA))
        self.assertEqual(sampled.read_bytes(), before)
        sampled.rename(self.check_p)
        on = {**self.cfg, "broll": {"locker_room_exclusion": True}}
        self.assertTrue(logbook.sha_problem(on, self.ref, 1, tp.SHA))
        self.assertIn("before the current sampler", logbook.evidence_detail(on, self.ref, 1, self.out))
        self.assertEqual(logbook.evidence_detail(self.cfg, self.ref, 1, self.out), "")
        self.out.write_bytes(b"changed")
        for cfg in (on, self.cfg):
            self.assertIn("changed since", logbook.evidence_detail(cfg, self.ref, 1, self.out))

    def test_a_pass_is_saved_whole_and_only_for_the_files_bytes(self):
        path = self.root / "c.json"
        save = lambda check: logbook.save_export_check(self.cfg, path, check, self.out)  # noqa: E731
        save({"problems": [], "sha256": tp.SHA})
        before = path.read_bytes()
        for check in ({"problems": []}, {"problems": [], "sha256": "0" * 64}, {}):
            with self.assertRaises(frame_coverage.QAError):
                save(check)
        with patch("logbook.os.replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            save({"problems": [], "sha256": tp.SHA})
        self.assertEqual((path.read_bytes(), list(self.root.glob(".*.tmp"))), (before, []))
        save({"problems": ["frozen"]})
        self.assertEqual(json.loads(path.read_text()), {"problems": ["frozen"]})

    def test_summaries_say_privacy_is_the_creators_check(self):
        said = logbook.playback({"problems": []}, self.cfg)
        self.assertIn("privacy not inspected by production: Ose checks it manually", said)
        self.assertNotIn("privacy passed", said.lower())
        page = status.data(self.cfg)
        self.assertIn("privacy not inspected", page["privacy"])
        self.assertNotIn("privacy", status.data({**self.cfg, "require_exact_export": False}))

    def test_only_the_privacy_refusals_are_lifted(self):
        lib = {"f.mov": {"file": "f.mov", "shirtless": True, "segments": [{"in": 0.0, "out": 9.0}]}}
        ask = {"clip": "f.mov", "scenes": [2], "in": 1, "out": 3}
        by_n = {1: {}, 2: {}}
        on = {**self.cfg, "broll": {"locker_room_exclusion": True}}
        self.assertIn("people check", script.broll_insert(ask, by_n, set(), lib, cfg=on)[1])
        got, why = script.broll_insert(ask, by_n, set(), lib, cfg=self.cfg)
        self.assertEqual((why, got["shirtless"]), ("", True))
        self.assertIn("opens on their face", script.broll_insert({**ask, "scenes": [1]}, by_n, set(), lib,
                                                              cfg=self.cfg)[1])
        self.addCleanup(voiceover.configure, {})
        voiceover.configure(self.cfg)
        self.assertFalse(voiceover.UNUSABLE.search("bystander"))
        self.assertTrue(voiceover.UNUSABLE.search("resting"))
        voiceover.configure(on)
        self.assertTrue(voiceover.UNUSABLE.search("bystander"))


if __name__ == "__main__":
    unittest.main()

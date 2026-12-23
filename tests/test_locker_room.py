"""Synthetic checks only. The model never sees any footage."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import auto_recheck
import autoedit
import common
import live
import locker_room as room


class LockerRoom(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cfg = {"data": self.folder, "broll": {"locker_room_exclusion": True}}
        self.file = self.folder / "pose.mov"
        self.file.write_bytes(b"synthetic")

    def test_conjunction_and_reflections(self):
        shot = dict(shirtless=True, locker_room=True, other_person=False, other_reflection=False)
        self.assertIn("Do not count the creator's own reflection", room.PROMPT)
        self.assertIs(room.verdict(shot), True)
        self.assertIs(room.verdict(dict(shot, other_person=True)), False)
        self.assertIs(room.verdict(dict(shot, other_reflection=True)), False)
        self.assertIs(room.verdict(dict(shot, locker_room=False, other_person=True)), True)
        self.assertIs(room.verdict(dict(shot, shirtless=False, other_reflection=True)), True)
        for key in shot:
            for value in (None, 0, "no"):
                self.assertIsNone(room.verdict({**shot, key: value}))
        self.assertIsNone(room.verdict({"other_person": False}))

    def test_profile_off_does_not_request_a_detection(self):
        with patch("locker_room._sample", side_effect=AssertionError):
            for cfg in ({}, {"broll": {"locker_room_exclusion": False}}):
                self.assertEqual(room.problem(cfg, self.file), [])
                self.assertEqual(common.people_clear(cfg, "missing.jpg", 0, 1), (True, ""))

    def test_exact_range_legacy_cache_and_new_bytes(self):
        (self.folder / "opener-checks.json").write_text('{"people:pose.mov@0-14": {"other_person": false}}')
        with patch("locker_room._sample", side_effect=[True, False, True, None]) as read:
            self.assertIs(room.check(self.cfg, self.file, 0, 14)[0], False)
            self.assertEqual(read.call_args.args[1:], (12, 2, False))
            self.assertIs(room.check(self.cfg, self.file, 0, 14)[0], False)
            self.assertIs(room.check(self.cfg, self.file, 0, 10)[0], True)
            self.file.write_bytes(b"changed")
            self.assertIsNone(room.check(self.cfg, self.file, 0, 10)[0])
            self.assertEqual(read.call_count, 4)

    def test_live_checks_kept_ranges_and_excludes_when_uncertain(self):
        lv = {"local": str(self.file)}
        clip = {"start": 0, "end": 10, "trims": [{"from": 4, "to": 6}]}
        with patch("locker_room._sample", side_effect=[True, None]) as read:
            self.assertEqual(live.locker_problem(self.cfg, lv, clip), room.UNKNOWN)
            self.assertEqual([c.args[1:3] for c in read.call_args_list], [(0, 4), (6, 4)])

    def test_reuse_cannot_copy_an_affected_export(self):
        ready = self.folder / "ready"
        with patch("ingest.probe", return_value={"duration_s": 3}), patch("locker_room._sample", return_value=False):
            with self.assertRaisesRegex(RuntimeError, room.EXCLUDE):
                autoedit.reuse_render(self.cfg, "id", {}, {"output": str(self.file), "res": {"expected_s": 3.0}}, ready)
        self.assertFalse(ready.exists())
        self.assertEqual(self.file.read_bytes(), b"synthetic")

    def test_real_ffmpeg_fractional_video_and_still_with_mock_model(self):
        ff = auto_recheck.installed_ffmpeg()
        still = self.folder / "pose.jpg"
        for output in (still, self.file):
            subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                            "color=c=blue:s=160x120:r=30:d=3",
                            *(["-frames:v", "1"] if output == still else ["-c:v", "libx264"]), str(output)],
                           check=True)

        def reply(prompt, tools):
            self.assertEqual(tools, "Read")
            sheet = Path(prompt.split("contact sheet ")[1].split(" of a creator")[0])
            self.assertGreater(sheet.stat().st_size, 100)
            return json.dumps(dict(shirtless=True, locker_room=True, other_person=False, other_reflection=True))

        with patch("ingest.FFMPEG", ff), patch("publish.run_claude", side_effect=reply) as ask:
            for path in (self.file, still):
                self.assertEqual(room.check(self.cfg, path, 0.25, 1.6), (False, room.EXCLUDE))
            self.assertEqual(ask.call_count, 2)

    def test_multiple_sheets_cover_offset_and_tail_and_photos(self):
        ff = auto_recheck.installed_ffmpeg()
        photo = self.folder / "front.png"
        for path in (self.file, photo):
            subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                            "testsrc2=s=96x128:r=30:d=14",
                            *(["-frames:v", "1"] if path == photo else ["-c:v", "libx264"]), str(path)], check=True)
        allow = '{"shirtless":false,"locker_room":true,"other_person":true}'
        skip = '{"shirtless":true,"locker_room":true,"other_person":true}'
        with patch("ingest.FFMPEG", ff), patch("publish.run_claude", side_effect=[allow, skip, allow]) as call:
            video = room.check(self.cfg, self.file, 0.31, 13.66)
            still = room.check(self.cfg, photo)
            self.assertEqual(still, (True, ""))
            self.assertEqual(video, (False, room.EXCLUDE))
            self.assertEqual(call.call_count, 3)

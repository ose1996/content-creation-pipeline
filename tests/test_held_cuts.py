"""Measured endings, B-roll inserts in a revision, partial versions, and cuts queued from existing takes."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autoedit  # noqa: E402
import script  # noqa: E402
from test_recut import WORDS, WordCutTest  # noqa: E402

# levels every 50 ms from 122.36 s, shaped like IMG_0255 at 2:03: "up." until ~123.45, quiet, a short sound at 123.65
LEVELS = [-24.0] * 21 + [-30, -40, -46, -45, -45] + [-25, -24] + [-45] * 12


class SpeechEndTest(unittest.TestCase):
    def test_ends_in_the_quiet_after_the_word_before_the_next_sound(self):
        end = autoedit.speech_end(LEVELS, 122.36, 123.36, 124.36)
        self.assertGreater(end, 123.45)  # "up" isn't clipped at the transcript's 123.36
        self.assertLess(end, 123.62)     # and the next sound (123.66) isn't heard

    def test_no_quiet_means_no_guess(self):
        self.assertIsNone(autoedit.speech_end([-24.0] * 30 + [-45.0] * 3, 0.0, 0.2, 1.4))

    def test_a_measured_end_may_pass_the_next_words_transcript_start(self):
        plan = {"scenes": [{"n": 1, "words": [0, 3]}, {"n": 2, "words": [4, 8]}], "drop": [2],
                "scene_times": [{"scene": 1, "end_at": 1.68, "measured": "audio"}]}
        rngs = autoedit.keep_ranges(autoedit.kept_words(plan, WORDS), 10.0, all_words=WORDS)
        self.assertEqual(rngs[-1][1], 1.68)  # past "right?"'s transcript start (1.6), where the audio is quiet


LIB = {"IMG_0245.MOV": {"file": "IMG_0245.MOV", "exercise": "rack pull", "shirtless": False,
                        "segments": [{"in": 46.0, "out": 69.75, "kind": "set"}]},
       "IMG_0252.MOV": {"file": "IMG_0252.MOV", "shirtless": True, "segments": [{"in": 0.0, "out": 20.0}]}}
PLAN3 = {"title": "t", "scenes": [{"n": 1, "words": [0, 2]}, {"n": 2, "words": [3, 5]}, {"n": 3, "words": [6, 8]}],
         "drop": []}


class BrollInsertTest(unittest.TestCase):
    def test_a_set_from_the_library_goes_over_kept_scenes(self):
        p = script.apply_changes(PLAN3, {"broll": [{"scenes": [2, 3], "clip": "IMG_0245", "in": 46, "out": 69.75}]},
                                 WORDS, LIB)
        self.assertEqual(p["unsupported"], [])
        self.assertEqual(p["broll"][0]["clip"], "IMG_0245.MOV")
        self.assertEqual((p["broll"][0]["seg_in"], p["broll"][0]["seg_out"]), (46.0, 69.75))

    def test_bad_inserts_are_named_not_fatal(self):
        for r, why in (({"scenes": [2], "clip": "IMG_9999", "in": 1, "out": 2}, "not in the tagged"),
                       ({"scenes": [1], "clip": "IMG_0245", "in": 50, "out": 60}, "opens on his face"),
                       ({"scenes": [2], "clip": "IMG_0245", "in": 10, "out": 30}, "not inside one tagged"),
                       ({"scenes": [2], "clip": "IMG_0252", "in": 1, "out": 5}, "people check")):
            p = script.apply_changes(PLAN3, {"broll": [r]}, WORDS, LIB)
            self.assertEqual(p["broll"], [])
            self.assertIn(why, p["unsupported"][0])

    def test_no_broll_key_keeps_the_current_inserts(self):
        p = script.apply_changes({**PLAN3, "broll": [{"scenes": [2], "clip": "x"}]}, {"drop": []}, WORDS, LIB)
        self.assertEqual(p["broll"], [{"scenes": [2], "clip": "x"}])


class CutQueueTest(unittest.TestCase):
    def test_the_same_request_queues_one_cut(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"data": Path(d)}
            script.queue_cut(cfg, "src_ab#c1", "plan the playlist cut")
            script.queue_cut(cfg, "src_ab#c1", "plan the playlist cut")
            q = json.loads((Path(d) / script.CUT_QUEUE).read_text())
            self.assertEqual(list(q), ["src_ab#c1"])

    def test_a_post_with_a_card_is_not_planned_again(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            cfg = {"data": Path(d)}
            con = sqlite3.connect(":memory:")
            con.execute("create table scripts (source_id text, plan text, updated_at text)")
            con.execute("insert into scripts values ('src_ab#c1', '{}', 'x')")
            script.queue_cut(cfg, "src_ab#c1", "plan it")
            with mock.patch.object(script, "run_claude") as rc:
                self.assertEqual(script.cuts_from_takes(cfg, con, None), 0)
            rc.assert_not_called()
            self.assertEqual(json.loads((Path(d) / script.CUT_QUEUE).read_text())["src_ab#c1"]["status"], "done")


class RefTest(unittest.TestCase):
    def test_escaped_refs_match_their_post(self):
        import re
        self.assertEqual(re.sub(r"\\([\\_*#\[\]`~])", r"\1", r"src\_f225a7cf38c4\#c1"), "src_f225a7cf38c4#c1")
        self.assertIn('r"\\\\([\\\\_*#\\[\\]`~])"', (Path(__file__).resolve().parents[1] / "engine/sync.py").read_text())


if __name__ == "__main__":
    unittest.main()

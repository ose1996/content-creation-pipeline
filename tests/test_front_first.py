import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import cuts  # noqa: E402
import script  # noqa: E402

FRONT = {"file": "A.MOV", "view": "front", "captured": "2026-12-09T20:00:00-05:00", "segments": [{"in": 10.0, "out": 30.0}]}
BACK = {"file": "A.MOV#back", "view": "back", "captured": "2026-12-09T20:00:00-05:00", "segments": [{"in": 40.0, "out": 55.0}]}


class FrontFirstTest(unittest.TestCase):
    cfg = {"min_clip_s": 4.0}

    def test_back_alone_never_opens(self):
        self.assertIsNone(cuts.opener(self.cfg, [BACK], target=10, weight="200"))

    def test_short_first_line_gets_front_alone(self):
        op = cuts.opener(self.cfg, [BACK, FRONT], target=5, weight="200")
        self.assertEqual([c["clip"] for c in op["clips"]], ["A.MOV"])

    def test_back_follows_front_when_both_read(self):
        op = cuts.opener(self.cfg, [BACK, FRONT], target=9, weight="200")
        self.assertEqual([c["clip"] for c in op["clips"]], ["A.MOV", "A.MOV#back"])
        self.assertTrue(all(c["out"] - c["in"] >= 4.0 for c in op["clips"]))


class CleanFrontTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = {"data": self.tmp / "data"}
        self.cfg["data"].mkdir()
        (self.tmp / "broll-cache").mkdir()
        (self.tmp / "broll-cache" / "A.MOV").write_bytes(b"")
        self.plan = {"sid": "s"}
        self._lib = cuts.library
        cuts.library = lambda cfg: [FRONT]

    def tearDown(self):
        cuts.library = self._lib

    def op(self):
        return {"clips": [{"clip": "A.MOV", "in": 10.0, "out": 14.5}], "label": ["5′10″ · 200 lb"], "captured": "2026-12-09"}

    def seen(self, d):
        (self.cfg["data"] / "opener-checks.json").write_text(json.dumps(d))

    def test_clean_stretch_moves_the_shot(self):
        self.seen({"A.MOV@10.0-30.0": [[20.0, 26.0]]})
        op, why = script.clean_front(self.cfg, self.plan, self.op())
        self.assertIsNone(why)
        self.assertEqual((op["clips"][0]["in"], op["clips"][0]["out"]), (20.0, 24.5))

    def test_talking_throughout_is_held_with_reason(self):
        self.seen({"A.MOV@10.0-30.0": [], "A.MOV@10.0-30.0#still": []})
        op, why = script.clean_front(self.cfg, self.plan, self.op())
        self.assertIsNone(op)
        self.assertIn("talking throughout", why)

    def test_confirmed_frame_becomes_dated_still(self):
        self.seen({"A.MOV@10.0-30.0": [[18.0, 18.5]], "A.MOV@10.0-30.0#still": [18.25]})
        (self.tmp / "broll-cache" / "A still 18.25.jpg").write_bytes(b"x")
        op, why = script.clean_front(self.cfg, self.plan, self.op())
        self.assertIsNone(why)
        self.assertEqual(op["clips"][0]["clip"], "A still 18.25.jpg")
        self.assertEqual(op["clips"][0]["out"], 4.5)
        self.assertTrue(op["label"][0].endswith("still"))


if __name__ == "__main__":
    unittest.main()


class SizeAndRoomTest(unittest.TestCase):
    def test_height_never_guessed(self):
        cfg = {"min_clip_s": 4.0, "broll": {"physique_label": {"height": "5′10″"}}}
        op = cuts.opener(cfg, [FRONT], target=5, weight="200")
        self.assertTrue(op["height_missing"])
        self.assertNotIn("5′10″", " ".join(op["label"]))
        op = cuts.opener(cfg, [FRONT], target=5, weight="200", height="6′0″")
        self.assertIn("6′0″ · 200 lb", op["label"][0])

    def test_room_take_gets_no_broll(self):
        run, why = script.broll_insert({"clip": "X.MOV", "scenes": [2], "in": 1, "out": 5}, {}, set(), {}, room=True)
        self.assertIsNone(run)
        self.assertIn("room take", why)


class CutPunctuationTest(unittest.TestCase):
    def test_cut_sentence_end_moves_to_kept_word(self):
        import autoedit
        words = [{"w": w, "start": k, "end": k + 0.5, "i": k} for k, w in
                 enumerate("rush into your top set because you're hurt. But there's ground.".split())]
        plan = {"scenes": [{"n": 1, "words": [0, 7]}, {"n": 2, "words": [8, 10]}], "drop": [],
                "cuts": [{"scene": 1, "words": [5, 7]}]}
        text = " ".join(w["w"] for w in autoedit.kept_words(plan, words))
        self.assertEqual(text, "rush into your top set. But there's ground.")


class EndingCandidatesTest(unittest.TestCase):
    def test_each_pause_after_the_word_is_a_candidate(self):
        import autoedit
        lv = [-20] * 10 + [-45] * 4 + [-20] * 3 + [-45] * 10 + [-20] * 3  # word, pause, short word, pause, next
        c = autoedit.speech_end_candidates(lv, 0.0, 0.5, 1.5)
        self.assertEqual(len(c), 2)
        self.assertLess(c[0], 0.7)
        self.assertTrue(0.85 <= c[1] <= 1.05)

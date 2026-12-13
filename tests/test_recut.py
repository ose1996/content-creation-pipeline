"""Word-level cuts, clean joins and the bank-or-revise read. Run: python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autoedit  # noqa: E402
import script  # noqa: E402

# "trying to get bigger right? one compound lift" at 0.4 s a word; then a dropped scene's "and" 0.1 s later
WORDS = [{"w": w, "start": round(0.4 * k, 2), "end": round(0.4 * k + 0.3, 2), "i": k}
         for k, w in enumerate(["trying", "to", "get", "bigger", "right?", "one", "compound", "lift", "and"])]


class KeepRangesTest(unittest.TestCase):
    def test_cut_word_splits_the_range_and_stays_out(self):
        kw = [w for w in WORDS if w["i"] not in (4, 8)]
        rngs = autoedit.keep_ranges(kw, 10.0, all_words=WORDS)
        self.assertEqual(len(rngs), 2)
        self.assertLessEqual(rngs[0][1], WORDS[4]["start"] - autoedit.EDGE + 1e-9)  # "right?" never heard
        self.assertGreaterEqual(rngs[1][0], WORDS[4]["end"] + autoedit.EDGE - 1e-9)
        self.assertLessEqual(rngs[1][1], WORDS[8]["start"] - autoedit.EDGE + 1e-9)  # no spill into the dropped "and"

    def test_without_all_words_behaviour_is_unchanged(self):
        self.assertEqual(autoedit.keep_ranges([dict(w) for w in WORDS], 10.0), [[0.0, 3.75]])

    def test_kept_words_skip_cuts_and_dropped_scenes(self):
        plan = {"scenes": [{"n": 1, "words": [0, 7]}, {"n": 2, "words": [8, 8]}], "drop": [2],
                "cuts": [{"scene": 1, "words": [4, 4], "text": "right?"}]}
        self.assertEqual([w["i"] for w in autoedit.kept_words(plan, WORDS)], [0, 1, 2, 3, 5, 6, 7])


class WordCutTest(unittest.TestCase):
    PLAN = {"title": "t", "scenes": [{"n": 1, "words": [0, 7], "spoken": "trying to get bigger right? one compound lift"},
                                     {"n": 2, "words": [8, 8], "spoken": "and"}], "drop": [2]}

    def test_exact_words_become_a_cut(self):
        p = script.apply_changes(self.PLAN, {"drop": [2], "cut_words": [{"scene": 1, "text": "right"}]}, WORDS)
        self.assertEqual(p["cuts"], [{"scene": 1, "words": [4, 4], "text": "right?"}])
        self.assertEqual(p["unsupported"], [])

    def test_words_not_in_the_scene_are_reported_not_guessed(self):
        p = script.apply_changes(self.PLAN, {"drop": [2], "cut_words": [{"scene": 1, "text": "you know"}]}, WORDS)
        self.assertEqual(p["cuts"], [])
        self.assertIn("aren't in that scene", p["unsupported"][0])

    def test_restoring_a_scene_by_leaving_it_out_of_drop(self):
        self.assertEqual(script.apply_changes(self.PLAN, {"drop": []}, WORDS)["drop"], [])


class BankReadTest(unittest.TestCase):
    def test_only_an_explicit_bank_banks(self):
        self.assertTrue(script.bank_requested("bank it", 7, ask=lambda p: {"decision": "bank"}))
        self.assertFalse(script.bank_requested("Bank remains a release hold only", 7, ask=lambda p: {"decision": "revise"}))
        self.assertFalse(script.bank_requested("?", 7, ask=lambda p: {"decision": "maybe"}))

    def test_a_failed_read_is_retried_not_guessed(self):
        def boom(p):
            raise RuntimeError("down")
        self.assertIsNone(script.bank_requested("bank it", 7, ask=boom))


if __name__ == "__main__":
    unittest.main()


class VersionHistoryTest(unittest.TestCase):
    def test_reads_kept_scenes_and_cuts_per_version(self):
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        try:
            d = tmp / "drafts" / "src_a"
            d.mkdir(parents=True)
            (d / "script-c2-v10.md").write_text('<b>Scene 1 · output 0:00</b>\n- Cut inside this scene: "right?" (words 4–4)\n')
            (d / "script-c2-v6.md").write_text("<b>Scene 1 · output 0:00</b>\n<b>Scene 2 · left out</b>\n<b>Scene 12 · output 0:29</b>\n")
            (d / "script-c1-v6.md").write_text("<b>Scene 5 · output 0:00</b>\n")
            self.assertEqual(script.version_history({"data": tmp}, "src_a#c2"),
                             "v6: kept scenes 1, 12\nv10: kept scenes 1; words cut: right?")
        finally:
            shutil.rmtree(tmp)


class ExactTimeTest(unittest.TestCase):
    PLAN = WordCutTest.PLAN

    def test_reviewer_out_point_inside_the_last_word_is_used(self):
        # "bigger" runs 1.2–1.5 in the transcript; the reviewer measured its real end at 1.32
        p = script.apply_changes(self.PLAN, {"drop": [2], "cut_words": [{"scene": 1, "text": "right one compound lift"}],
                                             "scene_times": [{"scene": 1, "end_at": 1.32}]}, WORDS)
        self.assertEqual(p["scene_times"], [{"scene": 1, "end_at": 1.32}])
        rngs = autoedit.keep_ranges(autoedit.kept_words(p, WORDS), 10.0, all_words=WORDS)
        self.assertEqual(rngs[-1][1], 1.32)

    def test_a_point_that_would_drop_the_word_or_reach_past_it_is_refused(self):
        for e in (1.21, 2.5):
            p = script.apply_changes(self.PLAN, {"drop": [2], "scene_times": [{"scene": 1, "end_at": e}]}, WORDS)
            self.assertEqual(p["scene_times"], [])
            self.assertIn("end scene 1", p["unsupported"][0])

    def test_exact_points_only_tighten(self):
        p = dict(self.PLAN, drop=[2], cuts=[], scene_times=[{"scene": 1, "end_at": 3.95}])
        rngs = autoedit.keep_ranges(autoedit.kept_words(p, WORDS), 10.0, all_words=WORDS)
        self.assertLessEqual(rngs[-1][1], WORDS[8]["start"] - autoedit.EDGE + 1e-9)  # still clear of the dropped "and"

    def test_a_scene_after_an_exact_out_point_starts_its_own_range(self):
        plan = {"scenes": [{"n": 1, "words": [0, 3]}, {"n": 2, "words": [4, 7]}], "drop": [],
                "scene_times": [{"scene": 1, "end_at": 1.4}]}
        rngs = autoedit.keep_ranges(autoedit.kept_words(plan, WORDS), 10.0, all_words=WORDS)
        self.assertEqual(rngs[0][1], 1.4)
        self.assertEqual(len(rngs), 2)


class EmptyExactTimeTest(unittest.TestCase):
    def test_entries_without_a_time_are_ignored_not_blocked(self):
        p = script.apply_changes(WordCutTest.PLAN, {"drop": [2], "cut_words": [{"scene": 1, "text": "right one compound lift"}],
                                                    "scene_times": [{"scene": 1, "start_at": None, "end_at": None},
                                                                    {"scene": 1, "end_at": 1.32}]}, WORDS)
        self.assertEqual(p["unsupported"], [])
        self.assertEqual(p["scene_times"], [{"scene": 1, "end_at": 1.32}])

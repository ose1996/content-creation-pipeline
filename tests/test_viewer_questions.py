"""Synthetic viewer prompts only. No model, recording, or external service."""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import viewer_questions as questions

CARDIO = ("one of you guys asked me, do I do cardio? You know, on days like these, I have time. "
          "I'll go do some cardio.")


def words(text, offset=0):
    return [dict(start=offset + i / 4, end=offset + i / 4 + 0.2, w=w)
            for i, w in enumerate(text.split())]


def scan(transcript, rows=(), uses=(), profile=None):
    return questions.discover(transcript, rows, uses, "abc", profile or {})


class ViewerQuestions(unittest.TestCase):
    def test_omitted_viewer_question_after_long_lead_in(self):
        speech = words("Other topic. " * 5000)
        clip = words(CARDIO, 3000)
        transcript = speech + clip
        before = copy.deepcopy(transcript)
        hit, = scan(transcript)
        self.assertEqual(before, transcript)
        self.assertEqual(hit["start"], clip[0]["start"])
        self.assertEqual(hit["end"], clip[-1]["end"])
        self.assertEqual(hit["question"] + " " + hit["answer"], CARDIO)
        self.assertIn("cardio", hit["tags"])
        self.assertFalse(hit["ready"])
        self.assertEqual(hit["issues"], ["missing visual check"])
        self.assertEqual(hit["id"], scan(clip)[0]["id"])
        self.assertNotEqual(hit["id"], questions.discover(clip, [], [], "changed", {})[0]["id"])

    def test_native_rounding_and_second_sentence_after_pause(self):
        first, last = CARDIO.split(" I'll")
        transcript = words(first)
        transcript[5]["end"] = 1.5000000000000002
        transcript.extend(words("I'll" + last, transcript[-1]["end"] + 2.15))
        hit, = scan(transcript)
        self.assertTrue(hit["answer"].endswith("I'll go do some cardio."))

    def test_no_unattributed_or_interrupted_guesses(self):
        negatives = ["", "Do I do cardio? I do when there's time.", "Who even cares? Nobody.",
                     "One of you asked me, do I run?", "Someone asked about shoes. Nice weather.",
                     "Chat asked me, can I run? Hold on a second, my phone is ringing.",
                     "Someone asked if I run? [BLANK_AUDIO] I do.",
                     "You asked me when—", "Someone asked if I run? Um..."]
        for text in negatives:
            with self.subTest(text=text):
                self.assertEqual(scan(words(text)), [])

    def test_pauses_and_uncertain_endings(self):
        hit, = scan(words("a viewer asked if I run") + words("I run twice weekly", 2.5))
        self.assertEqual(hit["answer"], "I run twice weekly")
        self.assertIn("uncertain ending", hit["issues"])
        self.assertIn("uncertain question boundary", hit["issues"])
        hit, = scan(words("Chat asks: how many reps？ I do twelve. Hold on a second."))
        self.assertIn("possible interruption", hit["issues"])
        self.assertNotIn("second", hit["answer"])

    def test_overlap_references_and_cache_privacy(self):
        transcript = words(CARDIO)
        bank = dict(id="private candidate name", start=1, end=2, banked=True)
        use = dict(url="https://example.invalid/private", ranges=[[4, 6]])
        hit, = scan(transcript, [bank], [use])
        self.assertEqual(hit["references"], [questions.reference(r) for r in (bank, use)])
        payload = json.dumps(questions.compact([hit], transcript))
        for private in ["private", "example.invalid", "cardio", "asked", "guys"]:
            self.assertNotIn(private, payload)
        self.assertEqual(questions.restore(json.loads(payload), transcript), [hit])
        bad = json.loads(payload)
        bad[0]["references"] = ["leaked link"]
        with self.assertRaises(ValueError):
            questions.restore(bad, transcript)

    def test_lexical_dedup_across_shifted_ranges(self):
        profile = dict(viewer_cues=["listeners wondering"], synonyms={"cardio": ["aerobics"]})
        first, second = scan(words(CARDIO) + words("Listeners wondering do you do aerobics? Sometimes.", 30),
                             profile=profile)
        self.assertEqual(first["references"], [])
        self.assertEqual(second["references"], [first["id"]])
        old = dict(id="B1", start=0, end=1, title="How to pick weights", banked=True)
        hit, = scan(words("A viewer asked how do I choose a weight? Start light.", 10), [old])
        self.assertEqual(hit["references"], [questions.reference(old)])

    def test_disjoint_cardio_distractors_do_not_hide_viewer_question(self):
        distractors = [
            "Pacing is more important than time. Go easy when you have a long cardio session coming up.",
            "I have to go back to consistency. Cardio takes time and you have to keep showing up.",
            "Take your time with machine settings. Go to the selector after you have done your cardio.",
        ]
        rows = [dict(id=str(i), start=100 * i, end=100 * (i + 1), transcript=text * 10)
                for i, text in enumerate(distractors)]
        hit, = scan(words(CARDIO, 400), rows)
        self.assertEqual(hit["references"], [])
        self.assertEqual(hit["question"] + " " + hit["answer"], CARDIO)

    def test_short_question_wording_and_interval_matches_survive(self):
        rows = [
            dict(id="old", start=0, end=30, transcript="Earlier topic. Do I do cardio? Yes I do."),
            dict(id="alias", start=30, end=40, question="A viewer asks do you do aerobics?"),
            dict(id="banked", start=49, end=51, banked=True),
        ]
        use = dict(id="previous", start=52, end=60)
        hit, = scan(words(CARDIO, 50), rows, [use], {"synonyms": {"cardio": ["aerobics"]}})
        self.assertEqual(hit["references"], [questions.reference(r) for r in rows + [use]])

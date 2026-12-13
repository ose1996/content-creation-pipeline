import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autoedit  # noqa: E402
import script  # noqa: E402


class CardInstructionTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.reply = self.d / "reply-c3.txt"
        self.cfg = {"data": self.d}

    def run_with(self, note, edited, replies, verdict=None):
        self.reply.write_text("".join(json.dumps(r) + "\n" for r in replies))
        asked = []

        def ask(q):
            asked.append(q)
            return verdict or {"conflict": False}
        with mock.patch("notion_api.version_notes", return_value={"text": note, "edited": edited, "blocks": 1}):
            out = script.card_instruction(self.cfg, "src_x#c3", "https://notion.so/abcdef0123456789abcdef0123456789",
                                          4, "model read", self.reply, ask=ask)
        return out, asked

    def test_card_note_drives_and_stale_replies_are_ignored(self):
        out, asked = self.run_with("keep the sign-off", "2026-12-11T01:51:00.000Z", [
            {"at": "2026-12-11T01:00:00+00:00", "version": 4, "text": "cut the sign-off"},   # before the note
            {"at": "2026-12-11T02:30:00+00:00", "version": 3, "text": "old version"}])      # about v3
        self.assertEqual(out["note"], "keep the sign-off")
        self.assertEqual(out["text"], "keep the sign-off")
        self.assertEqual(len(out["ignored"]), 2)
        self.assertFalse(asked)
        self.assertIsNone(out["conflict"])

    def test_newer_conflicting_reply_holds(self):
        out, _ = self.run_with("one uncut take", "2026-12-11T01:51:00.000Z",
                               [{"at": "2026-12-11T02:30:00+00:00", "version": 4, "text": "trim the pauses"}],
                               verdict={"conflict": True, "why": "uncut vs trimmed"})
        self.assertEqual(out["conflict"], "uncut vs trimmed")

    def test_newer_compatible_reply_is_added(self):
        out, _ = self.run_with("one uncut take", "2026-12-11T01:51:00.000Z",
                               [{"at": "2026-12-11T02:30:00+00:00", "version": 4, "text": "title: Warm-up note"}])
        self.assertIn("title: Warm-up note", out["text"])
        self.assertTrue(out["text"].startswith("one uncut take"))

    def test_record_acted_names_post_version_note(self):
        out, _ = self.run_with("keep the sign-off", "2026-12-11T01:51:00.000Z", [])
        line = script.record_acted(self.cfg, out, "revised")
        self.assertIn("src_x#c3 v4", line)
        self.assertIn("keep the sign-off", line)
        rec = json.loads((self.d / "revisions.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["post"], rec["version"], rec["note"]), ("src_x#c3", 4, "keep the sign-off"))

    def test_plain_text_replies_still_read(self):
        self.reply.write_text("an old answer\n")
        self.assertEqual(script.read_replies(self.reply)[0]["text"], "an old answer")


class MaterialChangeTest(unittest.TestCase):
    base = {"title": "A", "drop": [19], "cuts": [], "scene_times": [{"scene": 18, "end_at": 123.61}], "broll": []}

    def test_caption_or_copy_change_is_not_material(self):
        self.assertEqual(script.material_changes(self.base, {**self.base, "copy": {"tiktok": {}}, "fixes": [1]}), [])

    def test_out_point_title_and_scenes_are_material(self):
        after = {**self.base, "title": "B", "drop": [], "scene_times": [{"scene": 18, "end_at": 123.96}]}
        ch = " ".join(script.material_changes(self.base, after))
        self.assertIn("title", ch)
        self.assertIn("scenes left out", ch)
        self.assertIn("in/out point", ch)

    def test_tiny_re_measure_is_not_material(self):
        after = {**self.base, "scene_times": [{"scene": 18, "end_at": 123.62}]}
        self.assertEqual(script.material_changes(self.base, after), [])


class FullTakeTest(unittest.TestCase):
    words = [{"w": w, "start": s, "end": e} for w, s, e in [
        ("spending", 122.3, 122.65), ("warming", 122.98, 122.98), ("up.", 122.98, 123.36),
        ("warming", 123.36, 123.96), ("up,", 123.96, 124.52), ("right?", 124.52, 124.87), ("Good", 125.26, 125.36)]]

    def test_whisper_repeat_with_zero_length_word_shows_once(self):
        out = autoedit.full_take_words([dict(w, i=i) for i, w in enumerate(self.words)])
        self.assertEqual(" ".join(w["w"] for w in out), "spending warming up, right? Good")
        self.assertAlmostEqual(out[1]["start"], 122.65)

    def test_real_repeats_are_kept(self):
        ws = [{"w": w, "start": k, "end": k + 0.4, "i": k} for k, w in enumerate("one plate two plate two plate".split())]
        self.assertEqual(len(autoedit.full_take_words(ws)), 6)

    def test_full_take_plays_the_whole_source(self):
        plan = {"mode": "full_take", "scenes": [{"n": 1, "words": [0, 6]}], "drop": [1]}
        self.assertEqual(autoedit.plan_ranges(plan, [], 126.7, []), [[0.0, 126.7]])
        self.assertEqual(len(autoedit.kept_words(plan, [dict(w, i=i) for i, w in enumerate(self.words)])), 5)

    def test_revision_can_switch_to_full_take(self):
        plan = {"scenes": [{"n": 1, "words": [0, 1], "spoken": "x"}], "drop": [1], "cuts": [{"words": [0, 0]}],
                "scene_times": [{"scene": 1, "end_at": 3}], "flags": [], "unsupported": [], "title": "T"}
        p = script.apply_changes(plan, {"changed": True, "full_take": True}, [])
        self.assertEqual((p["mode"], p["drop"], p["cuts"], p["scene_times"]), ("full_take", [], [], []))


if __name__ == "__main__":
    unittest.main()

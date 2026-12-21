"""B-roll indexer against a temporary folder: the model and ffmpeg are stubbed.
Run: python3 -m unittest discover tests"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import broll  # noqa: E402


class BrollTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "data").mkdir()
        self.dir = self.tmp / "drive" / "B-roll"
        (self.dir / "Archive").mkdir(parents=True)
        self.cfg = {"name": "t", "data": self.tmp / "data", "env": {"DRIVE_ROOT": str(self.tmp / "drive")},
                    "broll": {"drive_folder": "B-roll"}}
        broll.save_json(broll.library_path(self.cfg), {"_note": "x", "clips": [{"file": "OLD.MOV"}, {"file": "OLD.MOV#back"}]})

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def put(self, name, size=10):
        (self.dir / name).write_bytes(b"x" * size)

    def entry(self, name):
        return [{"file": name, "segments": [{"in": 1, "out": 9, "kind": "set"}], "shirtless": False}]

    def test_waits_for_a_stable_size_and_skips_known_and_archived(self):
        self.put("OLD.MOV"); self.put("NEW.MOV"); self.put("note.txt"); (self.dir / "Archive" / "A.MOV").write_bytes(b"x")
        self.assertEqual(broll.pending(self.cfg), 1)
        r = broll.index(self.cfg, tagger=lambda c, f: self.fail("tagged on first sight"))
        self.assertEqual(r["INDEXED"], 0)
        self.put("NEW.MOV", 20)  # still growing
        broll.index(self.cfg, tagger=lambda c, f: self.fail("tagged while growing"))
        r = broll.index(self.cfg, tagger=lambda c, f: self.entry(f["name"]))
        self.assertEqual(r["INDEXED"], 1)
        files = [c["file"] for c in broll.load_json(broll.library_path(self.cfg), {})["clips"]]
        self.assertEqual(files, ["OLD.MOV", "OLD.MOV#back", "NEW.MOV"])
        self.assertEqual(broll.pending(self.cfg), 0)

    def test_failures_back_off_then_give_up(self):
        self.put("BAD.MOV")
        broll.index(self.cfg, tagger=lambda c, f: None)  # first sight

        def boom(c, f):
            raise RuntimeError("model down")
        self.assertEqual(broll.index(self.cfg, tagger=boom)["FAILED"], 1)
        self.assertEqual(broll.pending(self.cfg), 0)  # retry not due yet
        self.assertEqual(broll.index(self.cfg, tagger=boom)["FAILED"], 0)
        for _ in range(2):  # make the retry due, fail again
            st = broll.load_json(broll.state_path(self.cfg), {})
            st["files"]["BAD.MOV"]["next_try"] = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
            broll.save_json(broll.state_path(self.cfg), st)
            r = broll.index(self.cfg, tagger=boom)
        self.assertEqual(r["GAVE_UP"], 1)
        self.assertEqual(broll.pending(self.cfg), 0)
        self.assertEqual(len(broll.load_json(broll.library_path(self.cfg), {})["clips"]), 2)

    def test_rclone_listing_is_cached_between_checks(self):
        import subprocess
        cfg = dict(self.cfg, env=dict(self.cfg["env"], RCLONE_REMOTE="r"))
        calls = []
        orig = subprocess.run

        def fake(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"Name": "NEW.MOV", "Size": 5}, {"Name": "a.txt", "Size": 1}]), "")
        broll.subprocess.run = fake
        try:
            self.assertEqual(broll.pending(cfg), 1)
            self.assertEqual(broll.pending(cfg), 1)
            self.assertEqual(len(calls), 1)  # second check used the cached listing
            self.assertEqual(calls[0][1:3], ["lsjson", "r:B-roll"])
            broll.index(cfg, tagger=lambda c, f: self.fail("first sight"))
            self.assertEqual(len(calls), 2)  # index always lists fresh
        finally:
            broll.subprocess.run = orig

    def test_no_broll_config_means_nothing_to_do(self):
        cfg = dict(self.cfg); cfg.pop("broll")
        self.put("NEW.MOV")
        self.assertEqual(broll.pending(cfg), 0)
        self.assertEqual(broll.index(cfg, tagger=lambda c, f: self.fail("ran"))["INDEXED"], 0)


class CleanTest(unittest.TestCase):
    def test_times_clamped_short_and_overlapping_dropped(self):
        e = broll.clean([{"exercise": "bench", "outfit": "black top", "shirtless": False, "segments": [
            {"in": -2, "out": 10, "kind": "set 1"}, {"in": 8, "out": 14, "kind": "overlaps"},
            {"in": 20, "out": 21, "kind": "too short"}, {"in": 25, "out": 99, "kind": "set 2"}, {"kind": "no times"}]}],
            "IMG_1.MOV", 40.0, "2026-12-09T22:40:00Z")
        self.assertEqual(len(e), 1)
        self.assertEqual([(s["in"], s["out"]) for s in e[0]["segments"]], [(0.0, 10.0), (25.0, 40.0)])
        self.assertEqual(e[0]["file"], "IMG_1.MOV")

    def test_shirtless_views_get_their_own_entries_without_legacy_people_check(self):
        e = broll.clean([
            {"view": "front", "shirtless": True, "outfit": "shirtless, grey sweatpants", "people_check": "none",
             "segments": [{"in": 1, "out": 6}]},
            {"view": "back", "shirtless": True, "outfit": "shirtless", "segments": [{"in": 7, "out": 12}]},
            {"view": "front", "shirtless": True, "people_check": "none", "segments": [{"in": 13, "out": 18}]}],
            "front 185.mov", 20.0, None)
        self.assertEqual([x["file"] for x in e], ["front 185.mov", "front 185.mov#back"])
        self.assertEqual(e[1]["segments"][0]["in"], 7)  # the range check takes place after refinement
        self.assertIn("185 lb", e[0]["weight_source"])
        self.assertIn("no weight", broll.clean([{"shirtless": True, "people_check": "none"}], "IMG_0245.MOV", 9, None)[0]
                      ["weight_source"])


class RefineTest(unittest.TestCase):
    def test_moves_boundaries_only_within_their_sheet(self):
        orig = broll.window_sheet
        broll.window_sheet = lambda clip, t0, out: out
        try:
            ents = [{"segments": [{"in": 20.0, "out": 42.0, "kind": "set 1"}, {"in": 50.0, "out": 53.0, "kind": "set 2"}]}]
            broll.refine({"broll": {}}, Path("c.mov"), "c.mov", 107.0, ents, Path("/tmp"), ask=lambda p: {"boundaries": [
                {"id": "e0s0-in", "t": 24.0}, {"id": "e0s0-out", "t": 90.0},  # 90 is outside its sheet: ignored
                {"id": "e0s1-in", "t": 52.5}]})  # set 2 shrinks under MIN_SEG_S: dropped
            self.assertEqual(ents[0]["segments"], [{"in": 24.0, "out": 42.0, "kind": "set 1"}])
        finally:
            broll.window_sheet = orig


if __name__ == "__main__":
    unittest.main()


class CorrectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = {"name": "t", "data": self.tmp, "env": {}, "broll": {}, "notion": {"log": "x"}}
        broll.save_json(broll.library_path(self.cfg), {"clips": [
            {"file": "IMG_0245.MOV", "exercise": "stiff-leg deadlift", "outfit": "beige tee", "shirtless": False,
             "segments": [{"in": 46, "out": 69.75, "kind": "set"}]},
            {"file": "IMG_0250.MOV", "exercise": "triceps pushdown", "outfit": "sage tee", "shirtless": False,
             "segments": [{"in": 4, "out": 38, "kind": "set"}]}]})

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_reply_changes_only_named_fields_and_is_remembered(self):
        note = broll.apply_corrections(self.cfg, "0245 is a rack pull, 0250 is unusable, 0999 is a squat",
                                       ask=lambda p: {"changes": [{"file": "IMG_0245.MOV", "exercise": "rack pull"},
                                                                  {"file": "IMG_0250.MOV", "unusable": True},
                                                                  {"file": "IMG_0999.MOV", "exercise": "squat"}]})
        clips = {c["file"]: c for c in broll.load_json(broll.library_path(self.cfg), {})["clips"]}
        self.assertEqual(clips["IMG_0245.MOV"]["exercise"], "rack pull")
        self.assertEqual(clips["IMG_0245.MOV"]["outfit"], "beige tee")
        self.assertEqual(clips["IMG_0250.MOV"]["segments"], [])
        self.assertIn("IMG_0245.MOV exercise → rack pull", note)
        self.assertIn('was "stiff-leg deadlift", is "rack pull"', broll.past_fixes(self.cfg))

    def test_nothing_mapped_changes_nothing(self):
        note = broll.apply_corrections(self.cfg, "looks good", ask=lambda p: {"changes": [], "unclear": ""})
        self.assertEqual(note, "Nothing changed in the B-roll library.")
        self.assertFalse(broll.fixes_path(self.cfg).exists())

    def test_batch_report_is_one_open_row(self):
        broll.report(self.cfg, [{"file": "IMG_0245.MOV", "exercise": "rack pull", "outfit": "beige tee",
                                 "segments": [{"in": 46, "out": 69.75}]}])
        rows = [json.loads(l) for l in (self.tmp / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["entry"].startswith("Check B-roll tags"))
        self.assertEqual(rows[0]["status"], "Open")
        self.assertIn("IMG_0245.MOV: rack pull", rows[0]["details"])

    def test_same_day_words_come_from_that_days_talking_heads(self):
        import sqlite3
        con = sqlite3.connect(self.tmp / "studio.db")
        con.execute("create table sources (id text, filename text, created text, transcript text)")
        con.executemany("insert into sources values (?, ?, ?, ?)", [
            ("a", "drive_2026-12-09_194821_IMG_0244.MOV", "2026-12-10T00:41:12Z", "starting with rack pulls"),
            ("b", "drive_2026-12-07_204657_IMG_0236.MOV", "2026-12-08T01:33:50Z", "only cardio today")])
        con.commit(); con.close()
        said = broll.same_day_words(self.cfg, "2026-12-10T02:01:24Z")
        self.assertIn("IMG_0244.MOV: starting with rack pulls", said)
        self.assertNotIn("cardio", said)

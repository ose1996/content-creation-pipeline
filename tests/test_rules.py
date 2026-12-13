"""Size label, copy, version notes and Ready-folder timing, on fixture data only.
Run: python3 -m unittest discover tests"""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import publish  # noqa: E402
import release  # noqa: E402
import script  # noqa: E402
import sync  # noqa: E402

OPENER = {"clips": [{"clip": "front 185lb.mov"}], "weight_lb": "185", "weight_source": "file name front 185lb.mov",
          "height": "5'10\"", "captured": "2026-12-09"}


class SizeLabelTest(unittest.TestCase):
    def check(self, opener=None, card=None, broll=None):
        plan = {"opener": opener if opener is not None else dict(OPENER), "broll": broll or []}
        return release.size_problem(plan, card or {})

    def test_no_physique_beat_needs_nothing(self):
        self.assertIsNone(self.check(opener={}))

    def test_file_name_with_unit_and_capture_date_counts(self):
        self.assertIsNone(self.check())

    def test_bare_number_in_file_name_does_not_count(self):
        op = dict(OPENER, weight_source="file name front 185.mov (no unit)")
        self.assertIn("no verified shoot-day weight", self.check(op))

    def test_clip_tag_alone_does_not_count(self):
        self.assertIn("no verified", self.check(dict(OPENER, weight_source="clip tag")))

    def test_card_weight_for_the_capture_day_counts(self):
        op = dict(OPENER, weight_source=None)
        self.assertIsNone(self.check(op, {"weight": "185 lb · Dec 9"}))

    def test_card_weight_for_another_day_blocks(self):
        self.assertIn("captured Dec 9", self.check(dict(OPENER, weight_source=None), {"weight": "185 lb · Dec 2"}))

    def test_conflicting_sources_ask_ose(self):
        p = self.check(card={"weight": "183 lb · Dec 9"})
        self.assertTrue(p.startswith(release.SIZE_CONFLICT), p)

    def test_render_must_show_the_verified_weight(self):
        op = dict(OPENER, weight_lb="180", weight_source=None)
        self.assertIn("needs a re-render", self.check(op, {"weight": "185 lb · Dec 9"}))

    def test_card_height_must_match_the_render(self):
        self.assertIn("confirmed height", self.check(card={"height": "6'0\""}))

    def test_plans_from_before_verification_fail_closed(self):
        self.assertIn("planned before", self.check({"clips": [{"clip": "x.mov"}], "weight_lb": "185"}))

    def test_shirtless_broll_is_a_physique_beat(self):
        self.assertIn("planned before", self.check({}, broll=[{"shirtless": True}]))


class CopyTest(unittest.TestCase):
    CFG = {"hashtags": {"core": {"lean": ["#StayLean", "#BuildMuscle"]}, "topic": ["#BackDay"],
                        "max_per_platform": {"tiktok": 3, "instagram": 4, "youtube": 0}}}

    def test_good_copy(self):
        caps = {"tiktok": {"text": "x #BuildMuscle #StayLean"}, "youtube": {"title": "t", "description": "d"},
                "instagram": {"text": "x #StayLean #BackDay"}}
        self.assertEqual(publish.copy_problems(self.CFG, caps), [])

    def test_hashtag_on_shorts(self):
        self.assertTrue(publish.copy_problems(self.CFG, {"youtube": {"title": "t #gym", "description": "d"}}))

    def test_instagram_tag_outside_the_set(self):
        self.assertTrue(publish.copy_problems(self.CFG, {"instagram": {"text": "x #fitfam"}}))


class VersionNotesTest(unittest.TestCase):
    def test_earlier_version_notes_are_not_carried(self):
        flags = ["Check the audio", "Not possible from this take: crop", "v2 addresses: shorter",
                 "New version because: brief changed", "Brief check: same day"]
        self.assertEqual(script.base_flags(flags), ["Check the audio", "Brief check: same day"])


class ReadyFolderTest(unittest.TestCase):
    def setUp(self):
        self.rdir = Path(tempfile.mkdtemp())
        (self.rdir / "2026-12-09_a_abc1c1.mp4").write_text("x")
        import common
        self.addCleanup(setattr, common, "ready_dir", common.ready_dir)  # never leak the stubs into other tests
        self.addCleanup(setattr, sync, "emit", sync.emit)
        common.ready_dir = lambda cfg: self.rdir
        sync.emit = lambda *a, **k: None
        self.con = sqlite3.connect(":memory:")
        self.con.execute("create table publish (source_id text, status text, created_at text, meta text)")
        self.con.execute("create table drafts (source_id text, output text)")
        self.con.execute("create table scripts (source_id text, status text, page_url text)")
        self.con.execute("insert into drafts values ('A', '/out/2026-12-09_a_abc1c1.mp4')")
        self.con.execute("insert into scripts values ('A', 'rendered', null)")
        self.posts = {"1": {"networks": {"tiktok": {"status": "PUBLISHED"}}}}

    def run_clear(self, meta):
        self.con.execute("delete from publish")
        self.con.execute("insert into publish values ('A', 'published', '', ?)",
                         (json.dumps({"per_network": True, "metricool": {"tiktok": {"uuid": "1"}}, **meta}),))
        sync.clear_posted({"data": self.rdir}, self.con, self.posts, {})
        return (self.rdir / "2026-12-09_a_abc1c1.mp4").exists()

    def test_kept_when_it_just_went_live(self):
        self.assertTrue(self.run_clear({}))

    def test_kept_within_48_hours(self):
        t = (datetime.now(timezone.utc) - timedelta(hours=47)).isoformat()
        self.assertTrue(self.run_clear({"all_live_at": t}))

    def test_removed_after_48_hours(self):
        t = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()
        self.assertFalse(self.run_clear({"all_live_at": t}))

    def test_kept_while_a_correction_is_open(self):
        self.con.execute("update scripts set status = 'pending'")
        t = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()
        self.assertTrue(self.run_clear({"all_live_at": t}))


if __name__ == "__main__":
    unittest.main()

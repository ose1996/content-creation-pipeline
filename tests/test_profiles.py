"""Per-profile rules: the engine's defaults are generic and switched off; a profile's pipeline.json turns its own rules
on. A new profile (pipelines/example) gets no other creator's names, folders, sign-off or physique rules."""
import io
import json
import re
import sys
import tempfile
import tokenize
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import inventory  # noqa: E402
import logbook  # noqa: E402
import publish  # noqa: E402
import release  # noqa: E402
import voiceover as vo  # noqa: E402
from profiles import OSEFIT, osefit  # noqa: E402

EXAMPLE = json.loads((ROOT / "pipelines/example/pipeline.json").read_text())


def tearDownModule():
    vo.configure(OSEFIT)  # leave the module as the other voiceover tests expect it


def take(text: str) -> dict:
    d = Path(tempfile.mkdtemp())
    words = [{"w": w, "start": k * 0.4, "end": k * 0.4 + 0.35} for k, w in enumerate(text.split())]
    (d / "t.json").write_text(json.dumps({"words": words}))
    return {"original": "x.m4a", "transcript": str(d / "t.json")}


class NothingOseFitInTheEngine(unittest.TestCase):
    def test_no_creator_specific_names_folders_or_ids_in_engine_strings(self):
        bad = re.compile(r"\b(Ose|Dot|Osefit|OseFit|BodyThesis)\b|Good luck on your journey|42d9a9fc|4339a9fc")
        hits = []
        for f in sorted((ROOT / "engine").glob("*.py")):
            for tk in tokenize.generate_tokens(io.StringIO(f.read_text()).readline):
                if tk.type != tokenize.COMMENT and bad.search(tk.string):
                    hits.append(f"{f.name}:{tk.start[0]}: {tk.string[:80]}")
        sh = (ROOT / "engine/watch.sh").read_text()
        hits += [f"watch.sh: {m.group(0)}" for m in bad.finditer(sh)]
        self.assertEqual(hits, [])


class ExampleProfile(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = dict(json.loads(json.dumps(EXAMPLE)), name="example", data=self.d, env={})
        vo.configure(self.cfg)

    def test_voiceover_lane_is_off(self):
        self.assertFalse(vo.enabled(self.cfg))
        self.assertEqual(vo.pending(self.cfg), (0, 0))
        self.assertEqual(vo.run(self.cfg), {})
        self.assertIsNone(vo.drive_folder(self.cfg))

    def test_no_gym_rules_by_default(self):
        self.assertEqual((vo.FAMILIES, vo.PARENT, vo.TEMPLATES, vo.FACE_FIRST), ({}, {}, {}, set()))
        self.assertFalse(vo.PHYSIQUE_OPENER)
        self.assertEqual((vo.SLOW_MIN, vo.LEAD_MAX, vo.TAIL_MAX, vo.STAMP_PX), (1.0, 0.0, 0.0, None))
        self.assertEqual(vo.families("rack pulls, then rows and bench"), [])
        self.assertEqual(vo.label_cfg(self.cfg), {})

    def test_no_sign_off_required_when_the_profile_has_none(self):
        card = {"url": "c", "title": "Weeknight Pasta", "hook": "Here's the fastest pasta I make on a weeknight."}
        m = vo.match_take(self.cfg, take("Here's the fastest pasta I make on a weeknight. Boil the water first."), [card])
        self.assertEqual((m["status"], m["card"]), ("matched", "c"))

    def test_people_come_from_the_profile(self):
        self.assertEqual(common.people(self.cfg),
                         {"creator": "Sam", "reviewer": "Reviewer", "notes_heading": "Reviewer's notes"})
        self.assertEqual(common.people({}), {"creator": "Creator", "reviewer": "Reviewer",
                                             "notes_heading": "Reviewer's notes"})
        self.assertEqual(common.people({"speaker": "Ana"})["creator"], "Ana")

    def test_log_rows_go_to_the_profiles_people(self):
        cfg = dict(self.cfg, notion={"log": "log"})
        logbook.emit(cfg, "r", "Question", "a", for_="creator")
        logbook.emit(cfg, "r", "Question", "b", for_="reviewer")
        logbook.emit(cfg, "r", "Note", "c")
        rows = [json.loads(x) for x in (self.d / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual([r["for"] for r in rows], ["Sam", "Reviewer", "Everyone"])

    def test_inventory_lists_only_the_profiles_folders(self):
        f = inventory.folders(self.cfg)
        self.assertEqual([x[0] for x in f], ["My Channel Inbox", "My Channel Inbox/Processed"])
        self.assertEqual(f[0][1], "My Channel Inbox")

    def test_watcher_shell_exports_the_names(self):
        with mock.patch("common.pipeline", lambda name: dict(self.cfg, inbox=self.d, data=self.d)):
            out = common.shell("example")
        self.assertIn("P_CREATOR=Sam", out)
        self.assertIn("P_REVIEWER=Reviewer", out)


class ExampleReleaseRules(unittest.TestCase):
    """Phase 2: how posts go out comes from the profile's "release" and "hashtags" blocks."""
    def setUp(self):
        self.cfg = json.loads(json.dumps(EXAMPLE))

    def test_no_spacing_check_and_no_hashtag_limits_by_default(self):
        self.assertEqual(release.spacing_hours(self.cfg), 0)
        posts = {"p": {"date": "2026-12-13T12:00:00", "networks": {"tiktok": {}}}}
        from datetime import datetime
        self.assertEqual(release.neighbours(self.cfg, posts, "tiktok", datetime(2026, 12, 13, 13), set()), [])
        caps = {"tiktok": {"title": "t", "text": "#a #b #c #d #e"}, "youtube": {"title": "#x", "description": "y"}}
        self.assertEqual(publish.copy_problems(self.cfg, caps), [])

    def test_timezone_and_copy_heading_are_the_profiles(self):
        self.assertEqual(common.tz_name({}), "UTC")
        self.assertEqual(common.tz_name(self.cfg), "America/New_York")
        self.assertEqual(release.copy_heading(dict(self.cfg, release={"copy_heading": "Caption"})), "Caption")
        self.assertIn('"Caption" has no tiktok', release.copy_missing({}, ["tiktok"], "Caption")[0])

    def test_retry_and_recheck_timings_are_the_profiles(self):
        meta = {"error": publish.RETRYABLE[0], "tries": 3, "at": "2000-01-01T00:00:00+00:00"}
        self.assertFalse(publish.retry_due(meta, cfg=self.cfg))  # 3 tries by default
        self.assertTrue(publish.retry_due(meta, cfg=dict(self.cfg, release={"retry_tries": 5})))


class OseFitProfile(unittest.TestCase):
    """The OseFit settings switch its rules back on, with the values it has always used."""
    def setUp(self):
        vo.configure(OSEFIT)

    def test_its_rules_are_on(self):
        self.assertTrue(vo.PHYSIQUE_OPENER)
        self.assertEqual((vo.SLOW_MIN, vo.LEAD_MAX, vo.TAIL_MAX, vo.STAMP_PX), (0.4, 8.0, 5.0, 60))
        self.assertEqual(vo.families("rack pulls, then T-bar rows"), ["rack pull", "row"])
        self.assertEqual(vo.FACE_FIRST, {"room-take-v1"})
        self.assertIn("gym-decision-v1", vo.TEMPLATES)
        self.assertTrue(vo.TEST_CARD.match("[Test] Bench") and vo.TEST_CARD.match("\\[TEST\\] Bench"))
        self.assertEqual(common.people(OSEFIT)["notes_heading"], "Dot's notes")
        f = inventory.folders(dict(OSEFIT, display_name="OseFit", drive={"inbox": "Osefit Inbox"},
                                   broll={"drive_folder": "Osefit B-roll"},
                                   voiceover={"drive_folder": "Osefit Voiceover"}))
        self.assertEqual([x[1] for x in f], ["OseFit Voiceover", "Voiceover / Processed", "OseFit Inbox",
                                             "Inbox / Processed", "OseFit B-roll", "B-roll / Archive"])

    def test_its_release_rules_are_on(self):
        self.assertEqual(release.spacing_hours(OSEFIT), 48)
        bad = publish.copy_problems(OSEFIT, {"youtube": {"title": "#x", "description": ""},
                                             "tiktok": {"title": "t", "text": "#BuildMuscle #StayLean #a #b"}})
        self.assertEqual(len(bad), 2)

    def test_the_sign_off_is_required(self):
        card = {"url": "c", "title": "T", "hook": "I'm trying to build a wider back, so here's how."}
        m = vo.match_take(OSEFIT, take("I'm trying to build a wider back, so here's how. Elbows down."), [card])
        self.assertEqual(m["status"], "incomplete")


class MatchingNumbersFromTheProfile(unittest.TestCase):
    def tearDown(self):
        vo.configure(OSEFIT)

    def test_hook_threshold_and_test_prefix_are_the_profiles(self):
        card = {"url": "c", "title": "T", "hook": "I'm trying to build a wider back, so here's how I train pull-ups."}
        t = take("I'm trying to build a wide back, so here's how I do my pull-ups. Good luck on your journey.")
        vo.configure(OSEFIT)
        self.assertEqual(vo.match_take(OSEFIT, t, [card])["status"], "matched")
        strict = osefit(voiceover=dict(OSEFIT["voiceover"], matching={"hook_min": 0.99}))
        vo.configure(strict)
        self.assertEqual(vo.match_take(strict, t, [card])["status"], "unmatched")
        vo.configure(osefit(voiceover=dict(OSEFIT["voiceover"], matching={"test_prefix": "DRAFT:"})))
        self.assertTrue(vo.TEST_CARD.match("draft: idea") and not vo.TEST_CARD.match("[Test] idea"))


if __name__ == "__main__":
    unittest.main()
